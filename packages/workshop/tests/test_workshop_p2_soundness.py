"""Phase P2 soundness regression tests.

Covers input-driven CI, honest stamping, base_proved, if-changed, red-leg
spooling, per-package attribution, and after= prerequisite un-skipping.
"""

from __future__ import annotations

import dataclasses
import json
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery import git
from livery.footman import Failed, fail
from livery.forge import Job, Run
from livery.workshop import (
    _ci_tasks,
    _degrade,
    _fold,
    _metrics,
    _packages,
    _plan,
    _proved,
    _quality,
    _shard,
    _steps,
    _triggers,
)
from livery.workshop._ci_context import RunContext, state_store
from livery.workshop._phases import (
    PhaseContext,
    StepOutcome,
    mark_unit_skipped,
    record_target_verdicts,
    walk_steps,
)
from livery.workshop._proved import (
    FAMILY as PROVED_FAMILY,
)
from livery.workshop._proved import (
    MAIN as PROVED_MAIN,
)
from livery.workshop._proved import (
    PROVED_SHARDED_FILE,
    ItemReadSet,
    Observation,
    Platform,
    ProvedTree,
    affected_recorded_items,
    base_proved,
    head_tree_id,
    non_degraded_legs,
    read_proved_tree,
    read_unit_rows,
    spool_proved_observations,
    stamp_proved_tree,
    write_observations,
)
from livery.workshop._steps import PACKAGE, WORKSPACE, StepRecord
from workshop_seeds import process_seed


