"""Per-item shadow selection measures and store.show proved --item inspection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from extensions_pytest_host import (
    _bind_pytest_sdk_host as _bind_pytest_sdk_host,
)
from extensions_pytest_observer import (
    _bare_and_clone,
    _ci_store,
)
from livery.extensions.pytest import _runner
from livery.footman import Failed
from livery.workshop import _store_tasks
from livery.workshop_sdk import RunContext

# --- 8. fm store.show proved --item <path> & flag refusals -------------------


def test_store_show_proved_item_lists_what_it_read_and_refuses_bad_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """store.show proved --item prints recorded reads and refuses bad combinations."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    # Refusals first.
    with pytest.raises(Failed, match="--item applies only to the proved family"):
        _store_tasks.show_flow(clone, "metrics", item="tests/test_a.py")
    with pytest.raises(Failed, match="cannot combine --item"):
        _store_tasks.show_flow(
            clone, "proved", item="tests/test_a.py", key="main,ubuntu"
        )
    with pytest.raises(Failed, match="cannot combine --differences"):
        _store_tasks.show_flow(
            clone, "proved", item="tests/test_a.py", differences=True
        )

    # Record a real item in CI mode with files, absent, dirs, and dists.
    item_path = "packages/forge/tests/test_gitea_pulls.py"
    target_file = clone / item_path
    target_file.parent.mkdir(parents=True)
    (clone / "data").mkdir()
    (clone / "data" / "fixture.json").write_text("{}\n", encoding="utf-8")
    target_file.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "def test_reads() -> None:\n"
        '    Path("data/fixture.json").read_text()\n'
        '    os.listdir("data")\n'
        "    try:\n"
        '        Path("data/missing.json").read_text()\n'
        "    except FileNotFoundError:\n"
        "        pass\n",
        encoding="utf-8",
    )

    ci_ctx = RunContext(
        "github",
        "9901",
        "pull_request",
        "refs/pull/42/merge",
        head_sha="a" * 40,
        head_ref="feat/c2",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_ctx)

    (outcome,) = _runner.run_items(
        clone,
        [item_path],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        store=store,
    )
    assert outcome.verdict == "green", outcome.stdout + outcome.stderr

    lines = _store_tasks.show_flow(clone, "proved", item=item_path)
    joined = "\n".join(lines)
    assert f"proved (item {item_path}): 1 record(s)" in joined
    assert "data/fixture.json" in joined
    assert "data/missing.json" in joined
    assert "dirs (" in joined
    assert "      data" in joined

    payload = json.loads(
        _store_tasks.show_flow(clone, "proved", item=item_path, as_json=True)[0]
    )
    assert len(payload) == 1
    assert payload[0]["target"] == item_path
    assert "data/fixture.json" in payload[0]["reads"]["files"]
    assert "data/missing.json" in payload[0]["reads"]["absent"]
    assert "data" in payload[0]["reads"]["dirs"]


