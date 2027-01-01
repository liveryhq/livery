"""Scale and soundness tests for closure-scoped proved fingerprinting and store ops.

Tests refusals, parse-failure fallbacks, and cache-miss paths first, then
verifies closure-scoped fingerprinting, sparse-cone discipline, local
``proved-local`` orphan blob sweeping, two-pass ``only=`` item lookup, and
OID-preserving ``write_observations``.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.git import _objects
from livery.git.testing import seeded
from livery.workshop import _proved, _sweep
from livery.workshop._ci_context import RunContext
from livery.workshop._influence import InputEntry, Inputs
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._steps import PACKAGE, Option, StepRecord

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _lock_entry(name: str, version: str, source: str, *deps: str) -> str:
    listed = ", ".join(f'{{ name = "{dep}" }}' for dep in deps)
    return (
        f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {source}\n'
        f"dependencies = [{listed}]\n\n"
    )


_PYPI = '{ registry = "https://pypi.org/simple" }'


def _build_uv_lock(
    *,
    requires_python: str = ">=3.11",
    members: tuple[str, ...] = ("acme-base", "acme-consumer", "acme-alone"),
    six_version: str = "1.16.0",
    attrs_version: str = "24.1.0",
    alone_version: str = "0.1.0",
    workshop_version: str = "0.9.0",
    include_workshop: bool = True,
    extra_entries: str = "",
) -> str:
    member_list = ", ".join(f'"{m}"' for m in members)
    dev_deps = ", ".join(f'{{ name = "{m}" }}' for m in (*members, "pytest"))
    parts = [
        f'version = 1\nrevision = 1\nrequires-python = "{requires_python}"\n\n',
        f"[manifest]\nmembers = [{member_list}]\n\n",
        (
            '[[package]]\nname = "demo"\nversion = "0.0.1"\n'
            'source = { virtual = "." }\n\n'
            f"[package.dev-dependencies]\ndev = [{dev_deps}]\n\n"
        ),
        _lock_entry("acme-base", "0.1.0", '{ editable = "packages/base" }', "six"),
        _lock_entry(
            "acme-consumer",
            "0.1.0",
            '{ editable = "packages/consumer" }',
            "acme-base",
        ),
        _lock_entry(
            "acme-alone",
            alone_version,
            '{ editable = "packages/alone" }',
            "attrs",
        ),
        _lock_entry("six", six_version, _PYPI),
        _lock_entry("attrs", attrs_version, _PYPI),
        _lock_entry("pytest", "9.0.0", _PYPI),
    ]
    if include_workshop:
        parts.append(_lock_entry("livery-workshop", workshop_version, _PYPI))
    if extra_entries:
        parts.append(extra_entries)
    return "".join(parts)


def _build_pyproject(
    *,
    requires_python: str = ">=3.11",
    members: tuple[str, ...] = ("packages/base", "packages/consumer", "packages/alone"),
    member_names: tuple[str, ...] = ("acme-base", "acme-consumer", "acme-alone"),
    dev_tools: tuple[str, ...] = ("pytest>=9.0",),
    docs_group: tuple[str, ...] = ("zensical>=0.0.50",),
    uv_extra: str = "",
    footman_extra: str = "",
    custom_table: str = "",
    exclude_newer_pkgs: dict[str, Any] | None = None,
) -> str:
    members_toml = ", ".join(f'"{m}"' for m in members)
    sources_lines = "\n".join(
        f"{name} = {{ workspace = true }}" for name in member_names
    )
    dev_entries = ",\n".join(f'    "{item}"' for item in (*member_names, *dev_tools))
    docs_entries = ",\n".join(f'    "{item}"' for item in docs_group)
    enp_block = ""
    if exclude_newer_pkgs:
        enp_lines = "\n".join(
            f"{k} = {json.dumps(v)}" for k, v in exclude_newer_pkgs.items()
        )
        enp_block = f"\n[tool.uv.exclude-newer-package]\n{enp_lines}\n"
    return (
        f'[project]\nname = "demo"\nversion = "0.0.1"\n'
        f'requires-python = "{requires_python}"\n\n'
        f'[tool.uv]\npackage = false\ndefault-groups = ["dev", "docs"]\n'
        f"{uv_extra}{enp_block}\n"
        f"[tool.uv.workspace]\nmembers = [{members_toml}]\n\n"
        f"[tool.uv.sources]\n{sources_lines}\n\n"
        f"[dependency-groups]\ndocs = [\n{docs_entries},\n]\n"
        f"dev = [\n{dev_entries},\n]\n\n"
        f'[tool.footman]\nuv-handoff = "enter"\n{footman_extra}\n'
        f"{custom_table}"
    )


def _build_mypy_ini(
    *,
    files: tuple[str, ...] = (
        "packages/base/src",
        "packages/base/tests",
        "packages/consumer/src",
        "packages/consumer/tests",
        "packages/alone/src",
        "packages/alone/tests",
        "tests",
        "tasks.py",
    ),
    mypy_path: tuple[str, ...] = (
        "typings",
        "packages/base/src",
        "packages/base/tests",
        "packages/consumer/src",
        "packages/consumer/tests",
        "packages/alone/src",
        "packages/alone/tests",
        "tests",
    ),
    strict: str = "True",
    extra_section: str = "",
) -> str:
    files_body = ",\n    ".join(files)
    path_body = ",\n    ".join(mypy_path)
    return (
        "[mypy]\n"
        f"files =\n    {files_body}\n"
        f"mypy_path =\n    {path_body}\n"
        f"strict = {strict}\n"
        "python_version = 3.11\n\n"
        "[mypy-livery.*]\n"
        "disallow_untyped_defs = True\n"
        f"{extra_section}"
    )


def _build_scale_workspace(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    clone = base / "work"
    _git(base, "clone", "-q", str(bare), str(clone))

    (clone / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n', encoding="utf-8"
    )
    (clone / "pyproject.toml").write_text(
        _build_pyproject(
            exclude_newer_pkgs={
                "acme-base": False,
                "acme-consumer": False,
                "acme-alone": False,
            }
        ),
        encoding="utf-8",
    )
    (clone / "uv.lock").write_text(_build_uv_lock(), encoding="utf-8")
    (clone / "mypy.ini").write_text(_build_mypy_ini(), encoding="utf-8")

    for name, deps in (
        ("base", ()),
        ("consumer", ("packages/base",)),
        ("alone", ()),
    ):
        pkg = clone / "packages" / name
        (pkg / "src" / name).mkdir(parents=True)
        (pkg / "tests").mkdir(parents=True)
        (pkg / "src" / name / "mod.py").write_text(f"{name} = 1\n", encoding="utf-8")
        (pkg / "tests" / f"test_{name}.py").write_text(
            "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
        )
        (pkg / "tests" / "conftest.py").write_text("FLAG = 1\n", encoding="utf-8")
        (pkg / "pyproject.toml").write_text(
            f'[project]\nname = "acme-{name}"\n', encoding="utf-8"
        )
        dep_lines = "".join(
            f'\n[[depends]]\npath = "{dep}"\nkind = "runtime"\nfloor = "0.1.0"\n'
            for dep in deps
        )
        (pkg / "workshop.toml").write_text(
            f'name = "acme-{name}"\n'
            '[categories]\nsource = ["src/**"]\n'
            'test = ["tests/**/test_*.py"]\n'
            'test-support = ["tests/**"]\n'
            f"{dep_lines}",
            encoding="utf-8",
        )

    # Non-Python package absent from uv.lock that depends on packages/base.
    site = clone / "packages" / "site"
    (site / "src").mkdir(parents=True)
    (site / "src" / "index.html").write_text("<h1>site</h1>\n", encoding="utf-8")
    (site / "workshop.toml").write_text(
        'name = "acme-site"\n'
        '[categories]\nsource = ["src/**"]\n\n'
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )

    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "seed scale workspace")
    _git(clone, "push", "-q", "-u", "origin", "main")


def _make_scale_workspace(tmp_path: Path) -> tuple[Path, Path]:
    """Bare origin + clone with base, consumer, alone, and non-python site."""
    seeded(_build_scale_workspace, tmp_path)
    bare = tmp_path / "origin.git"
    clone = tmp_path / "work"
    return bare, clone


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _plat(
    os_name: str = "ubuntu-latest",
    image: str = "ubuntu24:20261201.1",
    py: str = "3.14.6",
) -> _proved.Platform:
    return _proved.Platform(os=os_name, image=image, python=py)


# --- 1. Refusals, parse-failure fallbacks, and fail-closed paths first -------


def test_malformed_root_configs_and_unresolved_provider_fall_back_to_raw_digest(
    tmp_path: Path,
) -> None:
    """Malformed uv.lock, pyproject.toml, mypy.ini, or missing provider fail closed."""
    _, clone = _make_scale_workspace(tmp_path)
    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    ruff_step = StepRecord("ruff", "lint", lambda _c: None, scope=PACKAGE)
    mypy_step = StepRecord(
        "mypy", "typecheck", lambda _c: None, scope=PACKAGE, extension="mypy"
    )
    dists = {"pytest": "9.0.0"}

    # 1. Malformed uv.lock falls back to raw digest in step_fingerprint and fallback.
    (clone / "uv.lock").write_text("[[package]\nbroken = 1\n", encoding="utf-8")
    fp_bad_lock_1 = _proved.step_fingerprint(ruff_step, ctx, "packages/base")
    fb_bad_lock_1 = _proved.unrecorded_fallback_fingerprint(
        clone,
        "packages/base/tests/test_base.py",
        mode="closure",
        packages=packages,
        installed_dists=dists,
    )
    (clone / "uv.lock").write_text("[[package]\nbroken = 2\n", encoding="utf-8")
    assert _proved.step_fingerprint(ruff_step, ctx, "packages/base") != fp_bad_lock_1
    assert (
        _proved.unrecorded_fallback_fingerprint(
            clone,
            "packages/base/tests/test_base.py",
            mode="closure",
            packages=packages,
            installed_dists=dists,
        )
        != fb_bad_lock_1
    )
    (clone / "uv.lock").write_text(_build_uv_lock(), encoding="utf-8")

    # 2. Unresolvable provider distribution in uv.lock falls back to raw uv.lock digest.
    (clone / "uv.lock").write_text(
        _build_uv_lock(include_workshop=False), encoding="utf-8"
    )
    fp_unres_1 = _proved.step_fingerprint(ruff_step, ctx, "packages/base")
    (clone / "uv.lock").write_text(
        _build_uv_lock(include_workshop=False, attrs_version="25.0.0"), encoding="utf-8"
    )
    assert _proved.step_fingerprint(ruff_step, ctx, "packages/base") != fp_unres_1
    (clone / "uv.lock").write_text(_build_uv_lock(), encoding="utf-8")

    # 3. Malformed root pyproject.toml falls back to raw digest.
    (clone / "pyproject.toml").write_text("[project\nbroken = 1\n", encoding="utf-8")
    fp_bad_py_1 = _proved.step_fingerprint(ruff_step, ctx, "packages/base")
    fb_bad_py_1 = _proved.unrecorded_fallback_fingerprint(
        clone,
        "packages/base/tests/test_base.py",
        mode="closure",
        packages=packages,
        installed_dists=dists,
    )
    (clone / "pyproject.toml").write_text("[project\nbroken = 2\n", encoding="utf-8")
    assert _proved.step_fingerprint(ruff_step, ctx, "packages/base") != fp_bad_py_1
    assert (
        _proved.unrecorded_fallback_fingerprint(
            clone,
            "packages/base/tests/test_base.py",
            mode="closure",
            packages=packages,
            installed_dists=dists,
        )
        != fb_bad_py_1
    )
    (clone / "pyproject.toml").write_text(_build_pyproject(), encoding="utf-8")

    # 4. Malformed mypy.ini falls back to raw digest for mypy, ignored by non-mypy.
    (clone / "mypy.ini").write_text("not_a_section = 1\n", encoding="utf-8")
    fp_mypy_bad_1 = _proved.step_fingerprint(mypy_step, ctx, "packages/base")
    fp_ruff_bad_1 = _proved.step_fingerprint(ruff_step, ctx, "packages/base")
    (clone / "mypy.ini").write_text("not_a_section = 2\n", encoding="utf-8")
    assert _proved.step_fingerprint(mypy_step, ctx, "packages/base") != fp_mypy_bad_1
    assert _proved.step_fingerprint(ruff_step, ctx, "packages/base") == fp_ruff_bad_1


def test_write_observations_and_local_sweep_refusals(tmp_path: Path) -> None:
    """Remote writes refuse outside CI/offline; corrupt rows block local blob drops."""
    _, clone = _make_scale_workspace(tmp_path)
    desk = _desk_store(clone)
    obs = _proved.Observation(
        step="test.pytest",
        target="packages/base/tests/test_base.py",
        verdict=_proved.GREEN,
        fingerprint="a" * 64,
        platform=_plat(),
    )
    # Non-CI remote write is refused.
    why_non_ci = _proved.write_observations(
        clone, [obs], base="main", leg="check-ubuntu-latest-3-14", store=desk
    )
    assert "only a CI run writes" in why_non_ci

    # Offline fetched_snapshot refuses remote write, allows local write.
    assert (
        git.FETCHED.put(
            desk,
            {"origin.json": {"refs": 0, "series": []}},
            message="seed mirror",
        )
        == ""
    )
    ci_mirror = _ci_store(clone)
    with git.fetched_snapshot(ci_mirror):
        why_offline = _proved.write_observations(
            clone, [obs], base="main", leg="check-ubuntu-latest-3-14", store=ci_mirror
        )
        assert "writes nothing to origin" in why_offline
        assert _proved.write_observations(clone, [obs], local=True, store=desk) == ""

    # Corrupt row on LOCAL blocks orphan blob deletion (fail-closed).
    assert (
        git.put(
            desk,
            _proved.LOCAL.ref,
            {
                "corrupt.json": "{not-valid-json",
                "reads/orphan99.json": '{"files":{}}',
            },
            message="plant corrupt row and orphan",
        )
        == ""
    )
    assert (
        _proved.sweep_proved_store(clone, remote=False, dry_run=False, store=desk) == []
    )
    after = git.read_bytes(desk, _proved.LOCAL.ref)
    assert after.files is not None
    assert "reads/orphan99.json" in after.files


# --- 2. Closure-scoped fingerprinting & sparse-cone discipline ---------------


def test_closure_scoped_fingerprints_ignore_unrelated_siblings(tmp_path: Path) -> None:
    """Adding/removing/bumping an unrelated package leaves other fingerprints stable."""
    _, clone = _make_scale_workspace(tmp_path)
    ruff_step = StepRecord("ruff", "lint", lambda _c: None, scope=PACKAGE)
    # Give mypy step a resolvable provider dist in uv.lock via livery.workshop.
    mypy_step_installed = StepRecord(
        "mypy",
        "typecheck",
        lambda _c: None,
        scope=PACKAGE,
        extension="livery.workshop",
    )
    dists = {"pytest": "9.0.0"}

    def _snapshot() -> dict[str, str]:
        pkgs = discover_packages(clone)
        ctx = PhaseContext(root=clone, packages=pkgs)
        cache = _proved.FingerprintContext.for_root(clone, pkgs)
        files = _proved._workspace_nonignored_files(clone)
        return {
            "ruff:base": _proved.step_fingerprint(
                ruff_step, ctx, "packages/base", cache=cache
            ),
            "ruff:consumer": _proved.step_fingerprint(
                ruff_step, ctx, "packages/consumer", cache=cache
            ),
            "ruff:alone": _proved.step_fingerprint(
                ruff_step, ctx, "packages/alone", cache=cache
            ),
            "ruff:site": _proved.step_fingerprint(
                ruff_step, ctx, "packages/site", cache=cache
            ),
            "mypy:base": _proved.step_fingerprint(
                mypy_step_installed, ctx, "packages/base", cache=cache
            ),
            "mypy:consumer": _proved.step_fingerprint(
                mypy_step_installed, ctx, "packages/consumer", cache=cache
            ),
            "mypy:alone": _proved.step_fingerprint(
                mypy_step_installed, ctx, "packages/alone", cache=cache
            ),
            "fb:base": _proved.unrecorded_fallback_fingerprint(
                clone,
                "packages/base/tests/test_base.py",
                mode="closure",
                packages=pkgs,
                installed_dists=dists,
                workspace_files=files,
            ),
            "fb:consumer": _proved.unrecorded_fallback_fingerprint(
                clone,
                "packages/consumer/tests/test_consumer.py",
                mode="closure",
                packages=pkgs,
                installed_dists=dists,
                workspace_files=files,
            ),
            "fb:alone": _proved.unrecorded_fallback_fingerprint(
                clone,
                "packages/alone/tests/test_alone.py",
                mode="closure",
                packages=pkgs,
                installed_dists=dists,
                workspace_files=files,
            ),
        }

    baseline = _snapshot()

    # 1. Add a brand-new unrelated sibling package packages/newcomer and update
    #    pyproject.toml, uv.lock, and mypy.ini.
    newcomer = clone / "packages" / "newcomer"
    (newcomer / "src" / "newcomer").mkdir(parents=True)
    (newcomer / "src" / "newcomer" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (newcomer / "pyproject.toml").write_text(
        '[project]\nname = "acme-newcomer"\n', encoding="utf-8"
    )
    (newcomer / "workshop.toml").write_text(
        'name = "acme-newcomer"\n', encoding="utf-8"
    )
    (clone / "pyproject.toml").write_text(
        _build_pyproject(
            members=(
                "packages/base",
                "packages/consumer",
                "packages/alone",
                "packages/newcomer",
            ),
            member_names=(
                "acme-base",
                "acme-consumer",
                "acme-alone",
                "acme-newcomer",
            ),
            exclude_newer_pkgs={
                "acme-base": False,
                "acme-consumer": False,
                "acme-alone": False,
                "acme-newcomer": False,
            },
        ),
        encoding="utf-8",
    )
    (clone / "uv.lock").write_text(
        _build_uv_lock(
            members=("acme-base", "acme-consumer", "acme-alone", "acme-newcomer"),
            extra_entries=(
                _lock_entry(
                    "acme-newcomer",
                    "0.1.0",
                    '{ editable = "packages/newcomer" }',
                    "click",
                )
                + _lock_entry("click", "8.2.0", _PYPI)
            ),
        ),
        encoding="utf-8",
    )
    (clone / "mypy.ini").write_text(
        _build_mypy_ini(
            files=(
                "packages/base/src",
                "packages/base/tests",
                "packages/consumer/src",
                "packages/consumer/tests",
                "packages/alone/src",
                "packages/alone/tests",
                "packages/newcomer/src",
                "tests",
                "tasks.py",
            ),
            mypy_path=(
                "typings",
                "packages/base/src",
                "packages/base/tests",
                "packages/consumer/src",
                "packages/consumer/tests",
                "packages/alone/src",
                "packages/alone/tests",
                "packages/newcomer/src",
                "tests",
            ),
        ),
        encoding="utf-8",
    )

    assert _snapshot() == baseline

    # 2. Bump unrelated sibling alone's version and dependency (attrs) in uv.lock.
    (clone / "uv.lock").write_text(
        _build_uv_lock(
            members=("acme-base", "acme-consumer", "acme-alone", "acme-newcomer"),
            alone_version="0.2.0",
            attrs_version="25.1.0",
            extra_entries=(
                _lock_entry(
                    "acme-newcomer",
                    "0.1.0",
                    '{ editable = "packages/newcomer" }',
                    "click",
                )
                + _lock_entry("click", "8.2.0", _PYPI)
            ),
        ),
        encoding="utf-8",
    )
    after_alone_bump = _snapshot()
    assert after_alone_bump["ruff:base"] == baseline["ruff:base"]
    assert after_alone_bump["ruff:consumer"] == baseline["ruff:consumer"]
    assert after_alone_bump["ruff:site"] == baseline["ruff:site"]
    assert after_alone_bump["mypy:base"] == baseline["mypy:base"]
    assert after_alone_bump["mypy:consumer"] == baseline["mypy:consumer"]
    assert after_alone_bump["fb:base"] == baseline["fb:base"]
    assert after_alone_bump["fb:consumer"] == baseline["fb:consumer"]
    # alone itself MUST invalidate!
    assert after_alone_bump["ruff:alone"] != baseline["ruff:alone"]
    assert after_alone_bump["mypy:alone"] != baseline["mypy:alone"]
    assert after_alone_bump["fb:alone"] != baseline["fb:alone"]

    # 3. Bump packages/base's dependency (six): invalidates base, consumer, AND
    #    non-python site (which depends on base), leaving alone untouched!
    (clone / "uv.lock").write_text(
        _build_uv_lock(
            members=("acme-base", "acme-consumer", "acme-alone", "acme-newcomer"),
            alone_version="0.2.0",
            attrs_version="25.1.0",
            six_version="1.17.0",
            extra_entries=(
                _lock_entry(
                    "acme-newcomer",
                    "0.1.0",
                    '{ editable = "packages/newcomer" }',
                    "click",
                )
                + _lock_entry("click", "8.2.0", _PYPI)
            ),
        ),
        encoding="utf-8",
    )
    after_six_bump = _snapshot()
    assert after_six_bump["ruff:base"] != after_alone_bump["ruff:base"]
    assert after_six_bump["ruff:consumer"] != after_alone_bump["ruff:consumer"]
    assert after_six_bump["ruff:site"] != after_alone_bump["ruff:site"]
    assert after_six_bump["fb:base"] != after_alone_bump["fb:base"]
    assert after_six_bump["fb:consumer"] != after_alone_bump["fb:consumer"]
    assert after_six_bump["ruff:alone"] == after_alone_bump["ruff:alone"]
    assert after_six_bump["fb:alone"] == after_alone_bump["fb:alone"]

    # 4. Bump installed extension distribution (livery-workshop) in uv.lock:
    #    invalidates steps provided by livery.workshop!
    (clone / "uv.lock").write_text(
        _build_uv_lock(
            members=("acme-base", "acme-consumer", "acme-alone", "acme-newcomer"),
            alone_version="0.2.0",
            attrs_version="25.1.0",
            six_version="1.17.0",
            workshop_version="0.10.0",
            extra_entries=(
                _lock_entry(
                    "acme-newcomer",
                    "0.1.0",
                    '{ editable = "packages/newcomer" }',
                    "click",
                )
                + _lock_entry("click", "8.2.0", _PYPI)
            ),
        ),
        encoding="utf-8",
    )
    after_ext_bump = _snapshot()
    assert after_ext_bump["ruff:alone"] != after_six_bump["ruff:alone"]
    assert after_ext_bump["mypy:alone"] != after_six_bump["mypy:alone"]

    # 5. Global [mypy] setting change invalidates mypy ONLY, not ruff!
    (clone / "mypy.ini").write_text(_build_mypy_ini(strict="False"), encoding="utf-8")
    after_mypy_setting = _snapshot()
    assert after_mypy_setting["mypy:base"] != after_ext_bump["mypy:base"]
    assert after_mypy_setting["mypy:alone"] != after_ext_bump["mypy:alone"]
    assert after_mypy_setting["ruff:base"] == after_ext_bump["ruff:base"]
    assert after_mypy_setting["ruff:alone"] == after_ext_bump["ruff:alone"]

    # 6. Global root pyproject.toml settings still invalidate every package.
    global_edits = (
        ("requires_python", _build_pyproject(requires_python=">=3.12")),
        ("prerelease", _build_pyproject(uv_extra='prerelease = "allow"\n')),
        ("docs_group", _build_pyproject(docs_group=("zensical>=0.1.0",))),
        ("dev_tools", _build_pyproject(dev_tools=("pytest>=9.1",))),
        ("footman_extra", _build_pyproject(footman_extra="extra-flag = true\n")),
        (
            "custom_table",
            _build_pyproject(custom_table="\n[tool.custom]\nenabled = true\n"),
        ),
    )
    before_global = after_mypy_setting
    for label, text in global_edits:
        (clone / "pyproject.toml").write_text(text, encoding="utf-8")
        after_global = _snapshot()
        assert after_global["ruff:base"] != before_global["ruff:base"], label
        assert after_global["ruff:alone"] != before_global["ruff:alone"], label
        assert after_global["fb:base"] != before_global["fb:base"], label
        before_global = after_global


def test_check_tests_false_excludes_test_and_test_support_from_fingerprint(
    tmp_path: Path,
) -> None:
    """When check-tests is false, editing test/test-support files keeps fp stable."""
    _, clone = _make_scale_workspace(tmp_path)
    (clone / "packages" / "base" / "workshop.toml").write_text(
        (clone / "packages" / "base" / "workshop.toml").read_text("utf-8")
        + "\n[phases.typecheck.ty]\ncheck-tests = false\n",
        encoding="utf-8",
    )
    ty_step = StepRecord(
        "ty",
        "typecheck",
        lambda _c: None,
        scope=PACKAGE,
        options=(Option("check-tests", "bool", True, "check tests"),),
        inputs=Inputs(
            reads=(
                InputEntry(category="source", suffixes=(".py", ".pyi")),
                InputEntry(category="test", suffixes=(".py", ".pyi")),
                InputEntry(category="test-support", suffixes=(".py", ".pyi")),
            ),
        ),
    )

    pkgs = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=pkgs)
    base_before = _proved.step_fingerprint(ty_step, ctx, "packages/base")
    alone_before = _proved.step_fingerprint(ty_step, ctx, "packages/alone")

    # Editing test & test-support under base (check-tests = false) keeps fp stable.
    (clone / "packages" / "base" / "tests" / "test_base.py").write_text(
        "def test_ok() -> None:\n    assert 1 == 1\n", encoding="utf-8"
    )
    (clone / "packages" / "base" / "tests" / "conftest.py").write_text(
        "FLAG = 2\n", encoding="utf-8"
    )
    assert _proved.step_fingerprint(ty_step, ctx, "packages/base") == base_before

    # Editing test under alone (check-tests = true default) invalidates alone!
    (clone / "packages" / "alone" / "tests" / "test_alone.py").write_text(
        "def test_ok() -> None:\n    assert 2 == 2\n", encoding="utf-8"
    )
    assert _proved.step_fingerprint(ty_step, ctx, "packages/alone") != alone_before

    # Editing src under base still invalidates base!
    (clone / "packages" / "base" / "src" / "base" / "mod.py").write_text(
        "base = 2\n", encoding="utf-8"
    )
    assert _proved.step_fingerprint(ty_step, ctx, "packages/base") != base_before


def test_sparse_cone_never_reads_unrelated_sibling_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fingerprinting consumer never reads disk contents under unrelated alone."""
    _, clone = _make_scale_workspace(tmp_path)
    pkgs = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=pkgs)
    step = StepRecord(
        "ruff",
        "lint",
        lambda _c: None,
        scope=PACKAGE,
        inputs=Inputs(
            reads=(
                InputEntry(category="source", suffixes=(".py",)),
                InputEntry(category="test", suffixes=(".py",)),
            )
        ),
    )
    unrelated_root = (clone / "packages" / "alone").resolve()
    real_read_bytes = Path.read_bytes
    real_read_text = Path.read_text

    def _guard_read_bytes(self: Path) -> bytes:
        resolved = self.resolve()
        if resolved == unrelated_root or unrelated_root in resolved.parents:
            raise AssertionError(f"sparse-cone violation (read_bytes): {self}")
        return real_read_bytes(self)

    def _guard_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        resolved = self.resolve()
        if resolved == unrelated_root or unrelated_root in resolved.parents:
            raise AssertionError(f"sparse-cone violation (read_text): {self}")
        return real_read_text(self, *args, **kwargs)

    cache = _proved.FingerprintContext.for_root(clone, pkgs)
    monkeypatch.setattr(Path, "read_bytes", _guard_read_bytes)
    monkeypatch.setattr(Path, "read_text", _guard_read_text)

    fp = _proved.step_fingerprint(step, ctx, "packages/consumer", cache=cache)
    assert len(fp) == 64
    fb = _proved.unrecorded_fallback_fingerprint(
        clone,
        "packages/consumer/tests/test_consumer.py",
        mode="closure",
        packages=pkgs,
        installed_dists={"pytest": "9.0.0"},
    )
    assert len(fb) == 64


