"""Coverage tests for the toolroom bridge, host seam, and testing double."""

from __future__ import annotations

import io
import sys
import types
from typing import Any

import pytest

import livery.toolroom.tools as tools
from livery.toolroom.tools import Result, Tool, _host, stub, testing
from livery.toolroom.tools.testing import answers


def test_version_tuple_handles_build_tails_non_numeric_segments_and_empty() -> None:
    assert tools.version_tuple("0.6.0-wk.5") == (0, 6, 0)
    assert tools.version_tuple("1.13.0.git.kitware.jobserver-1") == (1, 13, 0)
    assert tools.version_tuple("2.4.1") == (2, 4, 1)
    assert tools.version_tuple("") == ()
    assert tools.version_tuple("abc") == ()


def test_off_and_consumed_repr() -> None:
    assert repr(tools.off) == "off"
    assert repr(tools._CONSUMED) == "<input consumed>"


def test_load_color_degrades_on_missing_colordata_and_handles_off_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(tools, "_colordata", raising=False)
    monkeypatch.setitem(sys.modules, "livery.toolroom.tools._colordata", None)
    assert tools._load_color() == {}

    fake = types.ModuleType("livery.toolroom.tools._colordata")
    fake.__dict__["COLOUR"] = {
        "env_only": ("envtool", "env", "env", (), (), False),
        "off_flag": ("offtool", "env", "flag", (), ("--no-color",), True),
    }
    monkeypatch.setitem(sys.modules, "livery.toolroom.tools._colordata", fake)
    loaded = tools._load_color()
    assert "envtool" not in loaded
    assert loaded["offtool"][""] == tools._ColorFlag(
        on=(), off=("--no-color",), pre_verb=True
    )


def test_attach_falls_back_when_secret_subclass_cannot_rebuild() -> None:
    class _UnrebuildableSecret(str):
        def __new__(cls, value: str, _tag: str) -> _UnrebuildableSecret:
            return super().__new__(cls, value)

        def reveal(self) -> str:
            return str(self)

    secret = _UnrebuildableSecret("s3cr3t", "required-tag")
    attached = tools._attach("--token=", secret)
    assert type(attached) is str
    assert attached == "--token=s3cr3t"


def test_quote_uses_windows_list2cmdline_on_win32(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert tools._quote("hello world") == '"hello world"'


def test_public_metadata_helpers_return_copies() -> None:
    assert tools.console_script("pytest") is not None
    assert tools.console_script("definitely-no-such-console-script-xyz") is None

    negs = tools.negations()
    assert negs["mkdocs"]["clean"] == "--dirty"
    negs["mkdocs"]["clean"] = "mutated"
    assert tools.negations()["mkdocs"]["clean"] == "--dirty"

    wraps = tools.wrappers()
    assert "run" in wraps["uv"]
    wraps["extra"] = frozenset({"x"})
    assert "extra" not in tools.wrappers()

    controls = tools.colour_controls()
    assert controls["git"][0] == "git"
    controls.pop("git")
    assert "git" in tools.colour_controls()


def test_accepts_args_returns_false_for_unintrospectable_object() -> None:
    assert tools._accepts_args(object()) is False


def test_tool_getattr_rejects_underscore_attributes() -> None:
    with pytest.raises(AttributeError):
        _ = Tool("git")._nonexistent_private_attr


def test_module_getattr_redirects_public_submodules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(tools, "stub", raising=False)
    monkeypatch.delattr(tools, "testing", raising=False)
    resolved_stub: object = tools.__getattr__("stub")
    resolved_testing: object = tools.__getattr__("testing")
    assert resolved_stub is stub
    assert resolved_testing is testing


def test_in_process_zero_arg_entry_uses_argv_router_in_active_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.footman import Group, _manifest, _schedule
    from livery.footman._split import split_chain

    seen: list[list[str]] = []

    def zero_arg_main() -> int:
        seen.append(list(sys.argv))
        return 0

    class _EP:
        def load(self) -> Any:
            return zero_arg_main

    monkeypatch.setattr(
        tools,
        "_console_entrypoint",
        lambda name: _EP() if name == "legacy-zero" else None,
    )

    reg = Group("root")

    @reg.task
    def go() -> None:
        Tool("legacy-zero", in_process=True)("check", fix=True)

    tree = _manifest.build_manifest(reg)["tree"]
    _, segments = split_chain(tree, ["go"])
    results = {r.task: r for r in _schedule.run_plan(reg, segments)}
    assert results["go"].ok, results["go"].error
    assert seen == [["legacy-zero", "check", "--fix"]]


def test_in_process_entry_override_handles_missing_and_invalid_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_host, "hosted", lambda: True)

    missing = Tool("missing-entry", entry="definitely_no_such_module_xyz:main")
    with pytest.raises(ValueError, match="no importable in-process entry"):
        missing.opts(in_process=True)()

    nested_missing = Tool(
        "nested-missing-entry", entry="definitely_no_such_pkg_xyz.sub:main"
    )
    with pytest.raises(ValueError, match="no importable in-process entry"):
        nested_missing.opts(in_process=True)()

    relative = Tool("relative-entry", entry=".relative_mod:main")
    with pytest.raises(ValueError, match="no importable in-process entry"):
        relative.opts(in_process=True)()


