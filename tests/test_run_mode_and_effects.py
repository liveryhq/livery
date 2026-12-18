"""Phase D3 cross-package contract tests for rehearsal verbs and run modes."""

from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery.footman import Group, _registry
from livery.footman.testing import Runner


def _assert_no_param(fn: Any, name: str) -> None:
    sig = inspect.signature(fn)
    assert name not in sig.parameters, f"{fn!r} must not declare {name!r}"


def test_rehearsal_verbs_have_no_task_dry_run_and_declare_rehearse_true() -> None:
    from livery.extensions.cloudflare import _tasks as cf_tasks
    from livery.extensions.ssh import _tasks as ssh_tasks
    from livery.extensions.workflow import _canary, _prune, _start
    from livery.toolroom.registry import _tasks as tr_tasks
    from livery.workshop import _credentials, _deploy_tasks, _quality

    rehearsal_tasks = [
        _deploy_tasks.deploy_default,
        _credentials.credential_setup,
        ssh_tasks.ssh_deploy,
        cf_tasks.cloudflare_r2_deploy,
        cf_tasks.cloudflare_workers_deploy,
        cf_tasks.cloudflare_pages_deploy,
        _start.finish,
        _canary.workflow_canary,
        _prune.workflow_release_prune,
        tr_tasks.tools_convert,
        tr_tasks.refresh,
        _quality.check,
    ]
    for task_fn in rehearsal_tasks:
        _assert_no_param(task_fn, "dry_run")
        assert getattr(task_fn, _registry._REHEARSE, False) is True, task_fn


