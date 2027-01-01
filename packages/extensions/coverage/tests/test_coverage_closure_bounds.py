"""Tests for closure-scoped lock pins and per-unit kept-row bounds in coverage._record.

Refusals, fallbacks, and boundary edge cases come first.
"""

from __future__ import annotations

import subprocess
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from extensions_coverage_host import (
    _bind_coverage_sdk_host as _bind_coverage_sdk_host,
)
from extensions_coverage_meter import stored_unit
from extensions_coverage_seeds import (  # noqa: F401
    Seeds,
    _seed_home,
    pushed,
    read_files,
    seed_copier,
)
from livery.extensions.coverage import _record as coverage_record
from livery.workshop import _ci_context
from livery.workshop._ci_context import state_store
from livery.workshop._packages import (
    workspace_suite,
)
from livery.workshop_sdk import Edge, Package

LEG = "test-linux-3.14"
RUN = _ci_context.RunContext("gitea", "2001", "push", "refs/heads/main", leg=LEG)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _make_package(root: Path, name: str, depends: tuple[str, ...] = ()) -> Package:
    directory = root / "packages" / name
    (directory / "src" / name).mkdir(parents=True, exist_ok=True)
    (directory / "tests").mkdir(exist_ok=True)
    (directory / "src" / name / "mod.py").write_text("value = 1\n", encoding="utf-8")
    (directory / "tests" / "test_mod.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (directory / "workshop.toml").write_text(
        f'name = "acme-{name}"\n', encoding="utf-8"
    )
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"acme-{name}",
        depends=tuple(
            Edge(path=f"packages/{dep}", kind="runtime", floor="0.1.0")
            for dep in depends
        ),
        extensions=("python",),
    )


def _root_pyproject(
    *,
    exclude_newer: str = "30d",
    exclude_newer_packages: dict[str, str | bool] | None = None,
    members: tuple[str, ...] = ("packages/alpha", "packages/beta", "packages/gamma"),
    dev_entries: tuple[str, ...] = (
        "acme-alpha",
        "acme-beta",
        "acme-gamma",
        "pytest>=9.0",
    ),
) -> str:
    enp = (
        exclude_newer_packages
        if exclude_newer_packages is not None
        else {"acme-alpha": False, "acme-beta": False, "acme-gamma": False}
    )
    member_lines = "\n".join(f'    "{m}",' for m in members)
    source_lines = "\n".join(
        f"acme-{m.rsplit('/', 1)[-1]} = {{ workspace = true }}" for m in members
    )
    enp_lines = "\n".join(
        f"{k} = {str(v).lower() if isinstance(v, bool) else repr(v)}"
        for k, v in sorted(enp.items())
    )
    dev_lines = "\n".join(f'    "{d}",' for d in dev_entries)
    return (
        '[project]\nname = "acme"\nversion = "0.0.1"\nrequires-python = ">=3.11"\n\n'
        f'[tool.uv]\npackage = false\nexclude-newer = "{exclude_newer}"\n\n'
        f"[tool.uv.workspace]\nmembers = [\n{member_lines}\n]\n\n"
        f"[tool.uv.sources]\n{source_lines}\n\n"
        f"[tool.uv.exclude-newer-package]\n{enp_lines}\n\n"
        f"[dependency-groups]\ndev = [\n{dev_lines}\n]\n"
    )