def test_installed_version_errors_on_unreadable_or_nonzero_and_reads_stderr() -> None:
    with (
        answers({("fake-ver", "--version"): "no version digits here"}),
        pytest.raises(ValueError, match="could not read a version"),
    ):
        Tool("fake-ver").installed_version()

    with (
        answers({("fake-fail", "--version"): 1}),
        pytest.raises(ValueError, match="could not read a version"),
    ):
        Tool("fake-fail").installed_version()

    with answers(
        {("fake-stderr", "--version"): Result(0, stderr="OpenSSH_10.4p1, LibreSSL 4.1")}
    ):
        assert Tool("fake-stderr").installed_version() == (10, 4)


def test_host_result_repr_and_hosted_without_footman(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res = Result(0, tokens=("git", "status"))
    assert repr(res) == "Result(0, command='git status')"

    monkeypatch.delitem(sys.modules, "livery.footman", raising=False)
    assert _host.hosted() is False


def test_host_note_standalone_quiet_and_verbose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Standalone: note is silently dropped.
    with monkeypatch.context() as standalone:
        standalone.setattr(_host, "hosted", lambda: False)
        _host.note("standalone note\n")

    # Hosted: writes to real_stderr only when verbose=True.
    from livery.footman import Group, _manifest, _schedule
    from livery.footman._split import split_chain

    buf = io.StringIO()
    monkeypatch.setattr("livery.footman.real_stderr", lambda: buf)

    reg = Group("root")

    @reg.task
    def notify() -> None:
        _host.note("demotion note\n")

    tree = _manifest.build_manifest(reg)["tree"]
    _, segments = split_chain(tree, ["notify"])

    _schedule.run_plan(reg, segments, ctx_config={"verbose": False})
    assert buf.getvalue() == ""

    _schedule.run_plan(reg, segments, ctx_config={"verbose": True})
    assert "demotion note\n" in buf.getvalue()


def test_host_run_colour_fallback_and_standalone_callable_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unintrospectable fm_run falls back to False.
    monkeypatch.setattr(_host, "_RUN_COLOUR", None)
    assert _host._run_takes_colour(object()) is False

    # Hosted with legacy fm_run (no color= kwarg): auto skips note, explicit notes.
    captured_calls: list[dict[str, Any]] = []
    notes: list[str] = []

    def legacy_run(target: Any, **kwargs: Any) -> Result:
        captured_calls.append(kwargs)
        return Result(0)

    monkeypatch.setattr(_host, "hosted", lambda: True)
    monkeypatch.setattr(_host, "_RUN_COLOUR", False)
    monkeypatch.setattr(_host, "note", notes.append)
    monkeypatch.setattr("livery.footman.run", legacy_run)

    _host.run(["echo", "hi"], parts=(("prog", "echo"),), exact=("echo", "hi"))
    assert "color" not in captured_calls[-1]
    assert notes == []

    _host.run(
        ["echo", "hi"],
        parts=(("prog", "echo"),),
        exact=("echo", "hi"),
        color="always",
    )
    assert "color" not in captured_calls[-1]
    assert len(notes) == 1
    assert "no run(color=)" in notes[0]

    # Standalone refuses callable target.
    monkeypatch.setattr(_host, "hosted", lambda: False)
    with pytest.raises(TypeError, match="needs a footman host"):
        _host.run(lambda: 0, parts=(), exact=())


def test_testing_call_repr_and_hosted_without_footman(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with answers({("git", "--version"): "git version 2.45.0"}) as calls:
        tools.git.status()
        tools.git.installed_version()

    assert repr(calls[0]) == "Call('git status', call)"
    assert repr(calls[1]) == "Call('git --version', probe)"

    monkeypatch.setitem(sys.modules, "livery.footman", None)
    with (
        pytest.raises(ImportError, match="install footman"),
        answers(hosted=True),
    ):
        pytest.fail("answers(hosted=True) should fail before entering the block")
