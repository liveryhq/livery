"""Tests for ``fm ci.flaky`` and ``fm ci.narrowing`` diagnostics."""

from __future__ import annotations

import hashlib
import json
import platform
import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.git.testing import seeded
from livery.workshop import _ci_tasks, _narrowing_report, _proved, _shard
from livery.workshop._packages import Edge, Package

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _build_bare_and_clone(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    clone = base / "clone"
    _git(base, "clone", "-q", str(bare), str(clone))
    (clone / "workshop.toml").write_text("[workspace]\n", encoding="utf-8")
    _git(clone, "add", "workshop.toml")
    _git(clone, "commit", "-q", "-m", "seed")
    _git(clone, "push", "-q", "-u", "origin", "main")


def _bare_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    seeded(_build_bare_and_clone, tmp_path)
    bare = tmp_path / "origin.git"
    clone = tmp_path / "clone"
    return bare, clone


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _platform(os_name: str = "ubuntu-latest") -> _proved.Platform:
    return _proved.Platform(
        os=os_name, image="ubuntu24:20261201.1", python=platform.python_version()
    )


def _write_pkg(
    root: Path,
    rel: str,
    name: str,
    *,
    depends: tuple[str, ...] = (),
) -> None:
    pkg_dir = root / rel
    pkg_dir.mkdir(parents=True, exist_ok=True)
    lines = [f'name = "{name}"']
    for dep in depends:
        lines.append("")
        lines.append("[[depends]]")
        lines.append(f'path = "{dep}"')
        lines.append('kind = "runtime"')
        lines.append('floor = "0.1.0"')
    (pkg_dir / "workshop.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- fm ci.flaky --------------------------------------------------------------


def test_ci_flaky_reports_active_flake_and_clears_after_edit(tmp_path: Path) -> None:
    """Active item flake clears after edit while staying visible under ``--all``."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    test_file = clone / "packages/alpha/tests/test_alpha.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_one(): assert True\n", encoding="utf-8")

    rel = "packages/alpha/tests/test_alpha.py"
    rs = _proved.ItemReadSet(files={rel: _sha(test_file)})
    fp = rs.fingerprint()
    leg = "check-ubuntu-latest-3-14"

    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=_platform(),
                    run="101",
                    branch="main",
                    when="2026-12-08T10:00:00+00:00",
                    read_set=rs,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=_platform(),
                    run="102",
                    branch="main",
                    when="2026-12-08T11:00:00+00:00",
                    read_set=rs,
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )

    lines = _ci_tasks.flaky_flow(clone, store=store)
    text = "\n".join(lines)
    assert "1 active flaky test(s)" in text
    assert f"test.pytest@{rel}" in text
    assert f"[{leg}]" in text
    assert "green=1 red=1" in text
    assert "active" in text

    # Editing the test file invalidates its read-set -> automatically cleared.
    test_file.write_text("def test_one(): assert 1 == 1\n", encoding="utf-8")
    cleared = "\n".join(_ci_tasks.flaky_flow(clone, store=store))
    assert "no active flaky tests" in cleared
    assert "1 resolved" in cleared

    # --all still surfaces the historical flake marked resolved.
    all_lines = "\n".join(_ci_tasks.flaky_flow(clone, include_all=True, store=store))
    assert f"test.pytest@{rel}" in all_lines
    assert "resolved" in all_lines
    assert rel in all_lines


def test_ci_flaky_filters_to_active_checkout_and_clears_when_fingerprint_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fm ci.flaky`` shows only active flakes matching disk and clears on edit."""
    from livery.workshop import _steps
    from livery.workshop._packages import discover_packages
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import PACKAGE, StepRecord, register_step

    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    _write_pkg(clone, "packages/delta", "delta")
    src_file = clone / "packages/delta/src/delta.py"
    src_file.parent.mkdir(parents=True)
    src_file.write_text("X = 1\n", encoding="utf-8")
    test_file = clone / "packages/delta/tests/test_delta.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_d() -> None: assert True\n", encoding="utf-8")

    # Register a unit-level step so both item- and unit-level clearing are verified.
    monkeypatch.setattr(_steps, "_STEPS", dict(_steps._STEPS))
    unit_step = StepRecord(
        "flaky-check",
        "lint",
        lambda _ctx: None,
        scope=PACKAGE,
        extensions=("python",),
    )
    register_step(unit_step)

    packages = discover_packages(clone)
    ctx = PhaseContext(root=clone, packages=packages)
    unit_fp = _proved.step_fingerprint(unit_step, ctx, "packages/delta")
    item_rel = "packages/delta/tests/test_delta.py"
    item_rs = _proved.ItemReadSet(
        files={
            "packages/delta/src/delta.py": _sha(src_file),
            item_rel: _sha(test_file),
        }
    )
    item_fp = item_rs.fingerprint()
    leg = "check-ubuntu-latest-3-14"

    # Cross-branch flake: green on main, red on a feature branch at same fingerprints.
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item_rel,
                    verdict=_proved.GREEN,
                    fingerprint=item_fp,
                    platform=_platform(),
                    run="501",
                    branch="main",
                    when="2026-12-08T10:00:00+00:00",
                    read_set=item_rs,
                ),
                _proved.Observation(
                    step=unit_step.name,
                    target="packages/delta",
                    verdict=_proved.GREEN,
                    fingerprint=unit_fp,
                    platform=_platform(),
                    run="501",
                    branch="main",
                    when="2026-12-08T10:00:00+00:00",
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item_rel,
                    verdict=_proved.RED,
                    fingerprint=item_fp,
                    platform=_platform(),
                    run="502",
                    branch="feat/delta",
                    when="2026-12-08T11:00:00+00:00",
                    read_set=item_rs,
                ),
                _proved.Observation(
                    step=unit_step.name,
                    target="packages/delta",
                    verdict=_proved.RED,
                    fingerprint=unit_fp,
                    platform=_platform(),
                    run="502",
                    branch="feat/delta",
                    when="2026-12-08T11:00:00+00:00",
                ),
            ],
            base="feat-delta",
            leg=leg,
            store=store,
        )
        == ""
    )

    # Both flakes are active on the current checkout.
    active_json = json.loads(
        "\n".join(_ci_tasks.flaky_flow(clone, as_json=True, store=store))
    )
    assert {rec["unit"] for rec in active_json} == {
        f"test.pytest@{item_rel}",
        f"{unit_step.name}@packages/delta",
    }
    assert all(rec["active"] is True for rec in active_json)

    # Editing delta.py changes both item read-set and unit fingerprint -> both clear!
    src_file.write_text("X = 2\n", encoding="utf-8")
    after_default = "\n".join(_ci_tasks.flaky_flow(clone, store=store))
    assert "no active flaky tests" in after_default
    assert "2 resolved" in after_default

    after_json = json.loads(
        "\n".join(_ci_tasks.flaky_flow(clone, as_json=True, store=store))
    )
    assert after_json == []

    # --all retains both historical flakes marked resolved.
    all_json = json.loads(
        "\n".join(
            _ci_tasks.flaky_flow(clone, include_all=True, as_json=True, store=store)
        )
    )
    assert len(all_json) == 2
    assert all(
        rec["status"] == "resolved" and rec["active"] is False for rec in all_json
    )


