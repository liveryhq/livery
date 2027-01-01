"""Unit tests for contextvars host bindings, capability gates, and MemoryHost."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery.workshop_sdk import (
    DirEntry,
    ExecRequest,
    ExecResult,
    SdkError,
    answer,
    bind_host,
    exec,
    exec_tool,
    list_dir,
    log,
    read_file,
    read_series,
    read_text,
    write_series,
)
from livery.workshop_sdk.testing import MemoryHost


def test_unbound_host_calls_all_raise_unbound_host() -> None:
    calls = [
        lambda: read_file("pyproject.toml"),
        lambda: read_text("pyproject.toml"),
        lambda: list_dir(),
        lambda: answer("python.module-roots"),
        lambda: exec_tool(ExecRequest(argv=("ruff",))),
        lambda: exec(ExecRequest(argv=("ruff",))),
        lambda: log("info", "hello"),
        lambda: read_series("metrics"),
        lambda: write_series("observatory/index", {"k": {"v": 1}}, message="init"),
    ]
    for call in calls:
        with pytest.raises(SdkError) as exc_info:
            call()
        assert exc_info.value.code == "unbound_host"


def test_nested_bind_host_restores_context_even_on_exception() -> None:
    outer = MemoryHost(files={"id.txt": "outer"})
    inner = MemoryHost(files={"id.txt": "inner"})

    with outer.bind(store_read=("metrics",)) as bound_outer:
        assert bound_outer is outer
        assert read_text("id.txt") == "outer"

        with (
            pytest.raises(RuntimeError, match="inner boom"),
            bind_host(inner, store_read=("queue/state",)),
        ):
            assert read_text("id.txt") == "inner"
            with pytest.raises(SdkError) as denied_info:
                read_series("metrics")
            assert denied_info.value.code == "capability_denied"
            raise RuntimeError("inner boom")

        assert read_text("id.txt") == "outer"
        assert read_series("metrics") == ()

    with pytest.raises(SdkError) as unbound_info:
        read_text("id.txt")
    assert unbound_info.value.code == "unbound_host"


def test_vfs_read_file_read_text_and_list_dir() -> None:
    host = MemoryHost(
        files={
            "README.md": "# Title\n",
            "scripts/build.sh": b"#!/bin/sh\n",
            "packages/ci/pyproject.toml": "[project]\nname = 'livery-ci'\n",
            "binary.bin": b"\xff\xfe\xfd",
        },
        executable_files=("scripts/build.sh",),
        symlinks={
            "latest": "packages/ci",
            "links/current": "../packages/ci",
        },
    )

    with host.bind():
        assert read_file("README.md") == b"# Title\n"
        assert read_text("./README.md") == "# Title\n"
        assert read_file("missing.txt") is None
        assert read_text("missing.txt") is None

        with pytest.raises(SdkError) as root_err:
            read_file(".")
        assert root_err.value.code == "invalid_path"

        with pytest.raises(SdkError) as utf8_err:
            read_text("binary.bin")
        assert utf8_err.value.code == "invalid_payload"

        root_entries = list_dir(".")
        assert root_entries == (
            DirEntry(name="README.md", kind="file", size=8, executable=False),
            DirEntry(name="binary.bin", kind="file", size=3, executable=False),
            DirEntry(name="latest", kind="symlink", size=11, executable=False),
            DirEntry(name="links", kind="dir", size=0, executable=False),
            DirEntry(name="packages", kind="dir", size=0, executable=False),
            DirEntry(name="scripts", kind="dir", size=0, executable=False),
        )
        assert list_dir("scripts") == (
            DirEntry(name="build.sh", kind="file", size=10, executable=True),
        )
        assert list_dir("links") == (
            DirEntry(name="current", kind="symlink", size=14, executable=False),
        )
        assert list_dir("nonexistent") == ()

        host.put_file("scripts/build.sh", "#!/bin/sh\necho ok\n", executable=False)
        assert list_dir("scripts") == (
            DirEntry(name="build.sh", kind="file", size=18, executable=False),
        )
        host.remove_file("scripts/build.sh")
        assert list_dir("scripts") == ()

    with pytest.raises(SdkError) as dot_err:
        host.put_file(".", "bad")
    assert dot_err.value.code == "invalid_path"


def test_answer_exec_and_log_capabilities() -> None:
    def handle_exec(request: ExecRequest) -> ExecResult:
        return ExecResult(
            exit_code=0,
            stdout=" ".join(request.argv).encode("utf-8"),
            duration_ms=5,
        )

    host = MemoryHost(
        answers={("python.module-roots", "./packages/ci/"): ["livery.ci"]},
        exec_handler=handle_exec,
        allowed_tools=("ruff",),
    )

    with host.bind():
        roots = answer("python.module-roots", "packages/ci")
        assert roots == ["livery.ci"]
        roots.append("mutated")
        assert answer("python.module-roots", "packages/ci") == ["livery.ci"]
        assert answer("unknown.query") is None

        with pytest.raises(SdkError) as q_err:
            answer("")
        assert q_err.value.code == "invalid_payload"

        res = exec(ExecRequest(argv=("/opt/toolroom/bin/ruff", "check")))
        assert res.stdout_text == "/opt/toolroom/bin/ruff check"
        assert len(host.exec_requests) == 1

        with pytest.raises(SdkError) as denied_err:
            exec_tool(ExecRequest(argv=("git", "status")))
        assert denied_err.value.code == "tool_denied"

        bad_req: Any = {"argv": ["ruff"]}
        with pytest.raises(SdkError) as req_err:
            exec_tool(bad_req)
        assert req_err.value.code == "invalid_payload"

        for level in ("debug", "info", "warning", "error"):
            log(level, f"msg-{level}")
        assert host.logs == [
            ("debug", "msg-debug"),
            ("info", "msg-info"),
            ("warning", "msg-warning"),
            ("error", "msg-error"),
        ]

        bad_level: Any = "trace"
        with pytest.raises(SdkError) as lvl_err:
            log(bad_level, "bad")
        assert lvl_err.value.code == "invalid_payload"

        bad_msg: Any = 123
        with pytest.raises(SdkError) as msg_err:
            log("info", bad_msg)
        assert msg_err.value.code == "invalid_payload"


def test_default_memory_host_exec_and_non_cbor_host_answer_guard() -> None:
    default_host = MemoryHost()
    with default_host.bind():
        res = exec_tool(ExecRequest(argv=("any-tool",)))
        assert res == ExecResult(exit_code=0)

    default_host.answers[("bad.query", ".")] = Path("/not/cbor")
    with default_host.bind(), pytest.raises(SdkError) as exc_info:
        answer("bad.query")
    assert exc_info.value.code == "invalid_payload"


def test_series_capabilities_enforcement_and_persistence() -> None:
    host = MemoryHost(
        series={
            "metrics": {
                "run-2": {"duration_ms": 200},
                "run-1": {"duration_ms": 100},
            }
        }
    )

    with host.bind():
        with pytest.raises(SdkError) as r_err:
            read_series("metrics")
        assert r_err.value.code == "capability_denied"

        with pytest.raises(SdkError) as w_err:
            write_series(
                "observatory/index",
                {"latest": {"ok": True}},
                message="update index",
            )
        assert w_err.value.code == "capability_denied"

    with host.bind(
        store_read=("metrics", "observatory/index"),
        store_write=("observatory/index",),
    ):
        rows = read_series("metrics")
        assert rows == ({"duration_ms": 100}, {"duration_ms": 200})

        write_series(
            "observatory/index",
            {"b": {"count": 2}, "a": {"count": 1}},
            message="publish snapshot",
        )
        assert host.series_commits == [
            ("observatory/index", ("a", "b"), "publish snapshot")
        ]
        assert read_series("observatory/index") == ({"count": 1}, {"count": 2})

        with pytest.raises(SdkError) as blank_msg:
            write_series("observatory/index", {"a": {"count": 1}}, message="   ")
        assert blank_msg.value.code == "invalid_payload"

        bad_rows: Any = [("a", {"count": 1})]
        with pytest.raises(SdkError) as rows_err:
            write_series("observatory/index", bad_rows, message="msg")
        assert rows_err.value.code == "invalid_payload"

        empty_row_key: Any = {"": {"count": 1}}
        with pytest.raises(SdkError) as key_err:
            write_series("observatory/index", empty_row_key, message="msg")
        assert key_err.value.code == "invalid_payload"


def test_answer_hands_the_host_its_payload_unchanged() -> None:
    sent = {
        "path": "C:\\work\\pkg\\tests",
        "url": "https://example.com//a/../b",
        "env": {"PATH": "/bin:/usr/bin", "EMPTY": ""},
        "files": ["a\\b.py", "//server/share"],
        "raw": b"\x00\xff",
    }
    host = MemoryHost()
    with bind_host(host):
        assert answer("workshop.unit-ops:any", payload=sent) is None
        assert answer("workshop.unit-ops:none") is None
    assert host.answer_payloads == [("workshop.unit-ops:any", sent)]


def test_a_refused_payload_names_the_key_and_never_the_value() -> None:
    host = MemoryHost()
    bad: dict[str, Any] = {"env": {"TOKEN": "s3cret", "HOME": Path("/s3cret")}}
    with bind_host(host), pytest.raises(SdkError) as refused:
        answer("workshop.unit-ops:any", payload=bad)
    assert refused.value.code == "invalid_payload"
    assert "env.HOME" in str(refused.value)
    assert "s3cret" not in str(refused.value)
    assert host.answer_payloads == []