def _root_lock(
    *,
    alpha_ver: str = "0.1.0",
    beta_ver: str = "0.1.0",
    gamma_ver: str = "0.1.0",
    shared_dep_ver: str = "1.0.0",
    beta_only_dep_ver: str = "2.0.0",
    requires_python: str = ">=3.11",
    include_gamma: bool = True,
) -> str:
    manifest_members = ['"acme"', '"acme-alpha"', '"acme-beta"']
    if include_gamma:
        manifest_members.append('"acme-gamma"')
    parts = [
        "version = 1",
        "revision = 5",
        f'requires-python = "{requires_python}"',
        "",
        "[manifest]",
        f"members = [{', '.join(manifest_members)}]",
        "",
        "[[package]]",
        'name = "acme-alpha"',
        f'version = "{alpha_ver}"',
        'source = { editable = "packages/alpha" }',
        "dependencies = [",
        '    { name = "shared-lib" },',
        "]",
        "",
        "[[package]]",
        'name = "acme-beta"',
        f'version = "{beta_ver}"',
        'source = { editable = "packages/beta" }',
        "dependencies = [",
        '    { name = "beta-only-lib" },',
        "]",
        "",
        "[[package]]",
        'name = "shared-lib"',
        f'version = "{shared_dep_ver}"',
        'source = { registry = "https://pypi.org/simple" }',
        "dependencies = [",
        '    { name = "transitive-leaf" },',
        "]",
        "",
        "[[package]]",
        'name = "transitive-leaf"',
        'version = "0.5.0"',
        'source = { registry = "https://pypi.org/simple" }',
        "",
        "[[package]]",
        'name = "beta-only-lib"',
        f'version = "{beta_only_dep_ver}"',
        'source = { registry = "https://pypi.org/simple" }',
    ]
    if include_gamma:
        parts.extend(
            [
                "",
                "[[package]]",
                'name = "acme-gamma"',
                f'version = "{gamma_ver}"',
                'source = { editable = "packages/gamma" }',
                "dependencies = [",
                '    { name = "acme-alpha" },',
                "]",
            ]
        )
    return "\n".join(parts) + "\n"


def _init_repo(tmp_path: Path) -> tuple[Path, tuple[Package, Package, Package]]:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-q", "-b", "main")
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "commit.gpgsign", "false")
    _git(work, "remote", "add", "origin", str(origin))

    alpha = _make_package(work, "alpha")
    beta = _make_package(work, "beta")
    gamma = _make_package(work, "gamma", depends=("alpha",))
    (work / "tests").mkdir()
    (work / "tests" / "test_ws.py").write_text("def test_ws(): pass\n")
    (work / "pyproject.toml").write_text(_root_pyproject(), encoding="utf-8")
    (work / "uv.lock").write_text(_root_lock(), encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "seed workspace")
    _git(work, "push", "-qu", "origin", "main")
    return work, (alpha, beta, gamma)


def _part(path: str, lines: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "format": 3,
        "unit": path,
        "measurer": {
            "name": "coverage.py",
            "version": "7.16.2",
            "runtime": "CPython 3.14",
            "counts": "presence",
            "branches": "targets",
            "regions": [],
            "judges": ["lines", "branches"],
            "columns": False,
        },
        "contexts": [],
        "files": {
            name: {"digest": "", "statements": held, "hits": held}
            for name, held in (lines or {}).items()
        },
    }


def _unit(
    path: str,
    *,
    closure: str,
    run: str = "2001",
    lines: dict[str, str] | None = None,
) -> coverage_record.Unit:
    return stored_unit(
        path, (_part(path, lines),), closure=closure, run=run, sha="b" * 40
    )


# --- Refusals, fallbacks, and edge cases first --------------------------------


def test_closure_id_falls_back_gracefully_on_malformed_toml_or_missing_package(
    tmp_path: Path,
) -> None:
    """Malformed TOML or a package absent from uv.lock falls back to raw blob ids."""
    work, (alpha, beta, gamma) = _init_repo(tmp_path)
    pkgs = (alpha, beta, gamma)

    # Package absent from uv.lock falls back to raw uv.lock blob id.
    (work / "uv.lock").write_text(_root_lock(include_gamma=False), encoding="utf-8")
    _git(work, "commit", "-qam", "drop gamma from lock")
    gamma_before = coverage_record.closure_id(work, pkgs, gamma)
    (work / "uv.lock").write_text(
        _root_lock(include_gamma=False, beta_only_dep_ver="9.9.9"), encoding="utf-8"
    )
    _git(work, "commit", "-qam", "bump beta dep while gamma missing")
    gamma_after = coverage_record.closure_id(work, pkgs, gamma)
    assert gamma_after != gamma_before

    # Malformed uv.lock falls back to raw uv.lock blob id without crashing.
    (work / "uv.lock").write_text("[[package]\nbroken = [[\n", encoding="utf-8")
    _git(work, "commit", "-qam", "malformed lock 1")
    malformed_1 = coverage_record.closure_id(work, pkgs, alpha)
    (work / "uv.lock").write_text("[[package]\nbroken = [[2\n", encoding="utf-8")
    _git(work, "commit", "-qam", "malformed lock 2")
    malformed_2 = coverage_record.closure_id(work, pkgs, alpha)
    assert malformed_1 and malformed_2 and malformed_1 != malformed_2

    # Malformed pyproject.toml falls back to raw pyproject.toml blob id cleanly.
    (work / "pyproject.toml").write_text("[tool.uv\nbroken = 1\n", encoding="utf-8")
    _git(work, "commit", "-qam", "malformed pyproject 1")
    pp_1 = coverage_record.closure_id(work, pkgs, alpha)
    (work / "pyproject.toml").write_text("[tool.uv\nbroken = 2\n", encoding="utf-8")
    _git(work, "commit", "-qam", "malformed pyproject 2")
    pp_2 = coverage_record.closure_id(work, pkgs, alpha)
    assert pp_1 and pp_2 and pp_1 != pp_2


