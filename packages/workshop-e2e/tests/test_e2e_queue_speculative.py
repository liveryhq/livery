"""How the speculative scenario is chosen and wired, and what it refuses.

The rehearsals that land and cancel trains are in the files beside this one,
each on its own, so a run can spread them.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from livery import git
from livery.footman import Failed
from livery.workshop import (
    QUEUE_BRANCH_PREFIX,
    BatchProvenance,
    ProvedTree,
    state_store,
    write_batch_provenance,
)
from livery.workshop._proved import stamp_batch_proved_trees
from livery.workshop_e2e import _e2e
from workshop_e2e_speculative import git_at, speculative_workspace


def test_queue_speculative_scenario_selection_contract_and_eat_dev_wheels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Scenario selection, mode conflict refusals, and speculative contract wiring."""
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("queue-speculative,verified-skip")
    with pytest.raises(Failed, match="main-check = 'never'"):
        _e2e.scenarios_for("queue-speculative,develop")
    with pytest.raises(Failed, match="cannot run in the same pass"):
        _e2e.scenarios_for("queue,queue-speculative")
    with pytest.raises(Failed, match="cannot run in the same pass"):
        _e2e.scenarios_for("queue-batched,queue-speculative")

    assert _e2e.QUEUE_SPECULATIVE_SCENARIO not in _e2e.SETS["all"]
    spec_only = _e2e.scenarios_for("queue-speculative")
    assert [s.name for s in spec_only] == ["birth", "members", "queue-speculative"]
    assert not _e2e.daemon_needed(spec_only)

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "never"\n'
        '[queue]\nmode = "batched"\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="expected 'speculative'"):
        _e2e._require_queue_contract(tmp_path, expected_mode="speculative")  # pyright: ignore[reportPrivateUsage]
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["queue"]\n[ci]\nmain-check = "never"\n'
        '[queue]\nmode = "speculative"\n',
        encoding="utf-8",
    )
    _e2e._require_queue_contract(tmp_path, expected_mode="speculative")  # pyright: ignore[reportPrivateUsage]

    (tmp_path / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "ci-e2e-loop"\n'
        'extensions = ["python", "queue"]\n'
        "\n[toolroom]\n"
        'index = "https://tools.invalid/"\n'
        "\n[ci]\n"
        'runners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    lane = SimpleNamespace(
        url_var="LOOP_TEST_FORGE_URL",
        alias="http://forge.invalid:3000",
        index=lambda: "http://forge.invalid:3000/api/packages/livery/pypi/simple",
        publish=lambda: "http://forge.invalid:3000/api/packages/livery/pypi",
    )
    monkeypatch.setattr(_e2e, "_lane", lambda kind: lane)
    monkeypatch.setattr(_e2e, "_fresh_branch", lambda root, name: None)
    monkeypatch.setattr(_e2e, "_render_with_the_pass", lambda root: None)
    monkeypatch.setattr(_e2e, "_lock_pins", lambda root, pins: None)
    monkeypatch.setattr(_e2e, "_loop_fm", lambda root, *args, **kw: 0)
    monkeypatch.setattr(
        _e2e, "_listed_extensions", lambda root: frozenset({"python", "queue"})
    )
    monkeypatch.setattr(git, "is_clean", lambda root: True)
    monkeypatch.setattr(git, "head_sha", lambda root: "a" * 40)

    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True, queue_mode="speculative")  # pyright: ignore[reportPrivateUsage]
    contract = (tmp_path / "workshop.toml").read_text("utf-8")
    assert 'main-check = "never"\n' in contract
    assert 'mode = "speculative"\n' in contract
    assert "max-batch-size = 2\n" in contract
    assert "max-speculative = 2\n" in contract
    assert "batch-window-seconds = 0\n" in contract

    # Idempotent upgrade from batched mode keeps single key entries.
    (tmp_path / "workshop.toml").write_text(
        contract.replace('mode = "speculative"', 'mode = "batched"').replace(
            "max-speculative = 2\n", ""
        ),
        encoding="utf-8",
    )
    _e2e._eat_dev_wheels(tmp_path, {}, with_queue=True, queue_mode="speculative")  # pyright: ignore[reportPrivateUsage]
    upgraded = (tmp_path / "workshop.toml").read_text("utf-8")
    assert upgraded.count('mode = "speculative"') == 1
    assert upgraded.count("max-batch-size = 2") == 1
    assert upgraded.count("max-speculative = 2") == 1
    assert upgraded.count("batch-window-seconds = 0") == 1


