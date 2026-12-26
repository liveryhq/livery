"""Pure-stdlib Cargo sparse index client, SemVer, OIDC, upload, and local-registry.

Zero imports outside Python's standard library, ``livery.footman``,
``livery.forge``, and ``livery.workshop``: safe inside Tier-1
``python -I -m livery.workshop._publish_entry`` isolation.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import struct
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

from livery.footman import fail
from livery.forge import ForgeError

#: Standard Cargo User-Agent sent to sparse indexes and crates.io APIs.
_USER_AGENT = "livery-workshop (https://livery.sh)"

#: Duplicate upload markers tolerated by idempotent Cargo publishing.
_DUPLICATE_PHRASES: tuple[str, ...] = (
    "already exists",
    "already uploaded",
    "duplicate",
    "file name has already been taken",
    "crate version already exists",
)

#: Hosts recognized as the public crates.io registry.
CRATES_IO_HOSTS: frozenset[str] = frozenset({"crates.io", "index.crates.io"})

_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)(?:\.(0|[1-9]\d*))?(?:\.(0|[1-9]\d*))?"
    r"(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


def is_crates_io_url(url: str) -> bool:
    """Return whether *url* targets ``crates.io`` or ``index.crates.io``."""
    return (urlsplit(url.strip()).hostname or "").lower() in CRATES_IO_HOSTS


def sparse_index_relpath(crate: str) -> str:
    """Return RFC 2789 Cargo sparse index relative path for *crate*.

    Cargo preserves hyphens/underscores inside index filenames and
    lowercases ASCII characters: ``a`` -> ``1/a``, ``ab`` -> ``2/ab``,
    ``abc`` -> ``3/a/abc``, ``core-rs`` -> ``co/re/core-rs``.
    """
    lower = crate.strip().lower()
    if not lower:
        raise ValueError("crate name must be non-empty")
    if len(lower) == 1:
        return f"1/{lower}"
    if len(lower) == 2:
        return f"2/{lower}"
    if len(lower) == 3:
        return f"3/{lower[0]}/{lower}"
    return f"{lower[:2]}/{lower[2:4]}/{lower}"


class _StripCrossOriginAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Strip ``Authorization`` headers when following cross-origin redirects."""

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
        old_p = urlsplit(req.full_url)
        new_p = urlsplit(newurl)
        if (old_p.scheme, old_p.netloc) != (new_p.scheme, new_p.netloc):
            for header_map in (redirected.headers, redirected.unredirected_hdrs):
                for key in list(header_map):
                    if key.lower() == "authorization":
                        del header_map[key]
        return redirected


def _default_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_StripCrossOriginAuthRedirect())


def _auth_header(url: str, token: str) -> dict[str, str]:
    """Build Authorization header appropriate for *url* and *token*."""
    cleaned = token.strip()
    if not cleaned:
        return {}
    if cleaned.startswith(("Bearer ", "Basic ", "token ")):
        return {"Authorization": cleaned}
    if is_crates_io_url(url):
        return {"Authorization": cleaned}
    return {"Authorization": f"Bearer {cleaned}"}


def _auth_header_candidates(url: str, token: str) -> tuple[dict[str, str], ...]:
    """Return ordered Authorization header schemes for *url* and *token*."""
    cleaned = token.strip()
    if (
        not cleaned
        or is_crates_io_url(url)
        or cleaned.startswith(("Bearer ", "Basic ", "token "))
    ):
        return (_auth_header(url, token),)
    basic = base64.b64encode(f"__token__:{cleaned}".encode()).decode()
    return (
        {"Authorization": f"Bearer {cleaned}"},
        {"Authorization": f"token {cleaned}"},
        {"Authorization": f"Basic {basic}"},
    )


def _open_authed(
    opener: Any,
    url: str,
    *,
    token: str,
    base_headers: Mapping[str, str],
    timeout: int = 30,
    data: bytes | None = None,
    method: str | None = None,
) -> bytes:
    """Open *url* trying auth header candidates when a private forge returns 401."""
    candidates = _auth_header_candidates(url, token)
    for auth in candidates[:-1]:
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={**base_headers, **auth},
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                return bytes(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
    final_req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={**base_headers, **candidates[-1]},
    )
    with opener.open(final_req, timeout=timeout) as resp:
        return bytes(resp.read())