def test_closure_id_for_workspace_tests_keeps_hashing_raw_root_pins(
    tmp_path: Path,
) -> None:
    """WORKSPACE_TESTS continues hashing raw pyproject.toml and uv.lock blob ids."""
    work, (alpha, beta, gamma) = _init_repo(tmp_path)
    pkgs = (alpha, beta, gamma)
    ws = workspace_suite(work)
    assert ws is not None

    before_ws = coverage_record.closure_id(work, pkgs, ws)
    # Bumping an unrelated third-party dep in uv.lock still rotates WORKSPACE_TESTS.
    (work / "uv.lock").write_text(
        _root_lock(beta_only_dep_ver="2.1.0"), encoding="utf-8"
    )
    _git(work, "commit", "-qam", "bump beta-only dep")
    after_lock = coverage_record.closure_id(work, pkgs, ws)
    assert after_lock != before_ws

    # Changing an unrelated entry in root pyproject.toml still rotates WORKSPACE_TESTS.
    (work / "pyproject.toml").write_text(
        _root_pyproject(
            exclude_newer_packages={
                "acme-alpha": False,
                "acme-beta": "2026-01-01T00:00:00Z",
                "acme-gamma": False,
            }
        ),
        encoding="utf-8",
    )
    _git(work, "commit", "-qam", "edit beta exclude-newer-package")
    after_pp = coverage_record.closure_id(work, pkgs, ws)
    assert after_pp != after_lock


# --- Closure-scoped lock pins and caching -------------------------------------


