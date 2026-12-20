"""Birth end to end: idempotent, interruption-proof, taught refusals."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from livery.workshop._new_project import new_project
from workshop_installed import skip_unless_installed
from workshop_new_project_rig import (  # noqa: F401
    _FAILURES,
    _REAL_HAND_OFF,
    ROOT,
    _birth,
    birth_rig_fixture,
)


def test_a_birth_test_that_reaches_the_network_refuses_naming_the_host() -> None:
    # The fallback before the births: a fetch the fakes miss fails here,
    # by name, rather than passing or failing with whatever the live
    # site answers at that moment.
    from livery.strongroom import fetch_url

    with (
        pytest.raises(
            AssertionError, match=r"reached the network: .*tools\.livery\.sh"
        ),
        fetch_url(
            "https://tools.livery.sh/pointer.json",
            connect_timeout=5,
            transfer_timeout=5,
        ),
    ):
        pass


def test_the_verb_is_offered_outside_a_project_and_inside_one(tmp_path: Path) -> None:
    # Outside one it starts a birth, inside one it resumes: a task of a
    # package is offered inside a project only unless it says otherwise.
    import os
    import sys

    bridge = tmp_path / "bridge-config"
    bridge.mkdir()
    (bridge / "tasks.py").write_text(
        'from livery.footman import plugin\n\nplugin("livery.workshop")\n'
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    env = {**os.environ, "FOOTMAN_CONFIG_DIR": str(bridge)}
    shown = subprocess.run(
        [sys.executable, "-m", "livery.footman", "new.project", "--help"],
        cwd=outside,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert shown.returncode == 0, shown.stdout + shown.stderr
    # Hidden from the options: the refusal and the description teach it.
    options = [line.strip() for line in shown.stdout.splitlines()]
    assert not any(line.startswith("--resume") for line in options)


# The refusals first: where no birth may start, nothing is written.


def test_a_folder_holding_a_project_refuses_and_names_resume(
    tmp_path: Path,
) -> None:
    _birth(local=True)
    with pytest.raises(_FAILURES) as caught:
        _birth(local=True)
    assert "new.project --resume" in str(caught.value)


def test_a_folder_that_is_not_empty_refuses(tmp_path: Path) -> None:
    folder = tmp_path / "acme-tools"
    (folder / "packages").mkdir(parents=True)
    (folder / "pyproject.toml").write_text("[project]\n")
    with pytest.raises(_FAILURES) as caught:
        _birth()
    assert "is not empty" in str(caught.value)
    assert not (folder / "workshop.toml").exists()


def test_resume_without_a_project_refuses(tmp_path: Path) -> None:
    with pytest.raises(_FAILURES) as caught:
        _birth(resume=True)
    assert "holds no project to resume" in str(caught.value)
    assert not (tmp_path / "acme-tools").exists()


def test_the_folder_names_the_project_unless_a_name_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A birth with no folder is born where the caller stands.
    here = tmp_path / "Odd_Dir"
    here.mkdir()
    monkeypatch.chdir(here)
    with pytest.raises(_FAILURES) as caught:
        new_project(local=True)
    assert "--name" in str(caught.value)
    assert list(here.iterdir()) == []
    new_project(name="odd-dir", local=True)
    assert 'name = "odd-dir"' in (here / "workshop.toml").read_text()


def test_a_birth_writes_canonical_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from workshop_extension_fakes import fake_extensions

    # The refusal first: a set whose declared order has no start cannot
    # be written, and the birth makes no folder.
    fake_extensions(
        tmp_path,
        monkeypatch,
        first='[extension]\nrequires = ["acme.second"]\n',
        second='[extension]\nrequires = ["acme.first"]\n',
    )
    with pytest.raises(_FAILURES) as caught:
        _birth(local=True, extensions="acme.first")
    assert str(caught.value) == (
        "the extensions cannot be listed: the extensions' declared order has no"
        " start: acme.first before acme.second before acme.first; remove one"
        " requires among them"
    )
    assert not (tmp_path / "acme-tools").exists()
    # The list given is written as its canonical list: an extension
    # another one requires is left out, in composition order. That
    # mkdocstrings requires docs is its declaration's to say.
    skip_unless_installed("mkdocstrings")
    _birth(local=True, extensions="ruff, mkdocstrings, docs, basedpyright")
    contract = (tmp_path / "acme-tools" / "workshop.toml").read_text()
    assert 'extensions = ["basedpyright", "mkdocstrings", "ruff"]' in contract


def test_birth_end_to_end_and_the_second_run_resumes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("workflow", "issues", "mkdocstrings")
    _birth()
    root = tmp_path / "acme-tools"
    # Without --extensions, the stock list, as its canonical list.
    assert (
        'extensions = ["basedpyright", "changelog", "coverage",'
        ' "mkdocstrings", "pytest", "python", "ruff", "issues"]'
    ) in (root / "workshop.toml").read_text()
    assert (root / "pyproject.toml").is_file()
    assert (root / "README.md").is_file() and (root / "LICENSE").is_file()
    assert (root / "docs" / "index.md").is_file()  # the docs seed, at birth
    assert (root / ".gitea" / "workflows" / "ci.yml").is_file()
    # AGENTS.md is the agents extension's seed, and the release
    # legs run the workshop's wheel without that extension: its own
    # suite pins the seed.
    out = capsys.readouterr().out
    assert "setup PR: opened" in out
    assert 'main-check = "if-unproved"' not in (root / "workshop.toml").read_text()
    _birth(resume=True)
    out = capsys.readouterr().out
    for line in (
        "delivery: already current",
        "git: already initialised",
        "setup PR: already open",
    ):
        assert line in out


def test_birth_with_queue_seeds_if_unproved_and_setup_pr_switches_to_default_never(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Queue birth pushes green with if-unproved; setup PR #1 switches to never."""
    from livery import git
    from livery.workshop._triggers import main_check_policy

    skip_unless_installed("workflow", "queue")
    _birth(extensions="workflow, queue")
    root = tmp_path / "acme-tools"

    # Birth commit on main carries main-check = "if-unproved" so the initial
    # unprotected push runs checks and seeds proved/trees green.
    assert git.current_branch(root) == "main"
    assert main_check_policy(root) == "if-unproved"
    main_contract = (root / "workshop.toml").read_text("utf-8")
    assert 'main-check = "if-unproved"\n' in main_contract
    import yaml

    main_ci = (root / ".gitea" / "workflows" / "ci.yml").read_text("utf-8")
    main_doc = yaml.safe_load(main_ci)
    assert "main" in (main_doc.get(True) or main_doc.get("on") or {}).get(
        "push", {}
    ).get("branches", [])

    # Setup PR #1 (chore/setup-check) removes the bootstrap override and
    # re-renders ci.yml so merging it transitions to queue's default ("never").
    out = capsys.readouterr().out
    assert "setup PR: opened" in out
    pr_contract = git.run(root, "show", "chore/setup-check:workshop.toml")
    assert "main-check" not in pr_contract
    pr_ci = git.run(root, "show", "chore/setup-check:.gitea/workflows/ci.yml")
    pr_doc = yaml.safe_load(pr_ci)
    assert "main" not in (pr_doc.get(True) or pr_doc.get("on") or {}).get(
        "push", {}
    ).get("branches", [])

    # Resuming after PR #1 opened is idempotent.
    _birth(extensions="workflow, queue", resume=True)
    resumed_out = capsys.readouterr().out
    assert "setup PR: already open" in resumed_out
    assert git.current_branch(root) == "main"