def test_ci_flaky_aggregates_across_refs_and_prefers_item_precision(
    tmp_path: Path,
) -> None:
    """Cross-ref green+red is flaky and item rows suppress enclosing package rows."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    _write_pkg(clone, "packages/beta", "beta")
    test_file = clone / "packages/beta/tests/test_beta.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_b(): pass\n", encoding="utf-8")

    rel = "packages/beta/tests/test_beta.py"
    rs = _proved.ItemReadSet(files={rel: _sha(test_file)})
    fp = rs.fingerprint()
    leg = "check-ubuntu-latest-3-14"
    pkg_fp = "b" * 64

    # Green on main (both item and enclosing package).
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=_platform(),
                    run="201",
                    branch="main",
                    when="2026-12-08T08:00:00+00:00",
                    read_set=rs,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target="packages/beta",
                    verdict=_proved.GREEN,
                    fingerprint=pkg_fp,
                    platform=_platform(),
                    run="201",
                    branch="main",
                    when="2026-12-08T08:00:00+00:00",
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )
    # Red on a feature branch at the exact same fingerprints.
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=_platform(),
                    run="202",
                    branch="feat/something",
                    when="2026-12-08T09:00:00+00:00",
                    read_set=rs,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target="packages/beta",
                    verdict=_proved.RED,
                    fingerprint=pkg_fp,
                    platform=_platform(),
                    run="202",
                    branch="feat/something",
                    when="2026-12-08T09:00:00+00:00",
                ),
            ],
            base="feat-something",
            leg=leg,
            store=store,
        )
        == ""
    )

    payload = json.loads(
        "\n".join(_ci_tasks.flaky_flow(clone, as_json=True, store=store))
    )
    assert len(payload) == 1
    rec = payload[0]
    assert rec["unit"] == f"test.pytest@{rel}"
    assert rec["green"] == 1
    assert rec["red"] == 1
    assert rec["active"] is True
    assert rec["status"] == "active"
    assert sorted(rec["bases"]) == ["feat-something", "main"]


def test_ci_flaky_leg_filter_and_clean_state(tmp_path: Path) -> None:
    """``--leg`` filters strictly to the requested leg; clean store reports clean."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)

    clean = "\n".join(_ci_tasks.flaky_flow(clone, store=store))
    assert "no active flaky tests" in clean

    test_file = clone / "packages/gamma/tests/test_gamma.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("x = 1\n", encoding="utf-8")
    rel = "packages/gamma/tests/test_gamma.py"
    rs = _proved.ItemReadSet(files={rel: _sha(test_file)})
    fp = rs.fingerprint()

    for leg_name in ("check-ubuntu-latest-3-14", "check-macos-latest-3-14"):
        assert (
            _proved.write_observations(
                clone,
                [
                    _proved.Observation(
                        step="test.pytest",
                        target=rel,
                        verdict=_proved.GREEN,
                        fingerprint=fp,
                        platform=_platform(),
                        run=f"g-{leg_name}",
                        when="2026-12-08T10:00:00+00:00",
                        read_set=rs,
                    ),
                    _proved.Observation(
                        step="test.pytest",
                        target=rel,
                        verdict=_proved.RED,
                        fingerprint=fp,
                        platform=_platform(),
                        run=f"r-{leg_name}",
                        when="2026-12-08T11:00:00+00:00",
                        read_set=rs,
                    ),
                ],
                base=_proved.MAIN,
                leg=leg_name,
                store=store,
            )
            == ""
        )

    mac_only = json.loads(
        "\n".join(
            _ci_tasks.flaky_flow(
                clone, leg="check-macos-latest-3.14", as_json=True, store=store
            )
        )
    )
    assert len(mac_only) == 1
    assert mac_only[0]["leg"] == "check-macos-latest-3-14"

    win_only = "\n".join(
        _ci_tasks.flaky_flow(clone, leg="check-windows-latest-3-14", store=store)
    )
    assert "no active flaky tests" in win_only

    # Local desk proved-local rows stay out of default CI ci.flaky, but appear
    # when explicitly requested with --leg=local.
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=_platform(),
                    run="loc-1",
                    when="2026-12-08T12:00:00+00:00",
                    read_set=rs,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=_platform(),
                    run="loc-2",
                    when="2026-12-08T12:05:00+00:00",
                    read_set=rs,
                ),
            ],
            local=True,
            store=store,
        )
        == ""
    )
    local_only = json.loads(
        "\n".join(_ci_tasks.flaky_flow(clone, leg="local", as_json=True, store=store))
    )
    assert len(local_only) == 1
    assert local_only[0]["leg"] == "local"
    default_legs = {
        rec["leg"]
        for rec in json.loads(
            "\n".join(_ci_tasks.flaky_flow(clone, as_json=True, store=store))
        )
    }
    assert "local" not in default_legs


