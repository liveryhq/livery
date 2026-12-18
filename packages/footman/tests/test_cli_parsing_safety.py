"""Phase D2 regression suite: CLI parsing hazards, bare(), interactivity, Enums, completers."""

from __future__ import annotations

import enum
import json
from typing import Annotated

from livery.footman import (
    Group,
    _app,
    _context,
    _manifest,
    ask,
    bare,
    confirm,
    default,
    env,
    given,
    prompt,
    select,
    suggest,
)
from livery.footman._split import split_chain
from livery.footman.testing import Runner

EX_USAGE = _app.EX_USAGE


class Level(enum.Enum):
    LOW = 1
    HIGH = 2


EnvLevel = Annotated[Level, env("TEST_LEVEL")]
BareName = Annotated[str, bare()]
AskedTarget = Annotated[str, ask()]
ComputedPort = Annotated[int, default(lambda: 8080)]

_SOFT_CALLS = 0


def _slow_choices() -> list[str]:
    global _SOFT_CALLS
    _SOFT_CALLS += 1
    return ["alpha", "beta"]


def _broken_choices() -> list[str]:
    raise RuntimeError("offline forge")


SoftChoice = Annotated[str, suggest(_slow_choices, strict=False)]
StrictChoice = Annotated[str, suggest(_broken_choices, strict=True)]


# --- bare() opt-in -----------------------------------------------------------


def test_bare_value_option_refuses_without_marker_and_works_with_bare():
    ran: list[tuple[str, object, bool]] = []
    reg = Group("root")

    @reg.task
    def up(name: str = "default"):
        ran.append(("up", name, given("name")))

    @reg.task
    def check():
        ran.append(("check", None, False))

    @reg.task
    def profile(out: BareName = "profile.json"):
        ran.append(("profile", out, given("out")))

    # Forgotten `=` before a task name must refuse, never run the second task.
    bad = Runner().invoke("up --name check", tasks=reg)
    assert bad.exit_code == EX_USAGE
    assert "did you mean --name=check?" in bad.stderr
    assert ran == []

    # Bare option at end of line without bare() also refuses.
    bad_end = Runner().invoke("up --name", tasks=reg)
    assert bad_end.exit_code == EX_USAGE
    assert "--name expects a value" in bad_end.stderr
    assert ran == []

    # Opt-in bare() accepts bare mention and sets given() to True.
    ok_bare = Runner().invoke("profile --out", tasks=reg)
    assert ok_bare.ok, ok_bare.stderr
    assert ran == [("profile", "profile.json", True)]

    ran.clear()
    ok_omitted = Runner().invoke("profile", tasks=reg)
    assert ok_omitted.ok, ok_omitted.stderr
    assert ran == [("profile", "profile.json", False)]

    ran.clear()
    ok_explicit = Runner().invoke("profile --out=custom.json", tasks=reg)
    assert ok_explicit.ok, ok_explicit.stderr
    assert ran == [("profile", "custom.json", True)]

    # Manifest and --describe expose `"bare": True` only for opted-in options.
    tree = _manifest.build_manifest(reg)["tree"]
    up_param = tree["tasks"]["up"]["params"][0]
    profile_param = tree["tasks"]["profile"]["params"][0]
    assert "bare" not in up_param
    assert profile_param.get("bare") is True

    desc = Runner().invoke("--describe=profile", tasks=reg)
    assert desc.ok, desc.stderr
    data = json.loads(desc.stdout)
    profile_entry = next(t for t in data["tasks"] if t["task"] == "profile")
    assert profile_entry["params"][0].get("bare") is True


# --- --list / -l / --tree with trailing task name ----------------------------


def test_list_and_tree_with_task_name_refuse_without_executing(tmp_path):
    ran: list[str] = []
    reg = Group("root")

    @reg.task
    def deploy():
        ran.append("deploy")

    for cmd in ("--list deploy", "-l deploy", "--tree deploy"):
        res = Runner().invoke(cmd, tasks=reg)
        assert res.exit_code == EX_USAGE, (cmd, res.exit_code, res.stderr)
        assert "--help deploy" in res.stderr
        assert ran == []

    res_json = Runner().invoke("--json --list deploy", tasks=reg)
    assert res_json.exit_code == EX_USAGE
    payload = json.loads(res_json.stdout)
    assert "--help deploy" in payload["error"]["message"]
    assert ran == []

    # Empty directory (no tasks file) also refuses --list <arg>.
    empty_res = Runner().invoke("--list deploy", cwd=tmp_path)
    assert empty_res.exit_code == EX_USAGE
    assert "--help deploy" in empty_res.stderr


# --- misplaced single-dash globals vs negative numbers -----------------------