class CargoSparseRegistry:
    """Cargo HTTP sparse-index probe implementing ``livery.forge.Registry``.

    Queries ``<base>/<prefix>/<lower_crate>`` NDJSON lines and parses
    non-yanked ``vers`` strings (mapping optional workspace package names
    to crate names via *aliases*).
    """

    def __init__(
        self,
        base: str,
        *,
        token: str = "",
        aliases: Mapping[str, str] | None = None,
        opener: Any = None,
    ) -> None:
        self._base = base.rstrip("/")
        self._token = token
        self._aliases = dict(aliases or {})
        self._opener = opener

    def entries(self, name: str) -> tuple[dict[str, Any], ...]:
        """Fetch raw NDJSON index entries for crate *name* (or empty on 404)."""
        crate = self._aliases.get(name, name)
        rel = sparse_index_relpath(crate)
        url = f"{self._base}/{rel}"
        base_headers = {
            "Accept": "text/plain, application/json",
            "User-Agent": _USER_AGENT,
        }
        opener = self._opener if self._opener is not None else _default_opener()
        try:
            raw = _open_authed(
                opener,
                url,
                token=self._token,
                base_headers=base_headers,
                timeout=30,
            ).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return ()
            raise ForgeError(
                f"cargo sparse index refused {crate}: HTTP {exc.code}",
                status=exc.code,
            ) from exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            raise ForgeError(
                f"cargo sparse index at {self._base} is unreachable: {exc}"
            ) from exc

        found: list[dict[str, Any]] = []
        for line in raw.splitlines():
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ForgeError(
                    f"cargo sparse index at {url} returned malformed NDJSON: {exc}"
                ) from exc
            if isinstance(item, dict) and item.get("vers"):
                found.append(item)
        return tuple(found)

    def versions(self, name: str) -> tuple[str, ...]:
        """Non-yanked published versions of *name* in index order."""
        return tuple(
            str(entry["vers"])
            for entry in self.entries(name)
            if not bool(entry.get("yanked", False))
        )


# --- Cargo SemVer requirement matching (for combined floor leg) ----------------


@dataclass(frozen=True)
class _SemVer:
    major: int
    minor: int
    patch: int
    pre: tuple[tuple[int, int, str], ...]

    @property
    def is_pre(self) -> bool:
        return bool(self.pre)

    def sort_key(
        self,
    ) -> tuple[int, int, int, int, tuple[tuple[int, int, str], ...]]:
        # Pre-releases sort before the stable release (0 < 1).
        return (self.major, self.minor, self.patch, 0 if self.pre else 1, self.pre)


def _parse_pre(raw: str) -> tuple[tuple[int, int, str], ...]:
    if not raw:
        return ()
    parts: list[tuple[int, int, str]] = []
    for seg in raw.split("."):
        if seg.isdigit():
            parts.append((0, int(seg), ""))
        else:
            parts.append((1, 0, seg))
    return tuple(parts)


def _parse_semver(raw: str) -> _SemVer | None:
    match = _SEMVER_RE.fullmatch(raw.strip())
    if match is None:
        return None
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    patch = int(match.group(3)) if match.group(3) is not None else 0
    pre = _parse_pre(match.group(4) or "")
    return _SemVer(major=major, minor=minor, patch=patch, pre=pre)


def _compare_semver(lhs: _SemVer, rhs: _SemVer) -> int:
    a, b = lhs.sort_key(), rhs.sort_key()
    return -1 if a < b else (1 if a > b else 0)


def _caret_upper(major: int, minor: int | None, patch: int | None) -> _SemVer:
    if major > 0:
        return _SemVer(major + 1, 0, 0, ())
    if minor is not None and minor > 0:
        return _SemVer(0, minor + 1, 0, ())
    if minor is None:
        return _SemVer(1, 0, 0, ())
    if patch is None:
        return _SemVer(0, 1, 0, ())
    return _SemVer(0, 0, patch + 1, ())