def test_closure_id_ignores_unrelated_sibling_bumps_and_tracks_closure_deps(
    tmp_path: Path,
) -> None:
    """Unrelated sibling bumps keep closure_id stable; closure & uv changes move it."""
    work, (alpha, beta, gamma) = _init_repo(tmp_path)
    pkgs = (alpha, beta, gamma)

    base_alpha = coverage_record.closure_id(work, pkgs, alpha)
    base_beta = coverage_record.closure_id(work, pkgs, beta)
    base_gamma = coverage_record.closure_id(work, pkgs, gamma)

    # 1. Bump sibling beta's version, third-party dep, and exclude-newer-package.
    (work / "uv.lock").write_text(
        _root_lock(beta_ver="0.2.0", beta_only_dep_ver="2.5.0"), encoding="utf-8"
    )
    (work / "pyproject.toml").write_text(
        _root_pyproject(
            exclude_newer_packages={
                "acme-alpha": False,
                "acme-beta": "2026-06-01T00:00:00Z",
                "acme-gamma": False,
                "unrelated-third-party": False,
            },
            dev_entries=(
                "acme-alpha",
                "acme-beta[extra]",
                "acme-gamma",
                "pytest>=9.0",
            ),
        ),
        encoding="utf-8",
    )
    _git(work, "commit", "-qam", "bump beta only")

    assert coverage_record.closure_id(work, pkgs, alpha) == base_alpha
    assert coverage_record.closure_id(work, pkgs, gamma) == base_gamma
    assert coverage_record.closure_id(work, pkgs, beta) != base_beta

    beta_after_bump = coverage_record.closure_id(work, pkgs, beta)

    # 2. Bump shared-lib (direct dep of alpha, transitive dep of gamma):
    # alpha and gamma move; beta stays unchanged.
    (work / "uv.lock").write_text(
        _root_lock(beta_ver="0.2.0", beta_only_dep_ver="2.5.0", shared_dep_ver="1.1.0"),
        encoding="utf-8",
    )
    _git(work, "commit", "-qam", "bump shared-lib")

    assert coverage_record.closure_id(work, pkgs, alpha) != base_alpha
    assert coverage_record.closure_id(work, pkgs, gamma) != base_gamma
    assert coverage_record.closure_id(work, pkgs, beta) == beta_after_bump

    alpha_after_dep = coverage_record.closure_id(work, pkgs, alpha)
    gamma_after_dep = coverage_record.closure_id(work, pkgs, gamma)

    # 2b. Bump transitive-leaf (transitive dep of alpha & gamma, not beta):
    # alpha and gamma move; beta stays unchanged.
    (work / "uv.lock").write_text(
        _root_lock(
            beta_ver="0.2.0", beta_only_dep_ver="2.5.0", shared_dep_ver="1.1.0"
        ).replace('version = "0.5.0"', 'version = "0.5.1"'),
        encoding="utf-8",
    )
    _git(work, "commit", "-qam", "bump transitive-leaf")

    assert coverage_record.closure_id(work, pkgs, alpha) != alpha_after_dep
    assert coverage_record.closure_id(work, pkgs, gamma) != gamma_after_dep
    assert coverage_record.closure_id(work, pkgs, beta) == beta_after_bump

    alpha_after_dep = coverage_record.closure_id(work, pkgs, alpha)
    gamma_after_dep = coverage_record.closure_id(work, pkgs, gamma)

    # 3. Change a global [tool.uv] resolution setting: all packages move.
    (work / "pyproject.toml").write_text(
        _root_pyproject(exclude_newer="7d"), encoding="utf-8"
    )
    _git(work, "commit", "-qam", "change exclude-newer")

    assert coverage_record.closure_id(work, pkgs, alpha) != alpha_after_dep
    assert coverage_record.closure_id(work, pkgs, beta) != beta_after_bump
    assert coverage_record.closure_id(work, pkgs, gamma) != gamma_after_dep


