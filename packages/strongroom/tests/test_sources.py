"""Sources and tiers: refusals first, then the read path that holds."""

from __future__ import annotations

import contextlib
import http.server
import io
import re
import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import (
    Digest,
    ErasedObject,
    FolderSource,
    HttpSource,
    IntegrityError,
    MissingObject,
    OriginHint,
    Store,
    Subject,
    Unreachable,
    _store,
    digest_of,
    fetch_url,
    silent,
)
from livery.strongroom._sources import REDIRECTS

HELLO = digest_of(b"hello")


def _mirror(root: Path, *objects: bytes) -> Store:
    mirror = Store.create(root)
    for data in objects:
        mirror.put(data)
    return mirror


class _Reports:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, message: str) -> None:
        self.lines.append(message)


@contextlib.contextmanager
def _serve(directory: Path) -> Iterator[str]:
    handler = type(
        "Quiet",
        (http.server.SimpleHTTPRequestHandler,),
        {"log_message": lambda self, *args: None},
    )
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), lambda *args: handler(*args, directory=str(directory))
    )
    # A short poll interval: `serve_forever` reads its stop flag once
    # per interval, and the default half second is paid by every stop.
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


#: Seconds to wait for a port nobody listens on. Windows retries a refused
#: connection for two seconds, so the tests that want one wait no longer.
_NO_ANSWER = 0.1


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


# Declaring sources: what is refused before any fetch.


def test_a_fill_policy_and_a_url_are_checked_at_declaration(tmp_path: Path) -> None:
    with pytest.raises(ValueError) as exc_info:
        FolderSource(tmp_path, "move")  # type: ignore[arg-type]
    assert str(exc_info.value)
    with pytest.raises(ValueError) as exc_info:
        HttpSource("ftp://mirror.example/store")
    assert str(exc_info.value)
    with pytest.raises(ValueError) as exc_info:
        OriginHint(HELLO, "file:///tmp/hello")
    assert str(exc_info.value)
    with pytest.raises(ValueError) as exc_info:
        HttpSource("http:///nohost")
    assert str(exc_info.value)


# Fetching: what is refused, skipped, and reported.


def test_fetch_refuses_an_erased_object_before_any_source(tmp_path: Path) -> None:
    mirror = _mirror(tmp_path / "m", b"hello")
    store = Store.create(tmp_path / "s", sources=[FolderSource(mirror.root)])
    store.erase(HELLO, by=Subject("person", "w"), reason="gone")
    with pytest.raises(ErasedObject) as exc_info:
        store.fetch(HELLO)
    assert exc_info.value.code == "object_erased"
    assert str(exc_info.value)


def test_a_miss_raises_missing_object(tmp_path: Path) -> None:
    mirror = _mirror(tmp_path / "m")
    store = Store.create(tmp_path / "s", sources=[FolderSource(mirror.root)])
    with pytest.raises(MissingObject):
        store.fetch(HELLO)


def test_a_corrupt_mirror_is_skipped_and_the_next_source_answers(
    tmp_path: Path,
) -> None:
    bad = Store.create(tmp_path / "bad")
    wrong = bad.object_path(HELLO)
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_bytes(b"hallo")
    good = _mirror(tmp_path / "good", b"hello")
    store = Store.create(
        tmp_path / "s",
        sources=[FolderSource(bad.root), FolderSource(good.root)],
    )
    assert store.fetch(HELLO).read_bytes() == b"hello"
    assert store.get(HELLO) == b"hello"


def test_an_unreachable_http_source_is_skipped_and_reported(tmp_path: Path) -> None:
    reports = _Reports()
    dead = HttpSource(f"http://127.0.0.1:{_closed_port()}", connect_timeout=_NO_ANSWER)
    good = _mirror(tmp_path / "good", b"hello")
    store = Store.create(
        tmp_path / "s", sources=[dead, FolderSource(good.root)], progress=reports
    )
    assert store.fetch(HELLO).read_bytes() == b"hello"
    assert store.get(HELLO) == b"hello"
    assert any(dead.base_url in line for line in reports.lines)


def test_an_http_404_for_the_object_is_the_source_lacking_it(tmp_path: Path) -> None:
    mirror = _mirror(tmp_path / "m")
    reports = _Reports()
    with _serve(mirror.root) as base:
        store = Store.create(
            tmp_path / "s", sources=[HttpSource(base)], progress=reports
        )
        with pytest.raises(MissingObject):
            store.fetch(HELLO)
    assert any("HTTP 404" in line for line in reports.lines)


