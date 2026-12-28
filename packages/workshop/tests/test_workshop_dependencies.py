"""Tests for unified workspace ``[dependencies]`` supply-chain cooldown."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import (
    dependencies_cooldown,
    dependencies_exclude_newer_allow,
)
from livery.workshop._contract import forget_contracts
from livery.workshop._dependencies import (
    dependency_injections,
    probe_upgrade_exclude_newer_args,
    uv_exclude_newer_packages,
)
from livery.workshop._forge_config import CACHE_DIR_ENV, CONFIG_FILE
from livery.workshop._templates import apply_project
from livery.workshop._tools import exclude_newer_setting
from workshop_installed import skip_unless_installed


@pytest.fixture(autouse=True)
def _isolated_contract_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    forget_contracts()
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path / "wc-cache"))


def test_dependencies_cooldown_validation_and_toolroom_inheritance(
    tmp_path: Path,
) -> None:
    """``[dependencies] exclude-newer`` validates, cascades to toolroom, and yields."""
    assert dependencies_cooldown(tmp_path) == ""
    assert dependencies_exclude_newer_allow(tmp_path) == ()
    assert exclude_newer_setting(tmp_path) == ""

    contract = tmp_path / "workshop.toml"
    contract.write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[dependencies]\nexclude-newer = "0d"\n',
        encoding="utf-8",
    )
    forget_contracts()
    with pytest.raises(Failed, match=r"\[dependencies\] exclude-newer.*positive"):
        dependencies_cooldown(tmp_path)

    contract.write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[dependencies]\nexclude-newer = "30d"\n'
        'exclude-newer-allow = ["livery-*", "my_internal_pkg", "livery-*", ""]\n',
        encoding="utf-8",
    )
    forget_contracts()
    assert dependencies_cooldown(tmp_path) == "30d"
    assert dependencies_exclude_newer_allow(tmp_path) == (
        "livery-*",
        "my_internal_pkg",
    )
    # Toolroom inherits [dependencies] exclude-newer when [toolroom] omits it.
    assert exclude_newer_setting(tmp_path) == "30d"

    # Explicit [toolroom] exclude-newer overrides [dependencies] exclude-newer.
    contract.write_text(
        contract.read_text("utf-8") + '[toolroom]\nexclude-newer = "7d"\n',
        encoding="utf-8",
    )
    forget_contracts()
    assert exclude_newer_setting(tmp_path) == "7d"


def test_uv_exclude_newer_allow_expands_globs_and_renders_valid_uv_config(
    tmp_path: Path,
) -> None:
    """``exclude-newer-allow`` expands globs deterministically into ``[tool.uv]``."""
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[dependencies]\nexclude-newer = "30d"\n'
        'exclude-newer-allow = ["livery-*", "acme-*", "exact_dep"]\n',
        encoding="utf-8",
    )

    allowed = uv_exclude_newer_packages(
        tmp_path,
        extension_requirements=("livery-extensions-python>=0.2.0",),
        extra_requirements=("acme_core>=1.0", "acme-plugin>=0.2", "pytest>=8"),
    )
    assert "livery-ci" in allowed
    assert "livery-workshop" in allowed
    assert "livery-extensions-python" in allowed
    assert "acme-core" in allowed
    assert "acme-plugin" in allowed
    assert "exact-dep" in allowed
    assert "pytest" not in allowed

    injected = dependency_injections(
        tmp_path,
        extension_requirements=("livery-extensions-python>=0.2.0",),
    )
    assert injected["python_exclude_newer"] == "30d"
    assert "livery-workshop" in injected["python_exclude_newer_allow"]

    # Render real root pyproject.toml and verify uv parses it cleanly.
    apply_project(tmp_path)
    rendered = (tmp_path / "pyproject.toml").read_text("utf-8")
    assert 'exclude-newer = "30d"' in rendered
    assert '"livery-workshop" = false' in rendered
    assert '"exact-dep" = false' in rendered

    # Probe with real uv lock --dry-run (no network needed with empty deps).
    probe = tmp_path / "uv-probe"
    probe.mkdir()
    uv_section = rendered[
        rendered.index("[tool.uv]") : rendered.index("[tool.uv.workspace]")
    ]
    (probe / "pyproject.toml").write_text(
        '[project]\nname = "probe"\nversion = "0.0.1"\n'
        'requires-python = ">=3.11"\ndependencies = []\n'
        "[dependency-groups]\ndev = []\ndocs = []\n\n" + uv_section,
        encoding="utf-8",
    )
    result = subprocess.run(
        ["uv", "lock", "--dry-run"],
        cwd=probe,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_uv_exclude_newer_allow_discovers_member_requirements_via_python_extension(
    tmp_path: Path,
) -> None:
    """Member requirements expand ``exclude-newer-allow`` via ``python``."""
    skip_unless_installed("python")
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["python"]\n'
        '[dependencies]\nexclude-newer = "30d"\n'
        'exclude-newer-allow = ["acme-*"]\n',
        encoding="utf-8",
    )
    pkg = tmp_path / "packages" / "app"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text('name = "demo-app"\n', encoding="utf-8")
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "demo-app"\nversion = "0.0.1"\n'
        'requires-python = ">=3.11"\n'
        'dependencies = ["acme_core>=1.0", "acme-plugin>=0.2"]\n',
        encoding="utf-8",
    )
    allowed = uv_exclude_newer_packages(tmp_path)
    assert allowed == ("acme-core", "acme-plugin")
    apply_project(tmp_path)
    rendered = (tmp_path / "pyproject.toml").read_text("utf-8")
    assert '"acme-core" = false' in rendered
    assert '"acme-plugin" = false' in rendered


def test_dependencies_cooldown_inherits_from_workshop_config(tmp_path: Path) -> None:
    """``[defaults.dependencies]`` in ``workshop-config`` cascades into the repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(repo)], check=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "origin",
            "gitea@gitea.example.test:acme/demo.git",
        ],
        check=True,
    )
    (repo / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n', encoding="utf-8"
    )
    wc_dir = tmp_path / "wc-cache" / "GITEA_EXAMPLE_TEST" / "acme" / "workshop-config"
    wc_dir.mkdir(parents=True)
    (wc_dir / CONFIG_FILE).write_text(
        '[defaults.dependencies]\nexclude-newer = "30d"\n'
        'exclude-newer-allow = ["livery-*"]\n',
        encoding="utf-8",
    )
    forget_contracts()
    assert dependencies_cooldown(repo) == "30d"
    assert dependencies_exclude_newer_allow(repo) == ("livery-*",)
    assert exclude_newer_setting(repo) == "30d"