def test_closure_id_parses_root_pins_once_per_commit_across_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HEAD's pyproject.toml and uv.lock parse with tomllib at most once per commit."""
    work, (alpha, beta, gamma) = _init_repo(tmp_path)
    pkgs = (alpha, beta, gamma)

    # Start from a clean cache for this commit by making a unique pin edit.
    (work / "pyproject.toml").write_text(
        _root_pyproject(exclude_newer="14d"), encoding="utf-8"
    )
    _git(work, "commit", "-qam", "unique pins for cache count")

    calls = 0
    real_loads = tomllib.loads

    def _counting_loads(text: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(tomllib, "loads", _counting_loads)

    for pkg in (alpha, beta, gamma, alpha, beta, gamma):
        coverage_record.closure_id(work, pkgs, pkg)

    # Exactly 2 parses total: 1 for pyproject.toml + 1 for uv.lock across all 6 calls.
    assert calls == 2


# --- Per-unit kept-row cap and 2h in-flight floor -----------------------------


def test_record_expired_enforces_24h_ttl_2h_inflight_floor_and_5_closure_cap() -> None:
    """Record.expired retains <2h rows and caps aged rows at 5 closures per unit."""
    assert coverage_record.KEEP_PARTS_CLOSURES == 5
    assert coverage_record.PARTS_MIN_KEPT_AGE.total_seconds() == 2 * 3600
    assert coverage_record.KEPT_FOR.total_seconds() == 24 * 3600

    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)

    # Unit A: 7 distinct closures younger than 2h -> ALL 7 retained (in-flight floor),
    # plus 2 aged closures (3h, 4h) -> both dropped because K=7 >= 5,
    # plus 1 expired (>24h) and 1 malformed -> both dropped.
    young_a = [
        coverage_record.kept_name(
            "packages/a", f"ya{i:02d}", now - timedelta(minutes=10 * i)
        )
        for i in range(1, 8)
    ]
    aged_a = [
        coverage_record.kept_name("packages/a", "aa01", now - timedelta(hours=3)),
        coverage_record.kept_name("packages/a", "aa02", now - timedelta(hours=4)),
    ]
    expired_a = coverage_record.kept_name(
        "packages/a", "old1", now - timedelta(hours=25)
    )
    malformed_a = "notastamp.bad.packages-a.json"

    # Unit B: 2 distinct closures <2h (yb1 + older <2h dup, yb2), plus aged rows:
    # - older <2h duplicate of yb1 at 45m -> dropped (newer 30m stamp wins)
    # - duplicate of yb1 at 3h -> dropped (already supplied by <2h)
    # - duplicate of ab1 at 5h and 7h -> newer 5h kept, older 7h dropped
    # - ab2 (4h), ab3 (6h), ab4 (8h) -> budget 5-2=3 -> ab2, ab1(5h), ab3 stay; ab4 goes
    yb1 = coverage_record.kept_name("packages/b", "yb1", now - timedelta(minutes=30))
    dup_young_yb1 = coverage_record.kept_name(
        "packages/b", "yb1", now - timedelta(minutes=45)
    )
    yb2 = coverage_record.kept_name("packages/b", "yb2", now - timedelta(minutes=60))
    dup_yb1 = coverage_record.kept_name("packages/b", "yb1", now - timedelta(hours=3))
    ab2 = coverage_record.kept_name("packages/b", "ab2", now - timedelta(hours=4))
    ab1_new = coverage_record.kept_name("packages/b", "ab1", now - timedelta(hours=5))
    ab3 = coverage_record.kept_name("packages/b", "ab3", now - timedelta(hours=6))
    ab1_old = coverage_record.kept_name("packages/b", "ab1", now - timedelta(hours=7))
    ab4 = coverage_record.kept_name("packages/b", "ab4", now - timedelta(hours=8))

    all_kept = (
        *young_a,
        *aged_a,
        expired_a,
        malformed_a,
        dup_young_yb1,
        yb1,
        yb2,
        dup_yb1,
        ab2,
        ab1_new,
        ab3,
        ab1_old,
        ab4,
    )
    record = coverage_record.Record(
        {}, kept=tuple(coverage_record.Kept(n) for n in all_kept)
    )
    dropped = set(record.expired(now))

    # Unit A expectations
    for name in young_a:
        assert name not in dropped
    assert set(aged_a) <= dropped
    assert expired_a in dropped
    assert malformed_a in dropped

    # Unit B expectations
    assert {yb1, yb2, ab2, ab1_new, ab3}.isdisjoint(dropped)
    assert {dup_young_yb1, dup_yb1, ab1_old, ab4} <= dropped