_BOMBS = (
    ("deliver", "livery.workshop._shipped_files.deliver"),
    ("sync", "livery.workshop._sync.sync_workspace"),
    ("apply", "livery.workshop._templates.apply_project"),
    ("configure", "livery.workshop._governance.assert_configuration"),
    ("setup-pr", "livery.workshop._new_project._open_setup_pr"),
)


@pytest.mark.parametrize(("boundary", "target"), _BOMBS)
def test_a_kill_at_any_boundary_resumes_on_rerun(
    boundary: str,
    target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _Killed(RuntimeError):
        pass

    def _bomb(*args: Any, **kwargs: Any) -> None:
        raise _Killed(boundary)

    with monkeypatch.context() as scoped:
        scoped.setattr(target, _bomb)
        with pytest.raises((_Killed, *(_FAILURES if boundary else ()))):
            _birth()
    capsys.readouterr()
    _birth(resume=True)  # the resume IS the recovery procedure
    out = capsys.readouterr().out
    assert "done: merge the setup PR" in out


def test_birth_records_written_once_root_files_so_deleted_ones_stay_deleted(
    tmp_path: Path,
) -> None:
    from livery.workshop._fragment_engine import read_once

    _birth(local=True)
    root = tmp_path / "acme-tools"
    assert {"LICENSE", "README.md", "docs/index.md"} <= read_once(root)
    (root / "README.md").unlink()
    _birth(local=True, resume=True)
    assert not (root / "README.md").exists()


def test_birth_toolroom_index_defaults_and_overrides_hand_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tomllib

    from livery.workshop._new_project import PUBLISHED_INDEX

    # 1. Default birth keeps PUBLISHED_INDEX and writes no index-key.
    _birth(local=True)
    root = tmp_path / "acme-tools"
    contract = tomllib.loads((root / "workshop.toml").read_text("utf-8"))
    assert contract["toolroom"] == {"index": PUBLISHED_INDEX}

    # 2. Explicit --toolroom-index and --toolroom-index-key write both and
    #    forward them through _hand_off on --resume.
    forwarded: list[list[str]] = []

    def _capture_run(argv: list[str], **kwargs: Any) -> None:
        del kwargs
        forwarded.append(list(argv))

    custom_dir = tmp_path / "custom-index-project"
    _birth(
        folder=str(custom_dir),
        local=True,
        toolroom_index="http://127.0.0.1:4242/",
        toolroom_index_key="ed25519:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    )
    custom_contract = tomllib.loads((custom_dir / "workshop.toml").read_text("utf-8"))
    assert custom_contract["toolroom"] == {
        "index": "http://127.0.0.1:4242/",
        "index-key": "ed25519:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    }

    # Verify _hand_off passes --toolroom-index and --toolroom-index-key.
    from livery.workshop._pythons import runner_script

    runner = runner_script(custom_dir / ".venv")
    runner.parent.mkdir(parents=True, exist_ok=True)
    runner.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("livery.footman.run", _capture_run)
    _REAL_HAND_OFF(
        custom_dir,
        local=True,
        toolroom_index="http://127.0.0.1:5353/",
        toolroom_index_key="ed25519:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
    )
    assert "--toolroom-index=http://127.0.0.1:5353/" in forwarded[-1]
    assert (
        "--toolroom-index-key=ed25519:BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB="
        in forwarded[-1]
    )

    # 3. Resuming with updated overrides rewrites [toolroom] cleanly.
    _birth(
        folder=str(custom_dir),
        local=True,
        resume=True,
        toolroom_index="http://127.0.0.1:6464/",
        toolroom_index_key="ed25519:CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC=",
    )
    resumed = tomllib.loads((custom_dir / "workshop.toml").read_text("utf-8"))
    assert resumed["toolroom"] == {
        "index": "http://127.0.0.1:6464/",
        "index-key": "ed25519:CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC=",
    }


def test_push_created_default_branch_retries_protected_branch_lag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from livery.footman import Failed
    from livery.workshop._new_project import _push_created_default_branch

    answers = iter(
        [
            SimpleNamespace(code=1, stdout="", stderr="remote: protected branch"),
            SimpleNamespace(code=0, stdout="", stderr=""),
        ]
    )
    monkeypatch.setattr("livery.git.call", lambda *_a, **_k: next(answers))
    _push_created_default_branch(tmp_path, attempts=3, delay=0.0)

    monkeypatch.setattr(
        "livery.git.call",
        lambda *_a, **_k: SimpleNamespace(code=1, stdout="", stderr="network down"),
    )
    with pytest.raises(Failed, match="network down"):
        _push_created_default_branch(tmp_path, attempts=3, delay=0.0)
