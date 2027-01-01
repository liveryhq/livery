"""CI affected-legs contract, empty-shard marker, and leg scope / proving branch."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from livery import git
from livery.workshop import _proved, _quality, _scope, _shard, verified_branch
from livery.workshop._ci_context import RunContext
from livery.workshop._scope import leg_scope


def _root(tmp_path: Path, ci: str, listed: str = "[]") -> Path:
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "workshop.toml").write_text(
        f'[workspace]\nextensions = {listed}\n\n[forge]\nkind = "gitea"\n\n[ci]\n{ci}'
    )
    return tmp_path


def _run(event: str, base: str, leg: str = "check-a") -> RunContext:
    return RunContext("gitea", "7", event, "refs/pull/3/merge", "a" * 40, base, leg=leg)


def _refusal(action: Callable[[], object]) -> str:
    with pytest.raises(BaseException) as caught:
        action()
    return str(caught.value)


# --- refusals and fallbacks first ------------------------------------------


def test_a_non_boolean_key_refuses_naming_it(tmp_path: Path) -> None:
    root = _root(tmp_path, 'affected-legs = "yes"\n')
    message = _refusal(lambda: _quality.affected_legs(root))
    assert "ci.affected-legs is a string ('yes'); it takes true or false" in message


def test_ci_affected_base_refuses_outside_ci_without_key_or_off_pull_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declared = _root(tmp_path / "on", "affected-legs = true\n")
    undeclared = _root(tmp_path / "off", 'runners = ["ubuntu-latest"]\n')
    assert _quality.ci_affected_base(declared, None) == ""
    assert _quality.ci_affected_base(undeclared, _run("pull_request", "main")) == ""
    assert _quality.ci_affected_base(declared, _run("push", "")) == ""
    assert capsys.readouterr().out == ""
    assert _quality.ci_affected_base(declared, _run("workflow_dispatch", "")) == ""
    assert "a workflow_dispatch run pays the full gate" in capsys.readouterr().out
    assert _quality.ci_affected_base(declared, _run("pull_request", "")) == ""
    assert "names no base branch; full gate" in capsys.readouterr().out
    assert _quality.ci_affected_base(declared, _run("pull_request", "main")) == "main"


def test_leg_scope_reads_unknown_when_missing_or_corrupt_and_round_trips(
    tmp_path: Path,
) -> None:
    assert leg_scope(tmp_path) == _scope.LegScope("unknown")
    (tmp_path / _scope.MARKER).write_text("{not json")
    assert leg_scope(tmp_path) == _scope.LegScope("unknown")
    (tmp_path / _scope.MARKER).write_text("[]")
    assert leg_scope(tmp_path) == _scope.LegScope("unknown")

    _scope.write_marker(
        tmp_path,
        _scope.AFFECTED,
        ("packages/a",),
        leg="check-a",
        base_tree="b" * 40,
        branch="feat/demo",
    )
    assert leg_scope(tmp_path) == _scope.LegScope(
        scope=_scope.AFFECTED,
        packages=("packages/a",),
        leg="check-a",
        base_tree="b" * 40,
        branch="feat/demo",
    )
    assert verified_branch(tmp_path) == _scope.VerifiedBranch("feat/demo")


def test_verified_branch_reports_reason_when_store_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        _proved, "proving_branch", lambda root: ("", "proved: keys could not be listed")
    )
    found = verified_branch(tmp_path)
    assert found.branch == ""
    assert "could not be listed" in found.reason


def test_a_shard_that_skips_as_proved_leaves_the_record_of_an_empty_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path, "affected-legs = true\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "seed"], cwd=root, check=True)
    monkeypatch.setattr("livery.workshop._quality.workspace_root", lambda: root)
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda: _run("pull_request", "main", leg="check-a-2of2"),
    )
    decision = _proved.UnitDecision(proved=frozenset({"drift.check@."}), running=())
    plat = _proved.Platform(os="Linux", image="img", python="3.14.0")
    monkeypatch.setattr(
        "livery.workshop._quality._proved_decision",
        lambda *a, **kw: (_quality._context(shard=_shard.Shard(2, 2)), decision, plat),
    )
    _quality.check()
    assert "skipping the gate" in capsys.readouterr().out
    assert leg_scope(root).scope == _scope.VERIFIED
    assert leg_scope(root).leg == "check-a-2of2"
    marker, why = _shard.read_shard(root)
    assert why == "" and marker is not None
    assert marker.shard == _shard.Shard(2, 2) and marker.items == ()
    assert marker.rows == () and marker.digest == _shard.files_digest(())
    assert marker.before == _shard.checkout_time(root)
    # One shard of one leaves none.
    (root / _shard.SHARD_FILE).unlink()
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context", lambda: _run("pull_request", "main")
    )
    monkeypatch.setattr(
        "livery.workshop._quality._proved_decision",
        lambda *a, **kw: (_quality._context(), decision, plat),
    )
    _quality.check()
    assert not (root / _shard.SHARD_FILE).exists()
    assert git.head_sha(root)
