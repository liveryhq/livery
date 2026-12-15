"""Cross-platform LF stdin semantics in standalone toolroom spawns."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest

import livery.toolroom.tools as tools
from livery.toolroom.tools import _host


@pytest.fixture(autouse=True)
def _standalone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_host, "hosted", lambda: False)


def test_str_input_sends_raw_utf8_lf_bytes_without_text_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`str` stdin encodes as UTF-8 bytes without `text=True` newline translation."""
    seen: list[dict[str, Any]] = []
    real_run = subprocess.run

    def _spy(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(dict(kwargs))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy)

    payload = "first\nsecond\nhéllo\n"
    reader = "import sys; print(repr(sys.stdin.buffer.read()))"
    result = tools.python.opts(input=payload)("-c", reader)

    assert result.ok
    assert len(seen) == 1
    assert not seen[0].get("text")
    assert not seen[0].get("universal_newlines")
    assert seen[0]["input"] == payload.encode("utf-8")
    assert result.stdout.strip() == repr(payload.encode("utf-8"))


def test_str_input_preserves_explicit_crlf_and_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit CRLF in `str` stdin stays verbatim and empty string still pipes EOF."""
    seen: list[dict[str, Any]] = []
    real_run = subprocess.run

    def _spy(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(dict(kwargs))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy)

    reader = "import sys; print(repr(sys.stdin.buffer.read()))"
    crlf = tools.python.opts(input="a\r\nb\n")("-c", reader)
    empty = tools.python.opts(input="")("-c", reader)

    assert crlf.stdout.strip() == repr(b"a\r\nb\n")
    assert empty.stdout.strip() == repr(b"")
    assert seen[0]["input"] == b"a\r\nb\n"
    assert seen[1]["input"] == b""


def test_str_and_none_input_normalize_output_newlines_and_replace_invalid_utf8(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Text-lane `str` and `None` stdin normalize output newlines and invalid bytes."""
    seen: list[dict[str, Any]] = []
    real_run = subprocess.run

    def _spy(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(dict(kwargs))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy)

    emitter = (
        "import sys; "
        "sys.stdout.buffer.write(b'a\\r\\nb\\rc\\n\\xff'); "
        "sys.stderr.buffer.write(b'e1\\r\\ne2\\r\\xfe')"
    )
    with_str = tools.python.opts(input="ignored\n")("-c", emitter)
    with_none = tools.python("-c", emitter)

    assert with_str.stdout == "a\nb\nc\n\ufffd"
    assert with_str.stderr == "e1\ne2\n\ufffd"
    assert with_none.stdout == "a\nb\nc\n\ufffd"
    assert with_none.stderr == "e1\ne2\n\ufffd"
    assert seen[0]["input"] == b"ignored\n"
    assert seen[1]["input"] is None
    assert not seen[1].get("text")


def test_bytes_input_keeps_surrogateescape_and_raw_output_newlines() -> None:
    """Binary-lane `bytes` stdin keeps surrogateescape with no newline folding."""
    payload = b"raw\r\nlines\r\n\xff\xfe"
    echo = (
        "import sys; data = sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(data); sys.stderr.buffer.write(data)"
    )
    t = tools.Tool("python", "-c", echo, path=sys.executable)
    result = t.opts(input=payload)()

    assert result.ok
    assert result.stdout.encode("utf-8", "surrogateescape") == payload
    assert result.stderr.encode("utf-8", "surrogateescape") == payload