def test_shadow_item_selection_runs_all_items_and_records_measures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Phase C3: shadow mode runs every item, logs selection, and writes measures."""
    _, clone = _bare_and_clone(tmp_path)
    store = _ci_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)

    (clone / "tests").mkdir()
    (clone / "data").mkdir()
    (clone / "data" / "a.txt").write_text("alpha-v1\n", encoding="utf-8")
    (clone / "data" / "b.txt").write_text("beta-v1\n", encoding="utf-8")
    (clone / "tests" / "test_alpha.py").write_text(
        "from pathlib import Path\n"
        "def test_a() -> None:\n"
        '    assert Path("data/a.txt").read_text()\n',
        encoding="utf-8",
    )
    (clone / "tests" / "test_beta.py").write_text(
        "from pathlib import Path\n"
        "def test_b() -> None:\n"
        '    assert Path("data/b.txt").read_text()\n',
        encoding="utf-8",
    )

    items = ["tests/test_alpha.py", "tests/test_beta.py"]
    run1 = RunContext(
        "github",
        "8101",
        "push",
        "refs/heads/main",
        head_sha="a" * 40,
        head_ref="main",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run1)
    monkeypatch.setattr(_runner, "ci_run", lambda: run1)

    from livery.workshop._proved import ItemSelection

    # Refusal / fallback first: shadow lookup failure and measure write failure
    # never abort the test run; every item still executes.
    with monkeypatch.context() as mp:
        mp.setattr(
            "livery.workshop._proved.shadow_select_items",
            lambda root, its, **kw: (
                ItemSelection(
                    selected=tuple(its),
                    skipped=(),
                    reasons=dict.fromkeys(its, "store offline"),
                ),
                "store offline",
            ),
        )
        outcomes_failopen = _runner.run_items(
            clone,
            items,
            pytest_args=("-o", "addopts="),
            max_workers=2,
            record=False,
            shadow=True,
            store=store,
        )
        assert len(outcomes_failopen) == 2
        assert "proved (shadow items): store offline" in capsys.readouterr().out

    with monkeypatch.context() as mp:
        mp.setattr(
            "livery.workshop._proved.record_selection_measure",
            lambda *a, **kw: "measures write refused",
        )
        outcomes_mfail = _runner.run_items(
            clone,
            items,
            pytest_args=("-o", "addopts="),
            max_workers=2,
            record=False,
            shadow=True,
            store=store,
        )
        assert len(outcomes_mfail) == 2
        assert "measures: measures write refused" in capsys.readouterr().out

    # Seed main's proved item rows in run #1 (no prior rows -> 2/2 selected).
    outcomes1 = _runner.run_items(
        clone,
        items,
        pytest_args=("-o", "addopts="),
        max_workers=2,
        record=True,
        shadow=True,
        store=store,
    )
    assert [o.verdict for o in outcomes1] == ["green", "green"]
    out1 = capsys.readouterr().out
    assert "would run 2/2 item(s), skipping 0" in out1

    # Change ONLY data/a.txt; run #2 on a PR branch must still execute BOTH
    # items, report 1/2 would run (skipping test_beta.py), and write measures.
    (clone / "data" / "a.txt").write_text("alpha-v2\n", encoding="utf-8")
    run2 = RunContext(
        "github",
        "8102",
        "pull_request",
        "refs/pull/77/merge",
        head_sha="b" * 40,
        head_ref="feat/c3-test",
        leg="check-ubuntu-latest-3.14",
        attempt="1",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run2)
    monkeypatch.setattr(_runner, "ci_run", lambda: run2)

    outcomes2 = _runner.run_items(
        clone,
        items,
        pytest_args=("-o", "addopts="),
        max_workers=2,
        record=True,
        shadow=True,
        store=store,
    )
    assert [o.verdict for o in outcomes2] == ["green", "green"]
    out2 = capsys.readouterr().out
    assert "would run 1/2 item(s), skipping 1" in out2

    lines = _store_tasks.show_flow(clone, "measures")
    joined = "\n".join(lines)
    assert "measures: 2 row(s)" in joined
    assert "run=8102" in joined
    assert "1/2 items (50.0%)" in joined

    payload = json.loads(
        _store_tasks.show_flow(clone, "measures", limit=1, as_json=True)[0]
    )
    assert len(payload) == 1
    row = payload[0]
    assert row["measure"] == "selected"
    assert row["run"] == "8102"
    assert row["items-total"] == 2
    assert row["items-selected"] == 1
    assert row["items-skipped"] == 1
    assert row["items-ratio"] == 0.5
    assert row["seconds-total"] > 0
    assert row["reasons"] == {"data/a.txt": 1}


def test_run_items_skips_unrecorded_item_on_second_run_when_closure_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unrecorded item records a fallback digest and skips on consecutive runs."""
    from livery import git

    for marker in (
        "CI",
        "GITHUB_ACTIONS",
        "GITEA_ACTIONS",
        "GITLAB_CI",
        "WORKSHOP_SNAPSHOT",
    ):
        monkeypatch.delenv(marker, raising=False)
    _, clone = _bare_and_clone(tmp_path)
    (clone / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n', encoding="utf-8"
    )
    pkg = clone / "packages" / "alpha"
    (pkg / "src").mkdir(parents=True)
    (pkg / "tests").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "demo-alpha"\n\n[tests]\nselection = "on"\n',
        encoding="utf-8",
    )
    (pkg / "src" / "alpha.py").write_text("ALPHA = 1\n", encoding="utf-8")
    (pkg / "tests" / "test_isolated_child.py").write_text(
        "import os, subprocess, sys\n\n"
        "def test_isolated_flag() -> None:\n"
        "    clean = {'PATH': os.environ.get('PATH', '')}\n"
        "    res = subprocess.run(\n"
        "        [sys.executable, '-S', '-c', 'pass'], env=clean, check=True\n"
        "    )\n"
        "    assert res.returncode == 0\n",
        encoding="utf-8",
    )
    other = clone / "packages" / "beta"
    (other / "src").mkdir(parents=True)
    (other / "workshop.toml").write_text('name = "demo-beta"\n', encoding="utf-8")
    (other / "src" / "beta.py").write_text("BETA = 1\n", encoding="utf-8")
    git.run(clone, "add", ".")
    git.run(clone, "commit", "-m", "chore: seed alpha and beta")
    git.run(clone, "push", "origin", "main")

    store = git.StateStore(
        clone,
        in_ci=False,
        identity=_ci_store(clone).identity,
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)
    item = "packages/alpha/tests/test_isolated_child.py"

    # First run: executes, marks unrecorded=True, and records fallback_fingerprint.
    outcomes1 = _runner.run_items(
        clone,
        [item],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        select=True,
        local=True,
        store=store,
    )
    assert len(outcomes1) == 1
    assert outcomes1[0].verdict == "green"
    assert outcomes1[0].read_set is not None
    assert outcomes1[0].read_set.unrecorded is True
    assert outcomes1[0].read_set.fallback_fingerprint

    # Second run (even after editing unrelated packages/beta): skips with 0 re-runs!
    (other / "src" / "beta.py").write_text("BETA = 2\n", encoding="utf-8")
    capsys.readouterr()
    outcomes2 = _runner.run_items(
        clone,
        [item],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        select=True,
        local=True,
        store=store,
    )
    assert outcomes2 == ()
    assert "skipping 1 proved item(s)" in capsys.readouterr().out

    # Editing packages/alpha itself invalidates the closure fallback and re-runs!
    (pkg / "src" / "alpha.py").write_text("ALPHA = 2\n", encoding="utf-8")
    outcomes3 = _runner.run_items(
        clone,
        [item],
        pytest_args=("-o", "addopts="),
        max_workers=1,
        record=True,
        select=True,
        local=True,
        store=store,
    )
    assert len(outcomes3) == 1 and outcomes3[0].verdict == "green"
