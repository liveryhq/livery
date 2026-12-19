"""Tests for proved-parts bounds, orphan blobs, metrics compaction, and flaky reuse.

Refusals, edge cases, and CI safety invariants come first.
"""

from __future__ import annotations

import atexit
import json
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.workshop import _proved
from livery.workshop._ci_context import RunContext
from livery.workshop._packages import discover_packages
from livery.workshop._phases import PhaseContext
from livery.workshop._steps import PACKAGE, StepRecord
from workshop_seeds import copy_seed

_SEED_HOME: Path | None = None


def _seed_home_dir() -> Path:
    global _SEED_HOME
    if _SEED_HOME is None:
        _SEED_HOME = Path(tempfile.mkdtemp(prefix="livery-bounds-seed-"))
        atexit.register(shutil.rmtree, _SEED_HOME, True)
    return _SEED_HOME


_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _clean_ci_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITHUB_ACTIONS",
        "GITEA_ACTIONS",
        "GITLAB_CI",
        "GITHUB_EVENT_PATH",
        "GITHUB_SHA",
        "GITHUB_REF",
        "GITHUB_JOB",
        "GITHUB_RUN_ID",
        "WORKSHOP_SNAPSHOT",
    ):
        monkeypatch.delenv(name, raising=False)


def _build_bounds_seed(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    work = base / "work"
    _git(base, "clone", "-q", str(bare), str(work))
    with (work / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write("[commit]\n\tgpgsign = false\n")
    (work / "workshop.toml").write_text('[workspace]\nextensions = ["python"]\n')
    (work / "pyproject.toml").write_text('[project]\nname = "demo"\n')
    pkg = work / "packages" / "alpha"
    (pkg / "src" / "alpha").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "src" / "alpha" / "mod.py").write_text("x = 1\n")
    (pkg / "tests" / "test_alpha.py").write_text("def test_ok(): assert True\n")
    (pkg / "pyproject.toml").write_text('[project]\nname = "demo-alpha"\n')
    (pkg / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "demo-alpha"\n'
        '[categories]\nsource = ["src/**"]\ntest = ["tests/**"]\n'
    )
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "seed")
    _git(work, "push", "-qu", "origin", "main")


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, git.StateStore]:
    dest = copy_seed(
        _seed_home_dir(), "bounds-rig", _build_bounds_seed, tmp_path / "rig"
    )
    work = dest / "work"
    store = git.StateStore(
        work,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="TEST_BOUNDS_SNAPSHOT",
    )
    return work, store


def _desk_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=False,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="TEST_BOUNDS_SNAPSHOT",
    )


def _cov_row(closure: str, fact_digests: tuple[str, ...]) -> str:
    return json.dumps(
        {
            "unit": "packages/alpha",
            "closure": closure,
            "parts": [
                {
                    "format": 3,
                    "files": {
                        f"packages/alpha/src/alpha/f{idx}.py": {"facts": digest}
                        for idx, digest in enumerate(fact_digests)
                    },
                }
            ],
        },
        sort_keys=True,
    )


# --- 1. Proved-parts kept-row bounds and orphan blobs pruning -----------------