def test_misplaced_short_globals_refuse_even_with_positionals_and_variadics():
    seen: list[object] = []
    reg = Group("root")

    @reg.task
    def check(*paths: str):
        seen.append(list(paths))

    @reg.task
    def start(ref: str):
        seen.append(ref)

    @reg.task
    def abandon(ref: str = ""):
        seen.append(ref)

    @reg.task
    def offset(value: int, *more: float):
        seen.append((value, list(more)))

    for cmd in ("check -n", "start -n", "abandon -y", "check -q", "check -s"):
        res = Runner().invoke(cmd, tasks=reg)
        assert res.exit_code == EX_USAGE, (cmd, res.exit_code, res.stderr)
        assert "is a global option" in res.stderr
        assert seen == []

    # Negative numbers still bind cleanly as positionals and variadics.
    ok = Runner().invoke("offset -5 -1.5 -2", tasks=reg)
    assert ok.ok, ok.stderr
    assert seen == [(-5, [-1.5, -2.0])]


# --- empty attached values for required globals ------------------------------


def test_empty_attached_values_refuse_for_required_globals():
    reg = Group("root")

    @reg.task
    def noop():
        pass

    for flag in (
        "-C=",
        "--directory=",
        "-f=",
        "--tasks-file=",
        "--config=",
        "--where=",
    ):
        res = Runner().invoke(f"{flag} noop", tasks=reg)
        assert res.exit_code == EX_USAGE, (flag, res.exit_code, res.stderr)
        assert "requires a non-empty value" in res.stderr


# --- lenient pre-parse hardening and --json error envelopes ------------------


def test_misspelled_double_dash_globals_and_unknown_inspection_globals_refuse(tmp_path):
    reg = Group("root")

    @reg.task
    def noop():
        pass

    for cmd in (
        "--install_completion=zsh",
        "---version=1",
        "--bogus --where=noop",
        "--bogus --describe=noop",
        "--bogus --plugins",
        "--bogus --help",
    ):
        res = Runner().invoke(cmd, tasks=reg)
        assert res.exit_code == EX_USAGE, (cmd, res.exit_code, res.stdout, res.stderr)
        assert "unknown global option" in res.stderr

    # Empty directory (no tasks file) also refuses misspelled globals.
    for cmd in ("--install_completion=zsh", "---version=1"):
        res = Runner().invoke(cmd, cwd=tmp_path)
        assert res.exit_code == EX_USAGE, (cmd, res.exit_code, res.stdout, res.stderr)
        assert "unknown global option" in res.stderr


def test_where_and_describe_refusals_emit_json_error_envelope():
    reg = Group("root")

    @reg.task
    def noop():
        pass

    for cmd in ("--json --where=nope", "--json --describe=nope"):
        res = Runner().invoke(cmd, tasks=reg)
        assert res.exit_code == EX_USAGE, (cmd, res.exit_code, res.stdout, res.stderr)
        payload = json.loads(res.stdout)
        assert payload["schema"] == 1
        assert "nope" in payload["error"]["message"]


# --- interactivity never blocks under --json or --dry-run --------------------


def test_interactivity_never_blocks_on_tty_under_json_or_dry_run(monkeypatch):
    monkeypatch.setattr(_context, "_stdin_is_tty", lambda: True)

    def _boom(*_a, **_kw):
        raise AssertionError("stdin was read under non-interactive mode")

    monkeypatch.setattr("builtins.input", _boom)

    reg = Group("root")

    @reg.task(rehearse=True)
    def ask_task(target: AskedTarget):
        return target

    @reg.task(confirm="Proceed?", rehearse=True)
    def confirm_gate_task():
        return "ran"

    @reg.task(rehearse=True)
    def prompt_task():
        return prompt("Name?")

    @reg.task(rehearse=True)
    def confirm_task():
        return confirm("Sure?")

    @reg.task(rehearse=True)
    def select_task():
        return select("Pick one", ["a", "b"])

    # Under --json: none may block on stdin.
    res_ask = Runner().invoke("--json ask-task", tasks=reg)
    assert not res_ask.ok
    assert "--target is required" in res_ask.stdout

    res_gate = Runner().invoke("--json confirm-gate-task", tasks=reg)
    assert not res_gate.ok
    assert "not confirmed" in res_gate.stdout
    # Explicit --yes approves without reading stdin.
    res_gate_yes = Runner().invoke("--json --yes confirm-gate-task", tasks=reg)
    assert res_gate_yes.ok, res_gate_yes.stderr

    res_prompt = Runner().invoke("--json prompt-task", tasks=reg)
    assert not res_prompt.ok

    res_confirm = Runner().invoke("--json confirm-task", tasks=reg)
    assert not res_confirm.ok

    res_select = Runner().invoke("--json select-task", tasks=reg)
    assert not res_select.ok

    # Under --dry-run: none may block on stdin either.
    res_ask_dry = Runner().invoke("--dry-run ask-task", tasks=reg)
    assert not res_ask_dry.ok

    res_gate_dry = Runner().invoke("--dry-run confirm-gate-task", tasks=reg)
    # A rehearsable task's confirm gate under --dry-run assumes yes with an
    # info note rather than blocking on stdin.
    assert res_gate_dry.ok, res_gate_dry.stderr
    assert "dry-run:" in res_gate_dry.stderr

    res_prompt_dry = Runner().invoke("--dry-run prompt-task", tasks=reg)
    assert not res_prompt_dry.ok

    res_confirm_dry = Runner().invoke("--dry-run confirm-task", tasks=reg)
    assert not res_confirm_dry.ok

    res_select_dry = Runner().invoke("--dry-run select-task", tasks=reg)
    assert not res_select_dry.ok


