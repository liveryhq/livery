"""Tests for CI workflow caching, checkout filtering, and scoped native sync."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from livery.workshop import _entry, _sync
from livery.workshop._ci_generate import generate
from livery.workshop._packages import Package


def _workspace(tmp_path: Path, *, kind: str = "github") -> Path:
    root = tmp_path / f"ws-{kind}"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        "extensions = []\n\n"
        f'[forge]\nkind = "{kind}"\nowner = "acme"\n\n'
        "[ci]\n"
        'runners = ["ubuntu-latest", "macos-latest"]\n'
        'python-versions = ["3.13"]\n'
        'shards = { "ubuntu-latest" = 2, "macos-latest" = 1 }\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    pkg = root / "packages" / "alpha"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    return root


def test_skip_native_sync_env_var_defaults_off_and_recognizes_truthy_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_entry.SKIP_NATIVE_SYNC_VAR, raising=False)
    assert _entry.skip_native_sync() is False
    for raw, expected in (
        ("", False),
        ("0", False),
        ("false", False),
        ("1", True),
        ("true", True),
        ("YES", True),
    ):
        monkeypatch.setenv(_entry.SKIP_NATIVE_SYNC_VAR, raw)
        assert _entry.skip_native_sync() is expected


def test_sync_skips_native_members_only_when_opt_in_env_is_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """WORKSHOP_SKIP_NATIVE_SYNC=1 skips native prepare and uv sync builds."""
    pure_pkg = Package(
        directory=tmp_path / "packages" / "pure",
        path="packages/pure",
        name="demo-pure",
        depends=(),
        extensions=("python",),
    )
    native_pkg = Package(
        directory=tmp_path / "packages" / "native_ext",
        path="packages/native_ext",
        name="demo-native-ext",
        depends=(),
        extensions=("nanobind",),
    )
    uv_calls: list[tuple[str, ...]] = []
    synced_pkgs: list[tuple[str, ...]] = []

    monkeypatch.setattr(
        "livery.workshop._packages.discover_packages",
        lambda _root: (pure_pkg, native_pkg),
    )
    monkeypatch.setattr(
        "livery.workshop._lifecycle.sync",
        lambda pkgs, _root, **_kw: synced_pkgs.append(tuple(p.path for p in pkgs)),
    )
    monkeypatch.setattr(
        "livery.workshop._entry.native_member_paths",
        lambda _root: frozenset({"packages/native_ext"}),
    )
    monkeypatch.setattr(
        "livery.workshop._entry.native_members",
        lambda _root: ("demo-native-ext",),
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.stack_names",
        lambda _root: (),
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.install_places",
        lambda _names: {},
    )
    monkeypatch.setattr(
        "livery.footman.rescan_entry_points",
        lambda: None,
    )
    monkeypatch.setattr(
        "livery.workshop._uv.run_uv",
        lambda *args, **_kw: uv_calls.append(tuple(str(a) for a in args)),
    )

    # Default (unset): native packages still prepare and compile.
    monkeypatch.delenv(_entry.SKIP_NATIVE_SYNC_VAR, raising=False)
    _sync._prepare_installs(tmp_path)
    _sync._uv_sync(tmp_path, ("--locked",))
    assert synced_pkgs == [("packages/pure", "packages/native_ext")]
    assert uv_calls == [("sync", "--locked")]

    # Opt-in set (before .venv exists): native packages are skipped cleanly.
    synced_pkgs.clear()
    uv_calls.clear()
    monkeypatch.setenv(_entry.SKIP_NATIVE_SYNC_VAR, "1")
    _sync._prepare_installs(tmp_path)
    _sync._uv_sync(tmp_path, ("--locked",))
    assert synced_pkgs == [("packages/pure",)]
    assert uv_calls == [("sync", "--locked", "--no-install-package", "demo-native-ext")]
    out = capsys.readouterr().out
    assert "skipping native build(s) (demo-native-ext)" in out

    # With .venv site-packages and native src/ present, a fallback .pth exposes
    # skipped native Python sources for static typecheckers and cleans up on full sync.
    site = tmp_path / ".venv" / "lib" / "python3.14" / "site-packages"
    site.mkdir(parents=True)
    native_src = native_pkg.directory / "src"
    native_src.mkdir(parents=True)
    _sync._uv_sync(tmp_path, ("--locked",))
    pth = site / _sync._SKIPPED_NATIVE_PTH
    assert pth.read_text(encoding="utf-8") == f"{native_src.resolve().as_posix()}\n"

    monkeypatch.delenv(_entry.SKIP_NATIVE_SYNC_VAR, raising=False)
    _sync._uv_sync(tmp_path, ("--locked",))
    assert not pth.exists()


def test_generated_github_ci_emits_blob_filter_and_control_plane_skip_native(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path, kind="github")
    rendered = generate(root)
    doc: dict[str, Any] = yaml.safe_load(rendered[".github/workflows/ci.yml"])

    for full_job in ("plan", "static", "test", "gate"):
        checkout = next(
            s
            for s in doc["jobs"][full_job]["steps"]
            if str(s.get("uses", "")).startswith("actions/checkout@")
        )
        assert checkout["with"]["fetch-depth"] == 0, full_job
        assert checkout["with"]["filter"] == "blob:none", full_job

    # Non-full checkout (govern fetch-depth: 2) in govern.yml does not add blob:none.
    gov_doc: dict[str, Any] = yaml.safe_load(rendered[".github/workflows/govern.yml"])
    gov_checkout = next(
        s
        for s in gov_doc["jobs"]["govern"]["steps"]
        if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert gov_checkout["with"]["fetch-depth"] == 2
    assert "filter" not in gov_checkout["with"]

    # No job archives uv-cache across runs.
    for job_name in ("plan", "static", "test", "gate"):
        steps = doc["jobs"][job_name]["steps"]
        assert not any(
            str(s.get("uses", "")).startswith("actions/cache@")
            and "uv-cache" in str(s.get("with", {}).get("path", ""))
            for s in steps
        ), job_name

    # Control-plane jobs skip native builds; test legs pass matrix.skip_native_sync.
    for no_native_job in ("plan", "static", "gate"):
        enter = next(
            s
            for s in doc["jobs"][no_native_job]["steps"]
            if s.get("name") == "Enter the workspace"
        )
        assert str(enter["env"][_entry.SKIP_NATIVE_SYNC_VAR]) == "1"

    check_enter = next(
        s
        for s in doc["jobs"]["test"]["steps"]
        if s.get("name") == "Enter the workspace"
    )
    assert (
        check_enter["env"][_entry.SKIP_NATIVE_SYNC_VAR]
        == "${{ matrix.skip_native_sync }}"
    )


def test_keep_whole_package_tests_atomic_and_record_skipped(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from livery.workshop import _proved, _quality
    from livery.workshop._packages import Package

    hybrid = Package(
        name="hybrid",
        path="packages/hybrid",
        directory=tmp_path / "packages/hybrid",
        extensions=("python", "cmake"),
        depends=(),
        test_selection="off",
    )
    selective = Package(
        name="selective",
        path="packages/selective",
        directory=tmp_path / "packages/selective",
        extensions=("python",),
        depends=(),
        test_selection="on",
    )
    ctest_rec = SimpleNamespace(name="test.ctest", phase="test")
    pytest_rec = SimpleNamespace(name="test.pytest", phase="test")
    lint_rec = SimpleNamespace(name="lint.ruff", phase="lint")
    cands = [
        (ctest_rec, hybrid.path),
        (pytest_rec, hybrid.path),
        (pytest_rec, selective.path),
        (lint_rec, hybrid.path),
    ]
    # Hybrid package has test.pytest proved and test.ctest unproved -> both run.
    skip = frozenset(
        {
            _proved.unit_id("test.pytest", hybrid.path),
            _proved.unit_id("test.pytest", selective.path),
            _proved.unit_id("lint.ruff", hybrid.path),
        }
    )
    from typing import cast

    cands_typed = cast(Any, cands)
    atomic = _quality._keep_whole_package_tests_atomic(  # pyright: ignore[reportPrivateUsage]
        (hybrid, selective),
        cands_typed,
        skip,
    )
    assert _proved.unit_id("test.pytest", hybrid.path) not in atomic
    assert _proved.unit_id("lint.ruff", hybrid.path) in atomic
    assert _proved.unit_id("test.pytest", selective.path) in atomic

    # When both test steps of hybrid are skipped, record_skipped writes hybrid.
    both_skip = frozenset(
        {
            _proved.unit_id("test.ctest", hybrid.path),
            _proved.unit_id("test.pytest", hybrid.path),
        }
    )
    assert (
        _quality._keep_whole_package_tests_atomic(  # pyright: ignore[reportPrivateUsage]
            (hybrid, selective),
            cands_typed,
            both_skip,
        )
        == both_skip
    )
    _quality._record_skipped_whole_packages(  # pyright: ignore[reportPrivateUsage]
        tmp_path,
        (hybrid, selective),
        cands_typed,
        both_skip,
        running_test_pkgs=set(),
    )
    state = _proved.read_ran_items(tmp_path)
    assert hybrid.path in state.skipped
