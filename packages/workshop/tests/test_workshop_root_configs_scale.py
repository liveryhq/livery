"""Root tool configs scale with package count and merge cleanly."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from livery.workshop._packages import package_roots
from livery.workshop._shipped_files import deliver
from workshop_installed import skip_unless_installed

CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
    "extensions = [\n"
    '    "astro", "basedpyright", "coverage", "mypy",\n'
    '    "pyrefly", "pytest", "python", "ruff", "ty",\n'
    "]\n\n"
    "[phases.typecheck.ty]\n"
    "check-tests = false\n\n"
    "[phases.typecheck.pyrefly]\n"
    "check-tests = false\n"
)

INVARIANT_CONFIGS = (
    "ruff.toml",
    "ty.toml",
    "pyrefly.toml",
    "pytest.toml",
    "pyrightconfig.json",
    ".coveragerc",
)


def _add_python_package(root: Path, name: str) -> None:
    pkg = root / "packages" / name
    (pkg / "src" / "acme" / name).mkdir(parents=True)
    (pkg / "tests").mkdir()
    (pkg / "src" / "acme" / name / "__init__.py").write_text("X = 1\n")
    (pkg / "tests" / f"test_{name}.py").write_text("def test_x(): pass\n")
    (pkg / "workshop.toml").write_text(f'name = "acme-{name}"\n')
    (pkg / "pyproject.toml").write_text(f'[project]\nname = "acme-{name}"\n')


def _add_astro_package(root: Path, name: str) -> None:
    pkg = root / "packages" / name
    (pkg / "src").mkdir(parents=True)
    (pkg / "src" / "helper.py").write_text("bad: int = 'no'\n")
    (pkg / "package.json").write_text(
        f'{{"name": "acme-{name}", "version": "0.1.0",'
        ' "dependencies": {"astro": "^5.0.0"}}\n'
    )


def _jsonc(text: str) -> dict[str, object]:
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
    loaded: dict[str, object] = json.loads(
        re.sub(r",(\s*[}\]])", r"\1", "\n".join(lines))
    )
    return loaded


def test_package_roots_returns_packages_seam(tmp_path: Path) -> None:
    assert package_roots(tmp_path) == ("packages",)


def test_adding_python_package_leaves_glob_configs_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skip_unless_installed(
        "astro",
        "basedpyright",
        "coverage",
        "mypy",
        "pyrefly",
        "pytest",
        "python",
        "ruff",
        "ty",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "workshop.toml").write_text(CONTRACT)
    _add_python_package(tmp_path, "alpha")
    _add_astro_package(tmp_path, "site")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: tmp_path
    )
    deliver(tmp_path)
    before = {name: (tmp_path / name).read_bytes() for name in INVARIANT_CONFIGS}

    # Verify non-Python Astro package is excluded from ruff, ty, pyrefly, basedpyright.
    ruff = tomllib.loads(before["ruff.toml"].decode())
    assert ruff["src"] == ["packages/**/src", "packages/**/tests", "tests"]
    assert "packages/site" in ruff["extend-exclude"]

    ty = tomllib.loads(before["ty.toml"].decode())
    assert ty["src"]["include"] == ["packages/**/src"]
    assert ty["src"]["exclude"] == ["packages/site"]

    pf = tomllib.loads(before["pyrefly.toml"].decode())
    assert pf["project-includes"] == ["packages/**/src"]
    assert pf["project-excludes"] == ["packages/site"]

    pt = tomllib.loads(before["pytest.toml"].decode())
    assert pt["pytest"]["pythonpath"] == ["tests"]
    assert pt["pytest"]["testpaths"] == ["packages", "tests"]

    bp = _jsonc(before["pyrightconfig.json"].decode())
    assert bp["include"] == ["packages", "tests", "tasks.py"]
    assert "packages/site" in bp["exclude"]  # type: ignore[operator]

    # Add a second Python package: all six root configs stay byte-identical.
    _add_python_package(tmp_path, "beta")
    deliver(tmp_path)
    after = {name: (tmp_path / name).read_bytes() for name in INVARIANT_CONFIGS}
    for name in INVARIANT_CONFIGS:
        assert after[name] == before[name], (
            f"{name} changed when adding a Python package"
        )


def test_pyproject_members_and_exclude_newer_are_multiline_and_merge_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python")
    base_contract = (
        "[workspace]\n"
        'name = "acme"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
        'copyright-year = "2026"\n'
        'extensions = ["python"]\n\n'
        "[dependencies]\n"
        'exclude-newer = "30d"\n'
        'exclude-newer-allow = ["acme-*", "livery-*"]\n'
    )
    # Build three copies: base (middle), branch A (+alpha), branch B (+zeta).
    renders: dict[str, str] = {}
    for label, extras in (
        ("base", ("middle",)),
        ("branch_a", ("alpha", "middle")),
        ("branch_b", ("middle", "zeta")),
    ):
        ws = tmp_path / label
        ws.mkdir()
        (ws / "workshop.toml").write_text(base_contract)
        for name in extras:
            _add_python_package(ws, name)
        monkeypatch.setattr(
            "livery.workshop._extensions.workspace_root",
            lambda start=None, root=ws: root,
        )
        deliver(ws)
        renders[label] = (ws / "pyproject.toml").read_text("utf-8")

    # Multi-line members and multi-line exclude-newer-package parse as valid TOML 1.0.
    parsed = tomllib.loads(renders["branch_a"])
    assert parsed["tool"]["uv"]["workspace"]["members"] == [
        "packages/alpha",
        "packages/middle",
    ]
    assert (
        'members = [\n    "packages/alpha",\n    "packages/middle",\n]'
        in renders["branch_a"]
    )
    assert "[tool.uv.exclude-newer-package]\n" in renders["branch_a"]
    assert parsed["tool"]["uv"]["exclude-newer-package"]["livery-workshop"] is False

    # Non-adjacent member additions 3-way merge cleanly without conflicts.
    base_file = tmp_path / "base.toml"
    a_file = tmp_path / "a.toml"
    b_file = tmp_path / "b.toml"
    base_file.write_text(renders["base"], encoding="utf-8")
    a_file.write_text(renders["branch_a"], encoding="utf-8")
    b_file.write_text(renders["branch_b"], encoding="utf-8")
    merged = subprocess.run(
        ["git", "merge-file", "-p", str(a_file), str(base_file), str(b_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert merged.returncode == 0, merged.stdout + merged.stderr
    merged_parsed = tomllib.loads(merged.stdout)
    assert merged_parsed["tool"]["uv"]["workspace"]["members"] == [
        "packages/alpha",
        "packages/middle",
        "packages/zeta",
    ]
