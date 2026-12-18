"""Phase D3 workshop contract tests for global run modes and --json verbs."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from livery.footman import Group, _registry
from livery.footman.testing import Runner


def _assert_no_param(fn: Any, name: str) -> None:
    sig = inspect.signature(fn)
    assert name not in sig.parameters, f"{fn!r} must not declare {name!r}"


def test_workshop_rehearsal_and_query_annotations() -> None:
    from livery.workshop import _credentials, _deploy_tasks, _quality

    for task_fn in (
        _deploy_tasks.deploy_default,
        _credentials.credential_setup,
        _quality.check,
    ):
        _assert_no_param(task_fn, "dry_run")
        assert getattr(task_fn, _registry._REHEARSE, False) is True, task_fn

    assert getattr(_deploy_tasks.deploy_status, _registry._EFFECT, None) == "query"
    assert getattr(_credentials.credential_status, _registry._EFFECT, None) == "query"


def test_clean_reads_global_assume_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import _clean

    _assert_no_param(_clean.clean, "yes")

    seen_clean: list[tuple[Path, bool, bool]] = []
    monkeypatch.setattr("livery.workshop._extensions.workspace_root", lambda: tmp_path)
    monkeypatch.setattr(
        _clean,
        "clean_tree",
        lambda root, *, everything=False, assume_yes=False: seen_clean.append(
            (root, everything, assume_yes)
        ),
    )
    reg = Group("root")
    reg.tasks["clean"] = _clean.clean
    res = Runner().invoke("-y clean --all", tasks=reg)
    assert res.ok, res.stderr
    assert seen_clean == [(tmp_path, True, True)]


def test_json_verbs_return_structured_payloads_under_global_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop import _ci_tasks, _narrowing_report, _store_tasks

    for task_fn in (
        _ci_tasks.ci_flaky,
        _ci_tasks.ci_narrowing,
        _ci_tasks.ci_degrade,
        _store_tasks.store_show,
    ):
        _assert_no_param(task_fn, "json")

    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(_store_tasks, "_root", lambda: tmp_path)

    monkeypatch.setattr(
        _ci_tasks,
        "_flaky_data",
        lambda _root, *, include_all=False, leg="", store=None: (
            ["  flaky: 1 active flaky test(s)"],
            [{"unit": "test.pytest@foo", "green": 2, "red": 1}],
        ),
    )
    monkeypatch.setattr(
        _narrowing_report,
        "narrowing_data",
        lambda _root, **_kw: (
            ["  narrowing ok"],
            {"summary": {"items": 3, "leg": "ubuntu-latest"}},
            "",
        ),
    )
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (object(), tmp_path))
    monkeypatch.setattr(
        _ci_tasks,
        "degrade_flow",
        lambda _repo, _root, **_kw: {
            "variable": "LIVERY_SKIP_RUNNERS",
            "degraded": [],
        },
    )
    monkeypatch.setattr(
        _store_tasks,
        "show_data",
        lambda _root, _series, **_kw: (
            ["  metrics: 1 row(s)"],
            [{"name": "row-1", "duration": 12}],
        ),
    )

    reg = Group("root")
    ci_grp = reg.group("ci")
    ci_grp.tasks["flaky"] = _ci_tasks.ci_flaky
    ci_grp.tasks["narrowing"] = _ci_tasks.ci_narrowing
    ci_grp.tasks["degrade"] = _ci_tasks.ci_degrade
    st_grp = reg.group("store")
    st_grp.tasks["show"] = _store_tasks.store_show

    for cmd, expected in (
        (
            "--json ci.flaky",
            [{"unit": "test.pytest@foo", "green": 2, "red": 1}],
        ),
        (
            "--json ci.narrowing",
            {"summary": {"items": 3, "leg": "ubuntu-latest"}},
        ),
        (
            "--json ci.degrade",
            {"variable": "LIVERY_SKIP_RUNNERS", "degraded": []},
        ),
        (
            "--json store.show metrics",
            [{"name": "row-1", "duration": 12}],
        ),
    ):
        res = Runner().invoke(cmd, tasks=reg)
        assert res.ok, (cmd, res.stderr)
        envelope = json.loads(res.stdout)
        task_rows = [item for item in envelope["items"] if "task" in item]
        assert len(task_rows) == 1
        assert task_rows[0]["returned"] == expected
