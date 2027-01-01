"""Reading over HTTP, and unpacking what was read: bytes, JSON, a file, an archive.

One retrying read over [livery.strongroom.fetch_url][] for the store
and for every reader built on it. A transient failure (a connection
that dropped, a timeout, a 408, a 429, a 5xx) is tried again after a
pause; an answer (a 404, a 403) is final at once, since asking again
does not change it. Reach for [livery.toolroom.fetch_bytes][]
for an index, [livery.toolroom.fetch_json][] for a forge API
with its token, [livery.toolroom.fetch_file][] for an asset
cached by name, and [livery.toolroom.unpack][] to extract an
archive whole into a directory.
"""

from __future__ import annotations

import json
import os
import tarfile
import time
import uuid
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, ClassVar

from livery.strongroom import PolicyDenied as _StrongroomPolicyDenied
from livery.strongroom import Unreachable, fetch_url
from livery.toolroom._errors import ToolroomError
from livery.toolroom._record import ARCHIVE_SUFFIXES

USER_AGENT = "livery-toolroom"
"""What every read says it is; GitHub and GitLab refuse a request without one."""

TRIES = 3
"""How many times a transient failure is tried before it is reported."""

BACKOFF = 1.0
"""Seconds between tries, multiplied by the try number."""

ARCHIVES = ARCHIVE_SUFFIXES
"""The archive suffixes the store unpacks; the record module's list."""

ZSTD = (".tar.zst", ".tzst")
"""The archive suffixes that need a Python whose `tarfile` reads zstd."""

_TRANSIENT_STATUSES = frozenset({408, 429})


class FetchError(ToolroomError, Unreachable):
    """A URL not read after the tries; the message names it and the last cause."""

    CODES: ClassVar[tuple[str, ...]] = (
        "http_error",
        "invalid_json",
        "transport_error",
    )

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
    ) -> None:
        resolved_code = (
            code
            if code is not None
            else ("http_error" if status is not None else "transport_error")
        )
        ToolroomError.__init__(self, message, code=resolved_code)
        self.status = status


class PolicyDenied(ToolroomError, _StrongroomPolicyDenied):
    """A remote host denied access (HTTP 401, 403, or 451); fail closed, no retry."""

    CODES: ClassVar[tuple[str, ...]] = ("policy_denied",)

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str = "policy_denied",
    ) -> None:
        ToolroomError.__init__(self, message, code=code)
        self.status = status


class UnpackError(ToolroomError):
    """An archive that will not unpack; the message names the archive and why."""

    CODES: ClassVar[tuple[str, ...]] = ("extract_failed", "unsupported_archive")

    def __init__(self, message: str, *, code: str = "extract_failed") -> None:
        super().__init__(message, code=code)


def api_headers(url: str) -> dict[str, str]:
    """The headers a read of *url* sends: a user agent, and GitHub's token for its API.

    The token comes from the environment (`GH_TOKEN`, then
    `GITHUB_TOKEN`) so nothing here depends on a CLI: GitHub allows 60
    unauthenticated API calls an hour per address and 5,000 with a
    token, and a shared runner spends the smaller budget on whoever
    else is on it. Only a URL on GitHub's API host gets the token;
    [livery.strongroom.fetch_url][] keeps it off any other host a
    redirect reaches.
    """
    headers = {"User-Agent": USER_AGENT}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    return headers


def transient(error: Unreachable) -> bool:
    """Whether *error* is about the connection rather than the object.

    A failed connection, a timeout and a chain that did not end carry no
    status and are worth another try; so are a 408, a 429 and any 5xx.
    Every other status is the source's answer.
    """
    if error.status is None:
        return True
    return error.status in _TRANSIENT_STATUSES or 500 <= error.status < 600


sleep: Callable[[float], None] = time.sleep
"""Waits between tries. A variable, so a test retries without the pause."""


def fetch_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    tries: int = TRIES,
    connect_timeout: float = 10.0,
    transfer_timeout: float = 600.0,
) -> bytes:
    """The bytes at *url*, read whole; a transient failure is tried *tries* times.

    *headers* default to [livery.toolroom.api_headers][] for the
    URL.

    Raises:
        FetchError: when the tries are spent, or at once for an answer
            that says the object is not there.
    """
    sent = dict(headers) if headers is not None else api_headers(url)
    last: Unreachable | None = None
    for attempt in range(max(1, tries)):
        try:
            with fetch_url(
                url,
                connect_timeout=connect_timeout,
                transfer_timeout=transfer_timeout,
                headers=sent,
            ) as response:
                return response.read()
        except _StrongroomPolicyDenied as error:
            raise PolicyDenied(
                f"{url}: {error}",
                status=error.status,
                code="policy_denied",
            ) from None
        except Unreachable as error:
            last = error
            if not transient(error) or attempt + 1 == tries:
                break
            sleep(BACKOFF * (attempt + 1))
    raise FetchError(
        f"{url}: {last}",
        status=last.status if last else None,
        code="http_error" if (last and last.status is not None) else "transport_error",
    )


