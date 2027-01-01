"""Unit tests for desk store mirror auto-refresh (#4) and branch narrowing (#4A)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.git.testing import seeded
from livery.workshop import _proved, _quality, _steps, _sync
from livery.workshop._ci_context import RunContext
from livery.workshop._influence import InputEntry, Inputs
from livery.workshop._packages import Package
from livery.workshop._phases import PhaseContext
from livery.workshop._shard import ONE


def _build_git_ws(base: Path) -> None:
    bare = base / "origin.git"
    ws = base / "ws"
    subprocess.run(
        ["git", "init", "--bare", "--initial-branch=main", str(bare)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "clone", str(bare), str(ws)],
        check=True,
        capture_output=True,
    )
    for args in (
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.com"),
        ("config", "commit.gpgsign", "false"),
        ("checkout", "-B", "main"),
    ):
        subprocess.run(["git", *args], cwd=ws, check=True, capture_output=True)
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n',
        encoding="utf-8",
    )
    pkg = ws / "packages" / "alpha"
    (pkg / "src" / "alpha").mkdir(parents=True)
    (pkg / "workshop.toml").write_text('name = "alpha"\n', encoding="utf-8")
    (pkg / "src" / "alpha" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=ws, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "chore: seed"],
        cwd=ws,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=ws,
        check=True,
        capture_output=True,
    )


def _init_git_ws(tmp_path: Path) -> tuple[Path, Path]:
    seeded(_build_git_ws, tmp_path)
    bare = tmp_path / "origin.git"
    ws = tmp_path / "ws"
    return bare, ws


def _advance_origin(
    ws: Path, filename: str, content: str, *, branch: str = "main"
) -> str:
    (ws / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=ws, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", f"chore: update {filename}"],
        cwd=ws,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "origin", f"HEAD:{branch}"],
        cwd=ws,
        check=True,
        capture_output=True,
    )
    return git.head_sha(ws)


# --- #4: ensure_fresh_desk_mirror -----------------------------------------


def test_ensure_fresh_desk_mirror_fetches_only_when_origin_advances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _bare, ws = _init_git_ws(tmp_path)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    monkeypatch.setattr("livery.footman.dry_run", lambda: False)

    calls: list[Path] = []

    def _fake_fetch(
        _store: object,
        *,
        series: tuple[str, ...] = (),
        prefixes: tuple[str, ...] = (),
        branches: bool = False,
    ) -> git.Fetched:
        del series, prefixes, branches
        calls.append(ws)
        return git.Fetched(held=1, changed=1, why="")

    monkeypatch.setattr("livery.git.fetch_store", _fake_fetch)

    # First call: no stamp yet -> fetches once and writes stamp.
    assert _sync.ensure_fresh_desk_mirror(ws) is True
    assert len(calls) == 1
    assert "1 ref(s) changed" in capsys.readouterr().out
    stamp = _sync.mirror_stamp_path(ws)
    assert stamp is not None and stamp.is_file()
    first_sha = git.remote_head(ws, "main")
    assert stamp.read_text("utf-8").strip() == first_sha

    # Second call: origin/main unchanged -> zero fetches.
    assert _sync.ensure_fresh_desk_mirror(ws) is False
    assert len(calls) == 1

    # Advance origin/main -> fetches once and updates stamp.
    second_sha = _advance_origin(ws, "notes.md", "hello\n")
    assert _sync.ensure_fresh_desk_mirror(ws) is True
    assert len(calls) == 2
    assert stamp.read_text("utf-8").strip() == second_sha

    # Non-main base writes its own stamp file.
    assert _advance_origin(ws, "release.md", "rel\n", branch="release/1.0")
    assert _sync.ensure_fresh_desk_mirror(ws, base="release/1.0") is True
    rel_stamp = _sync.mirror_stamp_path(ws, base="release/1.0")
    assert rel_stamp is not None and rel_stamp.name == "store-mirror-release-1-0-sha"
    assert rel_stamp.is_file()

    # fetch_store failure prints reason and returns False without updating stamp.
    third_sha = _advance_origin(ws, "more.md", "more\n")
    monkeypatch.setattr(
        "livery.git.fetch_store",
        lambda *_a, **_kw: git.Fetched(held=0, changed=0, why="offline"),
    )
    assert _sync.ensure_fresh_desk_mirror(ws) is False
    assert "not fetched (offline)" in capsys.readouterr().out
    assert stamp.read_text("utf-8").strip() != third_sha


def test_ensure_fresh_desk_mirror_skips_in_ci_dry_run_and_non_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    non_git = tmp_path / "plain"
    non_git.mkdir()
    assert _sync.mirror_stamp_path(non_git) is None
    _sync._record_mirror_stamp(non_git)
    assert _sync.ensure_fresh_desk_mirror(non_git) is False

    _bare, ws = _init_git_ws(tmp_path)
    monkeypatch.setattr("livery.footman.dry_run", lambda: True)
    assert _sync.ensure_fresh_desk_mirror(ws) is False

    monkeypatch.setattr("livery.footman.dry_run", lambda: False)
    monkeypatch.setenv("CI", "true")
    assert _sync.ensure_fresh_desk_mirror(ws) is False

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda: RunContext(
            forge="github",
            run_id="1",
            event="pull_request",
            ref="refs/pull/1/merge",
            head_sha="a" * 40,
            base_ref="main",
        ),
    )
    assert _sync.ensure_fresh_desk_mirror(ws) is False

    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    monkeypatch.setattr(
        git,
        "remote_head",
        lambda *_a, **_kw: (_ for _ in ()).throw(git.GitError("bad")),
    )
    assert _sync.ensure_fresh_desk_mirror(ws) is False

    monkeypatch.setattr(git, "remote_head", lambda *_a, **_kw: "")
    _sync._record_mirror_stamp(ws)
    assert _sync.ensure_fresh_desk_mirror(ws) is False

    # Missing common dir after remote_head returns non-empty.
    monkeypatch.setattr(git, "remote_head", lambda *_a, **_kw: "a" * 40)
    monkeypatch.setattr("livery.workshop._sweep._common_git_dir", lambda _r: None)
    _sync._record_mirror_stamp(ws)
    assert _sync.ensure_fresh_desk_mirror(ws) is False


def test_fetch_origin_records_mirror_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bare, ws = _init_git_ws(tmp_path)
    monkeypatch.setattr(
        "livery.git.fetch_store",
        lambda *_a, **_kw: git.Fetched(held=2, changed=0, why=""),
    )
    assert _sync._fetch_origin(ws, ()) is True
    stamp = _sync.mirror_stamp_path(ws)
    assert stamp is not None
    assert stamp.read_text("utf-8").strip() == git.remote_head(ws, "main")


# --- #4A: _narrow_branch_decision -----------------------------------------


def _make_rec(
    name: str,
    phase: str,
    *,
    inputs: Inputs | None = None,
    extension: str = _steps.BASE_EXTENSION,
) -> _steps.StepRecord:
    step_name = name.split(".", 1)[1]
    return _steps.StepRecord(
        step=step_name,
        phase=phase,
        run=lambda _ctx: None,
        inputs=inputs,
        extension=extension,
    )


def test_narrow_branch_decision_notes_only_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _bare, ws = _init_git_ws(tmp_path)
    pkg = Package(
        name="alpha",
        path="packages/alpha",
        directory=ws / "packages" / "alpha",
        depends=(),
    )
    ctx = PhaseContext(root=ws, packages=(pkg,), shard=ONE)

    drift_rec = _make_rec(
        "drift.check",
        "drift",
        inputs=Inputs(reads=(InputEntry(channel="generated"),)),
    )
    layer_rec = _make_rec(
        "layering.graph",
        "layering",
        inputs=Inputs(reads=(InputEntry(set="graph"),)),
    )
    prose_rec = _make_rec(
        "lint.prose",
        "lint",
        inputs=Inputs(reads=(InputEntry(category="prose"),)),
    )
    always_rec = _make_rec(
        "security.always",
        "security",
        inputs=Inputs(always=True),
    )
    pkg_test_rec = _make_rec("test.unit", "test")
    pkg_test_b_rec = _make_rec("test.extra", "test")
    candidates = [
        (drift_rec, "."),
        (layer_rec, "."),
        (prose_rec, "."),
        (always_rec, "."),
        (pkg_test_rec, "packages/alpha"),
        (pkg_test_b_rec, "packages/alpha"),
    ]
    base_decision = _proved.UnitDecision(
        proved=frozenset(),
        running=tuple((rec, tgt, "no row") for rec, tgt in candidates),
    )

    # On main -> never narrows.
    got_ctx, got_dec = _quality._narrow_branch_decision(
        ws, ctx, candidates, base_decision, base="main", has_primary=True
    )
    assert got_dec == base_decision and got_ctx.changes is None

    # Feature branch with empty diff -> never narrows.
    subprocess.run(
        ["git", "checkout", "-b", "feat/notes"],
        cwd=ws,
        check=True,
        capture_output=True,
    )
    _, empty_dec = _quality._narrow_branch_decision(
        ws, ctx, candidates, base_decision, base="main", has_primary=True
    )
    assert empty_dec == base_decision

    # Add notes/-only change -> skips alpha tests, drift.check, layering.graph,
    # and lint.prose; keeps security.always.
    (ws / "notes").mkdir()
    (ws / "notes" / "plan.md").write_text("# Plan\n", encoding="utf-8")
    monkeypatch.setattr(_proved, "affected_recorded_items", lambda *_a, **_kw: ({}, ""))
    narrowed_ctx, narrowed_dec = _quality._narrow_branch_decision(
        ws, ctx, candidates, base_decision, base="main", has_primary=True
    )
    out = capsys.readouterr().out
    assert "branch: narrowed against origin/main; skipping 5 unaffected unit(s)" in out
    assert narrowed_ctx.changes is not None
    kept_ids = {_proved.unit_id(r.name, t) for r, t, _ in narrowed_dec.running}
    assert kept_ids == {"security.always@."}
    assert narrowed_dec.proved == frozenset(
        {
            "drift.check@.",
            "layering.graph@.",
            "lint.prose@.",
            "test.unit@packages/alpha",
            "test.extra@packages/alpha",
        }
    )

    # Recorded item hit wakes the owning package (atomic test suite reopens sibling).
    monkeypatch.setattr(
        _proved,
        "affected_recorded_items",
        lambda *_a, **_kw: ({"test.unit": ("packages/alpha/test_a.py",)}, ""),
    )
    _, woken_dec = _quality._narrow_branch_decision(
        ws, ctx, candidates, base_decision, base="main", has_primary=True
    )
    woken_ids = {_proved.unit_id(r.name, t) for r, t, _ in woken_dec.running}
    assert "test.unit@packages/alpha" in woken_ids
    assert "test.extra@packages/alpha" in woken_ids

    # Recorded item error (b_why) falls back to _classify_changes.
    monkeypatch.setattr(
        _proved,
        "affected_recorded_items",
        lambda *_a, **_kw: ({}, "corrupt"),
    )
    from livery.workshop import _plan

    monkeypatch.setattr(
        _plan,
        "_classify_changes",
        lambda *_a, **_kw: _plan._ChangeClassification(
            "full",
            skip_check=False,
            skip_docs=False,
            single_runner=False,
            skip_test=False,
        ),
    )
    _, why_dec = _quality._narrow_branch_decision(
        ws, ctx, candidates, base_decision, base="main", has_primary=True
    )
    why_ids = {_proved.unit_id(r.name, t) for r, t, _ in why_dec.running}
    assert "test.unit@packages/alpha" in why_ids

    # Provider closure touched & select() raising keep workspace steps.
    monkeypatch.setattr(_proved, "affected_recorded_items", lambda *_a, **_kw: ({}, ""))
    ext_rec = _make_rec(
        "lint.ext",
        "lint",
        extension="demo-ext",
        inputs=Inputs(reads=(InputEntry(category="source"),)),
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.extension_provider",
        lambda _ext, _pkgs: "packages/alpha",
    )
    monkeypatch.setattr(_plan, "_provider_closure_touched", lambda *_a, **_kw: True)
    _, touched_dec = _quality._narrow_branch_decision(
        ws,
        ctx,
        [(ext_rec, ".")],
        _proved.UnitDecision(proved=frozenset(), running=((ext_rec, ".", "no row"),)),
        base="main",
        has_primary=True,
    )
    assert len(touched_dec.running) == 1

    monkeypatch.setattr(_plan, "_provider_closure_touched", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        "livery.workshop._influence.select",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    _, err_dec = _quality._narrow_branch_decision(
        ws,
        ctx,
        [(ext_rec, ".")],
        _proved.UnitDecision(proved=frozenset(), running=((ext_rec, ".", "no row"),)),
        base="main",
        has_primary=True,
    )
    assert len(err_dec.running) == 1

    # Root workshop.toml edit forces aff is None -> zero narrowing.
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo-2"\nextensions = []\n',
        encoding="utf-8",
    )
    _, root_dec = _quality._narrow_branch_decision(
        ws, ctx, candidates, base_decision, base="main", has_primary=True
    )
    assert root_dec == base_decision

    # Git errors degrade safely without raising.
    monkeypatch.setattr(
        git,
        "changed_paths",
        lambda *_a, **_kw: (_ for _ in ()).throw(git.GitError("no diff")),
    )
    _, cp_err = _quality._narrow_branch_decision(
        ws, ctx, candidates, base_decision, base="main", has_primary=True
    )
    assert cp_err == base_decision

    monkeypatch.setattr(
        git,
        "current_branch",
        lambda _r: (_ for _ in ()).throw(git.GitError("no head")),
    )
    _, br_err = _quality._narrow_branch_decision(
        ws, ctx, candidates, base_decision, base="main", has_primary=True
    )
    assert br_err == base_decision


def test_proved_decision_calls_branch_narrowing_and_check_refreshes_mirror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bare, ws = _init_git_ws(tmp_path)
    monkeypatch.chdir(ws)
    monkeypatch.setattr(_quality, "workspace_root", lambda: ws)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)

    refreshed: list[str] = []

    def _fake_refresh(_r: Path, *, base: str = "main") -> bool:
        refreshed.append(base)
        return False

    monkeypatch.setattr(_sync, "ensure_fresh_desk_mirror", _fake_refresh)
    monkeypatch.setattr(_quality, "_run_check", lambda **_kw: None)

    # Normal desk check refreshes mirror; --full skips mirror refresh.
    _quality.check(base="develop")
    assert refreshed == ["develop"]
    _quality.check(full=True, base="develop")
    assert refreshed == ["develop"]

    # proved_decision forwards base & narrow_branch to _narrow_branch_decision.
    seen_bases: list[str] = []
    pkg = Package(
        name="alpha",
        path="packages/alpha",
        directory=ws / "packages" / "alpha",
        depends=(),
    )
    rec = _make_rec("test.unit", "test")
    monkeypatch.setattr(_quality, "_context", lambda **_kw: PhaseContext(ws, (pkg,)))
    monkeypatch.setattr(_quality, "_candidate_units", lambda *_a, **_kw: [(rec, ".")])
    monkeypatch.setattr(
        _proved,
        "lookup_proved_rows_for_decision",
        lambda *_a, **_kw: ({"other@.": []}, {}, ""),
    )
    monkeypatch.setattr(
        _proved,
        "decide_units",
        lambda *_a, **_kw: _proved.UnitDecision(
            proved=frozenset(), running=((rec, ".", "no row"),)
        ),
    )

    def _fake_narrow(
        _r: Path,
        c: PhaseContext,
        _cand: Any,
        d: Any,
        *,
        base: str,
        has_primary: bool,
    ) -> tuple[PhaseContext, Any]:
        seen_bases.append(f"{base}:{has_primary}")
        return c, d

    monkeypatch.setattr(_quality, "_narrow_branch_decision", _fake_narrow)
    got: Any = _quality.proved_decision(ws, run=None, trigger="", shard=ONE, base="dev")
    assert got is not None
    assert seen_bases == ["dev:True"]


def test_narrow_branch_decision_skips_zero_hit_test_dependents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Desk narrowing skips 1-hop ``test_dependents`` with 0 hit/AST tests."""
    from livery.workshop import _graph, _packages

    _bare, ws = _init_git_ws(tmp_path)
    subprocess.run(
        ["git", "checkout", "-b", "feat/dep-narrow"],
        cwd=ws,
        check=True,
        capture_output=True,
    )
    (ws / "packages" / "alpha" / "src").mkdir(parents=True, exist_ok=True)
    (ws / "packages" / "alpha" / "src" / "a.py").write_text("X = 2\n", encoding="utf-8")

    seed_pkg = Package(
        name="alpha",
        path="packages/alpha",
        directory=ws / "packages" / "alpha",
        depends=(),
    )
    consumer_pkg = Package(
        name="consumer",
        path="packages/consumer",
        directory=ws / "packages" / "consumer",
        depends=(_packages.Edge(path="packages/alpha", floor="", kind="test"),),
        test_selection="on",
    )
    ctx = PhaseContext(root=ws, packages=(seed_pkg, consumer_pkg), shard=ONE)
    test_rec = _make_rec("test.unit", "test")
    candidates = [(test_rec, "packages/alpha"), (test_rec, "packages/consumer")]
    decision = _proved.UnitDecision(
        proved=frozenset(),
        running=(
            (test_rec, "packages/alpha", "no row"),
            (test_rec, "packages/consumer", "no row"),
        ),
    )

    monkeypatch.setattr(_proved, "affected_recorded_items", lambda *_a, **_kw: ({}, ""))
    # Case 1: test_selection="on" with 0 recorded hits skips consumer test.
    monkeypatch.setattr(
        _graph,
        "affected_from_paths",
        lambda *_a, **_kw: _graph.Scope(
            packages=(seed_pkg, consumer_pkg),
            tests={},
            test_dependents=frozenset({"packages/consumer"}),
        ),
    )
    narrowed_ctx, narrowed_dec = _quality._narrow_branch_decision(
        ws, ctx, candidates, decision, base="main", has_primary=True
    )
    assert "packages/consumer" in narrowed_ctx.test_only_packages
    assert {_proved.unit_id(r.name, t) for r, t, _ in narrowed_dec.running} == {
        "test.unit@packages/alpha"
    }

    # Case 2: cold AST proved 0 test files -> skips consumer even without primary.
    monkeypatch.setattr(
        _graph,
        "affected_from_paths",
        lambda *_a, **_kw: _graph.Scope(
            packages=(seed_pkg, consumer_pkg),
            tests={"packages/consumer": ()},
            test_dependents=frozenset({"packages/consumer"}),
        ),
    )
    _, ast_dec = _quality._narrow_branch_decision(
        ws, ctx, candidates, decision, base="main", has_primary=False
    )
    assert {_proved.unit_id(r.name, t) for r, t, _ in ast_dec.running} == {
        "test.unit@packages/alpha"
    }