def test_put_record_enforces_kept_cap_and_prunes_dropped_kept_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """put_record drops over-cap aged kept rows and their orphaned facts blobs."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", RUN.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", LEG)

    work, _pkgs = _init_repo(tmp_path)
    t0 = datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC)

    # Write 7 sequential closures spaced 1 hour apart (t0..t0+6h), so at t0+8h
    # the oldest aged kept rows exceed KEEP_PARTS_CLOSURES (5) and must be pruned.
    for idx in range(7):
        unit = _unit(
            "packages/alpha",
            closure=f"{idx:064x}",
            run=str(2000 + idx),
            lines={f"packages/alpha/src/alpha/f{idx}.py": "1-2"},
        )
        when = t0 + timedelta(hours=idx)
        assert (
            coverage_record.put_record(
                work,
                RUN,
                leg=LEG,
                fresh={"packages/alpha": unit},
                now=when,
            )
            == ""
        )

    # One more write at t0 + 10h: previous current (idx=6) becomes kept at age 0 (<2h),
    # leaving room for 4 aged kept closures from idx=5,4,3,2; idx=0,1 must be gone!
    final_when = t0 + timedelta(hours=10)
    final_unit = _unit(
        "packages/alpha",
        closure=f"{99:064x}",
        run="2099",
        lines={"packages/alpha/src/alpha/final.py": "1-2"},
    )
    assert (
        coverage_record.put_record(
            work,
            RUN,
            leg=LEG,
            fresh={"packages/alpha": final_unit},
            now=final_when,
        )
        == ""
    )

    rec = coverage_record.recorded(work, leg=LEG)
    assert not rec.failed
    kept_closures = {k.closure for k in rec.kept}
    assert len(rec.kept) == 5
    assert kept_closures == {f"{i:064x}" for i in (2, 3, 4, 5, 6)}
    # Facts blobs referenced only by dropped closures 0 and 1 are pruned too.
    files = read_files(state_store(work), coverage_record.record_ref(LEG))
    assert files is not None
    held_fact_files = {name for name in files if name.startswith(coverage_record.FACTS)}
    surviving_units = [rec.units["packages/alpha"]] + [
        u for k in rec.kept if (u := rec.at("packages/alpha", k.closure)) is not None
    ]
    expected_fact_files = {
        coverage_record.facts_file(fact_name)
        for u in surviving_units
        for fact_name in u.named
    }
    assert held_fact_files == expected_fact_files


def test_put_record_preserves_since_on_first_branch_write_from_numbered_like(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First branch write preserves main's `since` on carried unchanged closures."""
    from dataclasses import replace

    from livery.workshop_sdk import RunContext

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITEA_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", RUN.run_id)
    monkeypatch.setenv("WORKSHOP_LEG", LEG)

    work, _pkgs = _init_repo(tmp_path)
    t0 = datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=30)

    c_alpha = "a" * 64
    c_beta = "b" * 64
    alpha_main = _unit(
        "packages/alpha",
        closure=c_alpha,
        run="2000",
        lines={"packages/alpha/src/alpha/f0.py": "1-2"},
    )
    assert (
        coverage_record.put_record(
            work, RUN, leg=LEG, fresh={"packages/alpha": alpha_main}, now=t0
        )
        == ""
    )
    main_rec = coverage_record.recorded(work, leg=LEG)
    assert main_rec.units["packages/alpha"].since == t0.isoformat()

    pr_run = RunContext(
        "gitea",
        "2001",
        "pull_request",
        "refs/pull/1/merge",
        head_ref="feat/demo",
        leg=LEG,
    )
    # Alpha is carried at the same closure (even with empty unit.since, numbered_like
    # supplies main's since); beta is newly measured at c_beta.
    alpha_carried = replace(main_rec.units["packages/alpha"], since="")
    beta_fresh = _unit(
        "packages/beta",
        closure=c_beta,
        run="2001",
        lines={"packages/beta/src/beta/f0.py": "1-2"},
    )
    assert (
        coverage_record.put_record(
            work,
            pr_run,
            leg=LEG,
            base="feat/demo",
            fresh={"packages/alpha": alpha_carried, "packages/beta": beta_fresh},
            numbered_like=main_rec.units,
            now=t1,
        )
        == ""
    )
    branch_rec = coverage_record.recorded(work, leg=LEG, base="feat/demo")
    assert branch_rec.units["packages/alpha"].since == t0.isoformat()
    assert branch_rec.units["packages/beta"].since == t1.isoformat()


def test_closure_id_root_pin_edge_shapes_and_cache_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise absent root pins, glob members, optional/dev deps, and cache cap."""
    work, (alpha, beta, gamma) = _init_repo(tmp_path)
    pkgs = (alpha, beta, gamma)

    # 1. Optional/dev dependency groups in uv.lock, nameless [[package]], list
    # workspace sources, third-party git source, glob members, and empty kept enp.
    (work / "uv.lock").write_text(
        """\
version = 1
requires-python = ">=3.12"

[[package]]
version = "0.0.0"

[[package]]
name = "acme-alpha"
version = "0.1.0"
source = { editable = "packages/alpha" }
dependencies = [{ name = "shared-lib" }]

[package.optional-dependencies]
extra = [{ name = "opt-dep" }, "not-a-mapping"]
bad = "not-a-list"