def test_offline_never_consults_an_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    @contextlib.contextmanager
    def never(url: str, **kwargs: Any) -> Iterator[io.BytesIO]:
        calls.append(url)
        yield io.BytesIO(b"hello")

    monkeypatch.setattr(_store, "fetch_url", never)
    hint = OriginHint(HELLO, "https://vendor.example/hello.bin")
    store = Store.create(tmp_path / "s", sources=[hint], offline=True)
    with pytest.raises(MissingObject):
        store.fetch(HELLO)
    assert calls == []


def test_an_origin_serving_wrong_bytes_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextlib.contextmanager
    def wrong(url: str, **kwargs: Any) -> Iterator[io.BytesIO]:
        yield io.BytesIO(b"hallo")

    monkeypatch.setattr(_store, "fetch_url", wrong)
    hint = OriginHint(HELLO, "https://vendor.example/hello.bin")
    store = Store.create(tmp_path / "s", sources=[hint])
    with pytest.raises(IntegrityError) as exc_info:
        store.fetch(HELLO)
    assert exc_info.value.code == "digest_mismatch"
    assert str(exc_info.value)
    assert store.state(HELLO) == "absent"


def test_fetch_url_refuses_every_non_200_and_every_failure(tmp_path: Path) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "ok").write_bytes(b"ok")
    with _serve(folder) as base:
        with (
            pytest.raises(Unreachable) as exc_info,
            fetch_url(f"{base}/missing", connect_timeout=1, transfer_timeout=1),
        ):
            pass
        assert exc_info.value.code == "source_unavailable"
        assert exc_info.value.status == 404
        assert str(exc_info.value)
        with fetch_url(f"{base}/ok?x=1", connect_timeout=1, transfer_timeout=1) as got:
            assert got.read() == b"ok"
    # Windows retries a refused connection for about a second before
    # reporting it, in its own words.
    with (
        pytest.raises(Unreachable) as exc_info,
        fetch_url(
            f"http://127.0.0.1:{_closed_port()}/",
            connect_timeout=_NO_ANSWER,
            transfer_timeout=1,
        ),
    ):
        pass
    assert exc_info.value.code == "source_unavailable"
    assert str(exc_info.value)


@contextlib.contextmanager
def _redirecting(directory: Path) -> Iterator[str]:
    """A server whose `/hop/<n>` redirects to `/hop/<n-1>` and `/hop/0` to `/ok`.

    `/loop` redirects to itself, `/nowhere` redirects with no location,
    and `/see` answers 303 to `/ok`; the rest serves *directory*.
    """

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_HEAD(self) -> None:
            if not self._redirect():
                super().do_HEAD()

        def do_GET(self) -> None:
            if not self._redirect():
                super().do_GET()

        def _redirect(self) -> bool:
            hop = re.fullmatch(r"/hop/(\d+)", self.path)
            if hop is not None:
                n = int(hop[1])
                self.send_response(302)
                self.send_header("Location", f"/hop/{n - 1}" if n else "/ok")
                self.end_headers()
                return True
            if self.path == "/loop":
                self.send_response(301)
                self.send_header("Location", "/loop")
                self.end_headers()
                return True
            if self.path == "/nowhere":
                self.send_response(302)
                self.end_headers()
                return True
            if self.path == "/see":
                self.send_response(303)
                self.send_header("Location", "/ok")
                self.end_headers()
                return True
            if self.path == "/off":
                self.send_response(302)
                self.send_header("Location", "ftp://nowhere.test/x")
                self.end_headers()
                return True
            return False

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), lambda *args: Handler(*args, directory=str(directory))
    )
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_fetch_url_follows_a_bounded_redirect_chain_and_refuses_the_rest(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "ok").write_bytes(b"ok")
    with _redirecting(folder) as base:
        # A release asset behind a redirect lands, for GET and HEAD alike.
        with fetch_url(f"{base}/hop/1", connect_timeout=1, transfer_timeout=1) as got:
            assert got.status == 200 and got.read() == b"ok"
        with fetch_url(f"{base}/see", connect_timeout=1, transfer_timeout=1) as got:
            assert got.read() == b"ok"
        with fetch_url(
            f"{base}/hop/0", connect_timeout=1, transfer_timeout=1, method="HEAD"
        ) as head:
            assert head.status == 200
        # Exactly the bound is followed; one hop more refuses naming the chain.
        with fetch_url(
            f"{base}/hop/{REDIRECTS - 1}", connect_timeout=1, transfer_timeout=1
        ) as got:
            assert got.read() == b"ok"
        with (
            pytest.raises(Unreachable) as exc_info,
            fetch_url(f"{base}/hop/{REDIRECTS}", connect_timeout=1, transfer_timeout=1),
        ):
            pass
        assert exc_info.value.code == "source_unavailable"
        assert "/hop/0 -> /ok" in str(exc_info.value)
        with (
            pytest.raises(Unreachable) as exc_info,
            fetch_url(f"{base}/loop", connect_timeout=1, transfer_timeout=1),
        ):
            pass
        assert exc_info.value.code == "source_unavailable"
        assert str(exc_info.value)
        with (
            pytest.raises(Unreachable) as exc_info,
            fetch_url(f"{base}/nowhere", connect_timeout=1, transfer_timeout=1),
        ):
            pass
        assert exc_info.value.code == "source_unavailable"
        assert str(exc_info.value)
        # A redirect off http is refused as no URL at all.
        with (
            pytest.raises(Unreachable) as exc_info,
            fetch_url(f"{base}/off", connect_timeout=1, transfer_timeout=1),
        ):
            pass
        assert exc_info.value.code == "source_unavailable"
        assert str(exc_info.value)