def test_merge_parts_entries_enforces_kept_cap_floor_and_orphan_blobs() -> None:
    """Promotion merge keeps <2h rows, caps aged closures at 5, drops orphan blobs."""
    assert _proved.KEEP_PARTS_CLOSURES == 5
    assert _proved.PARTS_MIN_KEPT_AGE.total_seconds() == 2 * 3600
    assert _proved.PARTS_KEPT_FOR.total_seconds() == 24 * 3600

    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")

    texts: dict[bytes, str] = {}

    def _oid(label: str, content: str) -> bytes:
        oid = label.encode("utf-8")
        texts[oid] = content
        return oid

    def _read_text(oid: bytes) -> str:
        return texts[oid]

    def _ts(delta: timedelta) -> str:
        return (now - delta).strftime("%Y%m%dT%H%M%SZ")

    # Main currently holds:
    # - current row at c_old (fact_old) -> will be replaced and demoted to <2h kept row
    # - 1 young kept row (<2h) at c_y1 (fact_y1)
    # - 5 aged kept rows (2h..24h): c_a1..c_a5 with facts fact_a1..fact_a5
    #   Plus a duplicate older stamp of c_y1 at 3h (fact_dup)
    #   With 2 distinct <2h closures (c_old demoted + c_y1), aged budget is 5 - 2 = 3:
    #   c_a1 (3h), c_a2 (4h), c_a3 (5h) survive; c_a4, c_a5, and dup_y1 drop.
    # - 1 expired kept row (26h) at c_exp (fact_exp) -> drops
    # - 1 already-orphaned blob (fact_dead) -> drops
    existing: dict[str, bytes] = {
        "packages-alpha.json": _oid("cur_old", _cov_row("c_old", ("fact_old",))),
        f"{_ts(timedelta(minutes=30))}.c_y1.packages-alpha.json": _oid(
            "ky1", _cov_row("c_y1", ("fact_y1",))
        ),
        f"{_ts(timedelta(hours=3))}.c_y1.packages-alpha.json": _oid(
            "kdup", _cov_row("c_y1", ("fact_dup",))
        ),
        f"{_ts(timedelta(hours=3, minutes=10))}.c_a1.packages-alpha.json": _oid(
            "ka1", _cov_row("c_a1", ("fact_a1",))
        ),
        f"{_ts(timedelta(hours=4))}.c_a2.packages-alpha.json": _oid(
            "ka2", _cov_row("c_a2", ("fact_a2",))
        ),
        f"{_ts(timedelta(hours=5))}.c_a3.packages-alpha.json": _oid(
            "ka3", _cov_row("c_a3", ("fact_a3",))
        ),
        f"{_ts(timedelta(hours=6))}.c_a4.packages-alpha.json": _oid(
            "ka4", _cov_row("c_a4", ("fact_a4",))
        ),
        f"{_ts(timedelta(hours=7))}.c_a5.packages-alpha.json": _oid(
            "ka5", _cov_row("c_a5", ("fact_a5",))
        ),
        f"{_ts(timedelta(hours=26))}.c_exp.packages-alpha.json": _oid(
            "kexp", _cov_row("c_exp", ("fact_exp",))
        ),
        "blobs/facts/fact_old.json": b"blob-old",
        "blobs/facts/fact_y1.json": b"blob-y1",
        "blobs/facts/fact_dup.json": b"blob-dup",
        "blobs/facts/fact_a1.json": b"blob-a1",
        "blobs/facts/fact_a2.json": b"blob-a2",
        "blobs/facts/fact_a3.json": b"blob-a3",
        "blobs/facts/fact_a4.json": b"blob-a4",
        "blobs/facts/fact_a5.json": b"blob-a5",
        "blobs/facts/fact_exp.json": b"blob-exp",
        "blobs/facts/fact_dead.json": b"blob-dead",
    }
    incoming: dict[str, bytes] = {
        "packages-alpha.json": _oid("cur_new", _cov_row("c_new", ("fact_new",))),
        "blobs/facts/fact_new.json": b"blob-new",
    }

    kept_oids, new_texts = _proved._merge_parts_entries_for_promotion(
        existing, incoming, _read_text, stamp=stamp, now=now
    )
    assert new_texts == {}

    # Current row updated; demoted current + 1 young + 3 newest aged = 5 kept.
    assert kept_oids["packages-alpha.json"] == b"cur_new"
    assert f"{stamp}.c_old.packages-alpha.json" in kept_oids
    kept_rows = [
        name
        for name in kept_oids
        if not name.startswith("blobs/") and name.count(".") > 1
    ]
    assert len(kept_rows) == 5
    kept_closures = {name.split(".")[1] for name in kept_rows}
    assert kept_closures == {"c_old", "c_y1", "c_a1", "c_a2", "c_a3"}

    # Live blobs for surviving current + kept rows stay 100% intact; orphaned blobs go.
    surviving_blobs = {name for name in kept_oids if name.startswith("blobs/")}
    assert surviving_blobs == {
        "blobs/facts/fact_new.json",
        "blobs/facts/fact_old.json",
        "blobs/facts/fact_y1.json",
        "blobs/facts/fact_a1.json",
        "blobs/facts/fact_a2.json",
        "blobs/facts/fact_a3.json",
    }


