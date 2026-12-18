"""The package-index reader: livery.forge.Registry over the simple API.

One backend for every simple-API index, PyPI and the forges' own
registries alike: the simple API is the one interface they share,
and "which versions of this name are published" needs nothing more.
An index that answers PEP 691 JSON is read as JSON; one that answers
only PEP 503 HTML (Gitea's registry does) is read from its anchors'
filenames. The release train's receipt probe reads through this, so
the answer must be the index's own, never a cache's.
"""

from __future__ import annotations

import base64
import http.client
import json
import re
import urllib.error
import urllib.request
from collections.abc import Iterable
from html.parser import HTMLParser
from http.client import HTTPMessage
from typing import IO

from livery.forge._errors import ForgeError
from livery.forge._http import Opener, _assert_read_only_if_dry_run, _origin

_SDIST_SUFFIXES = (".tar.gz", ".zip")
_PEP503_RUN_RE = re.compile(r"[-_.]+")


class _StripCrossOriginAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects while stripping ``Authorization`` on cross-origin hops."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        if _origin(newurl) != _origin(req.full_url):
            for header_map in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(header_map):
                    if key.lower() == "authorization":
                        del header_map[key]
        return redirected


def _default_registry_opener() -> Opener:
    """Opener that drops ``Authorization`` whenever a redirect changes origin."""
    return urllib.request.build_opener(_StripCrossOriginAuthRedirect())


def _pep503_normalize(name: str) -> str:
    """Normalise a distribution name per PEP 503 (runs of ``-_.`` to ``-``)."""
    return _PEP503_RUN_RE.sub("-", name).lower()


class _Anchors(HTMLParser):
    """The anchor texts of a PEP 503 project page, in page order."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []
        self._inside = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._inside = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._inside = False

    def handle_data(self, data: str) -> None:
        if self._inside and data.strip():
            self.texts.append(data.strip())


def _versions_from_filenames(
    filenames: Iterable[str], canonical: str
) -> tuple[str, ...]:
    """Extract ordered version strings for *canonical* from distribution filenames."""
    prefix = canonical.replace("-", "_") + "-"
    ordered: dict[str, None] = {}
    for filename in filenames:
        stem = filename
        if stem.endswith(".whl"):
            stem = stem[: -len(".whl")]
        else:
            for suffix in _SDIST_SUFFIXES:
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
                    break
            else:
                continue
        if not stem.lower().startswith(prefix):
            continue
        version = stem[len(prefix) :].split("-")[0]
        if version:
            ordered.setdefault(version)
    return tuple(ordered)


def _versions_from_html(page: str, canonical: str) -> tuple[str, ...]:
    """The versions a PEP 503 page's file anchors carry, page order.

    Wheel and sdist filenames both start ``<name>-<version>`` with the
    name's runs of ``-``, ``_`` and ``.`` normalised to ``_``, so the
    version is the segment after the name, up to the wheel's first tag.
    """
    parser = _Anchors()
    parser.feed(page)
    return _versions_from_filenames(parser.texts, canonical)


class SimpleRegistry:
    """A simple-API index, addressed by its simple root.

    Args:
        base: The index's simple root (``https://pypi.org/simple``,
            or a forge registry's equivalent), with or without a
            trailing slash.
        token: Sent as HTTP basic auth when the index needs it;
            empty reads anonymously. Basic covers the union: a
            forge registry takes its account name and token, and an
            API-token index takes ``__token__`` as the user.
        username: The basic-auth user beside *token*; ``__token__``
            when empty, which is what an API-token index expects.
            Meaningless without a token.
        opener: Optional network seam; defaults to a redirect-safe opener
            that strips ``Authorization`` on cross-origin hops.
    """

    def __init__(
        self,
        base: str,
        *,
        token: str = "",
        username: str = "",
        opener: Opener | None = None,
    ) -> None:
        self._base = base.rstrip("/")
        self._token = token
        self._username = username
        self._opener = opener

    def versions(self, name: str) -> tuple[str, ...]:
        """The published versions of *name*, oldest first.

        An unpublished name answers the empty tuple (the index's 404
        is that answer, not an error); an unreachable index raises
        livery.forge.ForgeError with the reason, and so does an index
        whose answer is neither PEP 691 JSON nor PEP 503 HTML.
        """
        canonical = _pep503_normalize(name)
        if self._token:
            pair = f"{self._username or '__token__'}:{self._token}".encode()
            authorization = {
                "Authorization": f"Basic {base64.b64encode(pair).decode()}"
            }
        else:
            authorization = {}
        request = urllib.request.Request(
            f"{self._base}/{canonical}/",
            headers={
                # HTML is the fallback, declared so an index honouring
                # content negotiation still answers JSON first.
                "Accept": "application/vnd.pypi.simple.v1+json, text/html;q=0.1",
                **authorization,
            },
        )
        opener = (
            self._opener if self._opener is not None else _default_registry_opener()
        )
        _assert_read_only_if_dry_run(request.get_method(), request.full_url)
        try:
            with opener.open(request, timeout=30) as answer:
                body = answer.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return ()
            raise ForgeError(
                f"the index refused {canonical}: HTTP {exc.code}",
                status=exc.code,
            ) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise ForgeError(
                f"the index at {self._base} is unreachable: {exc}"
            ) from exc
        text = body.decode("utf-8", errors="replace")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            found = _versions_from_html(text, canonical)
            if found or "<a" in text.lower() or "<html" in text.lower():
                return found
            raise ForgeError(
                f"the index at {self._base} answered neither PEP 691"
                f" JSON nor PEP 503 HTML for {canonical}"
            ) from None
        if isinstance(payload, dict):
            raw_versions = payload.get("versions")
            if isinstance(raw_versions, list) and raw_versions:
                return tuple(str(v) for v in raw_versions)
            files = payload.get("files")
            if isinstance(files, list) and files:
                filenames = [
                    str(entry["filename"])
                    for entry in files
                    if isinstance(entry, dict) and entry.get("filename")
                ]
                return _versions_from_filenames(filenames, canonical)
            return ()
        raise ForgeError(
            f"the index at {self._base} answered unexpected JSON for {canonical}"
        )