# Then the read path that holds.


def test_a_copy_folder_lands_locally(tmp_path: Path) -> None:
    mirror = _mirror(tmp_path / "m", b"hello", b"world")
    copying = Store.create(tmp_path / "copy", sources=[FolderSource(mirror.root)])
    assert copying.fetch(HELLO).read_bytes() == b"hello"
    assert copying.state(HELLO) == "present"
    assert copying.get(HELLO) == b"hello"


def test_an_origin_hint_answers_only_its_own_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    @contextlib.contextmanager
    def vendor(url: str, **kwargs: Any) -> Iterator[io.BytesIO]:
        calls.append(url)
        yield io.BytesIO(b"hello")

    monkeypatch.setattr(_store, "fetch_url", vendor)
    hello = OriginHint(HELLO, "https://vendor.example/hello.bin")
    other = OriginHint(digest_of(b"other"), "https://vendor.example/other.bin")
    store = Store.create(tmp_path / "s", sources=[other, hello])
    assert store.fetch(HELLO).read_bytes() == b"hello"
    assert calls == ["https://vendor.example/hello.bin"]
    assert store.get(HELLO) == b"hello"


def test_the_default_progress_sink_is_silent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    silent("nothing")
    assert capsys.readouterr().out == ""


def test_sources_describe_themselves(tmp_path: Path) -> None:
    assert FolderSource(tmp_path).describe() == f"folder {tmp_path} (copy)"
    assert HttpSource("http://m.example/x/").describe() == "http http://m.example/x/"
    assert HttpSource("http://m.example/x/").url("a") == "http://m.example/x/a"
    assert (
        OriginHint(HELLO, "http://v.example/h").describe()
        == "origin http://v.example/h"
    )
    assert isinstance(Digest.parse(str(HELLO)), Digest)


@contextlib.contextmanager
def _recording(redirect_to: str) -> Iterator[tuple[str, list[dict[str, str]]]]:
    """A server recording each request's headers; `/go` redirects to *redirect_to*."""
    seen: list[dict[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            seen.append({k.lower(): v for k, v in self.headers.items()})
            if self.path == "/go":
                self.send_response(302)
                self.send_header("Location", redirect_to)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


def test_fetch_url_sends_headers_to_the_first_host_alone_and_names_the_status(
    tmp_path: Path,
) -> None:
    # The refusal first: an answered status rides the error, a failed
    # connection carries none.
    folder = tmp_path / "f"
    folder.mkdir()
    with _serve(folder) as base:
        with (
            pytest.raises(Unreachable) as refused,
            fetch_url(f"{base}/missing", connect_timeout=1, transfer_timeout=1),
        ):
            pass
        assert refused.value.status == 404
    with (
        pytest.raises(Unreachable) as failed,
        fetch_url(
            f"http://127.0.0.1:{_closed_port()}/",
            connect_timeout=_NO_ANSWER,
            transfer_timeout=1,
        ),
    ):
        pass
    assert failed.value.status is None
    # The headers reach the first host, and a redirect on that host,
    # and never another host: an API token stays off the storage host.
    token = {"Authorization": "Bearer secret", "User-Agent": "t"}
    with (
        _recording("") as (other, other_seen),
        _recording(f"{other}/asset") as (api, api_seen),
        fetch_url(
            f"{api}/go", connect_timeout=1, transfer_timeout=1, headers=token
        ) as got,
    ):
        assert got.read() == b"ok"
    assert api_seen[0]["authorization"] == "Bearer secret"
    assert api_seen[0]["user-agent"] == "t"
    assert not {"authorization", "user-agent"} & set(other_seen[0])