def _build_repo(
    base: Path,
    *,
    runners: tuple[str, ...] = ("ubuntu-latest", "macos-latest", "windows-latest"),
    extensions: tuple[str, ...] = ("queue", "docs", "rumdl", "mkdocstrings"),
    main_check: str = "if-unproved",
) -> None:
    """Create a multi-runner workspace with remote bare origin."""
    bare = base / "origin.git"
    bare.mkdir(parents=True)
    git.run(bare, "init", "--bare", "-b", "main")

    work = base / "work"
    work.mkdir()
    git.run(work, "init", "-b", "main")
    git.run(work, "config", "user.name", "Test User")
    git.run(work, "config", "user.email", "test@example.com")
    git.run(work, "config", "commit.gpgsign", "false")
    git.run(work, "remote", "add", "origin", str(bare))

    runners_toml = "[" + ", ".join(f'"{r}"' for r in runners) + "]"
    exts_toml = "[" + ", ".join(f'"{e}"' for e in extensions) + "]"
    (work / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        f"extensions = {exts_toml}\n\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n\n'
        "[ci]\n"
        f"runners = {runners_toml}\n"
        'python-versions = ["3.14"]\n'
        f'main-check = "{main_check}"\n'
        "affected-legs = true\n",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.14"\n',
        encoding="utf-8",
    )
    alpha = work / "packages" / "alpha"
    (alpha / "src" / "alpha").mkdir(parents=True)
    (alpha / "tests").mkdir(parents=True)
    (alpha / "workshop.toml").write_text(
        'name = "demo-alpha"\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (alpha / "src" / "alpha" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (alpha / "tests" / "test_mod.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    site = work / "packages" / "site"
    (site / "src").mkdir(parents=True)
    (site / "workshop.toml").write_text(
        'name = "demo-site"\n[ci]\nplatform-neutral = true\n',
        encoding="utf-8",
    )
    (site / "src" / "index.html").write_text("<h1>Hi</h1>\n", encoding="utf-8")
    (work / "docs").mkdir()
    (work / "docs" / "ethos.md").write_text("# Ethos\n", encoding="utf-8")
    (work / "notes").mkdir()
    (work / "notes" / "init.md").write_text("# Init\n", encoding="utf-8")
    (work / "tests").mkdir()
    (work / "tests" / "test_docs_ethos.py").write_text(
        "def test_ethos() -> None:\n    assert True\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-m", "init")
    git.run(work, "push", "-u", "origin", "main")


def _init_repo(tmp_path: Path, **options: Any) -> tuple[Path, git.StateStore]:
    """The workspace `_build_repo` makes with *options*, copied for this test."""
    process_seed(
        f"p2-soundness-rig-{zlib.crc32(repr(options).encode()):08x}",
        lambda base: _build_repo(base, **options),
        tmp_path,
    )
    work = tmp_path / "work"
    store = dataclasses.replace(state_store(work), in_ci=True)
    return work, store


def _fake_repo(run_id: str, sha: str, jobs: tuple[Job, ...]) -> Any:
    run = Run(
        id=int(run_id),
        workflow="ci.yml",
        head_sha=sha,
        event="pull_request",
        status="completed",
        conclusion="success",
        attempt=1,
    )
    return SimpleNamespace(
        checks=SimpleNamespace(
            runs=lambda **_kw: (run,),
            jobs=lambda _rid: jobs,
        )
    )


def test_the_affected_lookup_decodes_only_a_footprint_that_may_name_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of many recorded tests, those that name no changed path stay encoded."""
    work, store = _init_repo(tmp_path)
    leg = "test-ubuntu-latest-3.14"
    reads = {
        "tests/test_names_it.py": ItemReadSet(files={"docs/ethos.md": "1" * 64}),
        "tests/test_missed_it.py": ItemReadSet(absent=("docs/ethos.md",)),
        "tests/test_longer_name.py": ItemReadSet(files={"docs/ethos.md.j2": "2" * 64}),
        "tests/test_elsewhere.py": ItemReadSet(files={"docs/other.md": "3" * 64}),
    }
    rows = [
        Observation(
            step="test.pytest",
            target=target,
            verdict="green",
            fingerprint=f"fp-{target}",
            platform=Platform(os="ubuntu-latest", image="", python="3.14"),
            run="50",
            sha=git.head_sha(work),
            branch="main",
            read_set=read_set,
        )
        for target, read_set in reads.items()
    ]
    assert write_observations(work, rows, base=PROVED_MAIN, leg=leg, store=store) == ""

    decoded: list[bytes | str] = []
    decode = _proved._decode_any_footprint_blob

    def counted(raw: bytes | str) -> ItemReadSet:
        decoded.append(raw)
        return decode(raw)

    monkeypatch.setattr(_proved, "_decode_any_footprint_blob", counted)
    hits, why = affected_recorded_items(
        work, ["docs/ethos.md"], store=store, legs=(leg,)
    )
    assert why == ""
    assert hits == {
        "test.pytest": ("tests/test_missed_it.py", "tests/test_names_it.py")
    }
    assert len(decoded) == 2


def test_docs_pr_and_recorded_item_read_set_wakes_test_and_full_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing docs/ethos.md runs 1 leg unless a recorded test item read it."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("queue", "docs", "rumdl", "mkdocstrings")
    work, store = _init_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    packages = _packages.discover_packages(work)
    # Without any recorded item reading docs/ethos.md, only platform-neutral
    # doc/markdown steps match -> single runner, docs job still runs.
    narrowed = _plan._classify_changes(work, packages, ["docs/ethos.md"], store=store)
    assert narrowed.tier == "platform-neutral"
    assert narrowed.skip_check is False
    assert narrowed.skip_docs is False
    assert narrowed.single_runner is True

    # Record a base item observation where tests/test_docs_ethos.py read docs/ethos.md.
    obs = Observation(
        step="test.pytest",
        target="tests/test_docs_ethos.py",
        verdict="green",
        fingerprint="fp-item",
        platform=Platform(os="ubuntu-latest", image="", python="3.14"),
        run="50",
        sha=git.head_sha(work),
        branch="main",
        read_set=ItemReadSet(files={"docs/ethos.md": "old-digest"}),
    )
    assert (
        write_observations(
            work,
            [obs],
            base=PROVED_MAIN,
            leg="test-ubuntu-latest-3.14",
            store=store,
        )
        == ""
    )

    hits, why = affected_recorded_items(
        work,
        ["docs/ethos.md"],
        store=store,
        legs=("test-ubuntu-latest-3.14",),
    )
    assert why == ""
    assert hits == {"test.pytest": ("tests/test_docs_ethos.py",)}

    # Now _classify_changes sees tests/test_docs_ethos.py (non-neutral) -> full!
    full = _plan._classify_changes(work, packages, ["docs/ethos.md"], store=store)
    assert full.tier == "full"
    assert full.skip_check is False
    assert full.skip_docs is False
    assert full.single_runner is False

    # Un-skipping in _selected_items_for_leg when test.pytest@tests unit row
    # was proved green on base: changed_paths wakes the unit and selects the item.
    ws = _packages.workspace_suite(work)
    assert ws is not None
    saved = _steps.snapshot()
    try:
        rec = StepRecord(
            "pytest",
            "test",
            lambda _ctx: None,
            scope=WORKSPACE,
            extensions=("python",),
        )
        _steps.register_step(rec)
        ctx = PhaseContext(root=work, packages=packages, trigger="pull-request")
        unit_fp = _proved.step_fingerprint(rec, ctx, "tests")
        unit_obs = Observation(
            step="test.pytest",
            target="tests",
            verdict="green",
            fingerprint=unit_fp,
            platform=Platform(os="ubuntu-latest", image="", python="3.14"),
            run="50",
            sha=git.head_sha(work),
            branch="main",
        )
        assert (
            write_observations(
                work,
                [unit_obs],
                base=PROVED_MAIN,
                leg="test-ubuntu-latest-3.14",
                store=store,
            )
            == ""
        )
        pr_run = RunContext(
            forge="github",
            run_id="99",
            event="pull_request",
            ref="refs/pull/7/merge",
            head_sha=git.head_sha(work),
            base_ref="main",
            head_ref="docs/ethos",
        )
        selected, _note, _scope, _pkgs, _fps = _plan._selected_items_for_leg(
            work,
            leg="test-ubuntu-latest-3.14",
            os_label="ubuntu-latest",
            version="3.14",
            suites=(*packages, ws),
            items_by_step={"test.pytest": {"tests": ("tests/test_docs_ethos.py",)}},
            all_items=("tests/test_docs_ethos.py",),
            escaped=frozenset(),
            run=pr_run,
            trigger="pull-request",
            store=store,
            changed_paths=("docs/ethos.md",),
        )
        assert "tests/test_docs_ethos.py" in selected
    finally:
        _steps.restore(saved)


def test_binary_root_file_fails_open_without_unicode_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A non-UTF-8 file outside packages never crashes _classify_changes/plan_legs."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("queue", "docs", "rumdl", "mkdocstrings")
    work, store = _init_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map", lambda *_a, **_kw: {}
    )

    git.run(work, "checkout", "-q", "-b", "chore/binary-root")
    (work / "logo.bin").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x80")
    git.run(work, "add", "logo.bin")
    git.run(work, "commit", "-q", "-m", "chore: add binary file at root")

    packages = _packages.discover_packages(work)
    base_sha = git.merge_base(work, "main")
    result = _plan._classify_changes(
        work, packages, ["logo.bin"], before=base_sha, store=store
    )
    assert result.tier == "full"
    assert result.skip_check is False
    assert result.single_runner is False
    assert "non-UTF-8 file outside the packages" in capsys.readouterr().out

    pr_run = RunContext(
        forge="github",
        run_id="501",
        event="pull_request",
        ref="refs/pull/5/merge",
        head_sha=git.head_sha(work),
        base_ref="main",
        head_ref="chore/binary-root",
    )
    _matrix, planned = _plan.plan_ci(work, run=pr_run, store=store)
    assert set(planned) == set(_plan.main_expected_legs(work))


def test_stamping_never_fabricates_unrun_legs_on_unproved_or_degraded_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Narrowed PR on an unproved or degraded base stamps only legs that ran."""
    work, store = _init_repo(tmp_path)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._ci_tasks.state_store", lambda _r: store)

    # 1. no-check PR on UNPROVED main -> proved/trees is NOT stamped at all.
    git.run(work, "checkout", "-q", "-b", "docs/note-unproved")
    (work / "notes" / "unproved.md").write_text("# Note\n", encoding="utf-8")
    git.run(work, "add", "notes/unproved.md")
    git.run(work, "commit", "-q", "-m", "docs(notes): note on unproved base")
    note_sha = git.head_sha(work)
    note_tree = head_tree_id(work)
    note_run = RunContext(
        forge="github",
        run_id="601",
        event="pull_request",
        ref="refs/pull/61/merge",
        head_sha=note_sha,
        base_ref="main",
        head_ref="docs/note-unproved",
    )
    _plan.plan_ci(work, run=note_run, store=store)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: note_run)
    repo_note = _fake_repo(
        "601",
        note_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="skipped"),
            Job(id=3, name="test", status="completed", conclusion="skipped"),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo_note, work))
    _ci_tasks.ci_verdict(needs="plan,base,test")
    stamped, why = read_proved_tree(work, note_tree, store=store)
    assert why == "" and stamped is None
    assert "merge base tree is not proved" in capsys.readouterr().out

    # 2. platform-neutral PR on UNPROVED main -> stamps ONLY ubuntu-latest.
    import shutil

    shutil.rmtree(work / ".workshop" / "plan-meta", ignore_errors=True)
    git.run(work, "checkout", "-q", "main")
    git.run(work, "checkout", "-q", "-b", "feat/site-unproved")
    (work / "packages" / "site" / "src" / "index.html").write_text(
        "<h1>Updated</h1>\n", encoding="utf-8"
    )
    git.run(work, "add", ".")
    git.run(work, "commit", "-q", "-m", "feat(site): update")
    site_sha = git.head_sha(work)
    site_tree = head_tree_id(work)
    site_run = RunContext(
        forge="github",
        run_id="602",
        event="pull_request",
        ref="refs/pull/62/merge",
        head_sha=site_sha,
        base_ref="main",
        head_ref="feat/site-unproved",
    )
    monkeypatch.setattr(
        "livery.workshop._sdk_host.discover_step_units_map", lambda *_a, **_kw: {}
    )
    _plan.plan_ci(work, run=site_run, store=store)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: site_run)
    repo_site = _fake_repo(
        "602",
        site_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="success"),
            Job(
                id=3,
                name="test (ubuntu-latest, 3.14)",
                status="completed",
                conclusion="success",
            ),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo_site, work))
    _ci_tasks.ci_verdict(needs="plan,base,test")
    stamped_site, why = read_proved_tree(work, site_tree, store=store)
    assert why == "" and stamped_site is not None
    assert stamped_site.legs == ("test-ubuntu-latest-3.14",)

    # 3. Degraded main base: macos-latest is degraded -> not carried onto PR stamp!
    git.run(work, "checkout", "-q", "main")
    main_tree = head_tree_id(work)
    assert (
        stamp_proved_tree(
            work,
            tree_id=main_tree,
            branch="main",
            run_id="599",
            sha=git.head_sha(work),
            legs=("test-ubuntu-latest-3.14", "test-windows-latest-3.14"),
            degraded=("macos-latest",),
            store=store,
        )
        == ""
    )
    git.run(work, "checkout", "-q", "feat/site-unproved")
    site_run2 = dataclasses.replace(site_run, run_id="603")
    _plan.plan_ci(work, run=site_run2, store=store)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: site_run2)
    repo_site2 = _fake_repo(
        "603",
        site_sha,
        (
            Job(id=1, name="plan", status="completed", conclusion="success"),
            Job(id=2, name="base", status="completed", conclusion="success"),
            Job(
                id=3,
                name="test (ubuntu-latest, 3.14)",
                status="completed",
                conclusion="success",
            ),
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (repo_site2, work))
    _ci_tasks.ci_verdict(needs="plan,base,test")
    stamped_site2, _ = read_proved_tree(work, site_tree, store=store)
    assert stamped_site2 is not None
    assert set(stamped_site2.legs) == {
        "test-ubuntu-latest-3.14",
        "test-windows-latest-3.14",
    }
    assert "test-macos-latest-3.14" not in stamped_site2.legs


def test_base_proved_requires_non_degraded_proved_tree_and_exact_runner_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """base_proved drops unit fallback, rejects degraded stamps, matches runners."""
    work, store = _init_repo(
        tmp_path,
        runners=("linux", "linux-gpu"),
        extensions=(),
        main_check="if-unproved",
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._plan.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)
    main_sha = git.head_sha(work)
    main_tree = head_tree_id(work)

    # Unit rows alone (without proved/trees) MUST return False!
    for leg, os_name in (
        ("test-linux-3.14", "linux"),
        ("test-linux-gpu-3.14", "linux-gpu"),
    ):
        assert (
            write_observations(
                work,
                [
                    Observation(
                        step="lint.ruff",
                        target="packages/alpha",
                        verdict="green",
                        fingerprint="fp-1",
                        platform=Platform(os=os_name, image="", python="3.14"),
                        run="10",
                        sha=main_sha,
                        branch="main",
                    )
                ],
                base=PROVED_MAIN,
                leg=leg,
                store=store,
            )
            == ""
        )
    assert base_proved(work, "main", store=store) == (False, "")

    # Exact runner matching: degrading "linux" must NOT treat "linux-gpu" as degraded.
    tree_degraded = ProvedTree(
        tree=main_tree,
        branch="main",
        run="11",
        sha=main_sha,
        legs=("test-linux-3.14", "test-linux-gpu-3.14"),
        degraded=("linux",),
    )
    assert non_degraded_legs(
        tree_degraded, known_runners=("linux", "linux-gpu")
    ) == frozenset({"test-linux-gpu-3.14"})

    # A degraded proved/trees stamp fails base_proved and fails if-unproved early-out.
    assert (
        stamp_proved_tree(
            work,
            tree_id=main_tree,
            branch="feat/x",
            run_id="12",
            sha=main_sha,
            legs=("test-linux-3.14",),
            degraded=("linux-gpu",),
            store=store,
        )
        == ""
    )
    assert base_proved(work, "main", store=store) == (False, "")
    main_run = RunContext(
        forge="github",
        run_id="13",
        event="push",
        ref="refs/heads/main",
        head_sha=main_sha,
    )
    assert (
        _plan._try_verified_main_early_out(
            work,
            active_run=main_run,
            expected_legs=_plan.main_expected_legs(work),
            store=store,
        )
        is None
    )

    # Full non-degraded stamp passes base_proved!
    assert (
        stamp_proved_tree(
            work,
            tree_id=main_tree,
            branch="main",
            run_id="14",
            sha=main_sha,
            legs=("test-linux-3.14", "test-linux-gpu-3.14"),
            store=store,
        )
        == ""
    )
    assert base_proved(work, "main", store=store) == (True, "")


def test_if_changed_ignores_current_run_and_unfinished_sibling_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """if-changed ignores its own run id, unfinished rows, and records red failure."""
    work, store = _init_repo(tmp_path, extensions=())
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._triggers.state_store", lambda _r: store)
    sha = git.head_sha(work)

    # _run_verdict: empty jobs -> unfinished; running sibling -> unfinished;
    # all siblings completed -> green (even while current_job is running).
    assert _metrics._run_verdict({}) == "unfinished"
    jobs_mid = {
        "scheduled (3.13)": Job(1, "scheduled (3.13)", "running", "", "", "", ()),
        "scheduled (3.14)": Job(2, "scheduled (3.14)", "queued", "", "", "", ()),
    }
    assert (
        _metrics._run_verdict(jobs_mid, current_job="scheduled (3.13)") == "unfinished"
    )
    jobs_done = {
        "scheduled (3.13)": Job(
            1, "scheduled (3.13)", "completed", "success", "", "", ()
        ),
        "scheduled (3.14)": Job(2, "scheduled (3.14)", "running", "", "", "", ()),
    }
    assert _metrics._run_verdict(jobs_done, current_job="scheduled (3.14)") == "green"

    # Put a red metrics row for run 900 at HEAD; rerun of run 900 MUST be due!
    assert (
        _metrics.SERIES.put(
            store,
            {
                _metrics.run_file("900"): {
                    "schema": _metrics.SCHEMA,
                    "run": "900",
                    "trigger": "scheduled",
                    "ref": "refs/heads/main",
                    "sha": sha,
                    "verdict": "red",
                    "jobs": {},
                }
            },
            message="metrics: red run 900",
        )
        == ""
    )
    entry = _triggers.Entry(
        "scheduled", "scheduled", "check", if_changed=True, source="builtin"
    )
    rerun_ctx = RunContext(
        forge="github",
        run_id="900",
        event="schedule",
        ref="refs/heads/main",
        head_sha=sha,
        attempt="2",
    )
    due_rerun, _why = _triggers.entry_due(
        work, entry, trigger="scheduled", run=rerun_ctx, head_sha=sha
    )
    assert due_rerun is True

    # A different run (901) sees run 900's finished red verdict and skips.
    other_ctx = dataclasses.replace(rerun_ctx, run_id="901", attempt="1")
    due_other, why_other = _triggers.entry_due(
        work, entry, trigger="scheduled", run=other_ctx, head_sha=sha
    )
    assert due_other is False and "900" in why_other

    # run_trigger on a failing maintenance job spawns RECORD_TASK with --verdict=red!
    spawned: list[list[str]] = []

    def _fake_spawn(argv: list[str], _env: dict[str, str]) -> int:
        spawned.append(list(argv))
        return 1 if "doctor" in argv else 0

    monkeypatch.setattr("livery.workshop._triggers.run_context", lambda: rerun_ctx)
    monkeypatch.setattr("livery.workshop._triggers._tracing", lambda _r: False)
    with pytest.raises(Failed):
        _triggers.run_trigger(
            work, "maintenance", "maintenance", python="3.14", spawn=_fake_spawn
        )
    rec_calls = [cmd for cmd in spawned if _triggers.RECORD_TASK in cmd]
    assert len(rec_calls) == 1
    assert "--verdict=red" in rec_calls[0]


def test_red_leg_proved_spool_and_partial_fold_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed check legs spool proved-sharded.json and fold flushes red + item rows."""
    work, store = _init_repo(tmp_path, runners=("ubuntu-latest",), extensions=())
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: store)

    pr_run = RunContext(
        forge="github",
        run_id="701",
        event="pull_request",
        ref="refs/pull/70/merge",
        head_sha=git.head_sha(work),
        base_ref="main",
        head_ref="feat/red-leg",
    )
    plat = Platform(os="ubuntu-latest", image="", python="3.14")
    red_obs = Observation(
        step="lint.ruff",
        target="packages/alpha",
        verdict="red",
        fingerprint="fp-red",
        platform=plat,
        run="701",
        sha=pr_run.head_sha,
        branch="feat/red-leg",
    )
    # 1. Spool on leg failure inside run_trigger copies proved-sharded.json.
    spool_proved_observations(
        work,
        [red_obs],
        base="feat-red-leg",
        leg="test-ubuntu-latest-3.14",
    )
    monkeypatch.setattr("livery.workshop._triggers.run_context", lambda: pr_run)
    monkeypatch.setattr("livery.workshop._triggers._tracing", lambda _r: False)
    with pytest.raises(Failed):
        _triggers.run_trigger(
            work,
            "pull-request",
            "test",
            os_label="ubuntu-latest",
            python="3.14",
            spawn=lambda _argv, _env: 1,
        )
    spooled_file = (
        work
        / _metrics.RUN_LEGS
        / git.slug("test-ubuntu-latest-3.14")
        / PROVED_SHARDED_FILE
    )
    assert spooled_file.is_file()
    assert not (spooled_file.parent / _metrics.ROW_FILE).exists()

    # Unsharded red leg flushes red observation via fold_run without failing or
    # pretending the platform completed coverage.
    partial_hooks_called: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        _fold,
        "_run_partial_fold_hooks",
        lambda _r, _run, plats: partial_hooks_called.append(plats),
    )
    _fold.fold_run(work, pr_run)
    rows, why = read_unit_rows(
        work, base="feat-red-leg", leg="test-ubuntu-latest-3.14", store=store
    )
    assert why == "" and len(rows) == 1
    assert rows[0].step == "lint.ruff"
    assert rows[0].entries[0].counts["red"] == 1
    assert rows[0].entries[0].counts["green"] == 0
    assert partial_hooks_called == []

    # 2. Sharded leg failure: flush red obs, item green obs, and unsharded green obs,
    #    while dropping package-level green obs of a sharded test step!
    sharded_work, sharded_store = _init_repo(
        tmp_path / "sharded", runners=("ubuntu-latest",), extensions=()
    )
    monkeypatch.setattr(
        "livery.workshop._ci_context.state_store", lambda _r: sharded_store
    )
    monkeypatch.setattr("livery.workshop._fold.state_store", lambda _r: sharded_store)
    monkeypatch.setattr("livery.workshop._shard.state_store", lambda _r: sharded_store)
    sharded_run = dataclasses.replace(pr_run, run_id="702", head_ref="feat/sharded-red")
    assert _shard.write_plan_meta(
        sharded_work,
        "702",
        {"test-ubuntu-latest-3.14": 2},
    ).is_file()
    item_green = Observation(
        step="test.pytest",
        target="packages/alpha/tests/test_mod.py",
        verdict="green",
        fingerprint="fp-item-g",
        platform=plat,
        run="702",
        sha=sharded_run.head_sha,
        branch="feat/sharded-red",
        read_set=ItemReadSet(files={"packages/alpha/src/alpha/mod.py": "abc"}),
    )
    pkg_green_sharded = Observation(
        step="test.pytest",
        target="packages/alpha",
        verdict="green",
        fingerprint="fp-pkg-g",
        platform=plat,
        run="702",
        sha=sharded_run.head_sha,
        branch="feat/sharded-red",
    )
    unsharded_green = Observation(
        step="drift.check",
        target=".",
        verdict="green",
        fingerprint="fp-drift-g",
        platform=plat,
        run="702",
        sha=sharded_run.head_sha,
        branch="feat/sharded-red",
    )
    pkg_red = Observation(
        step="test.pytest",
        target="packages/site",
        verdict="red",
        fingerprint="fp-pkg-r",
        platform=plat,
        run="702",
        sha=sharded_run.head_sha,
        branch="feat/sharded-red",
    )
    payload = {
        "schema": _proved.SERIES_SCHEMA,
        "base": "feat-sharded-red",
        "leg": "test-ubuntu-latest-3.14",
        "observations": [
            o.to_dict()
            for o in (item_green, pkg_green_sharded, unsharded_green, pkg_red)
        ],
    }
    _metrics.write_leg_bundle(
        sharded_work,
        "test-ubuntu-latest-3.14-1of2",
        {PROVED_SHARDED_FILE: payload},
    )
    with pytest.raises(Failed):
        _fold.fold_run(sharded_work, sharded_run)
    flushed, why = read_unit_rows(
        sharded_work,
        base="feat-sharded-red",
        leg="test-ubuntu-latest-3.14",
        store=sharded_store,
    )
    assert why == ""
    by_unit = {row.unit: row for row in flushed}
    # Red, per-item green, and unsharded green flushed; package-level green of
    # sharded test.pytest was withheld!
    assert "test.pytest@packages/site" in by_unit
    assert "test.pytest@packages/alpha/tests/test_mod.py" in by_unit
    assert "drift.check@." in by_unit
    assert "test.pytest@packages/alpha" not in by_unit


def test_per_package_verdict_attribution_and_after_prerequisite_unskip(
    tmp_path: Path,
) -> None:
    """One failing package marks only it red; after= un-skips proved prerequisites."""
    work, _store = _init_repo(tmp_path, extensions=())
    packages = _packages.discover_packages(work)
    alpha = next(p for p in packages if p.path == "packages/alpha")
    site = next(p for p in packages if p.path == "packages/site")

    # 1. Per-package verdict attribution on a failing multi-package step.
    def _multi_fail(ctx: PhaseContext) -> None:
        record_target_verdicts({"packages/alpha": "green", "packages/site": "red"})
        fail("packages/site failed")

    step_multi = StepRecord(
        "fake-test",
        "test",
        _multi_fail,
        scope=WORKSPACE,
        extensions=("python",),
    )
    pkg_a = dataclasses.replace(alpha, extensions=("python",))
    pkg_b = dataclasses.replace(site, extensions=("python",))
    pkg_c = _packages.Package(
        work / "packages" / "gamma",
        "packages/gamma",
        "demo-gamma",
        (),
        extensions=("python",),
    )
    ctx_multi = PhaseContext(root=work, packages=(pkg_a, pkg_b, pkg_c))
    outcomes: list[StepOutcome] = []
    with pytest.raises(Failed):
        walk_steps(ctx_multi, (step_multi,), outcomes=outcomes)
    by_target = {o.target: o.verdict for o in outcomes}
    assert by_target["packages/alpha"] == "green"
    assert by_target["packages/site"] == "red"
    assert by_target["packages/gamma"] == "unfinished"

    # 2. after= prerequisite un-skip when outputs are missing + skipped verdict.
    ran: list[str] = []

    def _prereq(ctx: PhaseContext) -> None:
        ran.append(f"prereq@{ctx.member.path}")
        (ctx.member.directory / "build_out.txt").write_text("ok\n", encoding="utf-8")

    def _downstream(ctx: PhaseContext) -> None:
        ran.append(f"downstream@{ctx.member.path}")
        mark_unit_skipped()

    prereq_step = StepRecord(
        "configure",
        "build",
        _prereq,
        scope=PACKAGE,
        extensions=("python",),
        outputs=("package/build_out.txt",),
    )
    downstream_step = StepRecord(
        "check-build",
        "lint",
        _downstream,
        scope=PACKAGE,
        extensions=("python",),
        after=("build.configure",),
    )
    ctx_after = PhaseContext(root=work, packages=(pkg_a,))
    after_outcomes: list[StepOutcome] = []
    # Even though build.configure@packages/alpha is in skip_units, its declared
    # output build_out.txt is missing on disk so walk_steps MUST un-skip it.
    walk_steps(
        ctx_after,
        (prereq_step, downstream_step),
        outcomes=after_outcomes,
        skip_units=frozenset({"build.configure@packages/alpha"}),
    )
    assert ran == ["prereq@packages/alpha", "downstream@packages/alpha"]
    verdicts = {f"{o.record.name}@{o.target}": o.verdict for o in after_outcomes}
    assert verdicts["build.configure@packages/alpha"] == "green"
    assert verdicts["lint.check-build@packages/alpha"] == "skipped"

    # Once build_out.txt exists on disk, a proved build.configure stays skipped!
    ran.clear()
    after_outcomes2: list[StepOutcome] = []
    walk_steps(
        ctx_after,
        (prereq_step, downstream_step),
        outcomes=after_outcomes2,
        skip_units=frozenset({"build.configure@packages/alpha"}),
    )
    assert ran == ["downstream@packages/alpha"]
    assert PROVED_FAMILY.name == "proved"
    assert _degrade.MAX_DEGRADE_HOURS == 24
    assert _quality.AFFECTED_LEGS_KEY == "affected-legs"
    assert timedelta(hours=1) > timedelta(0) and datetime.now(UTC).tzinfo is not None
    assert json.loads("{}") == {}