def _tilde_upper(major: int, minor: int | None) -> _SemVer:
    if minor is None:
        return _SemVer(major + 1, 0, 0, ())
    return _SemVer(major, minor + 1, 0, ())


def _matches_clause(ver: _SemVer, clause: str) -> bool:
    cleaned = clause.strip()
    if not cleaned or cleaned == "*":
        return not ver.is_pre

    if cleaned.endswith(".*"):
        stem = cleaned[:-2].lstrip("=^~").strip()
        parts = stem.split(".")
        if len(parts) == 1 and parts[0].isdigit():
            return not ver.is_pre and ver.major == int(parts[0])
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return (
                not ver.is_pre
                and ver.major == int(parts[0])
                and ver.minor == int(parts[1])
            )
        return False

    op = ""
    for candidate in (">=", "<=", ">", "<", "=", "^", "~"):
        if cleaned.startswith(candidate):
            op = candidate
            cleaned = cleaned[len(candidate) :].strip()
            break
    if not op:
        op = "^"

    match = _SEMVER_RE.fullmatch(cleaned)
    if match is None:
        return False
    major = int(match.group(1))
    minor_opt = int(match.group(2)) if match.group(2) is not None else None
    patch_opt = int(match.group(3)) if match.group(3) is not None else None
    pre = _parse_pre(match.group(4) or "")
    target = _SemVer(major, minor_opt or 0, patch_opt or 0, pre)

    # Cargo SemVer pre-release rule: matches only if at least one comparator
    # shares (major, minor, patch) AND carries a pre-release tag.
    if ver.is_pre and (
        (ver.major, ver.minor, ver.patch) != (target.major, target.minor, target.patch)
        or not target.is_pre
    ):
        return False

    if op == "=":
        if minor_opt is None:
            return ver.major == major
        if patch_opt is None:
            return ver.major == major and ver.minor == minor_opt
        return (ver.major, ver.minor, ver.patch, ver.pre) == (
            target.major,
            target.minor,
            target.patch,
            target.pre,
        )
    if op == ">":
        return _compare_semver(ver, target) > 0
    if op == ">=":
        return _compare_semver(ver, target) >= 0
    if op == "<":
        return _compare_semver(ver, target) < 0
    if op == "<=":
        return _compare_semver(ver, target) <= 0
    if op == "~":
        return (
            _compare_semver(ver, target) >= 0
            and _compare_semver(ver, _tilde_upper(major, minor_opt)) < 0
        )
    # Default / caret (^)
    upper = _caret_upper(major, minor_opt, patch_opt)
    return _compare_semver(ver, target) >= 0 and _compare_semver(ver, upper) < 0


def version_matches_req(version_str: str, req_str: str) -> bool:
    """Return whether Cargo *version_str* satisfies Cargo SemVer *req_str*."""
    ver = _parse_semver(version_str)
    if ver is None:
        return False
    clauses = [c.strip() for c in req_str.split(",") if c.strip()]
    if not clauses:
        return not ver.is_pre
    return all(_matches_clause(ver, clause) for clause in clauses)


def lowest_matching_version(
    entries: Sequence[Mapping[str, Any]], req_str: str
) -> str | None:
    """Return the lowest non-yanked version in *entries* matching *req_str*."""
    candidates: list[tuple[_SemVer, str]] = []
    for entry in entries:
        if bool(entry.get("yanked", False)):
            continue
        raw_ver = str(entry.get("vers") or "").strip()
        parsed = _parse_semver(raw_ver) if raw_ver else None
        if parsed is not None and version_matches_req(raw_ver, req_str):
            candidates.append((parsed, raw_ver))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0].sort_key())
    return candidates[0][1]


# --- OIDC Trusted Publishing & PUT /api/v1/crates/new ------------------------