def test_merge_parts_entries_preserves_nested_rollup_rows_and_their_blobs() -> None:
    """Promotion preserves nested rows (e.g. rollups/) and blobs they reference."""
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    texts: dict[bytes, str] = {}

    def _oid(label: str, content: str) -> bytes:
        oid = label.encode("utf-8")
        texts[oid] = content
        return oid

    def _rollup(pkg: str, fact: str) -> str:
        return json.dumps(
            {
                "package": pkg,
                "units": {f"{pkg}/tests/test_a.py": "k1"},
                "parts": [
                    {"format": 3, "files": {f"{pkg}/src/mod.py": {"facts": fact}}}
                ],
            },
            sort_keys=True,
        )

    existing = {
        "packages-base.json": _oid("cur_base", _cov_row("cb", ("fact_base",))),
        "rollups/packages-base.json": _oid(
            "rollup_base", _rollup("packages/base", "fact_base_rollup")
        ),
        "rollups/packages-top.json": _oid(
            "rollup_top_old", _rollup("packages/top", "fact_top_old")
        ),
        "blobs/facts/fact_base.json": b"b-base",
        "blobs/facts/fact_base_rollup.json": b"b-base-r",
        "blobs/facts/fact_top_old.json": b"b-top-old",
    }
    incoming = {
        "packages-top.json": _oid("cur_top", _cov_row("ct", ("fact_top_new",))),
        "rollups/packages-top.json": _oid(
            "rollup_top_new", _rollup("packages/top", "fact_top_new")
        ),
        "blobs/facts/fact_top_new.json": b"b-top-new",
    }
    kept_oids, new_texts = _proved._merge_parts_entries_for_promotion(
        existing, incoming, lambda oid: texts[oid], stamp=stamp, now=now
    )
    assert new_texts == {}
    assert kept_oids["rollups/packages-base.json"] == b"rollup_base"
    assert kept_oids["rollups/packages-top.json"] == b"rollup_top_new"
    assert "blobs/facts/fact_base_rollup.json" in kept_oids
    assert "blobs/facts/fact_top_new.json" in kept_oids
    assert "blobs/facts/fact_top_old.json" not in kept_oids


def test_merge_parts_entries_for_promotion_prunes_rows_outside_valid_rows() -> None:
    """valid_rows demotes stale current rows and drops closureless ones."""
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    texts: dict[bytes, str] = {}

    def _oid(label: str, text: str) -> bytes:
        raw = label.encode("utf-8")
        texts[raw] = text
        return raw

    def _read_text(oid: bytes) -> str:
        return texts[oid]

    existing: dict[str, bytes] = {
        "packages-live.json": _oid("live_old", _cov_row("c_live_1", ("f_live_1",))),
        "packages-deleted.json": _oid("del_row", _cov_row("c_del", ("f_del",))),
        "tests.json": _oid("legacy_row", json.dumps({"unit": "tests", "parts": []})),
        "blobs/facts/f_live_1.json": b"blob-live-1",
        "blobs/facts/f_del.json": b"blob-del",
        "blobs/facts/f_orphan.json": b"blob-orphan",
    }
    incoming: dict[str, bytes] = {
        "packages-live.json": _oid("live_new", _cov_row("c_live_2", ("f_live_2",))),
        "packages-stale-incoming.json": _oid(
            "stale_in", _cov_row("c_stale_in", ("f_stale_in",))
        ),
        "blobs/facts/f_live_2.json": b"blob-live-2",
        "blobs/facts/f_stale_in.json": b"blob-stale-in",
    }

    # Without valid_rows, existing rows absent from incoming remain current.
    unpruned, _ = _proved._merge_parts_entries_for_promotion(
        existing, incoming, _read_text, stamp=stamp, now=now
    )
    assert "packages-deleted.json" in unpruned
    assert "tests.json" in unpruned

    # With valid_rows, only valid current rows stay current; rows with a closure
    # demote to kept rows (preserving their blobs while kept) and rows without a
    # closure drop outright.
    pruned, new_texts = _proved._merge_parts_entries_for_promotion(
        existing,
        incoming,
        _read_text,
        stamp=stamp,
        now=now,
        valid_rows=frozenset({"packages-live.json"}),
    )
    assert new_texts == {}
    current_names = {
        name
        for name in pruned
        if not name.startswith("blobs/") and name.count(".") == 1
    }
    assert current_names == {"packages-live.json"}
    assert f"{stamp}.c_del.packages-deleted.json" in pruned
    assert f"{stamp}.c_stale_in.packages-stale-incoming.json" in pruned
    assert not any(name.endswith("tests.json") for name in pruned)
    assert "blobs/facts/f_del.json" in pruned
    assert "blobs/facts/f_stale_in.json" in pruned
    assert "blobs/facts/f_orphan.json" not in pruned


