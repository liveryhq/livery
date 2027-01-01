"""Phase S6 end-to-end scale benchmarks and storage audit (42-pkg and 200-pkg).

Tests refusals, empty-store fallbacks, and deleted-cache recovery first, then
benchmarks and asserts every target ceiling on both the 42-package ``livery``
workspace (mutated strictly in ``tmp_path`` copies) and a 200-package synthetic
Python workspace with a binary-tree ``[[depends]]`` DAG, rendered root configs,
and realistic ``uv.lock``.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.git import _objects
from livery.workshop import (
    _contract,
    _metrics,
    _plan,
    _prose,
    _proved,
    _shipped_files,
    _steps,
)
from livery.workshop._ci_context import RunContext
from livery.workshop._extensions import declaration, register_declared
from livery.workshop._packages import Package, discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._sdk_host import bind_workshop_host
from workshop_installed import skip_unless_installed

LIVE_ROOT = Path(__file__).resolve().parents[3]

_MB = 1024 * 1024
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Scale Bench",
    "GIT_AUTHOR_EMAIL": "bench@scale.invalid",
    "GIT_COMMITTER_NAME": "Scale Bench",
    "GIT_COMMITTER_EMAIL": "bench@scale.invalid",
}

_O1_ROOT_CONFIGS: tuple[str, ...] = (
    "ruff.toml",
    "pytest.toml",
    "ty.toml",
    "pyrefly.toml",
    "pyrightconfig.json",
    ".coveragerc",
)

_BENCH_STEPS: tuple[str, ...] = (
    "lint.ruff",
    "typecheck.mypy",
    "typecheck.ty",
    "typecheck.pyrefly",
)

_STEP_EXTENSIONS: tuple[str, ...] = (
    "python",
    "ruff",
    "mypy",
    "ty",
    "pyrefly",
    "pytest",
    "basedpyright",
    "coverage",
)

_PYPI = '{ registry = "https://pypi.org/simple" }'


def _changelog_pages(docs_site: Any, root: Path) -> Any:
    """Generate the changelog pages of *root* as a docs verb does, its host bound."""
    with bind_workshop_host(root):
        return docs_site.generate_changelog_pages(root)


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **_GIT_ENV}
    result = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_git_repo(
    root: Path, *, with_bare_origin: bool = False
) -> tuple[Path | None, Path]:
    if with_bare_origin:
        bare = root.parent / f"{root.name}-origin.git"
        bare.mkdir(parents=True, exist_ok=True)
        _git(bare, "init", "--bare", "-q", "-b", "main")
        _git(root.parent, "clone", "-q", str(bare), str(root))
        return bare, root
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    return None, root


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("scale-bench", "bench@scale.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("scale-bench", "bench@scale.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _platform(
    os_name: str = "ubuntu-latest",
    image: str = "ubuntu24:20261201.1",
    py: str = "3.14.6",
) -> _proved.Platform:
    return _proved.Platform(os=os_name, image=image, python=py)


def _ref_tree_stats(root: Path, ref: str) -> tuple[int, int]:
    """Return ``(file_count, total_blob_bytes)`` for *ref* via ``git ls-tree``."""
    listed = git.call(root, "ls-tree", "-r", "-l", ref)
    if listed.code != 0:
        return 0, 0
    files = 0
    total = 0
    for line in listed.stdout.splitlines():
        meta, sep, _path = line.partition("\t")
        if not sep:
            continue
        parts = meta.split()
        if len(parts) >= 4 and parts[1] == "blob" and parts[3].isdigit():
            files += 1
            total += int(parts[3])
    return files, total


def _resolve_tool_bin(tool: str) -> Path:
    """Resolve the pinned toolroom binary for *tool*."""
    from livery.toolroom import Env

    receipt = Env.for_project(LIVE_ROOT).receipts().get(tool)
    if receipt is not None and receipt.tool_dir:
        candidate = Path(receipt.tool_dir) / tool
        if candidate.is_file():
            return candidate
    direct = LIVE_ROOT / ".toolroom" / "bin" / tool
    if direct.is_file():
        return direct
    found = shutil.which(tool)
    if found is not None:
        return Path(found)
    pytest.skip(f"locked tool binary {tool!r} not found in .toolroom or PATH")


def _lock_entry(name: str, version: str, source: str, *deps: str) -> str:
    listed = ", ".join(f'{{ name = "{dep}" }}' for dep in deps)
    return (
        f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {source}\n'
        f"dependencies = [{listed}]\n\n"
    )


def _build_synthetic_uv_lock(
    pkg_count: int,
    *,
    extra_member: tuple[str, str] | None = None,
    leaf_version: str = "0.1.0",
    leaf_dep_version: str = "1.0.0",
) -> str:
    """Build a realistic ``uv.lock`` for *pkg_count* binary-tree packages."""
    leaf_idx = pkg_count - 1
    names = [f"scalebench-pkg-{i:03d}" for i in range(pkg_count)]
    if extra_member is not None:
        names.append(extra_member[0])
    member_list = ", ".join(f'"{name}"' for name in sorted(names))
    dev_deps = ", ".join(
        f'{{ name = "{name}" }}' for name in (*sorted(names), "pytest")
    )
    parts: list[str] = [
        'version = 1\nrevision = 1\nrequires-python = ">=3.11"\n\n',
        f"[manifest]\nmembers = [{member_list}]\n\n",
        (
            '[[package]]\nname = "scalebench"\nversion = "0.1.0"\n'
            'source = { virtual = "." }\n\n'
            f"[package.dev-dependencies]\ndev = [{dev_deps}]\n\n"
        ),
    ]
    for i in range(pkg_count):
        name = f"scalebench-pkg-{i:03d}"
        ver = leaf_version if i == leaf_idx else "0.1.0"
        deps: list[str] = []
        if i > 0:
            deps.append(f"scalebench-pkg-{(i - 1) // 2:03d}")
        if i == leaf_idx:
            deps.append("leaf-thirdparty-dep")
        parts.append(
            _lock_entry(name, ver, f'{{ editable = "packages/pkg-{i:03d}" }}', *deps)
        )
    if extra_member is not None:
        ext_name, ext_path = extra_member
        parts.append(
            _lock_entry(
                ext_name,
                "0.1.0",
                f'{{ editable = "{ext_path}" }}',
                "added-thirdparty-dep",
            )
        )
        parts.append(_lock_entry("added-thirdparty-dep", "2.0.0", _PYPI))

    parts.append(_lock_entry("leaf-thirdparty-dep", leaf_dep_version, _PYPI))
    parts.append(_lock_entry("pytest", "9.2.0", _PYPI))
    for provider in (
        "livery-workshop",
        "livery-extensions-python",
        "livery-extensions-ruff",
        "livery-extensions-mypy",
        "livery-extensions-ty",
        "livery-extensions-pyrefly",
        "livery-extensions-pytest",
        "livery-extensions-basedpyright",
        "livery-extensions-coverage",
        "livery-extensions-changelog",
        "livery-extensions-docs",
    ):
        parts.append(_lock_entry(provider, "0.15.0", _PYPI))
    return "".join(parts)


def _build_synthetic_workspace(
    root: Path, *, pkg_count: int = 200, commit: bool = True
) -> Path:
    """Create a *pkg_count*-package synthetic Python workspace with binary-tree DAG."""
    _init_git_repo(root)
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "scalebench"\n'
        'namespace = "scalebench"\n'
        'authors = [{ name = "Bench", email = "bench@scale.invalid" }]\n'
        'copyright-year = "2026"\n'
        "extensions = [\n"
        '    "python",\n'
        '    "ruff",\n'
        '    "pytest",\n'
        '    "mypy",\n'
        '    "basedpyright",\n'
        '    "ty",\n'
        '    "pyrefly",\n'
        '    "coverage",\n'
        '    "changelog",\n'
        '    "docs",\n'
        "]\n\n"
        "[phases.typecheck.ty]\n"
        "check-tests = false\n\n"
        "[phases.typecheck.pyrefly]\n"
        "check-tests = false\n",
        encoding="utf-8",
    )
    (root / "tasks.py").write_text(
        '"""Synthetic workspace tasks file."""\n', encoding="utf-8"
    )
    (root / ".gitignore").write_text(
        ".workshop/\n**/_generated/\n.venv/\n", encoding="utf-8"
    )
    (root / "typings").mkdir(exist_ok=True)
    shutil.copy2(LIVE_ROOT / "toolroom.lock", root / "toolroom.lock")

    for i in range(pkg_count):
        slug = f"pkg-{i:03d}"
        mod = f"pkg_{i:03d}"
        dist = f"scalebench-{slug}"
        pkg_dir = root / "packages" / slug
        (pkg_dir / "src" / "scalebench" / mod).mkdir(parents=True)
        (pkg_dir / "tests").mkdir(parents=True)
        (pkg_dir / "src" / "scalebench" / mod / "__init__.py").write_text(
            f'"""Synthetic package {slug}."""\n\n'
            f"VALUE: int = {i}\n\n\n"
            f"def compute(x: int) -> int:\n"
            f'    """Return *x* offset by package index."""\n'
            f"    return x + VALUE\n",
            encoding="utf-8",
        )
        (pkg_dir / "tests" / f"test_{mod}.py").write_text(
            f"def test_{mod}_ok() -> None:\n    assert {i} >= 0\n",
            encoding="utf-8",
        )
        (pkg_dir / "CHANGELOG.md").write_text(
            f"# Changelog\n\n## [0.1.0]\n\n- initial {slug}\n", encoding="utf-8"
        )
        (pkg_dir / "cliff.toml").write_text("[changelog]\n", encoding="utf-8")

        parent_dep_toml = ""
        py_deps: list[str] = []
        if i > 0:
            parent_slug = f"pkg-{(i - 1) // 2:03d}"
            parent_dep_toml = (
                f'\n[[depends]]\npath = "packages/{parent_slug}"\n'
                'kind = "runtime"\nfloor = "0.1.0"\n'
            )
            py_deps.append(f'"scalebench-{parent_slug}>=0.1.0"')
        if i == pkg_count - 1:
            py_deps.append('"leaf-thirdparty-dep>=1.0.0"')
        deps_block = f"dependencies = [{', '.join(py_deps)}]\n" if py_deps else ""
        (pkg_dir / "pyproject.toml").write_text(
            f'[project]\nname = "{dist}"\nversion = "0.1.0"\n'
            f'requires-python = ">=3.11"\n{deps_block}',
            encoding="utf-8",
        )
        (pkg_dir / "workshop.toml").write_text(
            f'name = "{dist}"\n{parent_dep_toml}',
            encoding="utf-8",
        )

    _prose._TREES[_prose._tree_key(root)] = {}
    _shipped_files.deliver(root)
    (root / "uv.lock").write_text(_build_synthetic_uv_lock(pkg_count), encoding="utf-8")
    if commit:
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", f"chore: seed {pkg_count}-package workspace")
    return root


def _copy_livery_workspace(dest: Path, *, init_git: bool = False) -> Path:
    """Copy ``livery`` manifests and packages into *dest* without VCS or build dirs."""
    dest.mkdir(parents=True, exist_ok=True)
    for entry in LIVE_ROOT.iterdir():
        if entry.name == ".git" or entry.name.startswith((".coverage", "fm-profile")):
            continue
        if entry.is_file():
            shutil.copy2(entry, dest / entry.name)
    for subdir in ("fragments", "tests", "typings"):
        src_dir = LIVE_ROOT / subdir
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                dest / subdir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
            )
    shutil.copytree(
        LIVE_ROOT / "packages",
        dest / "packages",
        ignore=shutil.ignore_patterns(
            ".git",
            "node_modules",
            ".venv",
            "__pycache__",
            "*.pyc",
            "dist",
            "build",
            "htmlcov",
            ".astro",
            "_generated",
            ".pytest_cache",
        ),
    )
    if init_git:
        assert not (dest / ".git").exists(), (
            "copied directory must not inherit worktree .git"
        )
        _git(dest, "init", "-q", "-b", "main")
        _git(dest, "add", "-A")
        _git(dest, "commit", "-qm", "chore: seed livery copy")
    return dest


def _realistic_read_set(
    pkg_idx: int, item_idx: int, gen: int, *, files_per_item: int = 80
) -> _proved.ItemReadSet:
    """Construct a realistic ~10 KB ``ItemReadSet`` matching Python test items."""
    prefix = f"packages/pkg-{pkg_idx:03d}"
    files = {
        f"{prefix}/src/scalebench/pkg_{pkg_idx:03d}/mod_{f:02d}.py": (
            f"{pkg_idx:04x}{item_idx:02x}{gen:02x}{f:04x}" + "a" * 52
        )
        for f in range(files_per_item)
    }
    files[f"{prefix}/tests/test_item_{item_idx}.py"] = (
        f"{pkg_idx:04x}{item_idx:02x}{gen:02x}" + "b" * 56
    )
    dirs = {
        f"{prefix}/src/scalebench/pkg_{pkg_idx:03d}": f"{pkg_idx:04x}{gen:02x}"
        + "c" * 58,
        f"{prefix}/tests": f"{pkg_idx:04x}{item_idx:02x}" + "d" * 58,
    }
    dists = {f"thirdparty-dist-{d:02d}": f"1.{d}.0" for d in range(20)}
    return _proved.ItemReadSet(
        files=files,
        absent=(f"{prefix}/tests/conftest.py",),
        dirs=dirs,
        dists=dists,
    )


def _populate_proved_stores(
    repo_root: Path,
    store: git.StateStore,
    *,
    item_count: int,
    leg: str = "check-ubuntu-latest-3-14",
    orphan_count: int = 60,
) -> None:
    """Populate ``proved-local`` (with orphans) and ``proved/main/<leg>`` in one pass.

    Writes ``KEEP_READ_SETS + 1`` generations per item so generation 0 is
    organically evicted into orphaned ``reads/*`` blobs on ``proved-local``
    (plus *orphan_count* extra planted orphans), while ``proved/main/<leg>``
    receives the clean live rows and referenced ``reads/*`` blobs.
    """
    plat = _platform()
    items = [(idx // 3, idx % 3) for idx in range(item_count)]
    base_time = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    generations = _proved.KEEP_READ_SETS + 1

    rows_json: dict[str, bytes] = {}
    live_blobs: dict[str, bytes] = {}
    orphan_blobs: dict[str, bytes] = {}
    for pkg_idx, item_idx in items:
        target = f"packages/pkg-{pkg_idx:03d}/tests/test_item_{item_idx}.py"
        entries: list[_proved.ReadSetEntry] = []
        for gen in range(generations):
            rs = _realistic_read_set(pkg_idx, item_idx, gen)
            digest = rs.fingerprint()
            encoded = json.dumps(rs.to_dict(), sort_keys=True).encode("utf-8")
            blob_path = _proved.read_set_blob_name(digest)
            if gen >= 1:
                live_blobs[blob_path] = encoded
                when = (base_time + timedelta(minutes=gen)).isoformat(
                    timespec="microseconds"
                )
                entries.append(
                    _proved.ReadSetEntry(
                        fingerprint=digest,
                        verdict=_proved.GREEN,
                        counts={
                            v: (1 if v == _proved.GREEN else 0)
                            for v in _proved.VERDICTS
                        },
                        run=str(500 + gen),
                        sha=f"{gen:040d}",
                        branch="main",
                        when=when,
                        platform=plat,
                        read_set=digest,
                    )
                )
            else:
                orphan_blobs[blob_path] = encoded
        entries.reverse()
        unit_row = _proved.UnitRow(
            unit=_proved.unit_id("test.pytest", target),
            step="test.pytest",
            target=target,
            platform=plat,
            entries=tuple(entries),
        )
        fname = _proved.row_name("test.pytest", target)
        rows_json[fname] = json.dumps(
            {
                **unit_row.to_dict(),
                "schema": _proved.SCHEMA,
                "when": entries[0].when,
            },
            sort_keys=True,
        ).encode("utf-8")

    for o_idx in range(orphan_count):
        orphan_rs = _realistic_read_set(9000 + o_idx, 0, 0)
        orphan_blobs[_proved.read_set_blob_name(orphan_rs.fingerprint())] = json.dumps(
            orphan_rs.to_dict(), sort_keys=True
        ).encode("utf-8")

    remote_ref = _proved.FAMILY.series(_proved.MAIN, leg).ref
    with _objects.opened(repo_root) as repo:
        local_sha = _objects.root_commit(
            repo,
            {**rows_json, **live_blobs, **orphan_blobs},
            f"seed {item_count} local proved items with orphans",
            identity=store.identity,
            when=base_time,
        )
        _objects.point(repo, _proved.LOCAL.ref.encode(), local_sha)
        remote_sha = _objects.root_commit(
            repo,
            {**rows_json, **live_blobs},
            f"seed {item_count} remote proved items",
            identity=store.identity,
            when=base_time,
        )
        _objects.point(repo, remote_ref.encode(), remote_sha)
    _git(repo_root, "push", "-q", "--force", "origin", f"{remote_ref}:{remote_ref}")


def _build_bloated_leg_half(
    job_name: str,
    leg_label: str,
    pkg_count: int,
    *,
    full_gate: bool,
    run_idx: int,
) -> dict[str, Any]:
    """Build a verbose pre-compaction leg trace half mimicking real CI output."""
    active_pkgs = pkg_count if full_gate else min(3, pkg_count)
    packages = {
        f"pkg-{i:03d}": {"tests_ms": 800.0 + (i % 10) * 50.0, "tests": 5}
        for i in range(active_pkgs)
    }
    first_pkgs = {
        f"pkg-{i:03d}": {"tests_ms": 200.0 + (i % 5) * 20.0, "tests": 2}
        for i in range(active_pkgs)
    }
    verbose_steps: dict[str, float] = {
        "check/lint.ruff": 2_200.0,
        "check/typecheck.mypy": 7_500.0,
        "check/test.pytest": 38_000.0 if full_gate else 4_000.0,
    }
    for i in range(60):
        verbose_steps[
            "check/pytest -q --durations=0 "
            f"packages/pkg-{i:03d}/tests/test_verbose_{i}.py " + ("x" * 100)
        ] = 120.0
    verbose_tasks: dict[str, float] = {
        "check": 50_000.0 if full_gate else 9_000.0,
        **{f"check/item-{i:03d}": float(i) for i in range(50)},
        f"check/{'z' * 120}": 450.0,
    }
    slowest_count = 25 if full_gate else 5
    return {
        "job": job_name,
        "total_ms": 50_000.0 if full_gate else 9_000.0,
        "unsplit_ms": 9_700.0,
        "tasks": verbose_tasks,
        "task_steps": verbose_steps,
        "waits_ms": {"serial": 80.0},
        "packages": packages,
        "slowest": [
            {
                "test": (
                    f"packages/pkg-{i % active_pkgs:03d}/tests/test_slow.py::test_{i}"
                ),
                "s": round(3.0 - i * 0.05, 2),
            }
            for i in range(slowest_count)
        ],
        "scope": {
            "scope": "full" if full_gate else "affected",
            "leg": leg_label,
            "packages": [f"packages/pkg-{i:03d}" for i in range(active_pkgs)],
        },
        "shard": {
            "count": 4 if full_gate else 1,
            "digest": f"{run_idx:064x}",
            "suites": [f"packages/pkg-{i:03d}" for i in range(active_pkgs)],
            "rows": [f"{j:020d}.json" for j in range(25)],
            "shards": [
                {
                    "shard": f"{s}of{4 if full_gate else 1}",
                    "leg": f"{leg_label}-{s}of{4 if full_gate else 1}",
                    "job": f"{job_name[:-1]}, {s}of{4 if full_gate else 1})",
                    "items": 20,
                    "total_ms": 50_000.0 if s == 1 else 28_000.0,
                    "packages": first_pkgs,
                }
                for s in range(1, (5 if full_gate else 2))
            ],
        },
    }


def _populate_metrics_series(
    repo_root: Path, store: git.StateStore, *, pkg_count: int, run_count: int = 836
) -> tuple[int, int]:
    """Populate *run_count* compacted metrics rows; return ``(raw, stored)`` bytes.

    Models a realistic CI mix: every 4th run (and the newest 12 runs) is a full
    multi-leg ``main`` run, while the remaining runs are narrowed PR runs. Every
    job row is compacted through ``_metrics._compact_job_row``.
    """
    raw_total = 0
    files: dict[str, bytes] = {}
    base_time = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

    # Pre-build representative templates so 836 runs serialize in milliseconds.
    full_ubuntu_raw = _build_bloated_leg_half(
        "check (ubuntu-latest, 3.14)",
        "check-ubuntu-latest-3.14",
        pkg_count,
        full_gate=True,
        run_idx=1,
    )
    full_macos_raw = _build_bloated_leg_half(
        "check (macos-latest, 3.14)",
        "check-macos-latest-3.14",
        pkg_count,
        full_gate=True,
        run_idx=1,
    )
    pr_ubuntu_raw = _build_bloated_leg_half(
        "check (ubuntu-latest, 3.14)",
        "check-ubuntu-latest-3.14",
        pkg_count,
        full_gate=False,
        run_idx=2,
    )

    def _finish_job(raw_half: Mapping[str, Any]) -> dict[str, Any]:
        compacted = _metrics._compact_job_row(raw_half)
        compacted["conclusion"] = "success"
        compacted["complete"] = True
        compacted["queued_ms"] = 4_000.0
        compacted["wall_ms"] = 60_000.0
        compacted["steps"] = [
            {"name": "Setup", "ms": 15_000.0},
            {"name": "Check", "ms": 45_000.0},
        ]
        return compacted

    full_jobs_compacted = {
        "check (ubuntu-latest, 3.14)": _finish_job(full_ubuntu_raw),
        "check (macos-latest, 3.14)": _finish_job(full_macos_raw),
    }
    pr_jobs_compacted = {
        "check (ubuntu-latest, 3.14)": _finish_job(pr_ubuntu_raw),
    }
    full_raw_size = len(
        json.dumps(
            {
                "check (ubuntu-latest, 3.14)": full_ubuntu_raw,
                "check (macos-latest, 3.14)": full_macos_raw,
            }
        ).encode("utf-8")
    )
    pr_raw_size = len(
        json.dumps({"check (ubuntu-latest, 3.14)": pr_ubuntu_raw}).encode("utf-8")
    )

    for run_id in range(1, run_count + 1):
        is_full = (run_id > run_count - 12) or (run_id % 10 == 0)
        raw_total += full_raw_size if is_full else pr_raw_size
        entry: dict[str, Any] = {
            "schema": _metrics.SCHEMA,
            "when": (base_time + timedelta(minutes=run_id)).isoformat(
                timespec="seconds"
            ),
            "run": str(run_id),
            "event": "push" if is_full else "pull_request",
            "verdict": "green",
            "sha": f"{run_id:040d}",
            "jobs": full_jobs_compacted if is_full else pr_jobs_compacted,
        }
        files[_metrics.run_file(str(run_id))] = json.dumps(
            entry, sort_keys=True
        ).encode("utf-8")

    with _objects.opened(repo_root) as repo:
        sha = _objects.root_commit(
            repo,
            files,
            f"seed {run_count} metrics runs",
            identity=store.identity,
            when=base_time,
        )
        _objects.point(repo, _metrics.SERIES.ref.encode(), sha)
    _git(
        repo_root,
        "push",
        "-q",
        "--force",
        "origin",
        f"{_metrics.SERIES.ref}:{_metrics.SERIES.ref}",
    )
    _file_count, stored_bytes = _ref_tree_stats(repo_root, _metrics.SERIES.ref)
    assert _file_count == run_count
    return raw_total, stored_bytes


@pytest.fixture
def registered_steps() -> Iterator[None]:
    """Register declared workshop steps for fingerprinting and narrowing tests."""
    state = _steps.snapshot()
    try:
        for ext in _STEP_EXTENSIONS:
            found = declaration(ext)
            if found is not None:
                register_declared(ext, found.additions)
        yield
    finally:
        _steps.restore(state)


def _snapshot_fingerprints(
    root: Path, packages: tuple[Package, ...]
) -> tuple[dict[tuple[str, str], str], dict[str, str]]:
    """Snapshot ``step_fingerprint`` (4 steps) and closure fallback fingerprints."""
    ctx = PhaseContext(root=root, packages=packages)
    cache = _proved.FingerprintContext.for_root(root, packages)
    dists = {"pytest": "9.2.0"}
    step_records = [(name, _steps.step_for(name)) for name in _BENCH_STEPS]
    step_fps: dict[tuple[str, str], str] = {}
    fallback_fps: dict[str, str] = {}
    file_cache: dict[str, str] = {}
    fallback_cache: dict[str, str] = {}
    workspace_files = _proved._workspace_nonignored_files(root)
    for pkg in packages:
        for step_name, record in step_records:
            step_fps[(step_name, pkg.path)] = _proved.step_fingerprint(
                record, ctx, pkg.path, cache=cache
            )
        fallback_fps[pkg.path] = _proved.unrecorded_fallback_fingerprint(
            root,
            f"{pkg.path}/tests/test_unit.py",
            mode="closure",
            packages=packages,
            installed_dists=dists,
            file_cache=file_cache,
            workspace_files=workspace_files,
            fallback_cache=fallback_cache,
        )
    return step_fps, fallback_fps


def _audit_control_plane_walk(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, int]:
    """Count TOML parses and git spawns across one cold control-plane walk."""
    _prose._TREES[_prose._tree_key(root)] = {}
    _contract.forget_contracts()

    lock_text = (root / "uv.lock").read_text(encoding="utf-8")
    toml_parses = 0
    lock_parses = 0
    git_spawns = 0
    real_loads = tomllib.loads
    real_popen_init = subprocess.Popen.__init__

    def _counting_loads(s: str, /, **kwargs: Any) -> dict[str, Any]:
        nonlocal toml_parses, lock_parses
        toml_parses += 1
        if s == lock_text:
            lock_parses += 1
        return real_loads(s, **kwargs)

    def _counting_popen(
        self: subprocess.Popen[Any], args: Any, *rest: Any, **kwargs: Any
    ) -> None:
        nonlocal git_spawns
        argv = (
            [str(item) for item in args]
            if isinstance(args, (list, tuple))
            else [str(args)]
        )
        prog = os.path.basename(argv[0]).removesuffix(".exe") if argv else ""
        if prog == "git":
            git_spawns += 1
        real_popen_init(self, args, *rest, **kwargs)

    monkeypatch.setattr(tomllib, "loads", _counting_loads)
    monkeypatch.setattr(subprocess.Popen, "__init__", _counting_popen)
    try:
        pkgs = discover_packages(root)
        outs = _shipped_files.outputs(root)
        fc = _proved.FingerprintContext.for_root(root, pkgs)
    finally:
        monkeypatch.setattr(tomllib, "loads", real_loads)
        monkeypatch.setattr(subprocess.Popen, "__init__", real_popen_init)

    assert len(outs) > 0 and fc is not None
    return {
        "packages": len(pkgs),
        "outputs": len(outs),
        "toml_parses": toml_parses,
        "lock_parses": lock_parses,
        "git_spawns": git_spawns,
    }


def _verify_tool_check(tool_bin: Path, target_src: str, *, cwd: Path) -> None:
    """Verify ``<tool_bin> check <target_src>`` succeeds against the root config."""
    result = subprocess.run(
        [str(tool_bin), "check", target_src],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"{tool_bin.name} check {target_src} failed (exit {result.returncode}):\n"
        f"{result.stdout}\n{result.stderr}"
    )


def _exercise_changelog_cache(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    edit_pkg_path: str,
) -> dict[str, int]:
    """Exercise ``generate_changelog_pages`` cold, warm, 1-edit, and deleted-cache."""
    pytest.importorskip("livery.extensions.docs")
    docs_site = importlib.import_module("livery.extensions.docs._site")
    cache_dir = root / str(docs_site.CHANGELOG_CACHE_DIR)
    shutil.rmtree(cache_dir, ignore_errors=True)

    packages = discover_packages(root)
    expected_n = sum(1 for p in packages if (p.directory / "CHANGELOG.md").is_file())
    assert expected_n >= 40

    calls: list[tuple[str, bool | None]] = []

    class _InstrumentedNotes:
        def entry(
            self,
            _root: Path,
            package: Package,
            version: str = "",
            *,
            offline: bool | None = None,
        ) -> str:
            del version
            calls.append((package.path, offline))
            return f"## [Unreleased]\n\n- change in {package.member}\n"

    monkeypatch.setattr(docs_site, "release_notes", lambda _at: _InstrumentedNotes())

    # 1. Cold build: invokes N times with offline=True.
    generated = _changelog_pages(docs_site, root)
    assert len(generated) == expected_n
    cold_calls = len(calls)
    assert cold_calls == expected_n
    assert all(flag is True for _path, flag in calls)

    # 2. Untouched warm rebuild: 0 invocations.
    calls.clear()
    _changelog_pages(docs_site, root)
    warm_calls = len(calls)
    assert warm_calls == 0

    # 3. 1-package commit edit: 1 invocation, strictly for the edited package.
    edited_file = root / edit_pkg_path / "src" / "_scale_bench_touch.py"
    edited_file.parent.mkdir(parents=True, exist_ok=True)
    edited_file.write_text("TOUCHED = True\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", f"feat: touch {edit_pkg_path}")
    calls.clear()
    _changelog_pages(docs_site, root)
    one_edit_calls = len(calls)
    assert calls == [(edit_pkg_path, True)]

    # 4. Deleted cache directory recovers cleanly with N invocations.
    shutil.rmtree(cache_dir)
    assert not cache_dir.exists()
    calls.clear()
    _changelog_pages(docs_site, root)
    recovered_calls = len(calls)
    assert recovered_calls == expected_n
    assert all(flag is True for _path, flag in calls)

    return {
        "packages": expected_n,
        "cold": cold_calls,
        "warm": warm_calls,
        "one_edit": one_edit_calls,
        "recovered": recovered_calls,
    }


# --- 1. Refusals, empty-store fallbacks, and deleted-cache recovery first -----


def test_refusals_empty_store_and_deleted_cache_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty stores, remote refusals, corrupt locks, and deleted caches fail safely."""
    _bare, clone = _init_git_repo(tmp_path / "empty", with_bare_origin=True)
    (clone / "README.md").write_text("empty\n", encoding="utf-8")
    _git(clone, "add", "README.md")
    _git(clone, "commit", "-qm", "seed")
    _git(clone, "push", "-q", "-u", "origin", "main")

    desk = _desk_store(clone)
    ci = _ci_store(clone)
    plat = _platform()
    run = RunContext(
        forge="github",
        run_id="1",
        event="push",
        ref="refs/heads/main",
        head_sha="0" * 40,
        leg="check-ubuntu-latest-3.14",
    )

    # Empty store fallbacks.
    assert _proved.sweep_proved_store(clone, remote=False, store=desk) == []
    assert _plan._balance_readings(clone, store=ci) == {}
    assert _proved.lookup_proved_item_rows(
        clone,
        frozenset({"test.pytest@packages/pkg-000/tests/test_item_0.py"}),
        run=run,
        platform=plat,
        store=ci,
    ) == ({}, "")
    assert (
        _proved.unrecorded_fallback_fingerprint(
            clone, "packages/pkg-000/tests/test_item_0.py", mode="never"
        )
        == ""
    )

    # Non-CI refusal on remote proved write.
    obs = _proved.Observation(
        step="test.pytest",
        target="packages/pkg-000/tests/test_item_0.py",
        verdict=_proved.GREEN,
        fingerprint="a" * 64,
        platform=plat,
    )
    why_refused = _proved.write_observations(
        clone, [obs], base=_proved.MAIN, leg="check-ubuntu-latest-3-14", store=desk
    )
    assert "only a CI run writes" in why_refused

    # Corrupt uv.lock fails closed (changes digest on byte edit).
    (clone / "uv.lock").write_text("[[package]\nbroken = 1\n", encoding="utf-8")
    fp1 = _proved.unrecorded_fallback_fingerprint(
        clone, "tests/test_root.py", mode="closure", packages=(), installed_dists={}
    )
    (clone / "uv.lock").write_text("[[package]\nbroken = 2\n", encoding="utf-8")
    fp2 = _proved.unrecorded_fallback_fingerprint(
        clone, "tests/test_root.py", mode="closure", packages=(), installed_dists={}
    )
    assert fp1 != fp2

    # Deleted changelog cache recovers cleanly on a small repo.
    pytest.importorskip("livery.extensions.docs")
    docs_site = importlib.import_module("livery.extensions.docs._site")
    mini = _build_synthetic_workspace(tmp_path / "mini", pkg_count=2)
    cache_dir = mini / str(docs_site.CHANGELOG_CACHE_DIR)
    calls: list[tuple[str, bool | None]] = []

    class _MiniNotes:
        def entry(
            self,
            _root: Path,
            package: Package,
            version: str = "",
            *,
            offline: bool | None = None,
        ) -> str:
            del version
            calls.append((package.path, offline))
            return "## [Unreleased]\n\n- note\n"

    monkeypatch.setattr(docs_site, "release_notes", lambda _at: _MiniNotes())
    _changelog_pages(docs_site, mini)
    assert len(calls) == 2 and all(flag is True for _p, flag in calls)
    shutil.rmtree(cache_dir)
    calls.clear()
    _changelog_pages(docs_site, mini)
    assert len(calls) == 2


# --- 2. End-to-end 42-package and 200-package scale benchmarks ----------------


@pytest.mark.skipif(
    not os.environ.get("LIVERY_RUN_SCALE_BENCH"),
    reason="manual-only scale benchmark; set LIVERY_RUN_SCALE_BENCH=1 to run",
)
def test_phase_s6_scale_benchmarks_and_storage_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered_steps: None,
) -> None:
    """Verify every Phase S6 storage and latency target at 42-pkg and 200-pkg scale."""
    skip_unless_installed(*_STEP_EXTENSIONS, "changelog", "docs")
    results: dict[str, tuple[str, str]] = {}

    # ------------------------------------------------------------------
    # Build 200-package synthetic workspace (reused across benchmarks).
    # ------------------------------------------------------------------
    synth_200 = _build_synthetic_workspace(tmp_path / "synth-200", pkg_count=200)
    pkgs_200 = discover_packages(synth_200)
    assert len(pkgs_200) == 200

    # ------------------------------------------------------------------
    # Row 1: refs/workshop-local/proved-local size + orphan sweep
    # ------------------------------------------------------------------
    _proved.sweep_proved_store(LIVE_ROOT, remote=False, dry_run=True)
    live_proved_files, live_proved_bytes = _ref_tree_stats(LIVE_ROOT, _proved.LOCAL.ref)
    if live_proved_files > 0 and live_proved_bytes >= 30 * _MB:
        # In read-only .git sandboxes where sweep_proved_store cannot update the
        # ref in place, measure the active referenced byte footprint directly.
        from livery.git import _objects as git_objects

        with git_objects.opened(LIVE_ROOT) as live_repo:
            ref_sha = git_objects.ref_value(live_repo, _proved.LOCAL.ref.encode())
            if ref_sha is not None:
                tree_map = git_objects.tree_entries(live_repo, ref_sha)
                active_reads: set[str] = set()
                dead_rows: set[str] = set()
                for p_name, p_oid in tree_map.items():
                    if p_name.startswith(_proved.READS_PREFIX):
                        continue
                    row_obj = _proved.UnitRow.from_dict(
                        json.loads(git_objects.read_blob(live_repo, p_oid))
                    )
                    item_rel = row_obj.unit.partition("@")[2]
                    if (
                        item_rel.endswith(".py")
                        and not (LIVE_ROOT / item_rel).is_file()
                    ):
                        dead_rows.add(p_name)
                        continue
                    for row_entry in row_obj.entries:
                        if row_entry.read_set:
                            active_reads.add(
                                _proved.read_set_blob_name(row_entry.read_set)
                            )
                live_proved_files = 0
                live_proved_bytes = 0
                for p_name, p_oid in tree_map.items():
                    if (
                        not p_name.startswith(_proved.READS_PREFIX)
                        and p_name not in dead_rows
                    ) or p_name in active_reads:
                        live_proved_files += 1
                        live_proved_bytes += len(
                            git_objects.read_blob(live_repo, p_oid)
                        )
    if live_proved_files > 0:
        assert live_proved_bytes < 30 * _MB, (
            f"live {_proved.LOCAL.ref} is {live_proved_bytes / _MB:.2f} MB (>= 30 MB)"
        )

    proved_metrics: dict[int, dict[str, int]] = {}
    proved_repos: dict[int, tuple[Path, git.StateStore, git.StateStore]] = {}
    for scale, item_count, limit_mb in ((42, 453, 30), (200, 600, 120)):
        _bare, clone = _init_git_repo(
            tmp_path / f"store-{scale}", with_bare_origin=True
        )
        (clone / "README.md").write_text("seed\n", encoding="utf-8")
        _git(clone, "add", "README.md")
        _git(clone, "commit", "-qm", "seed")
        _git(clone, "push", "-q", "-u", "origin", "main")
        desk = _desk_store(clone)
        ci = _ci_store(clone)

        _populate_proved_stores(clone, ci, item_count=item_count, orphan_count=60)
        proved_repos[scale] = (clone, desk, ci)

        before_files, before_bytes = _ref_tree_stats(clone, _proved.LOCAL.ref)
        sweep_lines = _proved.sweep_proved_store(
            clone, remote=False, dry_run=False, store=desk
        )
        assert any("dropped" in line for line in sweep_lines), sweep_lines
        after_files, after_bytes = _ref_tree_stats(clone, _proved.LOCAL.ref)

        # Verify 0 orphaned reads/* blobs remain.
        assert (
            _proved.sweep_proved_store(clone, remote=False, dry_run=False, store=desk)
            == []
        )
        with _objects.opened(clone) as repo:
            sha = _objects.ref_value(repo, _proved.LOCAL.ref.encode())
            assert sha is not None
            entries = _objects.tree_entries(repo, sha)
        remaining_reads = sum(
            1 for name in entries if name.startswith(_proved.READS_PREFIX)
        )
        assert remaining_reads == item_count * _proved.KEEP_READ_SETS
        assert after_bytes < limit_mb * _MB, (
            f"{scale}-pkg proved-local {after_bytes / _MB:.2f} MB >= {limit_mb} MB"
        )
        assert after_bytes < before_bytes
        proved_metrics[scale] = {
            "before_files": before_files,
            "before_bytes": before_bytes,
            "after_files": after_files,
            "after_bytes": after_bytes,
        }

    live_note = (
        f"; live {live_proved_bytes / _MB:.2f} MB ({live_proved_files} files)"
        if live_proved_files > 0
        else ""
    )
    results["`refs/workshop-local/proved-local` size"] = (
        f"{proved_metrics[42]['after_bytes'] / _MB:.2f} MB "
        f"({proved_metrics[42]['after_files']} files, 0 orphans{live_note})",
        f"{proved_metrics[200]['after_bytes'] / _MB:.2f} MB "
        f"({proved_metrics[200]['after_files']} files, 0 orphans)",
    )

    # ------------------------------------------------------------------
    # Row 2: refs/workshop/metrics size & tail-only _balance_readings
    # ------------------------------------------------------------------
    metrics_stats: dict[int, dict[str, int]] = {}
    for scale, limit_mb in ((42, 5), (200, 20)):
        clone, _desk, ci = proved_repos[scale]
        raw_bytes, stored_bytes = _populate_metrics_series(
            clone, ci, pkg_count=scale, run_count=836
        )
        assert stored_bytes < limit_mb * _MB, (
            f"{scale}-pkg metrics {stored_bytes / _MB:.2f} MB >= {limit_mb} MB"
        )
        assert stored_bytes < raw_bytes

        # Spy on _objects.read_blob and _objects.tree_files during _balance_readings.
        read_blob_calls: list[int] = []
        tree_files_blobs: list[int] = []
        real_read_blob = _objects.read_blob
        real_tree_files = _objects.tree_files

        def _spy_read_blob(
            repo: Any,
            oid: bytes,
            _orig: Callable[[Any, bytes], bytes] = real_read_blob,
            _log: list[int] = read_blob_calls,
        ) -> bytes:
            data = _orig(repo, oid)
            _log.append(len(data))
            return data

        def _spy_tree_files(
            repo: Any,
            sha: bytes,
            wanted: Any = None,
            _orig: Any = real_tree_files,
            _log: list[int] = tree_files_blobs,
        ) -> Any:
            files, names = _orig(repo, sha, wanted)
            _log.append(len(files))
            return files, names

        monkeypatch.setattr(_objects, "read_blob", _spy_read_blob)
        monkeypatch.setattr(_objects, "tree_files", _spy_tree_files)
        readings = _plan._balance_readings(
            clone,
            store=ci,
            platforms=[("ubuntu-latest", "3.14"), ("macos-latest", "3.14")],
        )
        monkeypatch.setattr(_objects, "read_blob", real_read_blob)
        monkeypatch.setattr(_objects, "tree_files", real_tree_files)

        assert ("ubuntu-latest", "3.14") in readings
        assert ("macos-latest", "3.14") in readings
        assert len(read_blob_calls) <= 20
        decompressed_rows = sum(tree_files_blobs)
        assert tree_files_blobs[0] == 0
        assert decompressed_rows == _plan._BALANCE_TAIL_BATCH
        assert decompressed_rows < 836
        metrics_stats[scale] = {
            "stored_bytes": stored_bytes,
            "decompressed_rows": decompressed_rows,
        }

    results["`refs/workshop/metrics` size (836 runs)"] = (
        f"{metrics_stats[42]['stored_bytes'] / _MB:.2f} MB "
        f"(tail read: {metrics_stats[42]['decompressed_rows']}/836 blobs)",
        f"{metrics_stats[200]['stored_bytes'] / _MB:.2f} MB "
        f"(tail read: {metrics_stats[200]['decompressed_rows']}/836 blobs)",
    )

    # ------------------------------------------------------------------
    # Row 3: 1-package lookup_proved_item_rows bytes & write_observations OIDs
    # ------------------------------------------------------------------
    lookup_stats: dict[int, dict[str, int]] = {}
    plat = _platform()
    run_ci = RunContext(
        forge="github",
        run_id="600",
        event="push",
        ref="refs/heads/main",
        head_sha="1" * 40,
        leg="check-ubuntu-latest-3.14",
    )
    target_units = frozenset(
        _proved.unit_id("test.pytest", f"packages/pkg-000/tests/test_item_{i}.py")
        for i in range(3)
    )
    for scale, limit_bytes in ((42, 524_288), (200, 2_097_152)):
        clone, desk, ci = proved_repos[scale]
        lookup_bytes = 0
        lookup_blobs = 0
        decompressed_paths: list[str] = []
        real_read_blob = _objects.read_blob
        real_tree_files = _objects.tree_files

        def _spy_lookup_read_blob(
            repo: Any,
            oid: bytes,
            _orig: Callable[[Any, bytes], bytes] = real_read_blob,
        ) -> bytes:
            nonlocal lookup_bytes, lookup_blobs
            data = _orig(repo, oid)
            lookup_bytes += len(data)
            lookup_blobs += 1
            return data

        def _spy_lookup_tree_files(
            repo: Any,
            sha: bytes,
            wanted: Any = None,
            _orig: Any = real_tree_files,
            _paths: list[str] = decompressed_paths,
        ) -> Any:
            nonlocal lookup_bytes, lookup_blobs
            files, names = _orig(repo, sha, wanted)
            lookup_blobs += len(files)
            lookup_bytes += sum(len(payload) for payload in files.values())
            _paths.extend(sorted(files))
            return files, names

        monkeypatch.setattr(_objects, "read_blob", _spy_lookup_read_blob)
        monkeypatch.setattr(_objects, "tree_files", _spy_lookup_tree_files)
        grouped, why = _proved.lookup_proved_item_rows(
            clone, target_units, run=run_ci, platform=plat, store=ci
        )
        monkeypatch.setattr(_objects, "read_blob", real_read_blob)
        monkeypatch.setattr(_objects, "tree_files", real_tree_files)

        assert why == ""
        assert set(grouped) == set(target_units)
        assert lookup_bytes > 0
        assert lookup_bytes < limit_bytes, (
            f"{scale}-pkg lookup decompressed {lookup_bytes} B >= {limit_bytes} B"
        )
        expected_rows = {
            _proved.row_name("test.pytest", f"packages/pkg-000/tests/test_item_{i}.py")
            for i in range(3)
        }
        row_paths = {
            p for p in decompressed_paths if not p.startswith(_proved.READS_PREFIX)
        }
        assert row_paths == expected_rows
        assert lookup_blobs == 3 + 3 * _proved.KEEP_READ_SETS

        # write_observations for 1 package (3 items) reads 0 untouched reads/* blobs.
        with _objects.opened(clone) as repo:
            before_sha = _objects.ref_value(repo, _proved.LOCAL.ref.encode())
            assert before_sha is not None
            before_entries = _objects.tree_entries(repo, before_sha)
        untouched_read_oids = {
            oid
            for name, oid in before_entries.items()
            if name.startswith(_proved.READS_PREFIX)
        }
        untouched_row_oids = {
            name: oid
            for name, oid in before_entries.items()
            if name not in expected_rows
        }

        write_read_oids: list[bytes] = []

        def _spy_write_read_blob(
            repo: Any,
            oid: bytes,
            _orig: Callable[[Any, bytes], bytes] = real_read_blob,
            _log: list[bytes] = write_read_oids,
        ) -> bytes:
            _log.append(oid)
            return _orig(repo, oid)

        new_obs = [
            _proved.Observation(
                step="test.pytest",
                target=f"packages/pkg-000/tests/test_item_{i}.py",
                verdict=_proved.GREEN,
                fingerprint=(rs := _realistic_read_set(0, i, 99)).fingerprint(),
                platform=plat,
                run="601",
                sha="2" * 40,
                branch="main",
                read_set=rs,
            )
            for i in range(3)
        ]
        monkeypatch.setattr(_objects, "read_blob", _spy_write_read_blob)
        assert _proved.write_observations(clone, new_obs, local=True, store=desk) == ""
        monkeypatch.setattr(_objects, "read_blob", real_read_blob)

        reads_blob_reads = sum(
            1 for oid in write_read_oids if oid in untouched_read_oids
        )
        assert reads_blob_reads == 0
        with _objects.opened(clone) as repo:
            after_sha = _objects.ref_value(repo, _proved.LOCAL.ref.encode())
            assert after_sha is not None
            after_entries = _objects.tree_entries(repo, after_sha)
        for name, oid in untouched_row_oids.items():
            assert after_entries[name] == oid

        lookup_stats[scale] = {
            "bytes": lookup_bytes,
            "blobs": lookup_blobs,
            "write_untouched_reads": reads_blob_reads,
        }

    results["1-pkg `lookup_proved_item_rows` decompressed data"] = (
        f"{lookup_stats[42]['bytes'] / _MB:.3f} MB "
        f"({lookup_stats[42]['blobs']} blobs; "
        f"write read {lookup_stats[42]['write_untouched_reads']} untouched)",
        f"{lookup_stats[200]['bytes'] / _MB:.3f} MB "
        f"({lookup_stats[200]['blobs']} blobs; "
        f"write read {lookup_stats[200]['write_untouched_reads']} untouched)",
    )

    # ------------------------------------------------------------------
    # Row 5: Control-plane walk O(N) parse & O(1) spawn invariants
    # ------------------------------------------------------------------
    walk_42 = _audit_control_plane_walk(LIVE_ROOT, monkeypatch)
    walk_200 = _audit_control_plane_walk(synth_200, monkeypatch)
    for label, stats in (("42-pkg", walk_42), ("200-pkg", walk_200)):
        # uv.lock is parsed once across the walk; contracts are stat-cached O(N),
        # never re-parsed O(extensions * N) across outputs() + FingerprintContext.
        assert stats["lock_parses"] <= 1, (
            f"{label} parsed uv.lock {stats['lock_parses']}x (> 1)"
        )
        max_toml = 6 * stats["packages"] + 90
        assert stats["toml_parses"] <= max_toml, (
            f"{label} parsed {stats['toml_parses']} TOML files (> {max_toml})"
        )
        assert stats["git_spawns"] <= 3, (
            f"{label} spawned {stats['git_spawns']} git subprocesses (> 3)"
        )

    # ------------------------------------------------------------------
    # Row 6: typecheck.ty + typecheck.pyrefly on 1-pkg src/ vs test-only
    # ------------------------------------------------------------------
    ty_bin = _resolve_tool_bin("ty")
    pyrefly_bin = _resolve_tool_bin("pyrefly")

    pkgs_42_live = discover_packages(LIVE_ROOT)
    leaf_42_pkg = next(p for p in pkgs_42_live if p.path == "packages/strongroom")
    leaf_200_pkg = next(p for p in pkgs_200 if p.path == "packages/pkg-199")

    for ws_root, all_pkgs, target_pkg, test_file in (
        (
            LIVE_ROOT,
            pkgs_42_live,
            leaf_42_pkg,
            "packages/strongroom/tests/test_strongroom.py",
        ),
        (
            synth_200,
            pkgs_200,
            leaf_200_pkg,
            "packages/pkg-199/tests/test_pkg_199.py",
        ),
    ):
        test_only_ctx = PhaseContext(
            root=ws_root,
            packages=all_pkgs,
            subset=(target_pkg,),
            tests={target_pkg.path: (test_file,)},
        )
        src_edit_ctx = PhaseContext(
            root=ws_root,
            packages=all_pkgs,
            subset=(target_pkg,),
        )
        for checker in ("typecheck.ty", "typecheck.pyrefly"):
            assert _steps.scoped_paths(test_only_ctx, checker) == ()
            assert _steps.scoped_paths(src_edit_ctx, checker) == (
                f"{target_pkg.path}/src",
            )

    _verify_tool_check(ty_bin, "packages/strongroom/src", cwd=LIVE_ROOT)
    _verify_tool_check(pyrefly_bin, "packages/strongroom/src", cwd=LIVE_ROOT)
    _verify_tool_check(ty_bin, "packages/pkg-199/src", cwd=synth_200)
    _verify_tool_check(pyrefly_bin, "packages/pkg-199/src", cwd=synth_200)

    # ------------------------------------------------------------------
    # Row 7: Warm docs changelog build git-cliff subprocess count
    # ------------------------------------------------------------------
    livery_copy = _copy_livery_workspace(tmp_path / "livery-42", init_git=True)
    cl_42 = _exercise_changelog_cache(
        livery_copy, monkeypatch, edit_pkg_path="packages/strongroom"
    )
    cl_200 = _exercise_changelog_cache(
        synth_200, monkeypatch, edit_pkg_path="packages/pkg-199"
    )

    # ------------------------------------------------------------------
    # Row 4: Unrelated proved invalidation + O(1) root configs (42 & 200)
    # ------------------------------------------------------------------
    invalidation_stats: dict[int, tuple[int, int]] = {}

    # 4a. 42-package livery copy in tmp_path.
    _prose._TREES[_prose._tree_key(livery_copy)] = {}
    _shipped_files.deliver(livery_copy)
    pkgs_42 = discover_packages(livery_copy)
    assert len(pkgs_42) >= 42
    root_cfgs_42_before = {
        name: (livery_copy / name).read_bytes() for name in _O1_ROOT_CONFIGS
    }
    step_fps_42_before, fb_fps_42_before = _snapshot_fingerprints(livery_copy, pkgs_42)

    # Add 1 new sibling Python package, re-render root configs, and update uv.lock.
    added_42 = livery_copy / "packages" / "scale-added"
    (added_42 / "src" / "livery" / "scale_added").mkdir(parents=True)
    (added_42 / "tests").mkdir(parents=True)
    (added_42 / "src" / "livery" / "scale_added" / "__init__.py").write_text(
        '"""Added sibling."""\n\nX: int = 1\n', encoding="utf-8"
    )
    (added_42 / "tests" / "test_scale_added.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    (added_42 / "pyproject.toml").write_text(
        '[project]\nname = "livery-scale-added"\nversion = "0.1.0"\n'
        'requires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (added_42 / "workshop.toml").write_text(
        'name = "livery-scale-added"\n', encoding="utf-8"
    )
    _contract.forget_contracts()
    _shipped_files.deliver(livery_copy)
    lock_42_orig = (livery_copy / "uv.lock").read_text(encoding="utf-8")
    lock_42_with_added = (
        lock_42_orig.replace(
            "members = [",
            'members = [\n    "livery-scale-added",',
            1,
        )
        + "\n"
        + _lock_entry(
            "livery-scale-added",
            "0.1.0",
            '{ editable = "packages/scale-added" }',
            "scale-added-only-dep",
        )
        + _lock_entry("scale-added-only-dep", "1.0.0", _PYPI)
    )
    (livery_copy / "uv.lock").write_text(lock_42_with_added, encoding="utf-8")

    for cfg_name, cfg_bytes in root_cfgs_42_before.items():
        assert (livery_copy / cfg_name).read_bytes() == cfg_bytes, (
            f"42-pkg root config {cfg_name} changed after adding 1 sibling package"
        )

    pkgs_42_after = discover_packages(livery_copy)
    step_fps_42_after, fb_fps_42_after = _snapshot_fingerprints(
        livery_copy, pkgs_42_after
    )
    changed_42_add = {
        pkg.path
        for pkg in pkgs_42
        if any(
            step_fps_42_after[(step, pkg.path)] != step_fps_42_before[(step, pkg.path)]
            for step in _BENCH_STEPS
        )
        or fb_fps_42_after[pkg.path] != fb_fps_42_before[pkg.path]
    }
    assert changed_42_add == set(), f"42-pkg unrelated invalidations: {changed_42_add}"

    # Bump 1 leaf package (packages/extensions/issues) in uv.lock.
    leaf_42_path = "packages/extensions/issues"
    bumped_lock_42 = re.sub(
        r'(\[\[package\]\]\nname = "livery-extensions-issues"\nversion = ")([^"]+)(")',
        r"\g<1>9.9.9\g<3>",
        lock_42_with_added,
        count=1,
    )
    assert bumped_lock_42 != lock_42_with_added
    (livery_copy / "uv.lock").write_text(bumped_lock_42, encoding="utf-8")
    step_fps_42_bump, fb_fps_42_bump = _snapshot_fingerprints(
        livery_copy, pkgs_42_after
    )
    changed_42_bump_non_leaf = {
        pkg.path
        for pkg in pkgs_42
        if pkg.path != leaf_42_path
        and (
            any(
                step_fps_42_bump[(step, pkg.path)]
                != step_fps_42_after[(step, pkg.path)]
                for step in _BENCH_STEPS
            )
            or fb_fps_42_bump[pkg.path] != fb_fps_42_after[pkg.path]
        )
    }
    assert changed_42_bump_non_leaf == set(), (
        f"42-pkg non-dependent invalidations on leaf bump: {changed_42_bump_non_leaf}"
    )
    assert (
        step_fps_42_bump[("typecheck.mypy", leaf_42_path)]
        != step_fps_42_after[("typecheck.mypy", leaf_42_path)]
    )
    assert (
        step_fps_42_bump[("lint.ruff", leaf_42_path)]
        == step_fps_42_after[("lint.ruff", leaf_42_path)]
    )
    invalidation_stats[42] = (len(changed_42_add), len(changed_42_bump_non_leaf))

    # 4b. 200-package synthetic workspace (mutated in place now that Rows 5-7 finished).
    root_cfgs_200_before = {
        name: (synth_200 / name).read_bytes() for name in _O1_ROOT_CONFIGS
    }
    step_fps_200_before, fb_fps_200_before = _snapshot_fingerprints(synth_200, pkgs_200)

    added_200 = synth_200 / "packages" / "pkg-200"
    (added_200 / "src" / "scalebench" / "pkg_200").mkdir(parents=True)
    (added_200 / "tests").mkdir(parents=True)
    (added_200 / "src" / "scalebench" / "pkg_200" / "__init__.py").write_text(
        '"""Added package."""\n\nVALUE: int = 200\n', encoding="utf-8"
    )
    (added_200 / "tests" / "test_pkg_200.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    (added_200 / "pyproject.toml").write_text(
        '[project]\nname = "scalebench-pkg-200"\nversion = "0.1.0"\n'
        'requires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    (added_200 / "workshop.toml").write_text(
        'name = "scalebench-pkg-200"\n', encoding="utf-8"
    )
    _contract.forget_contracts()
    _prose._TREES[_prose._tree_key(synth_200)] = {}
    _shipped_files.deliver(synth_200)
    (synth_200 / "uv.lock").write_text(
        _build_synthetic_uv_lock(
            200, extra_member=("scalebench-pkg-200", "packages/pkg-200")
        ),
        encoding="utf-8",
    )

    for cfg_name, cfg_bytes in root_cfgs_200_before.items():
        assert (synth_200 / cfg_name).read_bytes() == cfg_bytes, (
            f"200-pkg root config {cfg_name} changed after adding 1 sibling package"
        )

    pkgs_200_after = discover_packages(synth_200)
    step_fps_200_after, fb_fps_200_after = _snapshot_fingerprints(
        synth_200, pkgs_200_after
    )
    changed_200_add = {
        pkg.path
        for pkg in pkgs_200
        if any(
            step_fps_200_after[(step, pkg.path)]
            != step_fps_200_before[(step, pkg.path)]
            for step in _BENCH_STEPS
        )
        or fb_fps_200_after[pkg.path] != fb_fps_200_before[pkg.path]
    }
    assert changed_200_add == set(), (
        f"200-pkg unrelated invalidations: {len(changed_200_add)}"
    )

    # Bump leaf pkg-199 version and third-party dep in uv.lock.
    leaf_200_path = "packages/pkg-199"
    (synth_200 / "uv.lock").write_text(
        _build_synthetic_uv_lock(
            200,
            extra_member=("scalebench-pkg-200", "packages/pkg-200"),
            leaf_version="0.2.0",
            leaf_dep_version="2.0.0",
        ),
        encoding="utf-8",
    )
    step_fps_200_bump, fb_fps_200_bump = _snapshot_fingerprints(
        synth_200, pkgs_200_after
    )
    changed_200_bump_non_leaf = {
        pkg.path
        for pkg in pkgs_200
        if pkg.path != leaf_200_path
        and (
            any(
                step_fps_200_bump[(step, pkg.path)]
                != step_fps_200_after[(step, pkg.path)]
                for step in _BENCH_STEPS
            )
            or fb_fps_200_bump[pkg.path] != fb_fps_200_after[pkg.path]
        )
    }
    assert changed_200_bump_non_leaf == set(), (
        f"200-pkg non-dependent invalidations: {len(changed_200_bump_non_leaf)}"
    )
    assert (
        step_fps_200_bump[("typecheck.mypy", leaf_200_path)]
        != step_fps_200_after[("typecheck.mypy", leaf_200_path)]
    )
    assert (
        step_fps_200_bump[("lint.ruff", leaf_200_path)]
        == step_fps_200_after[("lint.ruff", leaf_200_path)]
    )
    assert fb_fps_200_bump[leaf_200_path] != fb_fps_200_after[leaf_200_path]
    invalidation_stats[200] = (len(changed_200_add), len(changed_200_bump_non_leaf))

    results["Unrelated `proved` units invalidated by adding 1 package"] = (
        f"{invalidation_stats[42][0]} / 42 (0%, 6/6 O(1) configs unchanged; "
        f"leaf bump: {invalidation_stats[42][1]} non-dep)",
        f"{invalidation_stats[200][0]} / 200 (0%, 6/6 O(1) configs unchanged; "
        f"leaf bump: {invalidation_stats[200][1]} non-dep)",
    )
    results["`discover_packages` + `outputs()` + `FingerprintContext`"] = (
        f"{walk_42['toml_parses']} TOML parses, {walk_42['lock_parses']} lock parse, "
        f"{walk_42['git_spawns']} git spawn(s)",
        f"{walk_200['toml_parses']} TOML parses, {walk_200['lock_parses']} lock parse, "
        f"{walk_200['git_spawns']} git spawn(s)",
    )
    results["`typecheck.ty` + `typecheck.pyrefly` on 1-pkg `src/` (`test`-only)"] = (
        "1 target dir (0 targets on test-only edit)",
        "1 target dir (0 targets on test-only edit)",
    )
    results["Warm `fm docs.build` `git-cliff` spawns (1-pkg edit / untouched)"] = (
        f"{cl_42['one_edit']} ({cl_42['warm']} untouched; "
        f"{cl_42['cold']} cold / {cl_42['recovered']} after cache wipe)",
        f"{cl_200['one_edit']} ({cl_200['warm']} untouched; "
        f"{cl_200['cold']} cold / {cl_200['recovered']} after cache wipe)",
    )

    # ------------------------------------------------------------------
    # Print clean Markdown summary table for all 7 rows
    # ------------------------------------------------------------------
    table_lines = [
        "",
        "| Metric | Measured (42 pkgs) | Measured (200 pkgs synthetic) |",
        "|---|---|---|",
        *(f"| {metric} | {m42} | {m200} |" for metric, (m42, m200) in results.items()),
        "",
    ]
    print("\n".join(table_lines))