def fetch_json(url: str, *, tries: int = TRIES) -> Any:
    """The JSON at *url*, whatever shape the endpoint answers with.

    Raises:
        FetchError: when the URL cannot be read, or answers with
            something that is not JSON.
    """
    data = fetch_bytes(url, tries=tries)
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError as error:
        raise FetchError(
            f"{url}: answered, but not with JSON ({error})",
            code="invalid_json",
        ) from error


def fetch_file(url: str, into: Path, *, tries: int = TRIES) -> Path:
    """Download *url* into *into*, named by its last path segment; the file.

    A file already there with bytes in it is the download, so a second
    ask costs nothing. A download that fails part-way leaves nothing
    behind: a part-written file is never a hit.

    Raises:
        FetchError: when the URL cannot be read after the tries.
    """
    into.mkdir(parents=True, exist_ok=True)
    dest = into / url.rsplit("/", 1)[-1]
    if dest.is_file() and dest.stat().st_size:
        return dest
    last: Unreachable | None = None
    for attempt in range(max(1, tries)):
        part = dest.parent / f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.part"
        try:
            with fetch_url(
                url,
                connect_timeout=10.0,
                transfer_timeout=600.0,
                headers=api_headers(url),
            ) as response:
                headers = getattr(response, "headers", None)
                raw_len = headers.get("Content-Length") if headers is not None else None
                expected_len = (
                    int(raw_len)
                    if isinstance(raw_len, str) and raw_len.isdigit()
                    else None
                )
                written = 0
                with part.open("wb") as out:
                    while chunk := response.read(65536):
                        written += len(chunk)
                        out.write(chunk)
                if expected_len is not None and written != expected_len:
                    raise Unreachable(
                        f"truncated download: got {written} of {expected_len} bytes"
                    )
            os.replace(part, dest)
            return dest
        except _StrongroomPolicyDenied as error:
            part.unlink(missing_ok=True)
            raise PolicyDenied(
                f"{url}: {error}",
                status=error.status,
                code="policy_denied",
            ) from None
        except (Unreachable, OSError) as error:
            part.unlink(missing_ok=True)
            last = error if isinstance(error, Unreachable) else Unreachable(str(error))
            if not transient(last) or attempt + 1 == tries:
                break
            sleep(BACKOFF * (attempt + 1))
        except BaseException:
            part.unlink(missing_ok=True)
            raise
    raise FetchError(
        f"{url}: {last}",
        status=last.status if last else None,
        code="http_error" if (last and last.status is not None) else "transport_error",
    )


def unpack(archive: Path, into: Path, *, name: str = "", format: str = "") -> None:
    """Extract *archive*, a zip or a tar, whole into *into*.

    *name* is the archive's file name when the path does not carry it
    (an object landed by digest); its suffix decides the format unless
    *format* says `zip` or `tar`, for an archive whose name lies. A
    zip member's mode is restored where it is set, and a tar is
    extracted with the data filter, so a member cannot write outside
    *into*.

    Raises:
        UnpackError: for a suffix the store does not unpack, a zstd
            archive on a Python older than 3.14, or an archive that will
            not extract.
    """
    label = (name or archive.name).lower()
    into.mkdir(parents=True, exist_ok=True)
    try:
        if format == "zip" or (not format and label.endswith(".zip")):
            with zipfile.ZipFile(archive) as opened:
                opened.extractall(into)
                root = into.resolve()
                for info in opened.infolist():
                    mode = (info.external_attr >> 16) & 0o777
                    if not mode or info.is_dir():
                        continue
                    target = (into / info.filename).resolve()
                    if target.is_relative_to(root) and target.is_file():
                        target.chmod(mode)
            return
        if format != "tar" and not label.endswith(ARCHIVES):
            raise UnpackError(
                f"{name or archive.name} is not an archive the store unpacks",
                code="unsupported_archive",
            )
        if label.endswith(ZSTD) and "zst" not in tarfile.TarFile.OPEN_METH:
            # Without this, tarfile tries every format it knows and reports
            # a damaged archive.
            raise UnpackError(
                f"{name or archive.name} is compressed with zstd, which Python"
                " reads from version 3.14; run it on a newer Python",
                code="unsupported_archive",
            )
        with tarfile.open(archive) as opened:
            opened.extractall(into, filter="data")
    except (tarfile.TarError, zipfile.BadZipFile, OSError) as error:
        raise UnpackError(
            f"{name or archive.name} will not extract: {error}",
            code="extract_failed",
        ) from None