def test_merge_parts_entries_skips_unchanged_closures_branch_kept_and_young_dups() -> (
    None
):
    """Unchanged closures never demote, branch kept rows drop, young dups collapse."""
    now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    texts: dict[bytes, str] = {}
    read_calls: list[bytes] = []

    def _oid(label: str, text: str) -> bytes:
        raw = label.encode("utf-8")
        texts[raw] = text
        return raw

    def _read_text(oid: bytes) -> str:
        read_calls.append(oid)
        return texts[oid]

    def _ts(delta: timedelta) -> str:
        return (now - delta).strftime("%Y%m%dT%H%M%SZ")

    # Main holds:
    # - packages-carried.json at c_same with fact_same (carried untouched on PR, only
    #   outer `when` metadata differs -> main's exact OID must stand, zero demotion)
    # - packages-remeasured.json at c_rem with fact_rem_old (re-measured at same closure
    #   c_rem with fact_rem_new -> incoming OID wins, still zero kept-row demotion)
    # - 3 young (<2h) duplicate stamps of (packages-alpha, c_dup) -> newest survives
    existing: dict[str, bytes] = {
        "packages-carried.json": _oid(
            "carried_main",
            json.dumps(
                {
                    "unit": "packages/carried",
                    "closure": "c_same",
                    "when": "t0",
                    "parts": [
                        {
                            "format": 3,
                            "files": {"a.py": {"facts": "fact_same", "lines": [1, 2]}},
                        }
                    ],
                }
            ),
        ),
        "packages-remeasured.json": _oid(
            "rem_main", _cov_row("c_rem", ("fact_rem_old",))
        ),
        f"{_ts(timedelta(minutes=10))}.c_dup.packages-alpha.json": _oid(
            "dup_newest", _cov_row("c_dup", ("fact_dup",))
        ),
        f"{_ts(timedelta(minutes=25))}.c_dup.packages-alpha.json": _oid(
            "dup_mid", _cov_row("c_dup", ("fact_dup",))
        ),
        f"{_ts(timedelta(minutes=40))}.c_dup.packages-alpha.json": _oid(
            "dup_oldest", _cov_row("c_dup", ("fact_dup",))
        ),
        "blobs/facts/fact_same.json": b"blob-same",
        "blobs/facts/fact_rem_old.json": b"blob-rem-old",
        "blobs/facts/fact_dup.json": b"blob-dup",
    }
    incoming: dict[str, bytes] = {
        "packages-carried.json": _oid(
            "carried_pr",
            json.dumps(
                {
                    "unit": "packages/carried",
                    "closure": "c_same",
                    "when": "t1",
                    "parts": [
                        {
                            "format": 3,
                            "files": {"a.py": {"facts": "fact_same", "lines": [1, 2]}},
                        }
                    ],
                }
            ),
        ),
        "packages-remeasured.json": _oid(
            "rem_pr", _cov_row("c_rem", ("fact_rem_new",))
        ),
        # Branch-local draft kept row and its exclusive draft facts blob must NOT land.
        f"{_ts(timedelta(minutes=5))}.c_pr_draft.packages-carried.json": _oid(
            "pr_draft_kept", _cov_row("c_pr_draft", ("fact_pr_draft",))
        ),
        "blobs/facts/fact_rem_new.json": b"blob-rem-new",
        "blobs/facts/fact_pr_draft.json": b"blob-pr-draft",
    }

    merged, new_texts = _proved._merge_parts_entries_for_promotion(
        existing, incoming, _read_text, stamp=stamp, now=now
    )
    assert new_texts == {}
    # Main's existing OID preserved for unchanged payload; incoming OID used when
    # payload changed at same closure; neither created a kept row!
    assert merged["packages-carried.json"] == b"carried_main"
    assert merged["packages-remeasured.json"] == b"rem_pr"
    kept_names = [
        name for name in merged if not name.startswith("blobs/") and name.count(".") > 1
    ]
    assert kept_names == [f"{_ts(timedelta(minutes=10))}.c_dup.packages-alpha.json"]
    # Draft PR blob and replaced rem_old blob are pruned; live blobs stay.
    surviving_blobs = {name for name in merged if name.startswith("blobs/")}
    assert surviving_blobs == {
        "blobs/facts/fact_same.json",
        "blobs/facts/fact_rem_new.json",
        "blobs/facts/fact_dup.json",
    }

    # Early-exit check: when current rows already reference every blob, kept rows are
    # never even decoded.
    read_calls.clear()
    no_orphan_existing = {
        "packages-carried.json": existing["packages-carried.json"],
        f"{_ts(timedelta(minutes=10))}.c_dup.packages-alpha.json": b"untracked_kept",
        "blobs/facts/fact_same.json": b"blob-same",
    }
    fast_merged, _ = _proved._merge_parts_entries_for_promotion(
        no_orphan_existing, {}, _read_text, stamp=stamp, now=now
    )
    assert b"untracked_kept" not in read_calls
    assert "blobs/facts/fact_same.json" in fast_merged