def test_uv_exclude_newer_allow_reads_uv_lock_and_probes_upgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``uv.lock`` and ``probe_upgrade_exclude_newer_args`` find new glob matches."""
    import livery.tools as tools
    from livery.workshop import _sync

    # Without cooldown or allow list, probe returns empty.
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n', encoding="utf-8"
    )
    assert probe_upgrade_exclude_newer_args(tmp_path) == ()

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[dependencies]\nexclude-newer = "30d"\n',
        encoding="utf-8",
    )
    assert probe_upgrade_exclude_newer_args(tmp_path) == ()

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[dependencies]\nexclude-newer = "30d"\n'
        'exclude-newer-allow = ["livery-*"]\n',
        encoding="utf-8",
    )
    # Invalid uv.lock is ignored cleanly.
    (tmp_path / "uv.lock").write_text("not toml = [", encoding="utf-8")
    assert "livery-locked-extra" not in uv_exclude_newer_packages(tmp_path)

    # Valid uv.lock surfaces locked matching dists.
    fake_hash = "sha256:" + "0" * 64
    ws_entry = (
        '[[package]]\nname = "livery-workshop"\nversion = "0.1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        f'wheels = [{{ hash = "{fake_hash}" }}]\n'
    )
    (tmp_path / "uv.lock").write_text(
        f"version = 1\n\n{ws_entry}"
        '\n[[package]]\nname = "livery_locked_extra"\nversion = "0.1.0"\n'
        '\n[[package]]\nname = "unrelated-pkg"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    allowed = uv_exclude_newer_packages(tmp_path)
    assert "livery-locked-extra" in allowed
    assert "unrelated-pkg" not in allowed

    # Probe calls uv lock --dry-run when pyproject.toml exists and discovers new dists.
    apply_project(tmp_path)
    seen_calls: list[tuple[str, ...]] = []

    class _FakeUvHandle:
        def opts(self, **_kw: object) -> object:
            def _call(*args: str) -> object:
                seen_calls.append(args)
                return type(
                    "_Res",
                    (),
                    {
                        "code": 0,
                        "stdout": (
                            "Added livery-brand-new v0.1.0\nAdded pytest v9.0.0\n"
                        ),
                        "stderr": "exclude-newer skipped livery-diag-hit\n",
                    },
                )()

            return _call

    monkeypatch.setattr(tools, "uv", _FakeUvHandle())
    args = probe_upgrade_exclude_newer_args(tmp_path)
    assert seen_calls == [
        ("lock", "--dry-run", "--upgrade", "--exclude-newer", "2099-01-01T00:00:00Z")
    ]
    assert "--exclude-newer-package" in args
    assert "livery-brand-new=false" in args
    assert "livery-diag-hit=false" in args
    assert "livery-locked-extra=false" in args
    assert all("pytest" not in a for a in args)

    scoped = probe_upgrade_exclude_newer_args(tmp_path, packages=("demo-pkg",))
    assert seen_calls[-1] == (
        "lock",
        "--dry-run",
        "--upgrade-package",
        "demo-pkg",
        "--exclude-newer",
        "2099-01-01T00:00:00Z",
    )
    assert "livery-brand-new=false" in scoped

    # lock(upgrade=True) forwards probed flags and re-locks when pyproject.toml grows.
    uv_runs: list[tuple[str, ...]] = []
    monkeypatch.setattr("livery.workshop._sync.workspace_root", lambda: tmp_path)
    monkeypatch.setattr("livery.git.is_sparse_checkout", lambda _r: False)
    monkeypatch.setattr("livery.workshop._tool_tasks.tools_lock", lambda **_kw: None)
    monkeypatch.setattr("livery.workshop._queries.answer", lambda *_a, **_kw: ())

    def _fake_run_uv(*uv_args: str, root: Path) -> None:
        uv_runs.append(uv_args)
        if uv_args and uv_args[0] == "lock" and "--upgrade" in uv_args:
            (root / "uv.lock").write_text(
                f"version = 1\n\n{ws_entry}"
                '\n[[package]]\nname = "livery-brand-new"\nversion = "0.1.0"\n',
                encoding="utf-8",
            )

    monkeypatch.setattr("livery.workshop._uv.run_uv", _fake_run_uv)
    _sync.lock(upgrade=True)
    assert "--upgrade" in uv_runs[0]
    assert "livery-brand-new=false" in uv_runs[0]
    assert uv_runs[1] == ("lock",)
    assert '"livery-brand-new" = false' in (tmp_path / "pyproject.toml").read_text(
        encoding="utf-8"
    )