# --- 3. Local proved-local orphan blob sweeping ------------------------------


def test_local_sweep_prunes_orphan_reads_preserving_live_oids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local sweep_store prunes orphaned reads/ blobs on proved-local in-process."""
    _, clone = _make_scale_workspace(tmp_path)
    desk = _desk_store(clone)
    plat = _plat()

    live_rs = _proved.ItemReadSet(files={"packages/base/src/base/mod.py": "1" * 64})
    live_blob = _proved.read_set_blob_name(live_rs.fingerprint())
    # Write KEEP_READ_SETS + 2 distinct read-sets for one item so older ones become
    # orphaned on proved-local, plus plant an explicit extra orphan blob.
    evicted_blobs: list[str] = []
    for idx in range(_proved.KEEP_READ_SETS + 2):
        rs = (
            live_rs
            if idx == _proved.KEEP_READ_SETS + 1
            else _proved.ItemReadSet(
                files={"packages/base/src/base/mod.py": f"{idx:064x}"}
            )
        )
        if idx < 2:
            evicted_blobs.append(_proved.read_set_blob_name(rs.fingerprint()))
        obs = _proved.Observation(
            step="test.pytest",
            target="packages/base/tests/test_base.py",
            verdict=_proved.GREEN,
            fingerprint=rs.fingerprint(),
            platform=plat,
            when=f"2026-12-10T10:0{idx}:00+00:00",
            read_set=rs,
        )
        assert _proved.write_observations(clone, [obs], local=True, store=desk) == ""

    assert (
        git.put(
            desk,
            _proved.LOCAL.ref,
            {"reads/planted001.json": '{"files":{}}'},
            message="plant local orphan",
        )
        == ""
    )

    with _objects.opened(clone) as repo:
        sha_before = _objects.ref_value(repo, _proved.LOCAL.ref.encode())
        assert sha_before is not None
        entries_before = _objects.tree_entries(repo, sha_before)
    assert live_blob in entries_before
    assert "reads/planted001.json" in entries_before
    for eb in evicted_blobs:
        assert eb in entries_before
    live_oid_before = entries_before[live_blob]

    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: desk)
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

    # Dry-run reports drops without mutating LOCAL.ref.
    dry_lines = _sweep.sweep_store(clone, dry_run=True, now=now)
    assert any(
        "refs/workshop-local/proved-local: would drop 3 unreferenced read-set blob(s)"
        in line
        for line in dry_lines
    ), dry_lines
    with _objects.opened(clone) as repo:
        assert _objects.ref_value(repo, _proved.LOCAL.ref.encode()) == sha_before

    # Live local sweep drops orphans without reading any reads/ blob, keeping live OID.
    read_oids: list[bytes] = []
    real_read_blob = _objects.read_blob

    def _spy_read_blob(repo: Any, oid: bytes) -> bytes:
        read_oids.append(oid)
        return real_read_blob(repo, oid)

    monkeypatch.setattr(_objects, "read_blob", _spy_read_blob)
    lines = _sweep.sweep_store(clone, dry_run=False, now=now)
    assert any(
        "refs/workshop-local/proved-local: dropped 3 unreferenced read-set blob(s)"
        in line
        for line in lines
    ), lines
    assert live_oid_before not in read_oids

    with _objects.opened(clone) as repo:
        sha_after = _objects.ref_value(repo, _proved.LOCAL.ref.encode())
        assert sha_after is not None
        entries_after = _objects.tree_entries(repo, sha_after)
    assert entries_after[live_blob] == live_oid_before
    assert "reads/planted001.json" not in entries_after
    for eb in evicted_blobs:
        assert eb not in entries_after

    # Second sweep finds nothing to drop.
    again = _sweep.sweep_store(clone, dry_run=False, now=now)
    assert not any("unreferenced read-set" in line for line in again)


# --- 4. Two-pass only= lookup_proved_item_rows -------------------------------


def test_lookup_proved_item_rows_two_pass_reads_only_targeted_rows_and_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """lookup_proved_item_rows skips unrelated rows, unrelated blobs, and wrong OS."""
    _, clone = _make_scale_workspace(tmp_path)
    store = _ci_store(clone)
    leg = "check-ubuntu-latest-3-14"
    linux = _plat(os_name="ubuntu-latest", image="ubuntu24:1", py="3.14.6")
    macos = _plat(os_name="macos-latest", image="macos15:1", py="3.14.6")

    # Empty target_units returns immediately without touching the store.
    run = RunContext(
        forge="github",
        run_id="300",
        event="push",
        ref="refs/heads/main",
        head_sha="1" * 40,
        leg="check-ubuntu-latest-3.14",
    )
    assert _proved.lookup_proved_item_rows(
        clone, frozenset(), run=run, platform=linux, store=store
    ) == ({}, "")

    obs: list[_proved.Observation] = []
    rs_by_idx: dict[int, _proved.ItemReadSet] = {}
    for idx in range(20):
        rs = _proved.ItemReadSet(
            files={f"packages/base/tests/test_{idx}.py": f"{idx:064x}"}
        )
        rs_by_idx[idx] = rs
        obs.append(
            _proved.Observation(
                step="test.pytest",
                target=f"packages/base/tests/test_{idx}.py",
                verdict=_proved.GREEN,
                fingerprint=rs.fingerprint(),
                platform=linux,
                run="300",
                sha="1" * 40,
                branch="main",
                read_set=rs,
            )
        )
    # Add a macOS-only entry on test_0 with a distinct read-set blob.
    rs_macos = _proved.ItemReadSet(files={"packages/base/tests/test_0.py": "f" * 64})
    obs.append(
        _proved.Observation(
            step="test.pytest",
            target="packages/base/tests/test_0.py",
            verdict=_proved.GREEN,
            fingerprint=rs_macos.fingerprint(),
            platform=macos,
            run="300",
            sha="1" * 40,
            branch="main",
            read_set=rs_macos,
        )
    )
    assert (
        _proved.write_observations(clone, obs, base=_proved.MAIN, leg=leg, store=store)
        == ""
    )

    decompressed_per_pass: list[set[str]] = []
    real_tree_files = _objects.tree_files

    def _spy_tree_files(repo: Any, sha: bytes, wanted: Any = None) -> Any:
        files, names = real_tree_files(repo, sha, wanted)
        decompressed_per_pass.append(set(files))
        return files, names

    def _forbid_file(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Series.file must not be called")

    monkeypatch.setattr(_objects, "tree_files", _spy_tree_files)
    monkeypatch.setattr(git.Series, "file", _forbid_file)

    target_uid = "test.pytest@packages/base/tests/test_0.py"
    grouped, why = _proved.lookup_proved_item_rows(
        clone, frozenset({target_uid}), run=run, platform=linux, store=store
    )
    assert why == ""
    assert list(grouped) == [target_uid]
    row, decoded = grouped[target_uid][0]
    assert row.unit == target_uid
    assert list(decoded) == [rs_by_idx[0].fingerprint()]
    assert decoded[rs_by_idx[0].fingerprint()].files == rs_by_idx[0].files

    # Three tree_files passes when an entry carries an unmatched cross-OS hermetic_fp:
    # Pass 1 read ONLY the single targeted UnitRow (zero reads/ or hermetic/ blobs).
    # Pass 2 read ONLY the unmatched macOS hermetic descriptor (zero warm linux read).
    # Pass 3 read ONLY the single linux-matching reads/ blob (not macOS, not 19 others).
    expected_row = _proved.row_name("test.pytest", "packages/base/tests/test_0.py")
    expected_blob = _proved.read_set_blob_name(rs_by_idx[0].fingerprint())
    macos_hfp = _proved.HermeticDescriptor.capture(clone, platform=macos).hermetic_fp
    expected_macos_hblob = _proved.hermetic_blob_name(macos_hfp)
    assert decompressed_per_pass == [
        {expected_row},
        {expected_macos_hblob},
        {expected_blob},
    ]

    # When all entries match current_hermetic_fp (warm hit), zero hermetic/ blobs load.
    decompressed_per_pass.clear()
    warm_uid = "test.pytest@packages/base/tests/test_1.py"
    grouped_warm, why_warm = _proved.lookup_proved_item_rows(
        clone, frozenset({warm_uid}), run=run, platform=linux, store=store
    )
    assert why_warm == ""
    assert list(grouped_warm) == [warm_uid]
    expected_warm_row = _proved.row_name("test.pytest", "packages/base/tests/test_1.py")
    expected_warm_blob = _proved.read_set_blob_name(rs_by_idx[1].fingerprint())
    assert decompressed_per_pass == [{expected_warm_row}, {expected_warm_blob}]


# --- 5. OID-preserving write_observations ------------------------------------


@pytest.mark.parametrize("local", [True, False])
def test_write_observations_preserves_untouched_oids_without_reading_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local: bool
) -> None:
    """write_observations links untouched rows/blobs by OID and merges collisions."""
    _, clone = _make_scale_workspace(tmp_path)
    store = _desk_store(clone) if local else _ci_store(clone)
    leg = "check-ubuntu-latest-3-14"
    plat = _plat()

    initial_obs: list[_proved.Observation] = []
    rs_map: dict[int, _proved.ItemReadSet] = {}
    for idx in range(15):
        rs = _proved.ItemReadSet(
            files={f"packages/base/tests/test_{idx}.py": f"{idx:064x}"}
        )
        rs_map[idx] = rs
        initial_obs.append(
            _proved.Observation(
                step="test.pytest",
                target=f"packages/base/tests/test_{idx}.py",
                verdict=_proved.GREEN,
                fingerprint=rs.fingerprint(),
                platform=plat,
                run="400",
                sha="1" * 40,
                branch="main",
                when="2026-12-10T10:00:00+00:00",
                read_set=rs,
            )
        )
    assert (
        _proved.write_observations(
            clone,
            initial_obs,
            base=_proved.MAIN,
            leg=leg,
            local=local,
            store=store,
        )
        == ""
    )

    ref = _proved.LOCAL.ref if local else _proved.FAMILY.series(_proved.MAIN, leg).ref
    if local:
        with _objects.opened(clone) as repo:
            sha_before = _objects.ref_value(repo, ref.encode())
            assert sha_before is not None
            before_entries = _objects.tree_entries(repo, sha_before)
    else:
        resolved = git.read(store, ref, only=lambda _n: False)
        assert resolved.sha is not None
        with _objects.opened(clone) as repo:
            before_entries = _objects.tree_entries(repo, resolved.sha.encode())

    colliding_row = _proved.row_name("test.pytest", "packages/base/tests/test_0.py")
    colliding_oid = before_entries[colliding_row]
    untouched_oids = {
        path: oid for path, oid in before_entries.items() if path != colliding_row
    }

    # Spy on _objects.read_blob and _objects.root_commit_from_entries.
    read_oids: list[bytes] = []
    written_new_paths: list[set[str]] = []
    real_read_blob = _objects.read_blob
    real_root_commit = _objects.root_commit_from_entries

    def _spy_read_blob(repo: Any, oid: bytes) -> bytes:
        read_oids.append(oid)
        return real_read_blob(repo, oid)

    def _spy_root_commit(
        repo: Any,
        entries: Any,
        new_files: Any,
        message: str,
        **kwargs: Any,
    ) -> bytes:
        written_new_paths.append(set(new_files))
        return real_root_commit(repo, entries, new_files, message, **kwargs)

    monkeypatch.setattr(_objects, "read_blob", _spy_read_blob)
    monkeypatch.setattr(_objects, "root_commit_from_entries", _spy_root_commit)

    # Write:
    # - colliding test_0 (reusing existing rs_map[0] blob + accumulating RED -> flaky)
    # - brand-new test_99 with a brand-new read-set blob
    rs_new = _proved.ItemReadSet(files={"packages/base/tests/test_99.py": "9" * 64})
    next_obs = [
        _proved.Observation(
            step="test.pytest",
            target="packages/base/tests/test_0.py",
            verdict=_proved.RED,
            fingerprint=rs_map[0].fingerprint(),
            platform=plat,
            run="401",
            sha="2" * 40,
            branch="main",
            when="2026-12-10T10:05:00+00:00",
            read_set=rs_map[0],
        ),
        _proved.Observation(
            step="test.pytest",
            target="packages/base/tests/test_99.py",
            verdict=_proved.GREEN,
            fingerprint=rs_new.fingerprint(),
            platform=plat,
            run="401",
            sha="2" * 40,
            branch="main",
            when="2026-12-10T10:05:01+00:00",
            read_set=rs_new,
        ),
    ]
    assert (
        _proved.write_observations(
            clone,
            next_obs,
            base=_proved.MAIN,
            leg=leg,
            local=local,
            store=store,
        )
        == ""
    )

    # Only the single colliding unit row blob was read — zero untouched rows or blobs.
    assert read_oids == [colliding_oid]

    # Only the two updated/new unit rows and the single new reads/ blob were written;
    # existing content-addressed rs_map[0] and 14 untouched rows were not rewritten.
    new_row = _proved.row_name("test.pytest", "packages/base/tests/test_99.py")
    new_blob = _proved.read_set_blob_name(rs_new.fingerprint())
    assert written_new_paths == [{colliding_row, new_row, new_blob}]

    # Untouched OIDs remain identical in the new tree, and collision merged counts.
    if local:
        with _objects.opened(clone) as repo:
            sha_after = _objects.ref_value(repo, ref.encode())
            assert sha_after is not None
            after_entries = _objects.tree_entries(repo, sha_after)
    else:
        resolved_after = git.read(store, ref, only=lambda _n: False)
        assert resolved_after.sha is not None
        with _objects.opened(clone) as repo:
            after_entries = _objects.tree_entries(repo, resolved_after.sha.encode())

    for path, oid in untouched_oids.items():
        assert after_entries[path] == oid
    assert new_row in after_entries
    assert new_blob in after_entries

    rows, why = _proved.read_unit_rows(
        clone, base=_proved.MAIN, leg=leg, local=local, store=store
    )
    assert why == ""
    by_unit = {r.unit: r for r in rows}
    merged_entry = by_unit["test.pytest@packages/base/tests/test_0.py"].latest
    assert merged_entry is not None
    assert merged_entry.counts[_proved.GREEN] == 1
    assert merged_entry.counts[_proved.RED] == 1
    assert merged_entry.flaky is True
    assert "test.pytest@packages/base/tests/test_99.py" in by_unit


def test_upstream_dep_ignores_prose_notes_and_meta_but_keeps_src_md_and_test_support(
    tmp_path: Path,
) -> None:
    """Upstream non-src prose/meta stay ignored; src/*.md and test-support do not."""
    _, clone = _make_scale_workspace(tmp_path)
    base_dir = clone / "packages" / "base"
    (base_dir / "notes").mkdir(parents=True)
    (base_dir / "src" / "base" / "content").mkdir(parents=True)
    (base_dir / "CHANGELOG.md").write_text("# v1\n", encoding="utf-8")
    (base_dir / "README.md").write_text("# Base\n", encoding="utf-8")
    (base_dir / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (base_dir / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    (base_dir / ".workshop-rendered").write_text("{}\n", encoding="utf-8")
    (base_dir / "notes" / "20261218-plan.md").write_text("draft 1\n", encoding="utf-8")
    (base_dir / "src" / "base" / "content" / "rules.md").write_text(
        "rule 1\n", encoding="utf-8"
    )
    (base_dir / "tests" / "base_helpers.py").write_text(
        "HELPER = 1\n", encoding="utf-8"
    )

    test_step = StepRecord(
        "pytest",
        "test",
        lambda _c: None,
        scope=PACKAGE,
        extension="pytest",
        extensions=("python",),
    )
    dists = {"pytest": "9.0.0"}

    def _consumer_fps() -> tuple[str, str]:
        pkgs = discover_packages(clone)
        ctx = PhaseContext(root=clone, packages=pkgs)
        return (
            _proved.step_fingerprint(test_step, ctx, "packages/consumer"),
            _proved.unrecorded_fallback_fingerprint(
                clone,
                "packages/consumer/tests/test_consumer.py",
                mode="closure",
                packages=pkgs,
                installed_dists=dists,
            ),
        )

    before_step, before_fb = _consumer_fps()

    # Non-code prose, notes, and package metadata under upstream base are ignored.
    (base_dir / "CHANGELOG.md").write_text("# v2\n", encoding="utf-8")
    (base_dir / "README.md").write_text("# Base updated\n", encoding="utf-8")
    (base_dir / "LICENSE").write_text("Apache-2.0\n", encoding="utf-8")
    (base_dir / ".gitignore").write_text("*.pyc\n*.pyo\n", encoding="utf-8")
    (base_dir / ".workshop-rendered").write_text('{"a": 1}\n', encoding="utf-8")
    (base_dir / "notes" / "20261218-plan.md").write_text("draft 2\n", encoding="utf-8")
    after_meta_step, after_meta_fb = _consumer_fps()
    assert after_meta_step == before_step
    assert after_meta_fb == before_fb

    # Shipped markdown under src/ (category=source) MUST still invalidate consumers.
    (base_dir / "src" / "base" / "content" / "rules.md").write_text(
        "rule 2\n", encoding="utf-8"
    )
    after_src_md_step, after_src_md_fb = _consumer_fps()
    assert after_src_md_step != before_step
    assert after_src_md_fb != before_fb

    # Upstream test-support helpers (imported by downstream suites) MUST invalidate.
    (base_dir / "tests" / "base_helpers.py").write_text(
        "HELPER = 2\n", encoding="utf-8"
    )
    after_helper_step, _ = _consumer_fps()
    assert after_helper_step != after_src_md_step


def test_reads_dependencies_false_skips_upstream_sources_and_lock(
    tmp_path: Path,
) -> None:
    """Steps with reads_dependencies=False ignore upstream source and uv.lock edits."""
    _, clone = _make_scale_workspace(tmp_path)
    (clone / "tests").mkdir(exist_ok=True)
    (clone / "tests" / "test_root.py").write_text(
        "def test_root() -> None:\n    assert True\n", encoding="utf-8"
    )
    local_only = StepRecord(
        "ruff",
        "lint",
        lambda _c: None,
        scope=PACKAGE,
        extension="livery.workshop",
        extensions=("python",),
        reads_dependencies=False,
    )
    dep_reading = StepRecord(
        "mypy",
        "typecheck",
        lambda _c: None,
        scope=PACKAGE,
        extension="livery.workshop",
        extensions=("python",),
        reads_dependencies=True,
    )

    def _fps() -> dict[str, str]:
        pkgs = discover_packages(clone)
        ctx = PhaseContext(root=clone, packages=pkgs)
        cache = _proved.FingerprintContext.for_root(clone, pkgs)
        return {
            "local:consumer": _proved.step_fingerprint(
                local_only, ctx, "packages/consumer", cache=cache
            ),
            "dep:consumer": _proved.step_fingerprint(
                dep_reading, ctx, "packages/consumer", cache=cache
            ),
            "local:tests": _proved.step_fingerprint(
                local_only, ctx, "tests", cache=cache
            ),
            "dep:tests": _proved.step_fingerprint(
                dep_reading, ctx, "tests", cache=cache
            ),
        }

    before = _fps()

    # Editing upstream base source invalidates dep-reading steps, not local-only steps.
    (clone / "packages" / "base" / "src" / "base" / "mod.py").write_text(
        "VALUE = 2\n", encoding="utf-8"
    )
    after_dep_src = _fps()
    assert after_dep_src["local:consumer"] == before["local:consumer"]
    assert after_dep_src["local:tests"] == before["local:tests"]
    assert after_dep_src["dep:consumer"] != before["dep:consumer"]
    assert after_dep_src["dep:tests"] != before["dep:tests"]

    # Bumping base's PyPI dependency in uv.lock leaves local-only consumer untouched.
    (clone / "uv.lock").write_text(
        _build_uv_lock(six_version="1.17.0"), encoding="utf-8"
    )
    after_lock = _fps()
    assert after_lock["local:consumer"] == after_dep_src["local:consumer"]
    assert after_lock["local:tests"] == after_dep_src["local:tests"]
    assert after_lock["dep:consumer"] != after_dep_src["dep:consumer"]

    # Editing consumer's own source still invalidates the local-only step.
    (clone / "packages" / "consumer" / "src" / "consumer" / "mod.py").write_text(
        "VALUE = 99\n", encoding="utf-8"
    )
    after_own = _fps()
    assert after_own["local:consumer"] != after_lock["local:consumer"]


def test_root_config_files_scoped_to_owning_extension_and_ignore_governance_pins(
    tmp_path: Path,
) -> None:
    """Extension-owned root configs scope to owners; pins/taplo invalidate nothing."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed(
        "basedpyright", "mypy", "pyrefly", "pytest", "python", "ruff", "ty"
    )
    _, clone = _make_scale_workspace(tmp_path)
    (clone / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\n'
        'extensions = ["basedpyright", "mypy", "pyrefly", "pytest", '
        '"python", "ruff", "ty"]\n',
        encoding="utf-8",
    )
    (clone / "ruff.toml").write_text("line-length = 88\n", encoding="utf-8")
    (clone / "pyrightconfig.json").write_text('{"strict": []}\n', encoding="utf-8")
    (clone / "ty.toml").write_text("[src]\n", encoding="utf-8")
    (clone / "pyrefly.toml").write_text("project-includes = []\n", encoding="utf-8")
    (clone / "pytest.toml").write_text("[pytest]\n", encoding="utf-8")
    (clone / ".coveragerc").write_text("[run]\nbranch = true\n", encoding="utf-8")
    (clone / ".taplo.toml").write_text("include = []\n", encoding="utf-8")
    (clone / ".workshop-governance.toml").write_text("schema = 1\n", encoding="utf-8")
    (clone / ".workshop-pins").mkdir()
    (clone / ".workshop-pins" / "livery-workshop.txt").write_text(
        "livery-workshop==0.1.0\n", encoding="utf-8"
    )

    steps = {
        "ruff": StepRecord(
            "ruff",
            "lint",
            lambda _c: None,
            scope=PACKAGE,
            extension="ruff",
            extensions=("python",),
            reads_dependencies=False,
        ),
        "basedpyright": StepRecord(
            "basedpyright",
            "typecheck",
            lambda _c: None,
            scope=PACKAGE,
            extension="basedpyright",
            extensions=("python",),
        ),
        "mypy": StepRecord(
            "mypy",
            "typecheck",
            lambda _c: None,
            scope=PACKAGE,
            extension="mypy",
            extensions=("python",),
        ),
        "ty": StepRecord(
            "ty",
            "typecheck",
            lambda _c: None,
            scope=PACKAGE,
            extension="ty",
            extensions=("python",),
        ),
        "pyrefly": StepRecord(
            "pyrefly",
            "typecheck",
            lambda _c: None,
            scope=PACKAGE,
            extension="pyrefly",
            extensions=("python",),
        ),
        "pytest": StepRecord(
            "pytest",
            "test",
            lambda _c: None,
            scope=PACKAGE,
            extension="pytest",
            extensions=("python",),
        ),
    }

    def _fps() -> dict[str, str]:
        pkgs = discover_packages(clone)
        ctx = PhaseContext(root=clone, packages=pkgs)
        cache = _proved.FingerprintContext.for_root(clone, pkgs)
        return {
            name: _proved.step_fingerprint(rec, ctx, "packages/base", cache=cache)
            for name, rec in steps.items()
        }

    base = _fps()

    # Non-package root files (.taplo.toml, governance, pins) invalidate no package step.
    (clone / ".taplo.toml").write_text('include = ["*.toml"]\n', encoding="utf-8")
    (clone / ".workshop-governance.toml").write_text("schema = 2\n", encoding="utf-8")
    (clone / ".workshop-pins" / "livery-workshop.txt").write_text(
        "livery-workshop==0.2.0\n", encoding="utf-8"
    )
    assert _fps() == base

    # Each extension-owned root config invalidates ONLY its owning step.
    edits: tuple[tuple[str, str, str], ...] = (
        ("ruff.toml", "line-length = 100\n", "ruff"),
        ("pyrightconfig.json", '{"strict": ["packages/base"]}\n', "basedpyright"),
        ("ty.toml", '[src]\ninclude = ["packages"]\n', "ty"),
        ("pyrefly.toml", 'project-includes = ["packages"]\n', "pyrefly"),
        ("pytest.toml", '[pytest]\naddopts = "-q"\n', "pytest"),
        (".coveragerc", "[run]\nbranch = false\n", "pytest"),
    )
    for rel, content, expected_owner in edits:
        before = _fps()
        (clone / rel).write_text(content, encoding="utf-8")
        after = _fps()
        changed = {name for name in steps if after[name] != before[name]}
        assert changed == {expected_owner}, (rel, changed)


def test_installed_single_package_steps_set_reads_dependencies_false() -> None:
    """Installed ruff and clang-format opt out of upstream deps; others fail closed."""
    from livery.workshop._extensions import installed_declaration
    from workshop_installed import skip_unless_installed

    skip_unless_installed("ruff", "clang-format", "mkdocstrings", "clang-tidy")

    ruff_decl = installed_declaration("ruff")
    assert ruff_decl is not None
    ruff_steps = {
        rec.name: rec for records in ruff_decl.phases.values() for rec in records
    }
    assert ruff_steps["format.ruff"].reads_dependencies is False
    assert ruff_steps["lint.ruff"].reads_dependencies is False

    cf_decl = installed_declaration("clang-format")
    assert cf_decl is not None
    cf_steps = {rec.name: rec for records in cf_decl.phases.values() for rec in records}
    assert cf_steps["format.clang-format"].reads_dependencies is False

    mk_decl = installed_declaration("mkdocstrings")
    assert mk_decl is not None
    mk_steps = {rec.name: rec for records in mk_decl.phases.values() for rec in records}
    assert mk_steps["lint.docstrings"].reads_dependencies is True

    ct_decl = installed_declaration("clang-tidy")
    assert ct_decl is not None
    ct_steps = {rec.name: rec for records in ct_decl.phases.values() for rec in records}
    assert ct_steps["lint.clang-tidy"].reads_dependencies is True