def test_sweep_proved_store_demotes_stale_main_rows_and_dedups_young_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sweep_proved_store demotes stale main rows via valid-rows and dedups <2h kept."""
    from livery.workshop import _queries

    work, store = _init_repo_with_remote(tmp_path)
    leg = "check-ubuntu-latest-3.14"
    main_ref = _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
    branch_ref = _proved.PROVED_PARTS.series("coverage", "feat-demo", leg).ref
    now = datetime(2026, 12, 16, 16, 0, 0, tzinfo=UTC)

    def _ts(delta: timedelta) -> str:
        return (now - delta).strftime("%Y%m%dT%H%M%SZ")

    assert (
        git.put(
            store,
            main_ref,
            {
                "packages-alpha.json": _cov_row("c_live", ("f_live",)),
                "packages-deleted.json": _cov_row("c_del", ("f_del",)),
                "tests.json": json.dumps({"unit": "tests", "parts": []}),
                f"{_ts(timedelta(minutes=10))}.c_dup.packages-alpha.json": _cov_row(
                    "c_dup", ("f_dup",)
                ),
                f"{_ts(timedelta(minutes=25))}.c_dup.packages-alpha.json": _cov_row(
                    "c_dup", ("f_dup_old",)
                ),
                "blobs/facts/f_live.json": '{"live":1}',
                "blobs/facts/f_del.json": '{"del":1}',
                "blobs/facts/f_dup.json": '{"dup":1}',
                "blobs/facts/f_dup_old.json": '{"dup_old":1}',
            },
            message="seed main parts with stale and young-dup rows",
        )
        == ""
    )
    # Branch ref has an extra unit not on main; sweep must NOT apply main's valid_rows
    # to feature-branch refs.
    assert (
        git.put(
            store,
            branch_ref,
            {
                "packages-new-on-branch.json": _cov_row("c_br", ("f_br",)),
                "blobs/facts/f_br.json": '{"br":1}',
            },
            message="seed branch parts",
        )
        == ""
    )

    real_answer = _queries.answer

    def _fake_answer(root: Path, query: object) -> object:
        if query is _queries.PROVED_PARTS_VALID_ROWS:
            return {"coverage": lambda _r, *, leg: frozenset({"packages-alpha.json"})}
        return real_answer(root, query)  # type: ignore[arg-type]

    monkeypatch.setattr(_queries, "answer", _fake_answer)

    dry = _proved.sweep_proved_store(
        work, remote=True, dry_run=True, now=now, store=store
    )
    assert any("would demote 1 stale current part(s)" in ln for ln in dry)
    assert any("would drop 1 stale current part(s)" in ln for ln in dry)
    assert any("would drop 1 expired kept part(s)" in ln for ln in dry)
    assert any("would drop 1 unreferenced part blob(s)" in ln for ln in dry)

    lines = _proved.sweep_proved_store(
        work, remote=True, dry_run=False, now=now, store=store
    )
    assert any("demoted 1 stale current part(s)" in ln for ln in lines)
    assert any("dropped 1 stale current part(s)" in ln for ln in lines)
    assert any("dropped 1 expired kept part(s)" in ln for ln in lines)
    assert any("dropped 1 unreferenced part blob(s)" in ln for ln in lines)

    after_main = git.read(store, main_ref)
    assert after_main.files is not None
    main_current = {
        n for n in after_main.files if not n.startswith("blobs/") and n.count(".") == 1
    }
    assert main_current == {"packages-alpha.json"}
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    assert f"{stamp}.c_del.packages-deleted.json" in after_main.files
    assert f"{_ts(timedelta(minutes=10))}.c_dup.packages-alpha.json" in after_main.files
    assert (
        f"{_ts(timedelta(minutes=25))}.c_dup.packages-alpha.json"
        not in after_main.files
    )
    assert "blobs/facts/f_del.json" in after_main.files
    assert "blobs/facts/f_dup_old.json" not in after_main.files

    after_branch = git.read(store, branch_ref)
    assert after_branch.files is not None
    assert "packages-new-on-branch.json" in after_branch.files

    # Immediate second sweep is a no-op.
    assert (
        _proved.sweep_proved_store(
            work, remote=True, dry_run=False, now=now, store=store
        )
        == []
    )


def test_sweep_proved_store_caps_kept_parts_and_prunes_orphan_part_blobs(
    tmp_path: Path,
) -> None:
    """sweep_proved_store enforces kept cap, 2h floor, and drops orphan part blobs."""
    work, store = _init_repo_with_remote(tmp_path)
    leg = "check-ubuntu-latest-3.14"
    parts_ref = _proved.PROVED_PARTS.series("coverage", _proved.MAIN, leg).ref
    now = datetime(2026, 12, 15, 14, 0, 0, tzinfo=UTC)

    def _ts(delta: timedelta) -> str:
        return (now - delta).strftime("%Y%m%dT%H%M%SZ")

    # Seed current row + 6 young (<2h) rows for unit A (all 6 must stay!) +
    # 2 aged rows for unit A (must drop since K=6 >= 5) +
    # 7 aged rows for unit B (newest 5 stay, oldest 2 drop) +
    # live & orphaned blobs/facts/*.json!
    seed_files: dict[str, str] = {
        "packages-alpha.json": _cov_row("cur_a", ("live_cur_a",)),
        "packages-beta.json": _cov_row("cur_b", ("live_cur_b",)),
        "blobs/facts/live_cur_a.json": '{"a":0}',
        "blobs/facts/live_cur_b.json": '{"b":0}',
        "blobs/facts/orphan_never_referenced.json": '{"dead":1}',
    }
    for i in range(1, 7):
        seed_files[f"{_ts(timedelta(minutes=15 * i))}.ya{i}.packages-alpha.json"] = (
            _cov_row(f"ya{i}", (f"fact_ya{i}",))
        )
        seed_files[f"blobs/facts/fact_ya{i}.json"] = f'{{"ya":{i}}}'
    for i in range(1, 3):
        seed_files[f"{_ts(timedelta(hours=2 + i))}.aa{i}.packages-alpha.json"] = (
            _cov_row(f"aa{i}", (f"fact_aa{i}",))
        )
        seed_files[f"blobs/facts/fact_aa{i}.json"] = f'{{"aa":{i}}}'
    for i in range(1, 8):
        seed_files[f"{_ts(timedelta(hours=2 + i))}.ab{i}.packages-beta.json"] = (
            _cov_row(f"ab{i}", (f"fact_ab{i}",))
        )
        seed_files[f"blobs/facts/fact_ab{i}.json"] = f'{{"ab":{i}}}'

    assert git.put(store, parts_ref, seed_files, message="seed bounded parts") == ""

    # Dry run reports drops without modifying ref.
    dry = _proved.sweep_proved_store(
        work, remote=True, dry_run=True, now=now, store=store
    )
    assert any("would drop 4 expired kept part(s)" in ln for ln in dry)
    assert any("would drop 5 unreferenced part blob(s)" in ln for ln in dry)
    before = git.read(store, parts_ref)
    assert before.files is not None and len(before.files) == len(seed_files)

    # Live sweep drops the 4 excess kept rows and 5 orphaned blobs in one commit.
    lines = _proved.sweep_proved_store(
        work, remote=True, dry_run=False, now=now, store=store
    )
    assert any("dropped 4 expired kept part(s)" in ln for ln in lines)
    assert any("dropped 5 unreferenced part blob(s)" in ln for ln in lines)

    after = git.read(store, parts_ref)
    assert after.files is not None
    # All 6 young (<2h) rows for alpha stay; both aged rows for alpha gone.
    alpha_kept = [n for n in after.files if n.endswith(".packages-alpha.json")]
    assert len(alpha_kept) == 6
    assert {n.split(".")[1] for n in alpha_kept} == {f"ya{i}" for i in range(1, 7)}
    # Newest 5 aged rows for beta (ab1..ab5) stay; ab6 & ab7 gone.
    beta_kept = [n for n in after.files if n.endswith(".packages-beta.json")]
    assert len(beta_kept) == 5
    assert {n.split(".")[1] for n in beta_kept} == {f"ab{i}" for i in range(1, 6)}
    # Orphan blobs (orphan_never_referenced, fact_aa1..2, fact_ab6..7) are gone;
    # every live blob for surviving current and kept rows stays intact.
    blobs_after = {n for n in after.files if n.startswith("blobs/")}
    expected_blobs = (
        {"blobs/facts/live_cur_a.json", "blobs/facts/live_cur_b.json"}
        | {f"blobs/facts/fact_ya{i}.json" for i in range(1, 7)}
        | {f"blobs/facts/fact_ab{i}.json" for i in range(1, 6)}
    )
    assert blobs_after == expected_blobs

    # Idempotent second sweep.
    assert (
        _proved.sweep_proved_store(
            work, remote=True, dry_run=False, now=now, store=store
        )
        == []
    )


# --- 2. Local proved-local green reuse on historically flaky units ------------


def test_local_proved_green_reuses_historically_flaky_main_unit_but_ci_reruns(
    tmp_path: Path,
) -> None:
    """Desk proved-local green overrides main flaky; CI and local flaky still rerun."""
    work, ci_store = _init_repo_with_remote(tmp_path)
    desk_store = _desk_store(work)
    packages = discover_packages(work)
    ctx = PhaseContext(root=work, packages=packages)
    step = StepRecord("fake", "test", lambda c: None, scope=PACKAGE)
    fp = _proved.step_fingerprint(step, ctx, "packages/alpha")
    unit = _proved.unit_id(step.name, "packages/alpha")

    ci_plat = _proved.Platform(
        os="ubuntu-latest", image="ubuntu24:20261204.1", python="3.14.6"
    )
    desk_plat = _proved.Platform(os="linux", image="6.8.0", python="3.14.2")
    leg = "check-ubuntu-latest-3-14"

    # Seed main with a historically flaky unit (green=1, red=1) for fp.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=step.name,
                    target="packages/alpha",
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=ci_plat,
                    run="9101",
                    sha="1" * 40,
                    branch="main",
                ),
                _proved.Observation(
                    step=step.name,
                    target="packages/alpha",
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=ci_plat,
                    run="9102",
                    sha="1" * 40,
                    branch="main",
                ),
            ],
            base=_proved.MAIN,
            leg=leg,
            store=ci_store,
        )
        == ""
    )
    # Mirror main into the desk's fetched namespace so desk lookup sees proved/main/*.
    git.fetch_store(desk_store, series=(), prefixes=("proved/main/",))

    # 1. Before running locally, desk sees main's flaky row and MUST run the unit.
    primary0, branch0, why0 = _proved.lookup_proved_rows_for_decision(
        work, run=None, platform=desk_plat, store=desk_store
    )
    assert why0 == ""
    d0 = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=primary0,
        branch_rows=branch0,
        platform=desk_plat,
        exact_image=False,
    )
    assert d0.proved == frozenset()
    assert d0.running == ((step, "packages/alpha", "flaky"),)

    # 2. Developer runs locally and unit passes cleanly -> written to proved-local.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=step.name,
                    target="packages/alpha",
                    verdict=_proved.GREEN,
                    fingerprint=fp,
                    platform=desk_plat,
                )
            ],
            local=True,
            store=desk_store,
        )
        == ""
    )

    # Now desk lookup + decide_units reuses proved-local green despite main's flaky.
    primary1, branch1, why1 = _proved.lookup_proved_rows_for_decision(
        work, run=None, platform=desk_plat, store=desk_store
    )
    assert why1 == ""
    d1 = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=primary1,
        branch_rows=branch1,
        platform=desk_plat,
        exact_image=False,
    )
    assert d1.proved == frozenset({unit})
    assert d1.running == ()
    assert d1.copied == ()
    assert d1.matched_branches == ()

    # 3. Inside CI (exact_image=True, or remote branch_rows with exact_image=False),
    # flaky on main still forces a rerun.
    main_run = RunContext(
        "github", "9200", "push", "refs/heads/main", head_sha="2" * 40, leg=leg
    )
    ci_primary, ci_branch, ci_why = _proved.lookup_proved_rows_for_decision(
        work, run=main_run, platform=ci_plat, store=ci_store
    )
    assert ci_why == ""
    d_ci = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=ci_primary,
        branch_rows=ci_branch,
        platform=ci_plat,
        exact_image=True,
    )
    assert d_ci.proved == frozenset()
    assert d_ci.running == ((step, "packages/alpha", "flaky"),)

    # Remote branch green + main flaky still reruns even with exact_image=False.
    remote_green = _proved.UnitRow(
        unit=unit,
        step=step.name,
        target="packages/alpha",
        platform=ci_plat,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.GREEN,
                counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
                run="9201",
                branch="feat/x",
                when="2026-12-15T10:00:00+00:00",
                platform=ci_plat,
            ),
        ),
    )
    d_sharded_ci = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=ci_primary,
        branch_rows={unit: [("feat-x", remote_green)]},
        platform=ci_plat,
        exact_image=False,
    )
    assert d_sharded_ci.proved == frozenset()
    assert d_sharded_ci.running == ((step, "packages/alpha", "flaky"),)

    # 4. If proved-local itself records red on the same fingerprint, it is locally
    # flaky and still reruns on the desk.
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step=step.name,
                    target="packages/alpha",
                    verdict=_proved.RED,
                    fingerprint=fp,
                    platform=desk_plat,
                )
            ],
            local=True,
            store=desk_store,
        )
        == ""
    )
    primary2, branch2, why2 = _proved.lookup_proved_rows_for_decision(
        work, run=None, platform=desk_plat, store=desk_store
    )
    assert why2 == ""
    d_local_flaky = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows=primary2,
        branch_rows=branch2,
        platform=desk_plat,
        exact_image=False,
    )
    assert d_local_flaky.proved == frozenset()
    assert d_local_flaky.running == ((step, "packages/alpha", "flaky"),)

    # 5. Clean green on main MUST NOT hide a local red failure on the same fingerprint.
    clean_main = _proved.UnitRow(
        unit=unit,
        step=step.name,
        target="packages/alpha",
        platform=ci_plat,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.GREEN,
                counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
                run="9300",
                branch="main",
                when="2026-12-15T11:00:00+00:00",
                platform=ci_plat,
            ),
        ),
    )
    local_red = _proved.UnitRow(
        unit=unit,
        step=step.name,
        target="packages/alpha",
        platform=desk_plat,
        entries=(
            _proved.ReadSetEntry(
                fingerprint=fp,
                verdict=_proved.RED,
                counts={"green": 0, "red": 1, "skipped": 0, "unfinished": 0},
                when="2026-12-15T11:05:00+00:00",
                platform=desk_plat,
            ),
        ),
    )
    d_local_red = _proved.decide_units(
        ctx,
        candidate_units=[(step, "packages/alpha")],
        primary_rows={unit: [clean_main]},
        branch_rows={unit: [(_proved.LOCAL.name, local_red)]},
        platform=desk_plat,
        exact_image=False,
    )
    assert d_local_red.proved == frozenset()
    assert d_local_red.running == ((step, "packages/alpha", "verdict is red"),)


def test_sweep_proved_store_preserves_counterparts_on_degraded_main_leg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Degraded main legs keep live counterparts while demoting deleted files."""
    from livery.workshop import _degrade, _queries

    work, store = _init_repo_with_remote(tmp_path)
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n',
        encoding="utf-8",
    )
    alpha_dir = work / "packages" / "alpha"
    (alpha_dir / "tests").mkdir(parents=True, exist_ok=True)
    (alpha_dir / "workshop.toml").write_text('name = "alpha"\nextensions = []\n')
    live_item = "packages/alpha/tests/test_live.py"
    (work / live_item).write_text("def test_live(): pass\n", encoding="utf-8")

    mac_leg = "check-macos-latest-3.14"
    mac_ref = _proved.PROVED_PARTS.series("coverage", _proved.MAIN, mac_leg).ref
    now = datetime(2026, 12, 17, 4, 0, 0, tzinfo=UTC)

    assert (
        git.put(
            store,
            mac_ref,
            {
                "packages-alpha-tests-test_live-py.json": json.dumps(
                    {
                        "unit": live_item,
                        "closure": "c_item",
                        "parts": [
                            {
                                "format": 3,
                                "files": {"a.py": {"facts": "f_item"}},
                            }
                        ],
                    }
                ),
                "packages-alpha-tests-test_deleted-py.json": json.dumps(
                    {
                        "unit": "packages/alpha/tests/test_deleted.py",
                        "closure": "c_gone",
                        "parts": [
                            {
                                "format": 3,
                                "files": {"a.py": {"facts": "f_gone"}},
                            }
                        ],
                    }
                ),
                "blobs/facts/f_item.json": '{"item":1}',
                "blobs/facts/f_gone.json": '{"gone":1}',
            },
            message="seed degraded macos main ref",
        )
        == ""
    )

    monkeypatch.setenv("LIVERY_SKIP_RUNNERS", "macos-latest@2099-01-01T00:00:00Z")
    assert _degrade.active_degraded_runners(work)

    real_answer = _queries.answer

    def _valid_rows_only_whole_suite(subject: Any, query: Any, **kw: Any) -> Any:
        if query == _queries.PROVED_PARTS_VALID_ROWS:
            return {"coverage": lambda _r, leg="": frozenset({"packages-alpha.json"})}
        return real_answer(subject, query, **kw)

    monkeypatch.setattr(_queries, "answer", _valid_rows_only_whole_suite)
    _proved.sweep_proved_store(work, store=store, now=now)

    listing = git.read(store, mac_ref, only=lambda _n: False)
    assert not listing.failed
    names = set(listing.names)
    # Live item counterpart stayed as a current row on the degraded leg; deleted item
    # was demoted to a stamped kept row!
    assert "packages-alpha-tests-test_live-py.json" in names
    assert "packages-alpha-tests-test_deleted-py.json" not in names
    assert any(
        n.endswith(".c_gone.packages-alpha-tests-test_deleted-py.json") for n in names
    )