# --- value-carrying Enums across variadics, env, GlobalOption, config, unions -


def test_value_carrying_enum_binds_via_token_everywhere(tmp_path, monkeypatch):
    seen: dict[str, object] = {}
    reg = Group("root")

    @reg.task
    def var_task(*levels: Level):
        seen["variadic"] = levels

    @reg.task
    def env_task(level: EnvLevel = Level.LOW):
        seen["env"] = level

    union_seen: list[Level | int] = []

    @reg.task
    def union_task(level: Level | int = Level.LOW):
        union_seen.append(level)

    ok_var = Runner().invoke("var-task low high", tasks=reg)
    assert ok_var.ok, ok_var.stderr
    assert seen["variadic"] == (Level.LOW, Level.HIGH)

    monkeypatch.setenv("TEST_LEVEL", "high")
    ok_env = Runner().invoke("env-task", tasks=reg)
    assert ok_env.ok, ok_env.stderr
    assert seen["env"] is Level.HIGH
    monkeypatch.delenv("TEST_LEVEL")

    ok_union_enum = Runner().invoke("union-task --level=high", tasks=reg)
    assert ok_union_enum.ok, ok_union_enum.stderr

    ok_union_int = Runner().invoke("union-task --level=42", tasks=reg)
    assert ok_union_int.ok, ok_union_int.stderr
    assert union_seen == [Level.HIGH, 42]

    # GlobalOption with CLI and config bindings.
    (tmp_path / "pyproject.toml").write_text(
        "[tool.footman.plugins.enum-test]\nlevel = 'high'\n",
        encoding="utf-8",
    )
    (tmp_path / "tasks.py").write_text(
        "import enum\n"
        "from livery.footman import GlobalOption, config_section, task\n\n"
        "config_section('enum-test')\n\n"
        "class Level(enum.Enum):\n"
        "    LOW = 1\n"
        "    HIGH = 2\n\n"
        "LVL = GlobalOption('level', Level, default=Level.LOW, config=True)\n\n"
        "@task\n"
        "def show():\n"
        "    print(LVL.value.name)\n",
        encoding="utf-8",
    )
    ok_cfg = Runner().invoke("show", cwd=tmp_path)
    assert ok_cfg.ok, ok_cfg.stderr
    assert "HIGH" in ok_cfg.stdout

    ok_cli = Runner().invoke("--level=low show", cwd=tmp_path)
    assert ok_cli.ok, ok_cli.stderr
    assert "LOW" in ok_cli.stdout


# --- --describe omits live-evaluated default on computed parameters ----------


def test_describe_drops_default_for_computed_parameters():
    reg = Group("root")

    @reg.task
    def serve(port: ComputedPort = 0, host: str = "localhost"):
        pass

    res = Runner().invoke("--describe=serve", tasks=reg)
    assert res.ok, res.stderr
    data = json.loads(res.stdout)
    serve_entry = next(t for t in data["tasks"] if t["task"] == "serve")
    params = {p["name"]: p for p in serve_entry["params"]}
    assert params["port"]["computed"] is True
    assert "default" not in params["port"]
    assert params["host"]["default"] == "localhost"


# --- soft completers (strict=False) and failing strict completers in --help --


def test_soft_completer_is_not_called_during_split_or_help():
    global _SOFT_CALLS
    _SOFT_CALLS = 0
    reg = Group("root")

    @reg.task
    def pick(item: SoftChoice = "alpha"):
        return item

    tree = _manifest.build_manifest(reg)["tree"]
    live = _app._choices_resolver(reg)
    split_chain(tree, ["pick", "--item=custom"], live)
    assert _SOFT_CALLS == 0

    help_res = Runner().invoke("--help pick", tasks=reg)
    assert help_res.ok, help_res.stderr
    assert _SOFT_CALLS == 0

    run_res = Runner().invoke("pick --item=custom", tasks=reg)
    assert run_res.ok, run_res.stderr
    assert _SOFT_CALLS == 0


def test_strict_completer_failure_in_help_refuses_cleanly():
    reg = Group("root")

    @reg.task
    def deploy(env: StrictChoice = "prod"):
        pass

    res = Runner().invoke("--help deploy", tasks=reg)
    assert res.exit_code == EX_USAGE
    assert "offline forge" in res.stderr
    assert "Traceback" not in res.stderr

    res_json = Runner().invoke("--json --help deploy", tasks=reg)
    assert res_json.exit_code == EX_USAGE
    payload = json.loads(res_json.stdout)
    assert "offline forge" in payload["error"]["message"]