def test_require_speculative_overlap_and_direct_proved_tree_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusal checks for speculative overlap and direct proved/trees helpers."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _origin, work = speculative_workspace(tmp_path, kind="gitea")
    base_sha = git.head_sha(work)
    base_tree = git_at(work, "rev-parse", f"{base_sha}:")

    # Refusal: fewer than 2 active livery-queue/* branches.
    with pytest.raises(Failed, match="expected at least 2 concurrent"):
        _e2e._require_speculative_overlap(work)  # pyright: ignore[reportPrivateUsage]

    b1 = f"{QUEUE_BRANCH_PREFIX}batch-111111111111"
    b2 = f"{QUEUE_BRANCH_PREFIX}batch-222222222222"
    git_at(work, "push", "-q", "origin", f"{base_sha}:refs/heads/{b1}")
    git_at(work, "push", "-q", "origin", f"{base_sha}:refs/heads/{b2}")

    # Refusal: branches exist but provenance missing.
    with pytest.raises(Failed, match="missing batch provenance"):
        _e2e._require_speculative_overlap(work)  # pyright: ignore[reportPrivateUsage]

    # Refusal: provenance exists but extra_bases does not chain train #1.
    assert not write_batch_provenance(
        work,
        BatchProvenance(
            batch_id="111111111111",
            branch=b1,
            base_sha=base_sha,
            members=(1, 2),
            member_bases=("a1", "a2"),
            expected_trees=(base_tree,),
        ),
    )
    assert not write_batch_provenance(
        work,
        BatchProvenance(
            batch_id="222222222222",
            branch=b2,
            base_sha=base_sha,
            members=(3, 4),
            member_bases=("a3", "a4"),
            expected_trees=(base_tree,),
        ),
    )
    with pytest.raises(Failed, match=r"BatchProvenance\.extra_bases"):
        _e2e._require_speculative_overlap(work)  # pyright: ignore[reportPrivateUsage]

    # Happy path: train #2 extra_bases names train #1.
    assert not write_batch_provenance(
        work,
        BatchProvenance(
            batch_id="222222222222",
            branch=b2,
            base_sha=base_sha,
            members=(3, 4),
            member_bases=("a3", "a4"),
            expected_trees=(base_tree,),
            extra_bases=(b1,),
        ),
    )
    assert _e2e._require_speculative_overlap(work) == (b1, b2)  # pyright: ignore[reportPrivateUsage]

    # Direct proved/trees refusals -> pass.
    with pytest.raises(Failed, match="missing from proved/trees"):
        _e2e._require_direct_proved_tree(work, sha=base_sha)  # pyright: ignore[reportPrivateUsage]

    store = state_store(work)
    trees_series = git.Series("proved/trees")
    wrong = ProvedTree(
        tree=base_tree,
        branch="livery-queue-batch-111111111111",
        run="1",
        sha=base_sha,
        legs=("ubuntu-latest-3.14",),
        kind="batch-member",
        batch_tree="f" * 40,
    )
    assert not trees_series.put(
        store, {f"{base_tree}.json": wrong.to_dict()}, message="test: wrong kind"
    )
    with pytest.raises(Failed, match="expected 'direct'"):
        _e2e._require_direct_proved_tree(work, sha=base_sha)  # pyright: ignore[reportPrivateUsage]

    assert not stamp_batch_proved_trees(
        work,
        tip_tree=base_tree,
        member_trees=(),
        branch=b1,
        run_id="2",
        sha=base_sha,
        legs=("ubuntu-latest-3.14",),
    )
    _e2e._require_direct_proved_tree(work, sha=base_sha)  # pyright: ignore[reportPrivateUsage]