def test_workflow_release_reads_global_keep_going(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery import git
    from livery.extensions.workflow import _release_driver

    _assert_no_param(_release_driver.workflow_release, "keep_going")

    seen_kg: list[bool] = []
    monkeypatch.setattr(git, "is_sparse_checkout", lambda _r: False)
    monkeypatch.setattr(_release_driver, "resolve_set", lambda _r, _p: ("pkg",))
    monkeypatch.setattr(git, "current_branch", lambda _r: "main")
    monkeypatch.setattr(_release_driver, "runs_the_train", lambda _b: True)
    monkeypatch.setattr(
        _release_driver,
        "local_release",
        lambda _r, _m, *, keep_going=False: seen_kg.append(keep_going),
    )
    wf_reg = Group("root")
    rel_grp = wf_reg.group("workflow").group("release")
    rel_grp.tasks["default"] = _release_driver.workflow_release
    res_kg = Runner().invoke("-k workflow.release --local pkg", tasks=wf_reg)
    assert res_kg.ok, res_kg.stderr
    assert seen_kg == [True]


def test_mutating_tasks_refuse_under_dry_run_before_body_executes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.extensions.queue import _tasks as queue_tasks
    from livery.extensions.workflow import _submit

    ran: list[str] = []
    monkeypatch.setattr(
        _submit,
        "abandon_flow",
        lambda *_a, **_kw: ran.append("abandon"),
    )
    monkeypatch.setattr(
        queue_tasks,
        "_context",
        lambda *_a, **_kw: ran.append("queue.tick"),
    )

    reg = Group("root")
    reg.tasks["abandon"] = _submit.abandon
    reg.group("queue").tasks["tick"] = queue_tasks.tick

    res_abandon = Runner().invoke("--dry-run abandon", tasks=reg)
    assert not res_abandon.ok
    assert "--plan" in res_abandon.stderr
    assert ran == []

    res_tick = Runner().invoke("--dry-run queue.tick", tasks=reg)
    assert not res_tick.ok
    assert "--plan" in res_tick.stderr
    assert ran == []


def test_global_dry_run_rehearses_all_eleven_rehearsal_verbs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.cloudflare import _tasks as cf_tasks
    from livery.extensions.ssh import _tasks as ssh_tasks
    from livery.extensions.workflow import _canary, _prune, _start, _sweep
    from livery.footman._tasks import janitor as janitor_mod
    from livery.toolroom.registry import _convert
    from livery.toolroom.registry import _tasks as tr_tasks
    from livery.workshop import _credentials, _deploy_tasks

    seen: dict[str, bool] = {}

    def _record(label: str, *, dry_run: bool = False) -> tuple[()]:
        seen[label] = dry_run
        return ()

    def _record_value(label: str, value: Any, *, dry_run: bool = False) -> Any:
        seen[label] = dry_run
        return value

    monkeypatch.setattr(_deploy_tasks, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(
        _deploy_tasks,
        "deploy_destinations",
        lambda _root, *, target="", kind="", dry_run=False: _record(
            "deploy", dry_run=dry_run
        ),
    )

    monkeypatch.setattr(_credentials, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(
        _credentials,
        "setup_credential",
        lambda *_a, dry_run=False, **_kw: _record_value(
            "credential.setup", "dry-run ok", dry_run=dry_run
        ),
    )

    monkeypatch.setattr(ssh_tasks, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(
        ssh_tasks,
        "deploy_ssh_targets",
        lambda _root, *, target_name="", dry_run=False: _record(
            "ssh.deploy", dry_run=dry_run
        ),
    )

    monkeypatch.setattr(cf_tasks, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(
        cf_tasks,
        "deploy_r2_targets",
        lambda _root, *, target_name="", dry_run=False: _record(
            "cloudflare.r2.deploy", dry_run=dry_run
        ),
    )
    monkeypatch.setattr(
        cf_tasks,
        "deploy_workers_targets",
        lambda _root, *, target_name="", dry_run=False: _record(
            "cloudflare.workers.deploy", dry_run=dry_run
        ),
    )
    monkeypatch.setattr(
        cf_tasks,
        "deploy_pages_targets",
        lambda _root, *, target_name="", dry_run=False: _record(
            "cloudflare.pages.deploy", dry_run=dry_run
        ),
    )

    monkeypatch.setattr(_start, "_workspace", lambda: tmp_path)
    monkeypatch.setattr(
        _sweep,
        "finish_flow",
        lambda _root, _ref, *, all_=False, dry_run=False: _record(
            "finish", dry_run=dry_run
        ),
    )

    monkeypatch.setattr(_canary, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(_canary, "this_repository", lambda _r: object())
    monkeypatch.setattr(_canary, "this_forge", lambda _r: object())
    monkeypatch.setattr(
        _canary,
        "canary_flow",
        lambda *_a, dry_run=False, **_kw: _record("workflow.canary", dry_run=dry_run),
    )

    monkeypatch.setattr(_prune, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(_prune, "this_repository", lambda _r: object())
    monkeypatch.setattr(_prune, "this_forge", lambda _r: object())
    monkeypatch.setattr(
        _prune,
        "prune_releases",
        lambda *_a, dry_run=False, **_kw: _record(
            "workflow.release.prune", dry_run=dry_run
        ),
    )
    monkeypatch.setattr(_prune, "render_prune_result", lambda _r: None)

    monkeypatch.setattr(tr_tasks, "_records_dir", lambda: tmp_path)
    monkeypatch.setattr(tr_tasks, "_bench_store", lambda: object())
    monkeypatch.setattr(
        _convert,
        "convert_mise_directory",
        lambda *_a, dry_run=False, **_kw: _record_value(
            "toolroom.convert",
            SimpleNamespace(converted=[], skipped={}, refused={}, failed={}),
            dry_run=dry_run,
        ),
    )

    monkeypatch.setattr(
        janitor_mod,
        "run_sweepers",
        lambda *, dry_run=False, **_kw: _record("janitor", dry_run=dry_run),
    )

    reg = Group("root")
    dep = reg.group("deploy")
    dep.tasks["default"] = _deploy_tasks.deploy_default
    dep.tasks["status"] = _deploy_tasks.deploy_status
    reg.group("credential").tasks["setup"] = _credentials.credential_setup
    reg.group("ssh").tasks["deploy"] = ssh_tasks.ssh_deploy
    cf = reg.group("cloudflare")
    cf.group("r2").tasks["deploy"] = cf_tasks.cloudflare_r2_deploy
    cf.group("workers").tasks["deploy"] = cf_tasks.cloudflare_workers_deploy
    cf.group("pages").tasks["deploy"] = cf_tasks.cloudflare_pages_deploy
    reg.tasks["finish"] = _start.finish
    wf = reg.group("workflow")
    wf.tasks["canary"] = _canary.workflow_canary
    wf.group("release").tasks["prune"] = _prune.workflow_release_prune
    reg.group("toolroom").tasks["convert"] = tr_tasks.tools_convert
    reg.tasks["janitor"] = janitor_mod.janitor

    for cmd in (
        "--dry-run deploy",
        "--dry-run credential.setup automation",
        "--dry-run ssh.deploy",
        "--dry-run cloudflare.r2.deploy",
        "--dry-run cloudflare.workers.deploy",
        "--dry-run cloudflare.pages.deploy",
        "--dry-run finish",
        "--dry-run workflow.canary",
        "--dry-run workflow.release.prune",
        "--dry-run toolroom.convert",
        "--dry-run janitor",
    ):
        res = Runner().invoke(cmd, tasks=reg)
        assert res.ok, (cmd, res.stderr)

    assert seen == {
        "deploy": True,
        "credential.setup": True,
        "ssh.deploy": True,
        "cloudflare.r2.deploy": True,
        "cloudflare.workers.deploy": True,
        "cloudflare.pages.deploy": True,
        "finish": True,
        "workflow.canary": True,
        "workflow.release.prune": True,
        "toolroom.convert": True,
        "janitor": True,
    }
    assert getattr(_deploy_tasks.deploy_status, _registry._EFFECT, None) == "query"