[package.dev-dependencies]
dev = [{ name = "shared-lib" }, { name = "" }]

[[package]]
name = "acme-alpha"
version = "0.1.0"
source = { editable = "packages/alpha" }

[[package]]
name = "shared-lib"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "opt-dep"
version = "3.0.0"
source = { registry = "https://pypi.org/simple" }
""",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        """\
[project]
name = "acme-root"

[tool.uv.workspace]
members = ["packages/*"]

[tool.uv.sources]
acme-beta = [{ workspace = true }]
ext-pin = { git = "https://example.invalid/ext.git" }

[tool.uv.exclude-newer-package]
acme-beta = false

[dependency-groups]
other = ["pytest"]
""",
        encoding="utf-8",
    )
    _git(work, "commit", "-qam", "edge shapes in pins")
    d1 = coverage_record.closure_id(work, pkgs, alpha)
    assert d1

    # 2. Minimal pyproject.toml with no [tool] or [dependency-groups], then no
    # [tool.uv], then [tool.uv] with no workspace/sources/exclude-newer-package.
    for idx, content in enumerate(
        (
            '[project]\nname = "bare"\n',
            '[project]\nname = "bare"\n[tool.ruff]\nline-length = 88\n',
            '[project]\nname = "bare"\n[tool.uv]\npackage = false\n',
        )
    ):
        (work / "pyproject.toml").write_text(content, encoding="utf-8")
        _git(work, "commit", "-qam", f"minimal pyproject {idx}")
        assert coverage_record.closure_id(work, pkgs, alpha)

    # 3. Repository with uv.lock only (no pyproject.toml), then neither root pin,
    # plus cache eviction when _ROOT_PINS_CACHE reaches _ROOT_PINS_CACHE_MAX.
    monkeypatch.setattr(coverage_record, "_ROOT_PINS_CACHE_MAX", 1)
    coverage_record._ROOT_PINS_CACHE.clear()
    _git(work, "rm", "-qf", "pyproject.toml")
    _git(work, "commit", "-qam", "remove pyproject.toml")
    only_lock = coverage_record.closure_id(work, pkgs, alpha)
    assert only_lock and len(coverage_record._ROOT_PINS_CACHE) == 1

    # Add pyproject.toml back without uv.lock -> triggers cache eviction (max=1).
    _git(work, "rm", "-qf", "uv.lock")
    (work / "pyproject.toml").write_text(
        '[project]\nname = "only-pp"\n', encoding="utf-8"
    )
    _git(work, "add", "pyproject.toml")
    _git(work, "commit", "-qam", "only pyproject.toml")
    only_pp = coverage_record.closure_id(work, pkgs, alpha)
    assert only_pp and only_pp != only_lock
    assert len(coverage_record._ROOT_PINS_CACHE) == 1

    # Remove pyproject.toml too -> neither root pin in HEAD!
    _git(work, "rm", "-qf", "pyproject.toml")
    _git(work, "commit", "-qam", "no root pins")
    no_pins = coverage_record.closure_id(work, pkgs, alpha)
    assert no_pins and no_pins != only_pp


def test_filter_workspace_members_preserves_dotfiles_and_strips_dot_slash() -> None:
    """Member path normalisation keeps leading `.` while stripping leading `./`."""
    closure = frozenset(
        {
            ".coveragerc",
            ".gitignore",
            ".github/workflows/ci.yml",
            "packages/foo",
            "packages/bar",
        }
    )
    kept = coverage_record._filter_workspace_members(
        [
            ".coveragerc",
            "./.coveragerc",
            ".gitignore",
            ".github/workflows/ci.yml",
            "./packages/foo",
            "././packages/bar",
        ],
        closure,
    )
    assert kept == [
        ".coveragerc",
        ".coveragerc",
        ".github/workflows/ci.yml",
        ".gitignore",
        "packages/bar",
        "packages/foo",
    ]
    assert coverage_record._normalize_relpath("/.coveragerc") == ".coveragerc"
    assert coverage_record._normalize_relpath(".\\packages\\foo") == "packages/foo"
    assert coverage_record._normalize_relpath(".") == ""
