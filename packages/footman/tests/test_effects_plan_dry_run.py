"""Phase D1 contract tests: effect, rehearse, --plan, safe --dry-run, and answers=."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any

import pytest

import livery.footman as footman
from livery.footman import (
    Group,
    Runner,
    Secret,
    ask,
    dry_run,
    env,
    keep_going,
    requires,
    run,
    step,
)
from livery.footman._application import App
from livery.footman._executor import EX_USAGE
from livery.footman._manifest import build_manifest
from livery.footman._registry import RegistrationError


def test_default_effect_and_group_inheritance_in_manifest_and_describe() -> None:
    root = Group("root")

    @root.task
    def mutate() -> None:
        """Default action."""

    queries = root.group("inspect", effect="query")

    @queries.task
    def status() -> None:
        """Inherited query."""

    @queries.task(effect="derivation", rehearse=True)
    def build() -> None:
        """Explicit derivation with rehearsal."""

    rehearsable = root.group("ops", rehearse=True)

    @rehearsable.task
    def deploy() -> None:
        """Inherited rehearse=True."""

    @rehearsable.task(rehearse=False)
    def nuke() -> None:
        """Explicit rehearse=False override."""

    tree = build_manifest(root)["tree"]
    assert tree["tasks"]["mutate"]["effect"] == "action"
    assert "rehearse" not in tree["tasks"]["mutate"]

    assert tree["groups"]["inspect"]["tasks"]["status"]["effect"] == "query"
    assert "rehearse" not in tree["groups"]["inspect"]["tasks"]["status"]

    assert tree["groups"]["inspect"]["tasks"]["build"]["effect"] == "derivation"
    assert tree["groups"]["inspect"]["tasks"]["build"]["rehearse"] is True

    assert tree["groups"]["ops"]["tasks"]["deploy"]["effect"] == "action"
    assert tree["groups"]["ops"]["tasks"]["deploy"]["rehearse"] is True

    assert tree["groups"]["ops"]["tasks"]["nuke"]["effect"] == "action"
    assert "rehearse" not in tree["groups"]["ops"]["tasks"]["nuke"]

    described = Runner().invoke("--describe", tasks=root)
    assert described.ok, described.stderr
    by_task = {t["task"]: t for t in json.loads(described.stdout)["tasks"]}
    assert by_task["mutate"]["effect"] == "action"
    assert "rehearse" not in by_task["mutate"]
    assert by_task["inspect.status"]["effect"] == "query"
    assert by_task["inspect.build"]["effect"] == "derivation"
    assert by_task["inspect.build"]["rehearse"] is True
    assert by_task["ops.deploy"]["rehearse"] is True
    assert "rehearse" not in by_task["ops.nuke"]


def test_invalid_effect_or_rehearse_raises_registration_error() -> None:
    g = Group("root")
    bad_effect: Any = "sideways"
    bad_rehearse: Any = "yes"
    with pytest.raises(RegistrationError, match="effect="):
        g.task(effect=bad_effect)
    with pytest.raises(RegistrationError, match="rehearse="):
        g.task(rehearse=bad_rehearse)
    with pytest.raises(RegistrationError, match="effect="):
        Group("bad", effect=bad_effect)
    with pytest.raises(RegistrationError, match="rehearse="):
        Group("bad", rehearse=bad_rehearse)


def test_plain_task_refuses_under_dry_run_without_running_or_confirming() -> None:
    root = Group("root")
    ran: list[str] = []

    @root.task(confirm="Delete production?")
    def drop(target: str = "prod") -> None:
        """Drop target."""
        ran.append(target)

    res = Runner().invoke("--dry-run drop", tasks=root)
    assert res.exit_code == EX_USAGE
    assert ran == []
    assert "--plan" in res.stderr
    assert "assumed yes" not in res.stderr

    # CLI typos still fail argument parsing with exit 64 before dry-run refusal.
    typo = Runner().invoke("--dry-run drop --nope", tasks=root)
    assert typo.exit_code == EX_USAGE
    assert "unknown option" in typo.stderr
    assert ran == []


def test_dry_run_runs_query_and_rehearse_tasks_with_result_dry_run_true() -> None:
    root = Group("root")
    seen: dict[str, object] = {}

    @step
    def fake_step() -> None:
        raise AssertionError("step body must not run under dry-run")

    @root.task(effect="query")
    def status() -> dict[str, bool]:
        """Read-only status."""
        return {"dry_run": dry_run(), "keep_going": keep_going()}

    @root.task(rehearse=True)
    def ship() -> None:
        """Rehearsable action."""
        seen["dry_run"] = dry_run()
        seen["keep_going"] = keep_going()
        res = run("echo shipping")
        seen["run_dry_run"] = res.dry_run
        fake_step()()
        seen["step_dry_run"] = footman.current().steps[-1].dry_run

    # Outside a task context, accessors answer False cleanly.
    assert dry_run() is False
    assert keep_going() is False

    q = Runner().invoke("--json -n -k status", tasks=root)
    assert q.ok, q.stderr
    q_items = [i for i in json.loads(q.stdout)["items"] if "task" in i]
    assert q_items[0]["effect"] == "query"
    assert "rehearse" not in q_items[0]
    assert q_items[0]["returned"] == {"dry_run": True, "keep_going": True}

    s = Runner().invoke("--json --dry-run -k ship", tasks=root)
    assert s.ok, s.stderr
    assert seen == {
        "dry_run": True,
        "keep_going": True,
        "run_dry_run": True,
        "step_dry_run": True,
    }
    s_items = [i for i in json.loads(s.stdout)["items"] if "task" in i]
    assert s_items[0]["effect"] == "action"
    assert s_items[0]["rehearse"] is True


def test_dry_run_refuses_unannotated_prerequisite_and_body_call() -> None:
    root = Group("root")
    ran: list[str] = []

    @root.task
    def secret_write() -> None:
        """Unannotated action."""
        ran.append("secret_write")

    @root.task(rehearse=True, pre=[secret_write])
    def outer() -> None:
        """Rehearsable task depending on unannotated action."""
        ran.append("outer")

    @root.task(rehearse=True)
    def caller() -> None:
        """Rehearsable task calling unannotated action mid-body."""
        ran.append("caller")
        secret_write()

    res_pre = Runner().invoke("--dry-run outer", tasks=root)
    assert res_pre.exit_code == EX_USAGE
    assert "secret-write" in res_pre.stderr
    assert ran == []

    res_call = Runner().invoke("--dry-run caller", tasks=root)
    assert not res_call.ok
    assert "secret-write" in res_call.stderr
    assert ran == ["caller"]


def test_dry_run_refuses_raw_subprocess_popen() -> None:
    root = Group("root")

    @root.task(rehearse=True)
    def raw_spawn() -> None:
        """Calls subprocess.Popen directly."""
        subprocess.Popen([sys.executable, "-c", "pass"]).wait()

    res = Runner().invoke("--dry-run raw-spawn", tasks=root)
    assert not res.ok
    assert "subprocess.Popen" in res.stderr and "--dry-run" in res.stderr


def test_plan_validates_and_prints_dag_without_running_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Group("root")
    ran: list[str] = []
    monkeypatch.setenv("PLAN_SECRET", "s3cr3t-value")

    @root.task(effect="derivation")
    def build(profile: str = "debug") -> None:
        """Build artifact."""
        ran.append(f"build:{profile}")

    @root.task(pre=[build], confirm="Deploy to target?")
    def deploy(
        target: str,
        reason: Annotated[str, ask()],
        token: Annotated[Secret, env("PLAN_SECRET")] = Secret(""),
    ) -> None:
        """Deploy artifact."""
        ran.append(f"deploy:{target}")

    # Text output
    text = Runner().invoke("--plan deploy prod", tasks=root)
    assert text.ok, text.stderr
    assert ran == []
    assert "1. build [derivation]" in text.stdout
    assert "2. deploy [action, confirm]" in text.stdout
    assert "(after build)" in text.stdout
    assert "s3cr3t-value" not in text.stdout

    # JSON output
    js = Runner().invoke("--json --plan deploy prod", tasks=root)
    assert js.ok, js.stderr
    assert ran == []
    assert "s3cr3t-value" not in js.stdout
    envelope = json.loads(js.stdout)
    assert envelope["schema"] == 1
    assert [p["task"] for p in envelope["plan"]] == ["build", "deploy"]
    assert envelope["plan"][0]["effect"] == "derivation"
    assert envelope["plan"][0]["rehearse"] is False
    assert envelope["plan"][0]["args"] == {"profile": "debug"}
    assert envelope["plan"][1]["effect"] == "action"
    assert envelope["plan"][1]["confirm"] == "Deploy to target?"
    assert envelope["plan"][1]["after"] == ["build"]
    assert envelope["plan"][1]["prompts"] == ["reason"]
    assert envelope["plan"][1]["args"]["target"] == "prod"
    assert envelope["plan"][1]["args"]["reason"] == "<prompt>"
    assert envelope["plan"][1]["args"]["token"] == "***"


def test_plan_validates_gates_and_empty_chain() -> None:
    root = Group("root")

    @root.task
    @requires(lambda: False, reason="needs docker")
    def gated() -> None:
        """Gated task."""

    res = Runner().invoke("--plan gated", tasks=root)
    assert res.exit_code == EX_USAGE
    assert "needs docker" in res.stderr

    empty = Runner().invoke("--plan", tasks=root)
    assert empty.exit_code == EX_USAGE
    assert "--plan requires at least one task" in empty.stderr


def test_runner_invoke_answers_decoupled_from_dry_run_and_passthrough() -> None:
    root = Group("root")
    seen: dict[str, object] = {}

    @root.task
    def test(*extra: str) -> None:
        """Run tests with passthrough args (plain action task, no rehearse=True)."""
        seen["extra"] = list(extra)
        seen["dry_run"] = dry_run()
        git_out = run("git status --short")
        seen["git_stdout"] = git_out.stdout
        seen["git_dry_run"] = git_out.dry_run

    res = Runner().invoke("test -- -n 4", tasks=root, answers={"git": "M a.py\n"})
    assert res.ok, res.stderr
    assert seen["extra"] == ["-n", "4"]
    assert seen["dry_run"] is False
    assert seen["git_stdout"] == "M a.py\n"
    assert seen["git_dry_run"] is False


def test_builtin_dry_run_janitor_doctor_and_self_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman._tasks import doctor, janitor, self_

    cache = tmp_path / "cache"
    data = tmp_path / "data"
    config = tmp_path / "config"
    for d in (cache, data, config):
        d.mkdir(parents=True)
        (d / "keep.txt").write_text("important", encoding="utf-8")

    monkeypatch.setenv("FOOTMAN_CACHE_DIR", str(cache))
    monkeypatch.setenv("FOOTMAN_DATA_DIR", str(data))
    monkeypatch.setenv("FOOTMAN_CONFIG_DIR", str(config))
    monkeypatch.setenv("FOOTMAN_CONFIG", str(config / "config.toml"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setattr(self_, "_uv", lambda: "/fake/uv")

    sweeper_seen: list[bool] = []

    def fake_sweeper(**facts: Any) -> list[str]:
        sweeper_seen.append(bool(facts["dry_run"]))
        return ["ok"]

    monkeypatch.setattr(janitor, "_sweepers", lambda: [("demo", fake_sweeper)])

    repaired: list[str] = []

    def do_repair() -> None:
        repaired.append("ran")

    monkeypatch.setattr(doctor, "_own", lambda facts: [])
    monkeypatch.setattr(
        doctor,
        "_doctors",
        lambda: [
            (
                "demo",
                lambda **f: [
                    footman.Finding(
                        "widget",
                        "missing",
                        "fm doctor --fix",
                        do_repair,
                    )
                ],
            )
        ],
    )

    app = App(
        dist="livery-footman",
        builtin=("footman.self", "footman.janitor", "footman.doctor"),
    )
    runner = Runner(app)

    # 1. fm --dry-run self.uninstall mutates nothing and succeeds without confirm prompt.
    r_un = runner.invoke("--dry-run self.uninstall --purge", cwd=tmp_path)
    assert r_un.ok, r_un.stderr
    assert "would remove" in r_un.stdout
    assert (cache / "keep.txt").exists()
    assert (data / "keep.txt").exists()
    assert (config / "keep.txt").exists()

    # 2. fm self.uninstall without --yes refuses on non-TTY without mutating.
    r_no_yes = runner.invoke("self.uninstall", cwd=tmp_path)
    assert not r_no_yes.ok
    assert "not confirmed" in r_no_yes.stderr
    assert (data / "keep.txt").exists()

    # 3. fm --dry-run self.path runs because self.path is effect="query".
    r_path = runner.invoke("--dry-run self.path data", cwd=tmp_path)
    assert r_path.ok, r_path.stderr
    assert str(data) in r_path.stdout

    # 4. fm --dry-run janitor passes dry_run=True and no task-level --dry-run exists.
    r_jan = runner.invoke("--dry-run janitor", cwd=tmp_path)
    assert r_jan.ok, r_jan.stderr
    assert sweeper_seen == [True]
    assert "nothing removed" in r_jan.stdout
    r_jan_old = runner.invoke("janitor --dry-run", cwd=tmp_path)
    assert r_jan_old.exit_code == EX_USAGE

    # 5. fm --dry-run doctor --fix reports would repair without calling repair().
    r_doc = runner.invoke("--dry-run doctor --fix", cwd=tmp_path)
    assert r_doc.ok, r_doc.stderr
    assert "would repair" in r_doc.stdout
    assert repaired == []


def test_self_uninstall_stops_loudly_when_uv_fails_and_preimports_shellcomp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _context, _shellcomp
    from livery.footman._tasks import self_

    cache = tmp_path / "cache"
    data = tmp_path / "data"
    config = tmp_path / "config"
    for d in (cache, data, config):
        d.mkdir(parents=True)
        (d / "keep.txt").write_text("stay", encoding="utf-8")

    monkeypatch.setenv("FOOTMAN_CACHE_DIR", str(cache))
    monkeypatch.setenv("FOOTMAN_DATA_DIR", str(data))
    monkeypatch.setenv("FOOTMAN_CONFIG_DIR", str(config))
    monkeypatch.setenv("FOOTMAN_CONFIG", str(config / "config.toml"))
    monkeypatch.setattr(self_, "_uv", lambda: "/fake/uv")

    # Simulate uv failing loudly (RunFailed when nofail=True is removed).
    def failing_run(cmd, *a, **kw):
        assert not kw.get("nofail"), "uv tool uninstall must not pass nofail=True"
        raise _context.RunFailed(
            _context.Result(1, stdout="", stderr="uv error", shown="uv tool uninstall")
        )

    monkeypatch.setattr(self_, "run", failing_run)
    with pytest.raises(_context.RunFailed):
        self_.uninstall()
    # Neither cache nor data was deleted when uv failed.
    assert (cache / "keep.txt").exists()
    assert (data / "keep.txt").exists()

    # Simulate uv deleting _shellcomp from sys.modules / importability during uv run:
    # uninstall pre-imported _shellcomp before running uv, so it must NOT hit ImportError.
    def deleting_run(cmd: Any, *a: Any, **kw: Any) -> Any:
        monkeypatch.setitem(sys.modules, "livery.footman._shellcomp", None)
        return _context.Result(0, stdout="", stderr="", shown="uv tool uninstall")

    monkeypatch.setattr(self_, "run", deleting_run)
    monkeypatch.setattr(_shellcomp, "uninstall", lambda shell, prog: [])
    self_.uninstall()
    assert not cache.exists()
    assert not data.exists()
    assert config.exists()


def test_self_uninstall_verifies_removal_and_handles_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import shutil

    from livery.footman import _context
    from livery.footman._tasks import self_

    real_target = tmp_path / "real-data"
    real_target.mkdir()
    (real_target / "important").write_text("x", encoding="utf-8")
    data_link = tmp_path / "data"
    data_link.symlink_to(real_target)
    cache = tmp_path / "cache"
    cache.mkdir()

    monkeypatch.setenv("FOOTMAN_CACHE_DIR", str(cache))
    monkeypatch.setenv("FOOTMAN_DATA_DIR", str(data_link))
    monkeypatch.setenv("FOOTMAN_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("FOOTMAN_CONFIG", str(tmp_path / "config" / "config.toml"))
    monkeypatch.setattr(self_, "_uv", lambda: "/fake/uv")
    monkeypatch.setattr(
        self_,
        "run",
        lambda cmd, *a, **kw: _context.Result(0, stdout="", stderr="", shown="uv"),
    )

    def fail_rmtree(path: Path) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(shutil, "rmtree", fail_rmtree)
    with pytest.raises(_context.Failed, match="could not remove"):
        self_.uninstall()
    out = capsys.readouterr().out
    # Symlink removed (and real target preserved), cache NOT falsely reported removed.
    assert f"removed {data_link}" in out
    assert f"removed {cache}" not in out
    assert not data_link.is_symlink()
    assert (real_target / "important").exists()
    assert cache.exists()


def test_fetch_dry_run_marks_result_dry_run_true(tmp_path: Path) -> None:
    from livery.footman import Context, fetch, use_context

    dest = tmp_path / "file.bin"
    with use_context(Context(dry_run=True, quiet=True)) as ctx:
        path = fetch("https://example.invalid/file.bin", into=dest)
    assert path == dest
    assert ctx.steps[-1].code == 0
    assert ctx.steps[-1].dry_run is True
    assert not dest.exists()