def _fetch_github_actions_jwt(audience: str, *, opener: Any = None) -> str:
    """Request an OIDC JWT for *audience* from the GitHub Actions OIDC endpoint."""
    req_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "").strip()
    req_tok = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "").strip()
    if not req_url or not req_tok:
        fail(
            "crates.io OIDC trusted publishing requires CARGO_ID_TOKEN or"
            " GitHub Actions id-token: write permissions"
            " (ACTIONS_ID_TOKEN_REQUEST_URL / ACTIONS_ID_TOKEN_REQUEST_TOKEN)"
        )
    sep = "&" if "?" in req_url else "?"
    full_url = f"{req_url}{sep}{urllib.parse.urlencode({'audience': audience})}"
    req = urllib.request.Request(
        full_url,
        headers={
            "Authorization": f"Bearer {req_tok}",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
    )
    active_opener = opener if opener is not None else _default_opener()
    try:
        with active_opener.open(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (
        urllib.error.URLError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ) as exc:
        fail(f"failed to mint OIDC JWT for audience {audience!r}: {exc}")
    jwt = str(data.get("value") or "").strip() if isinstance(data, dict) else ""
    if not jwt:
        fail(f"OIDC endpoint returned no token value for audience {audience!r}")
    return jwt


def exchange_crates_io_oidc_token(
    publish_url: str,
    *,
    audience: str = "crates.io",
    opener: Any = None,
) -> str:
    """Exchange a CI OIDC JWT for a short-lived ``crates.io`` publish token."""
    jwt = os.environ.get("CARGO_ID_TOKEN", "").strip()
    if not jwt:
        jwt = _fetch_github_actions_jwt(audience, opener=opener)

    endpoint = f"{publish_url.rstrip('/')}/api/v1/trusted_publishing/tokens"
    payload = json.dumps({"jwt": jwt}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
    )
    active_opener = opener if opener is not None else _default_opener()
    try:
        with active_opener.open(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        fail(
            f"crates.io OIDC token exchange failed (HTTP {exc.code}):"
            f" {detail or exc.reason}"
        )
    except (
        urllib.error.URLError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ) as exc:
        fail(f"crates.io OIDC token exchange failed: {exc}")

    token = str(body.get("token") or "").strip() if isinstance(body, dict) else ""
    if not token:
        fail("crates.io OIDC token exchange returned no 'token' field")
    return token


def _is_duplicate_response(text: str) -> bool:
    lowered = text.lower()
    return any(phrase in lowered for phrase in _DUPLICATE_PHRASES)


def put_crate_new(
    publish_url: str,
    *,
    metadata_bytes: bytes,
    crate_bytes: bytes,
    token: str,
    package_name: str,
    opener: Any = None,
) -> bool:
    """Upload a ``.crate`` + JSON metadata to ``PUT <publish_url>/api/v1/crates/new``.

    Returns:
        True when newly uploaded; False when the registry reports the version
        already exists (duplicate-tolerant idempotent re-run).
    """
    if not publish_url.strip():
        fail(f"{package_name}: no Cargo publish URL configured")
    endpoint = f"{publish_url.rstrip('/')}/api/v1/crates/new"
    body = (
        struct.pack("<I", len(metadata_bytes))
        + metadata_bytes
        + struct.pack("<I", len(crate_bytes))
        + crate_bytes
    )
    base_headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(body)),
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    active_opener = opener if opener is not None else _default_opener()
    try:
        raw = (
            _open_authed(
                active_opener,
                endpoint,
                token=token,
                base_headers=base_headers,
                timeout=60,
                data=body,
                method="PUT",
            )
            .decode("utf-8", errors="replace")
            .strip()
        )
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        if exc.code in (400, 409) and _is_duplicate_response(detail):
            print(f"  {package_name}: already published; walking past")
            return False
        fail(
            f"cargo publish ({package_name} -> {endpoint}) failed"
            f" HTTP {exc.code}: {detail or exc.reason}"
        )
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        fail(f"cargo publish ({package_name} -> {endpoint}) unreachable: {exc}")

    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("errors"):
            err_text = json.dumps(parsed["errors"])
            if _is_duplicate_response(err_text):
                print(f"  {package_name}: already published; walking past")
                return False
            fail(f"cargo publish ({package_name} -> {endpoint}) refused: {err_text}")
    return True


# --- Cargo local-registry materialization & verified restore ------------------


def _publish_json_to_index_entry(
    publish_meta: Mapping[str, Any], *, cksum: str
) -> dict[str, Any]:
    """Convert Cargo ``/api/v1/crates/new`` JSON into a sparse index line."""
    index_deps: list[dict[str, Any]] = []
    for raw_dep in publish_meta.get("deps") or ():
        if not isinstance(raw_dep, Mapping):
            continue
        dep_entry: dict[str, Any] = {
            "name": str(raw_dep.get("name") or ""),
            "req": str(raw_dep.get("version_req") or raw_dep.get("req") or "*"),
            "features": list(raw_dep.get("features") or ()),
            "optional": bool(raw_dep.get("optional", False)),
            "default_features": bool(raw_dep.get("default_features", True)),
            "target": raw_dep.get("target"),
            "kind": str(raw_dep.get("kind") or "normal"),
        }
        if raw_dep.get("registry") is not None:
            dep_entry["registry"] = raw_dep["registry"]
        explicit = raw_dep.get("explicit_name_in_toml")
        if explicit is not None:
            dep_entry["package"] = explicit
        index_deps.append(dep_entry)

    entry: dict[str, Any] = {
        "name": str(publish_meta.get("name") or ""),
        "vers": str(publish_meta.get("vers") or ""),
        "deps": index_deps,
        "cksum": cksum,
        "features": dict(publish_meta.get("features") or {}),
        "yanked": False,
    }
    if publish_meta.get("links") is not None:
        entry["links"] = publish_meta["links"]
    if publish_meta.get("rust_version") is not None:
        entry["rust_version"] = publish_meta["rust_version"]
    return entry


def materialize_local_registry(
    dest: Path, *, crate_path: Path, publish_json_path: Path
) -> Path:
    """Materialize *crate_path* and *publish_json_path* as a ``local-registry``.

    Writes ``<dest>/<crate>-<ver>.crate`` and merges the checksummed index
    JSON entry into ``<dest>/index/<prefix>/<lower_crate>``. Returns the
    materialized ``.crate`` path inside *dest*.
    """
    publish_meta = json.loads(publish_json_path.read_text("utf-8"))
    crate_bytes = crate_path.read_bytes()
    cksum = hashlib.sha256(crate_bytes).hexdigest()
    index_entry = _publish_json_to_index_entry(publish_meta, cksum=cksum)
    crate_name = index_entry["name"]
    crate_ver = index_entry["vers"]
    if not crate_name or not crate_ver:
        fail(f"{publish_json_path}: missing crate name or version")

    dest.mkdir(parents=True, exist_ok=True)
    target_crate = dest / crate_path.name
    shutil.copyfile(crate_path, target_crate)

    index_file = dest / "index" / sparse_index_relpath(crate_name)
    index_file.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[dict[str, Any]] = []
    if index_file.is_file():
        for line in index_file.read_text("utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            row = json.loads(stripped)
            if isinstance(row, dict) and str(row.get("vers") or "") != crate_ver:
                existing_lines.append(row)
    existing_lines.append(index_entry)
    index_file.write_text(
        "\n".join(json.dumps(row, separators=(",", ":")) for row in existing_lines)
        + "\n",
        encoding="utf-8",
    )
    return target_crate


def restore_from_releases(
    root: Path,
    name: str,
    version: str,
    *,
    dest: Path,
    crate_name: str = "",
    target: Any = None,
    repository: Any = None,
    repo_slug: str = "",
) -> Path:
    """Download, verify, and restore a Cargo crate from forge releases into *dest*.

    Verifies the release manifest (including SSH/Sigstore signature policy
    when configured), checks SHA-256 digests of ``<crate>-<ver>.crate`` and
    ``<crate>-<ver>.cargo-publish.json``, and materializes them into Cargo
    ``local-registry`` directory *dest*.
    """
    from livery.workshop import restore_release_assets

    resolved_crate = crate_name or name
    crate_filename = f"{resolved_crate}-{version}.crate"
    meta_filename = f"{resolved_crate}-{version}.cargo-publish.json"
    with tempfile.TemporaryDirectory(prefix="livery-cargo-restore-") as staging:
        stage_dir = Path(staging)
        restored = restore_release_assets(
            root,
            kind="cargo",
            package_name=name,
            version=version,
            dest=stage_dir,
            wanted_names=(crate_filename, meta_filename),
            target=target,
            repository=repository,
            repo_slug=repo_slug,
        )
        by_name = {path.name: path for path in restored}
        return materialize_local_registry(
            dest,
            crate_path=by_name[crate_filename],
            publish_json_path=by_name[meta_filename],
        )


def download_from_sparse_registry(
    base: str,
    crate_name: str,
    version: str,
    *,
    dest: Path,
    token: str = "",
    opener: Any = None,
) -> Path | None:
    """Download and SHA-256 verify ``<crate>-<ver>.crate`` from a sparse index.

    Queries ``<base>/<prefix>/<lower_crate>`` for *version*, resolves the
    download endpoint from ``<base>/config.json`` (falling back to
    ``<base>/api/v1/crates`` when ``config.json`` returns HTTP 404), and
    returns ``None`` when the crate version or archive is absent (404).
    """
    base_clean = base.rstrip("/")
    reg = CargoSparseRegistry(base_clean, token=token, opener=opener)
    matched = next(
        (
            entry
            for entry in reg.entries(crate_name)
            if str(entry.get("vers") or "") == version
        ),
        None,
    )
    if matched is None:
        return None
    expected_cksum = str(matched.get("cksum") or "").strip().lower()

    active_opener = opener if opener is not None else _default_opener()
    cfg_url = f"{base_clean}/config.json"
    cfg_headers = {
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
    }
    dl_template = f"{base_clean}/api/v1/crates"
    try:
        cfg_bytes = _open_authed(
            active_opener,
            cfg_url,
            token=token,
            base_headers=cfg_headers,
            timeout=30,
        )
        cfg_data = json.loads(cfg_bytes.decode("utf-8", errors="replace"))
        if isinstance(cfg_data, dict):
            raw_dl = str(cfg_data.get("dl") or "").strip()
            if raw_dl:
                dl_template = raw_dl
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise ForgeError(
                f"cargo sparse config refused {base_clean}: HTTP {exc.code}",
                status=exc.code,
            ) from exc
    except (
        urllib.error.URLError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ) as exc:
        raise ForgeError(
            f"cargo sparse config at {base_clean} is unreadable: {exc}"
        ) from exc

    rel = sparse_index_relpath(crate_name)
    prefix = rel.rsplit("/", 1)[0]
    markers = ("{crate}", "{version}", "{prefix}", "{lowerprefix}", "{sha256-checksum}")
    if not any(marker in dl_template for marker in markers):
        dl_url = f"{dl_template.rstrip('/')}/{crate_name}/{version}/download"
    else:
        dl_url = (
            dl_template.replace("{crate}", crate_name)
            .replace("{version}", version)
            .replace("{prefix}", prefix)
            .replace("{lowerprefix}", prefix.lower())
            .replace("{sha256-checksum}", expected_cksum)
        )

    dl_headers = {
        "Accept": "application/octet-stream, */*",
        "User-Agent": _USER_AGENT,
    }
    try:
        data = _open_authed(
            active_opener,
            dl_url,
            token=token,
            base_headers=dl_headers,
            timeout=60,
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise ForgeError(
            f"cargo sparse download refused {crate_name} {version}: HTTP {exc.code}",
            status=exc.code,
        ) from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise ForgeError(
            f"cargo sparse download at {dl_url} is unreachable: {exc}"
        ) from exc

    if expected_cksum:
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected_cksum:
            fail(
                f"cargo sparse download checksum mismatch for {crate_name} {version}:"
                f" expected {expected_cksum}, got {actual}"
            )
    dest.mkdir(parents=True, exist_ok=True)
    out_path = dest / f"{crate_name}-{version}.crate"
    out_path.write_bytes(data)
    return out_path