def test_ci_flaky_unit_level_row_and_offline_mirror_fallback(tmp_path: Path) -> None:
    """Unit-level flaky rows track HEAD/fingerprint and fall back to offline mirror."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    head = _git(clone, "rev-parse", "HEAD")
    leg = "check-ubuntu-latest-3-14"

    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="custom.step",
                    target=".",
                    verdict=_proved.GREEN,
                    fingerprint="c" * 64,
                    platform=_platform(),
                    run="401",
                    sha=head,
                    branch="main",
                    when="2026-12-08T10:00:00+00:00",
                ),
                _proved.Observation(
                    step="custom.step",
                    target=".",
                    verdict=_proved.RED,
                    fingerprint="c" * 64,
                    platform=_platform(),
                    run="402",
                    sha=head,
                    branch="main",
                    when="2026-12-08T11:00:00+00:00",
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )
    # Mirror proved/main/ locally, then point origin at a missing repo.
    fetched = git.fetch_store(store, series=(), prefixes=(_proved.MAIN_PREFIX,))
    assert fetched.why == ""
    _git(clone, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    offline = json.loads(
        "\n".join(_ci_tasks.flaky_flow(clone, as_json=True, store=store))
    )
    assert len(offline) == 1
    assert offline[0]["unit"] == "custom.step@."
    assert offline[0]["active"] is True

    # Moving HEAD resolves the unit-level flake when its step is unregistered.
    (clone / "note.txt").write_text("hi\n", encoding="utf-8")
    _git(clone, "add", "note.txt")
    _git(clone, "commit", "-q", "-m", "move head")
    after_move = "\n".join(_ci_tasks.flaky_flow(clone, store=store))
    assert "no active flaky tests" in after_move
    all_after = json.loads(
        "\n".join(
            _ci_tasks.flaky_flow(clone, include_all=True, as_json=True, store=store)
        )
    )
    assert len(all_after) == 1
    assert all_after[0]["status"] == "resolved"


# --- fm ci.narrowing ----------------------------------------------------------


def test_narrowing_analysis_blast_radius_undeclared_and_widest() -> None:
    """Blast-radius ranking, [dir] tags, closure, --undeclared, and widest tests."""
    # Dependency chain: app -> mid -> core; unrelated is outside app's closure.
    root = Path("/tmp/ws")
    core = Package(
        directory=root / "packages/core", path="packages/core", name="core", depends=()
    )
    mid = Package(
        directory=root / "packages/mid",
        path="packages/mid",
        name="mid",
        depends=(Edge(path="packages/core", kind="runtime", floor="0.1.0"),),
    )
    app = Package(
        directory=root / "packages/app",
        path="packages/app",
        name="app",
        depends=(Edge(path="packages/mid", kind="runtime", floor="0.1.0"),),
    )
    unrelated = Package(
        directory=root / "packages/unrelated",
        path="packages/unrelated",
        name="unrelated",
        depends=(),
    )
    packages = (core, mid, app, unrelated)

    items = (
        _narrowing_report.RecordedItem(
            item="packages/app/tests/test_app.py",
            unit="test.pytest@packages/app/tests/test_app.py",
            step="test.pytest",
            owner="packages/app",
            duration=12.0,
            read_set=_proved.ItemReadSet(
                files={
                    ".coveragerc": "hc",  # dotfile root pin (keeps leading dot)
                    "conftest.py": "h0",  # root pin (in-closure)
                    "packages/app/src/app.py": "h1",  # own package (in-closure)
                    "packages/core/src/core.py": "h2",  # transitive dep (in-closure)
                    "packages/unrelated/src/secret.py": "h3",  # UNDECLARED
                },
                dirs={
                    ".": "d0",  # UNDECLARED root dir listing
                    "packages/app/tests": "d1",  # own package dir (in-closure)
                },
            ),
        ),
        _narrowing_report.RecordedItem(
            item="packages/mid/tests/test_mid.py",
            unit="test.pytest@packages/mid/tests/test_mid.py",
            step="test.pytest",
            owner="packages/mid",
            duration=4.0,
            read_set=_proved.ItemReadSet(
                files={
                    "conftest.py": "h0",
                    "packages/mid/src/mid.py": "h4",
                    "packages/unrelated/src/secret.py": "h3",  # UNDECLARED
                },
                dirs={
                    ".": "d0",  # UNDECLARED
                },
            ),
        ),
        _narrowing_report.RecordedItem(
            item="packages/core/tests/test_core.py",
            unit="test.pytest@packages/core/tests/test_core.py",
            step="test.pytest",
            owner="packages/core",
            duration=2.0,
            read_set=_proved.ItemReadSet(
                files={
                    "conftest.py": "h0",
                    "packages/core/src/core.py": "h2",
                },
                dirs={},
            ),
        ),
    )

    full = _narrowing_report.analyze_narrowing(
        items,
        packages,
        leg="check-ubuntu-latest-3-14",
        top=10,
        undeclared_only=False,
        durations_available=True,
    )
    assert full.summary.items == 3
    assert full.summary.total_seconds == 18.0
    assert full.summary.max_files == 5
    assert full.summary.median_files == 3.0
    assert full.summary.undeclared_reads == 4  # app:(secret, .), mid:(secret, .)

    # Top blast radius includes conftest.py, [dir] ., .coveragerc (dot preserved),
    # and packages/unrelated/src/secret.py (undeclared across 2 pkgs).
    by_key = {(e.kind, e.path): e for e in full.blast_radius}
    assert by_key[("file", ".coveragerc")].items_hit == 1
    assert by_key[("file", ".coveragerc")].undeclared_packages_hit == 0
    assert by_key[("file", "conftest.py")].items_hit == 3
    assert by_key[("file", "conftest.py")].undeclared_packages_hit == 0
    assert by_key[("dir", ".")].items_hit == 2
    assert by_key[("dir", ".")].undeclared_packages_hit == 2
    assert by_key[("file", "packages/core/src/core.py")].undeclared_packages_hit == 0
    assert (
        by_key[("file", "packages/unrelated/src/secret.py")].undeclared_packages_hit
        == 2
    )

    # Widest test: test_app.py has 2 undeclared reads & 4 files & 12.0s -> ranks first.
    assert full.widest_tests[0].item == "packages/app/tests/test_app.py"
    assert full.widest_tests[0].undeclared_reads == 2
    assert full.widest_tests[0].undeclared_packages_touched == 1

    rendered = "\n".join(_narrowing_report.render_narrowing_report(full))
    assert "[dir] ." in rendered
    assert "[undeclared: 2 pkgs]" in rendered

    # --undeclared omits in-closure files like conftest.py and core.py.
    undecl = _narrowing_report.analyze_narrowing(
        items,
        packages,
        leg="check-ubuntu-latest-3-14",
        top=10,
        undeclared_only=True,
        durations_available=True,
    )
    undecl_paths = {(e.kind, e.path) for e in undecl.blast_radius}
    assert ("file", "conftest.py") not in undecl_paths
    assert ("file", "packages/core/src/core.py") not in undecl_paths
    assert ("dir", ".") in undecl_paths
    assert ("file", "packages/unrelated/src/secret.py") in undecl_paths
    # test_core.py has 0 undeclared reads so it is excluded from --undeclared widest.
    assert [w.item for w in undecl.widest_tests] == [
        "packages/app/tests/test_app.py",
        "packages/mid/tests/test_mid.py",
    ]


def test_narrowing_flow_end_to_end_with_durations_diff_and_json(tmp_path: Path) -> None:
    """End-to-end ``narrowing_flow`` reads proved+durations, --diff, and --json."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)

    _write_pkg(clone, "packages/core", "core")
    _write_pkg(clone, "packages/app", "app", depends=("packages/core",))
    core_src = clone / "packages/core/src/core.py"
    core_src.parent.mkdir(parents=True)
    core_src.write_text("VALUE = 1\n", encoding="utf-8")
    app_test = clone / "packages/app/tests/test_app.py"
    app_test.parent.mkdir(parents=True)
    app_test.write_text("def test_app(): pass\n", encoding="utf-8")
    core_test = clone / "packages/core/tests/test_core.py"
    core_test.parent.mkdir(parents=True)
    core_test.write_text("def test_core(): pass\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "packages")
    _git(clone, "push", "-q", "origin", "main")

    # Empty proved store reports a graceful message.
    empty_lines, empty_why = _narrowing_report.narrowing_flow(clone, store=store)
    assert empty_why == ""
    assert "no proved item rows recorded" in "\n".join(empty_lines)

    # Seed proved/main on two legs so default leg selection picks ubuntu check leg.
    rs_app = _proved.ItemReadSet(
        files={
            "packages/app/tests/test_app.py": _sha(app_test),
            "packages/core/src/core.py": _sha(core_src),
        },
        absent=("packages/app/extra.toml",),
        dirs={
            "packages/core/src": _proved.dir_listing_digest(clone, "packages/core/src")
        },
    )
    rs_core = _proved.ItemReadSet(
        files={
            "packages/core/tests/test_core.py": _sha(core_test),
            "packages/core/src/core.py": _sha(core_src),
        },
        dirs={".": _proved.dir_listing_digest(clone, ".")},
    )
    ubuntu_leg = "check-ubuntu-latest-3-14"
    mac_leg = "check-macos-latest-3-14"
    for leg_name in (mac_leg, ubuntu_leg):
        assert (
            _proved.write_observations(
                clone,
                [
                    _proved.Observation(
                        step="test.pytest",
                        target="packages/app/tests/test_app.py",
                        verdict=_proved.GREEN,
                        fingerprint=rs_app.fingerprint(),
                        platform=_platform(),
                        run="301",
                        branch="main",
                        when="2026-12-08T12:00:00+00:00",
                        read_set=rs_app,
                    ),
                    _proved.Observation(
                        step="test.pytest",
                        target="packages/core/tests/test_core.py",
                        verdict=_proved.GREEN,
                        fingerprint=rs_core.fingerprint(),
                        platform=_platform(),
                        run="301",
                        branch="main",
                        when="2026-12-08T12:00:00+00:00",
                        read_set=rs_core,
                    ),
                ],
                base=_proved.MAIN,
                leg=leg_name,
                store=store,
            )
            == ""
        )

    # Write durations for the ubuntu leg.
    assert (
        _shard.DURATIONS.series(ubuntu_leg).put(
            store,
            {
                "run-301.json": {
                    "run": "301",
                    "head": 1.0,
                    "items": {
                        "packages/app/tests/test_app.py": 7.5,
                        "packages/core/tests/test_core.py": 2.5,
                    },
                }
            },
            message="durations seed",
        )
        == ""
    )

    json_lines, why = _narrowing_report.narrowing_flow(clone, as_json=True, store=store)
    assert why == ""
    data = json.loads("\n".join(json_lines))
    assert data["summary"]["leg"] == ubuntu_leg
    assert data["summary"]["items"] == 2
    assert data["summary"]["durations_available"] is True
    assert data["summary"]["total_seconds"] == 10.0

    # Branch diff: modify packages/core/src/core.py in place (should NOT trigger
    # [dir] . or [dir] packages/core/src) and create absent packages/app/extra.toml.
    _git(clone, "checkout", "-q", "-b", "feat/check-diff")
    core_src.write_text("VALUE = 2\n", encoding="utf-8")
    (clone / "packages/app/extra.toml").write_text("k = 1\n", encoding="utf-8")
    (clone / "packages/core/src/new_helper.py").write_text("x = 1\n", encoding="utf-8")

    diff_lines, diff_why = _narrowing_report.narrowing_flow(
        clone, diff=True, base="main", as_json=True, store=store
    )
    assert diff_why == ""
    diff_data = json.loads("\n".join(diff_lines))
    assert diff_data["selected_items"] == 2
    assert diff_data["selected_seconds"] == 10.0
    by_item = {row["item"]: row["triggers"] for row in diff_data["selected"]}
    assert "packages/core/src/core.py" in by_item["packages/app/tests/test_app.py"]
    assert "absent:packages/app/extra.toml" in by_item["packages/app/tests/test_app.py"]
    assert any(
        t.startswith("[dir] packages/core/src")
        for t in by_item["packages/app/tests/test_app.py"]
    )
    # test_core.py listed ".", which was not structurally changed by package edits.
    assert by_item["packages/core/tests/test_core.py"] == ["packages/core/src/core.py"]

    # Human-readable diff renders cleanly too.
    human_diff, human_why = _narrowing_report.narrowing_flow(
        clone, diff=True, base="main", store=store
    )
    assert human_why == ""
    human_text = "\n".join(human_diff)
    assert "selected: 2/2 item(s) (100.0%), 10.0/10.0s (100.0%)" in human_text
    assert "packages/app/tests/test_app.py" in human_text

    # Unknown leg and negative --top return clear error reasons.
    _, bad_leg_why = _narrowing_report.narrowing_flow(
        clone, leg="check-nope-3-14", store=store
    )
    assert "no proved rows for leg" in bad_leg_why
    _, bad_top_why = _narrowing_report.narrowing_flow(clone, top=-1, store=store)
    assert "non-negative" in bad_top_why

    # Offline mirror fallback reads proved/main/<leg> cleanly without origin.
    fetched = git.fetch_store(store, series=(), prefixes=(_proved.MAIN_PREFIX,))
    assert fetched.why == ""
    _git(clone, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    offline_lines, offline_why = _narrowing_report.narrowing_flow(
        clone, as_json=True, store=store
    )
    assert offline_why == ""
    offline_data = json.loads("\n".join(offline_lines))
    assert offline_data["summary"]["leg"] == ubuntu_leg
    assert offline_data["summary"]["items"] == 2
    assert offline_data["summary"]["durations_available"] is False


def test_narrowing_explain_diff_edge_cases() -> None:
    """Unrecorded read-sets, empty diffs, and truncation render cleanly."""
    items = (
        _narrowing_report.RecordedItem(
            item="packages/a/tests/test_unrec.py",
            unit="test.pytest@packages/a/tests/test_unrec.py",
            step="test.pytest",
            owner="packages/a",
            duration=3.0,
            read_set=_proved.ItemReadSet(files={}, unrecorded=True),
        ),
        _narrowing_report.RecordedItem(
            item="packages/a/tests/test_many.py",
            unit="test.pytest@packages/a/tests/test_many.py",
            step="test.pytest",
            owner="packages/a",
            duration=5.0,
            read_set=_proved.ItemReadSet(
                files={f"f{i}.py": f"h{i}" for i in range(6)},
            ),
        ),
    )
    empty = _narrowing_report.explain_diff(
        items,
        leg="check-ubuntu-latest-3-14",
        base="main",
        changed_paths=(),
        changed_dirs={},
    )
    assert "no changed paths vs base" in "\n".join(
        _narrowing_report.render_diff_report(empty)
    )

    many = _narrowing_report.explain_diff(
        items,
        leg="check-ubuntu-latest-3-14",
        base="main",
        changed_paths=[f"f{i}.py" for i in range(6)],
        changed_dirs={},
    )
    rendered = "\n".join(_narrowing_report.render_diff_report(many, top=1))
    assert "+2 more" in rendered
    assert "... and 1 more item(s)" in rendered
    assert any(
        s.item == "packages/a/tests/test_unrec.py" and s.triggers == ("unrecorded",)
        for s in many.selected
    )


def test_narrowing_prefers_head_matching_entry_over_newer_stale_entry(
    tmp_path: Path,
) -> None:
    """``ci.narrowing`` prefers a HEAD-matching read-set over a newer stale entry."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)

    _write_pkg(clone, "packages/alpha", "alpha")
    _write_pkg(clone, "packages/other", "other")
    alpha_test = clone / "packages/alpha/tests/test_alpha.py"
    alpha_test.parent.mkdir(parents=True)
    alpha_test.write_text("def test_narrowed(): assert True\n", encoding="utf-8")
    other_src = clone / "packages/other/src/other.py"
    other_src.parent.mkdir(parents=True)
    other_src.write_text("X = 1\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "packages")
    _git(clone, "push", "-q", "origin", "main")

    rel = "packages/alpha/tests/test_alpha.py"
    # Older timestamp, narrowed read-set matching HEAD on disk (1 in-closure dir).
    rs_head_match = _proved.ItemReadSet(
        files={rel: _sha(alpha_test)},
        dirs={
            "packages/alpha/tests": _proved.dir_listing_digest(
                clone, "packages/alpha/tests"
            )
        },
    )
    # Newer timestamp, stale pre-change read-set (stale file digest + extra dirs).
    rs_stale_newer = _proved.ItemReadSet(
        files={rel: "0" * 64, "packages/other/src/other.py": _sha(other_src)},
        dirs={
            ".": _proved.dir_listing_digest(clone, "."),
            "packages/alpha/tests": _proved.dir_listing_digest(
                clone, "packages/alpha/tests"
            ),
            "packages/other/src": _proved.dir_listing_digest(
                clone, "packages/other/src"
            ),
        },
    )
    leg = "check-ubuntu-latest-3-14"
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=rs_head_match.fingerprint(),
                    platform=_platform(),
                    run="401",
                    branch="main",
                    when="2026-12-09T23:41:08+00:00",
                    read_set=rs_head_match,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=rs_stale_newer.fingerprint(),
                    platform=_platform(),
                    run="402",
                    branch="main",
                    when="2026-12-09T23:41:25+00:00",
                    read_set=rs_stale_newer,
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )

    json_lines, why = _narrowing_report.narrowing_flow(clone, as_json=True, store=store)
    assert why == ""
    data = json.loads("\n".join(json_lines))
    assert data["summary"]["items"] == 1
    assert data["summary"]["undeclared_reads"] == 0
    assert len(data["widest_tests"]) == 1
    widest = data["widest_tests"][0]
    assert widest["item"] == rel
    assert widest["files_read"] == 1
    assert widest["dirs_read"] == 1
    assert widest["undeclared_reads"] == 0

    # Among two HEAD-matching entries, the newer matching entry wins.
    rs_head_match_newer = _proved.ItemReadSet(
        files={rel: _sha(alpha_test)},
        dirs={},
    )
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=rs_head_match_newer.fingerprint(),
                    platform=_platform(),
                    run="403",
                    branch="main",
                    when="2026-12-09T23:41:15+00:00",
                    read_set=rs_head_match_newer,
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )
    json_lines_2, why_2 = _narrowing_report.narrowing_flow(
        clone, as_json=True, store=store
    )
    assert why_2 == ""
    data_2 = json.loads("\n".join(json_lines_2))
    assert data_2["widest_tests"][0]["dirs_read"] == 0

    # Cross-row merging for the same normalized item path also prefers HEAD match.
    stale_fp = rs_stale_newer.fingerprint()
    match_fp = rs_head_match.fingerprint()
    row_stale = _proved.UnitRow(
        unit=f"test.pytest@{rel}",
        step="test.pytest",
        target=rel,
        platform=_platform(),
        entries=(
            _proved.ReadSetEntry(
                fingerprint=stale_fp,
                verdict=_proved.GREEN,
                counts={_proved.GREEN: 1},
                when="2026-12-09T23:41:25+00:00",
                read_set=stale_fp,
            ),
        ),
    )
    row_match = _proved.UnitRow(
        unit=f"test.pytest@./{rel}",
        step="test.pytest",
        target=f"./{rel}",
        platform=_platform(),
        entries=(
            _proved.ReadSetEntry(
                fingerprint=match_fp,
                verdict=_proved.GREEN,
                counts={_proved.GREEN: 1},
                when="2026-12-09T23:41:08+00:00",
                read_set=match_fp,
            ),
        ),
    )
    synthetic = git.Rows(
        rows=(
            git.Row(name="a.json", data=row_stale.to_dict()),
            git.Row(name="b.json", data=row_match.to_dict()),
        ),
        blob_bytes={
            _proved.read_set_blob_name(stale_fp): json.dumps(
                rs_stale_newer.to_dict()
            ).encode(),
            _proved.read_set_blob_name(match_fp): json.dumps(
                rs_head_match.to_dict()
            ).encode(),
        },
    )
    extracted = _narrowing_report._extract_recorded_items(
        synthetic, packages=(), durations={}, root=clone
    )
    assert len(extracted) == 1
    assert extracted[0].read_set == rs_head_match


def test_narrowing_falls_back_to_newest_green_when_none_match_or_root_none(
    tmp_path: Path,
) -> None:
    """When no entry matches ``root`` (or ``root=None``), newest green entry wins."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)

    _write_pkg(clone, "packages/alpha", "alpha")
    alpha_test = clone / "packages/alpha/tests/test_alpha.py"
    alpha_test.parent.mkdir(parents=True)
    alpha_test.write_text("def test_v1(): assert True\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "packages")
    _git(clone, "push", "-q", "origin", "main")

    rel = "packages/alpha/tests/test_alpha.py"
    rs_older = _proved.ItemReadSet(
        files={rel: _sha(alpha_test)},
        dirs={
            "packages/alpha/tests": _proved.dir_listing_digest(
                clone, "packages/alpha/tests"
            )
        },
    )
    rs_newer = _proved.ItemReadSet(
        files={rel: "1" * 64},
        dirs={
            ".": _proved.dir_listing_digest(clone, "."),
            "packages/alpha/tests": _proved.dir_listing_digest(
                clone, "packages/alpha/tests"
            ),
        },
    )
    older_fp = rs_older.fingerprint()
    newer_fp = rs_newer.fingerprint()

    row = _proved.UnitRow(
        unit=f"test.pytest@{rel}",
        step="test.pytest",
        target=rel,
        platform=_platform(),
        entries=(
            _proved.ReadSetEntry(
                fingerprint=older_fp,
                verdict=_proved.GREEN,
                counts={_proved.GREEN: 1},
                when="2026-12-09T23:41:08+00:00",
                read_set=older_fp,
            ),
            _proved.ReadSetEntry(
                fingerprint=newer_fp,
                verdict=_proved.GREEN,
                counts={_proved.GREEN: 1},
                when="2026-12-09T23:41:25+00:00",
                read_set=newer_fp,
            ),
        ),
    )
    found = git.Rows(
        rows=(git.Row(name="unit.json", data=row.to_dict()),),
        blob_bytes={
            _proved.read_set_blob_name(older_fp): json.dumps(
                rs_older.to_dict()
            ).encode(),
            _proved.read_set_blob_name(newer_fp): json.dumps(
                rs_newer.to_dict()
            ).encode(),
        },
    )

    # Without root (backwards-compatible default), newest green entry wins even
    # though rs_older matches files on disk.
    without_root = _narrowing_report._extract_recorded_items(
        found, packages=(), durations={}
    )
    assert len(without_root) == 1
    assert without_root[0].read_set == rs_newer

    # With root, once the file is edited locally so neither entry matches disk,
    # selection falls back cleanly to the newest green entry.
    alpha_test.write_text("def test_v2_dirty(): assert True\n", encoding="utf-8")
    leg = "check-ubuntu-latest-3-14"
    assert (
        _proved.write_observations(
            clone,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=older_fp,
                    platform=_platform(),
                    run="501",
                    branch="main",
                    when="2026-12-09T23:41:08+00:00",
                    read_set=rs_older,
                ),
                _proved.Observation(
                    step="test.pytest",
                    target=rel,
                    verdict=_proved.GREEN,
                    fingerprint=newer_fp,
                    platform=_platform(),
                    run="502",
                    branch="main",
                    when="2026-12-09T23:41:25+00:00",
                    read_set=rs_newer,
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=store,
        )
        == ""
    )
    json_lines, why = _narrowing_report.narrowing_flow(clone, as_json=True, store=store)
    assert why == ""
    data = json.loads("\n".join(json_lines))
    assert len(data["widest_tests"]) == 1
    assert data["widest_tests"][0]["dirs_read"] == 2


def test_narrowing_skips_deleted_items_when_root_is_provided(tmp_path: Path) -> None:
    """Recorded rows for deleted or moved test files are omitted against *root*."""
    live_test = tmp_path / "packages" / "alpha" / "tests" / "test_live.py"
    live_test.parent.mkdir(parents=True)
    live_test.write_text("def test_ok(): assert True\n", encoding="utf-8")

    live_rel = "packages/alpha/tests/test_live.py"
    gone_rel = "packages/alpha/tests/test_deleted.py"
    rs_live = _proved.ItemReadSet(files={live_rel: _sha(live_test)})
    rs_gone = _proved.ItemReadSet(files={gone_rel: "0" * 64})
    live_fp = rs_live.fingerprint()
    gone_fp = rs_gone.fingerprint()

    def _row(rel: str, fp: str) -> dict[str, object]:
        return _proved.UnitRow(
            unit=f"test.pytest@{rel}",
            step="test.pytest",
            target=rel,
            platform=_platform(),
            entries=(
                _proved.ReadSetEntry(
                    fingerprint=fp,
                    verdict=_proved.GREEN,
                    counts={_proved.GREEN: 1},
                    when="2026-12-10T00:00:00+00:00",
                    read_set=fp,
                ),
            ),
        ).to_dict()

    found = git.Rows(
        rows=(
            git.Row(name="live.json", data=_row(live_rel, live_fp)),
            git.Row(name="gone.json", data=_row(gone_rel, gone_fp)),
        ),
        blob_bytes={
            _proved.read_set_blob_name(live_fp): json.dumps(rs_live.to_dict()).encode(),
            _proved.read_set_blob_name(gone_fp): json.dumps(rs_gone.to_dict()).encode(),
        },
    )

    with_root = _narrowing_report._extract_recorded_items(
        found, packages=(), durations={}, root=tmp_path
    )
    assert [item.item for item in with_root] == [live_rel]

    without_root = _narrowing_report._extract_recorded_items(
        found, packages=(), durations={}, root=None
    )
    assert sorted(item.item for item in without_root) == sorted([live_rel, gone_rel])


def test_narrowing_reports_split_candidates_for_ubuntu_and_windows_thresholds(
    tmp_path: Path,
) -> None:
    """ci.narrowing flags multi-test files >15s Ubuntu / >30s Windows."""
    # Direct threshold + AST fallback test on disk.
    multi = tmp_path / "packages" / "alpha" / "tests" / "test_slow_multi.py"
    solo = tmp_path / "packages" / "alpha" / "tests" / "test_slow_solo.py"
    under = tmp_path / "packages" / "alpha" / "tests" / "test_under.py"
    multi.parent.mkdir(parents=True)
    multi.write_text(
        "def test_one(): pass\ndef test_two(): pass\nasync def test_three(): pass\n",
        encoding="utf-8",
    )
    solo.write_text("def test_only(): pass\n", encoding="utf-8")
    under.write_text("def test_a(): pass\ndef test_b(): pass\n", encoding="utf-8")

    durations = {
        "packages/alpha/tests/test_slow_multi.py": 20.0,
        "packages/alpha/tests/test_slow_solo.py": 45.0,
        "packages/alpha/tests/test_under.py": 15.0,
    }
    ubuntu = _narrowing_report.find_split_candidates(
        durations, leg="check-ubuntu-latest-3.14", root=tmp_path
    )
    assert [(c.item, c.tests, c.threshold) for c in ubuntu] == [
        ("packages/alpha/tests/test_slow_multi.py", 3, 15.0)
    ]

    # 20s is under the 30s Windows threshold; 35s exceeds it.
    windows = _narrowing_report.find_split_candidates(
        {
            **durations,
            "packages/alpha/tests/test_win_param.py": 35.0,
            "packages/alpha/tests/test_win_edge.py": 30.0,
        },
        leg="check-windows-latest-3.14",
        item_tests={
            "packages/alpha/tests/test_win_param.py": 4,
            "packages/alpha/tests/test_win_edge.py": 4,
        },
        root=tmp_path,
    )
    assert [(c.item, c.tests, c.threshold) for c in windows] == [
        ("packages/alpha/tests/test_win_param.py", 4, 30.0)
    ]

    # macOS has no split threshold configured.
    assert (
        _narrowing_report.find_split_candidates(
            durations, leg="check-macos-latest-3.14", root=tmp_path
        )
        == ()
    )

    # Full analyze_narrowing + render_narrowing_report + JSON serialization.
    report = _narrowing_report.analyze_narrowing(
        (
            _narrowing_report.RecordedItem(
                item="packages/alpha/tests/test_slow_multi.py",
                unit="packages/alpha",
                step="test.pytest",
                owner="packages/alpha",
                duration=22.4,
                read_set=_proved.ItemReadSet(files={}),
                tests=6,
            ),
            _narrowing_report.RecordedItem(
                item="packages/alpha/tests/test_slow_solo.py",
                unit="packages/alpha",
                step="test.pytest",
                owner="packages/alpha",
                duration=28.0,
                read_set=_proved.ItemReadSet(files={}),
                tests=1,
            ),
        ),
        (),
        leg="check-ubuntu-latest-3.14",
        durations_available=True,
    )
    assert len(report.split_candidates) == 1
    assert report.to_dict()["split_candidates"] == [
        {
            "duration": 22.4,
            "item": "packages/alpha/tests/test_slow_multi.py",
            "leg": "check-ubuntu-latest-3.14",
            "tests": 6,
            "threshold": 15.0,
        }
    ]
    rendered = "\n".join(_narrowing_report.render_narrowing_report(report))
    assert "split advisory (multi-test files over threshold):" in rendered
    advisory_section = rendered.split(
        "split advisory (multi-test files over threshold):", 1
    )[1]
    assert "packages/alpha/tests/test_slow_multi.py  (22.4s > 15s" in advisory_section
    assert "test_slow_solo.py" not in advisory_section


def test_ci_narrowing_replay_selectivity_and_hotspots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--replay`` ranks hotspots by change_rate * blast_radius and compares grains."""
    _, clone = _bare_and_clone(tmp_path)
    (clone / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["python"]\n',
        encoding="utf-8",
    )
    core_dir = clone / "packages" / "core"
    app_dir = clone / "packages" / "app"
    (core_dir / "src").mkdir(parents=True)
    (core_dir / "data").mkdir(parents=True)
    (app_dir / "src").mkdir(parents=True)
    (core_dir / "workshop.toml").write_text('name = "acme-core"\n', encoding="utf-8")
    (app_dir / "workshop.toml").write_text('name = "acme-app"\n', encoding="utf-8")
    core_pyproj = core_dir / "pyproject.toml"
    core_pyproj.write_text(
        '[project]\nname = "acme-core"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    core_src = core_dir / "src" / "core.py"
    core_src.write_text("VALUE = 1\n", encoding="utf-8")
    app_pyproj = app_dir / "pyproject.toml"
    app_pyproj.write_text(
        '[project]\nname = "acme-app"\nversion = "0.1.0"\n'
        'dependencies = ["acme-core>=0.1.0"]\n',
        encoding="utf-8",
    )
    app_src = app_dir / "src" / "app.py"
    app_src.write_text("X = 1\n", encoding="utf-8")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "initial")

    # Commit 1: version-only bump in core/pyproject.toml.
    core_pyproj.write_text(
        '[project]\nname = "acme-core"\nversion = "0.2.0"\n', encoding="utf-8"
    )
    _git(clone, "add", "packages/core/pyproject.toml")
    _git(clone, "commit", "-q", "-m", "chore: bump core version")

    # Commit 2: core/src/core.py edit (shared hotspot).
    core_src.write_text("VALUE = 2\n", encoding="utf-8")
    _git(clone, "add", "packages/core/src/core.py")
    _git(clone, "commit", "-q", "-m", "feat: core v2")

    # Commit 3: core/src/core.py edit again (raises change_rate).
    core_src.write_text("VALUE = 3\n", encoding="utf-8")
    _git(clone, "add", "packages/core/src/core.py")
    _git(clone, "commit", "-q", "-m", "feat: core v3")

    # Commit 4: add file in core/data (structural dir change).
    (core_dir / "data" / "new.txt").write_text("hi\n", encoding="utf-8")
    _git(clone, "add", "packages/core/data/new.txt")
    _git(clone, "commit", "-q", "-m", "chore: add data")

    # Commit 5: delete & re-add app/pyproject.toml (A/D status on piece path).
    app_pyproj.unlink()
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "chore: drop app pyproj")
    app_pyproj.write_text(
        '[project]\nname = "acme-app"\nversion = "0.1.0"\n'
        'dependencies = ["acme-core>=0.1.0"]\n',
        encoding="utf-8",
    )
    _git(clone, "add", "packages/app/pyproject.toml")
    _git(clone, "commit", "-q", "-m", "chore: restore app pyproj")

    # Commit 6: root-level file edit.
    (clone / "README.md").write_text("# Acme\n", encoding="utf-8")
    _git(clone, "add", "README.md")
    _git(clone, "commit", "-q", "-m", "docs: readme")

    pkgs = (
        Package(core_dir, "packages/core", "acme-core", ()),
        Package(
            app_dir,
            "packages/app",
            "acme-app",
            (Edge("packages/core", "runtime", "0.1.0"),),
        ),
    )
    items = (
        _narrowing_report.RecordedItem(
            item="packages/core/tests/test_core.py",
            unit="packages/core",
            step="test.pytest",
            owner="packages/core",
            duration=2.0,
            read_set=_proved.ItemReadSet(
                files={"packages/core/src/core.py": "h"},
                absent=("packages/core/missing.toml",),
                dirs={"packages/core/data": "d"},
                pieces={("packages/core/pyproject.toml", "dependency-names"): "p"},
            ),
        ),
        _narrowing_report.RecordedItem(
            item="packages/app/tests/test_app.py",
            unit="packages/app",
            step="test.pytest",
            owner="packages/app",
            duration=3.0,
            read_set=_proved.ItemReadSet(
                files={"packages/core/src/core.py": "h"},
                pieces={
                    ("packages/core/pyproject.toml", "dependency-names"): "p",
                    ("packages/app/pyproject.toml", "dependency-names"): "p2",
                },
            ),
        ),
        _narrowing_report.RecordedItem(
            item="packages/app/tests/test_isolated.py",
            unit="packages/app",
            step="test.pytest",
            owner="packages/app",
            duration=5.0,
            read_set=_proved.ItemReadSet(
                files={"packages/app/src/app.py": "h2"},
            ),
        ),
    )

    # Analyze includes piece-only reads without double-counting overlapping files.
    an = _narrowing_report.analyze_narrowing(
        items, pkgs, leg="test-ubuntu-latest-3.14", durations_available=True
    )
    blast_paths = {entry.path for entry in an.blast_radius}
    assert "packages/core/pyproject.toml" in blast_paths

    # Zero-commit replay returns empty stats.
    zero = _narrowing_report.replay_narrowing(
        clone, items, pkgs, leg="test-ubuntu-latest-3.14", commits=0
    )
    assert zero.commits_analyzed == 0
    assert "    (none)" in "\n".join(_narrowing_report.render_replay_report(zero))

    # 7-commit replay covers version-only, shared hotspot, dir add, piece A/D, root.
    rep = _narrowing_report.replay_narrowing(
        clone,
        items,
        pkgs,
        leg="test-ubuntu-latest-3.14",
        commits=7,
        top=10,
        durations_available=True,
    )
    assert rep.commits_analyzed == 7
    assert rep.piece_grain.mean_items <= rep.footprint_grain.mean_items
    assert rep.footprint_grain.mean_items <= rep.package_grain.mean_items
    assert rep.hotspots[0].path == "packages/core/src/core.py"
    assert rep.hotspots[0].commits_changed == 2
    assert rep.hotspots[0].readers == 2
    assert rep.hotspots[0].hotspot_score == pytest.approx((2 / 7) * 2)
    payload = rep.to_dict()
    assert payload["commits_analyzed"] == 7
    rendered = "\n".join(_narrowing_report.render_replay_report(rep))
    assert "selectivity comparison" in rendered
    assert "packages/core/src/core.py" in rendered

    # Narrowing validation, empty store, and JSON replay flow.
    assert _narrowing_report.narrowing_data(clone, replay=-1)[2] == (
        "replay must be non-negative"
    )
    assert _narrowing_report.narrowing_data(clone, replay=5, diff=True)[2] == (
        "cannot combine --replay and --diff"
    )
    monkeypatch.setattr(
        _narrowing_report,
        "load_leg_items",
        lambda *_a, **_k: ("test-ubuntu-latest-3.14", (), False, ""),
    )
    empty_lines, empty_payload, empty_why = _narrowing_report.narrowing_data(
        clone, replay=10
    )
    assert empty_why == ""
    assert empty_lines == ["  narrowing: no proved item rows recorded"]
    assert empty_payload is not None and empty_payload["commits_analyzed"] == 0

    monkeypatch.setattr(
        _narrowing_report,
        "load_leg_items",
        lambda *_a, **_k: ("test-ubuntu-latest-3.14", items, True, ""),
    )
    json_lines, json_why = _narrowing_report.narrowing_flow(
        clone, replay=7, as_json=True
    )
    assert json_why == ""
    assert json.loads("\n".join(json_lines))["commits_analyzed"] == 7

    # CLI task wrapper validates cleanly and forwards replay=.
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: clone)
    monkeypatch.setattr(
        _narrowing_report,
        "narrowing_data",
        lambda *_a, **kw: (["ok"], {"replay": kw["replay"]}, ""),
    )
    assert _ci_tasks.ci_narrowing(replay=10) == {"replay": 10}
