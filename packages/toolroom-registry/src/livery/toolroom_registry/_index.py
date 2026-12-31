"""The published index: every record materialised into a store served as static files.

A client never replays a record. The build resolves every version of
every tool and lands two separate content-addressed objects per tool:

* **Core blob** (`index/<tool>`): one canonical JSON blob holding the
  tool axis and every version's metadata (`date`, `published_at`,
  `yanked`, `provenance`) and per-host resolved `Deployment` JSON.
* **Surface tree** (`surfaces/<tool>`, optional): one strongroom tree
  holding `<version>/observation` and `<version>/surface` blobs for each
  observed version. Omitted for download-only records with no surface
  observations, and never fetched by `toolroom lock` or `toolroom create`.

Beside the store, the build writes:

* `pointer.cbor` naming each tool's `core` blob digest, optional
  `surface` tree digest, and authored `record` digest as raw 32-byte
  CBOR byte strings inside a signed `[payload_bytes, signatures]`
  envelope.
* `keys.cbor` (when provided) delegating rotating pointer signing keys
  under the offline root key.
* `THIRD-PARTY-LICENSES` recording third-party registry attributions.
* `build.json` caching the records directory stat fingerprint for fast
  no-op checks.

Published artifact digests are immutable: comparing against an existing
index (or an explicit *previous_index*) refuses any change to an
already-published `(tool, version, host)` SHA-256 digest.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from livery.strongroom import Digest, Entry, Store
    from livery.toolroom import Record

import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from livery.strongroom import Subject

INDEX = "index"
"""The namespace of core tool blobs: `index/<tool>`; volatile."""

SURFACES = "surfaces"
"""The namespace of optional CLI surface trees: `surfaces/<tool>`; volatile."""

POINTER = "pointer.cbor"
"""The signed CBOR pointer envelope, beside the store's layout at the index root."""

LICENSES_FILE = "THIRD-PARTY-LICENSES"
"""Third-party license attribution file emitted at the index root."""

IMMUTABILITY_LEDGER = "immutability.jsonl"
"""Committed append-only JSON Lines ledger of published artifact digests."""

_HEX64 = re.compile(r"^[0-9a-f]{64}$")

_LEGACY_HOST_ALIASES: dict[str, str] = {
    "macos-arm": "macos-arm64",
    "linux-arm": "linux-arm64",
    "windows-arm": "windows-arm64",
}

SCHEMA = 1
"""The pointer document's shape. Bumped when a reader must know."""

DEFAULT_POINTER_TTL_DAYS = 30
"""Default validity window in days stamped onto signed `pointer.cbor` envelopes."""

BY = Subject("call", "toolroom.index.build")
"""Who moves the index refs: the build, named by its verb."""

_BASE_LICENSES = """\
# Third-Party Licenses

The toolroom central index publishes pure-data tool records curated by the
livery project. Some records originate from or incorporate metadata derived
from upstream open-source tool registries whose licenses appear below.
"""

MISE_LICENSE = """\
## mise (https://github.com/jdx/mise)

MIT License

Copyright (c) 2022 Jeff Dickey

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

AQUA_REGISTRY_LICENSE = """\
## aqua-registry (https://github.com/aquaproj/aqua-registry)

MIT License

Copyright (c) 2021 Shunsuke Suzuki

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


class ImmutabilityError(ValueError):
    """A build attempted to mutate an already-published version's artifact digest."""


@dataclass(frozen=True)
class LedgerEntry:
    """One immutable published `(tool, version, host)` tuple in the ledger."""

    tool: str
    version: str
    host: str
    sha256: str
    published_at: str = ""

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.tool, self.version, self.host)

    def to_json(self) -> dict[str, str]:
        return {
            "host": self.host,
            "published_at": self.published_at,
            "sha256": self.sha256,
            "tool": self.tool,
            "version": self.version,
        }


def parse_immutability_ledger(
    text: str, *, label: str = IMMUTABILITY_LEDGER
) -> dict[tuple[str, str, str], LedgerEntry]:
    """Parse an append-only immutability ledger JSONL document.

    Raises:
        ImmutabilityError: on malformed JSON, invalid fields, or conflicting
            duplicate `(tool, version, host)` entries inside the ledger.
    """
    entries: dict[tuple[str, str, str], LedgerEntry] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError as error:
            raise ImmutabilityError(
                f"{label} line {lineno}: not JSON ({error})"
            ) from None
        if not isinstance(row, dict):
            raise ImmutabilityError(
                f"{label} line {lineno}: entry must be a JSON object"
            )
        tool = row.get("tool")
        version = row.get("version")
        host = row.get("host")
        sha256 = row.get("sha256")
        published_at = row.get("published_at", "")
        if (
            not isinstance(tool, str)
            or not tool
            or not isinstance(version, str)
            or not version
            or not isinstance(host, str)
            or not host
        ):
            raise ImmutabilityError(
                f"{label} line {lineno}: requires non-empty string tool, version, host"
            )
        if not isinstance(sha256, str) or not _HEX64.fullmatch(sha256):
            raise ImmutabilityError(
                f"{label} line {lineno}: sha256 must be 64 lowercase hex characters"
            )
        if not isinstance(published_at, str):
            raise ImmutabilityError(
                f"{label} line {lineno}: published_at must be a string"
            )
        entry = LedgerEntry(tool, version, host, sha256, published_at)
        prior = entries.get(entry.key)
        if prior is not None and (
            prior.sha256 != entry.sha256 or prior.published_at != entry.published_at
        ):
            raise ImmutabilityError(
                f"{label} line {lineno}: conflicting duplicate entry for"
                f" {tool} {version} ({host})"
            )
        entries[entry.key] = entry
    return entries


def read_immutability_ledger(path: Path) -> dict[tuple[str, str, str], LedgerEntry]:
    """Read and validate an append-only immutability ledger file."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ImmutabilityError(f"{path}: cannot read ledger ({error})") from None
    return parse_immutability_ledger(text, label=str(path))


def _artifact_digest(record: Record, version: str, host: str, artifact: Any) -> str:
    """Canonical digest for ledger and immutability checks.

    Multi-component overlays resolve ``{version}`` inside each component's
    ``root`` before computing the composite digest so ledger entries match
    materialised core blobs.
    """
    if artifact.components:
        from livery.toolroom import resolve

        return resolve(record, version, host).sha256
    return str(artifact.sha256)


def record_ledger_entries(records: Path) -> dict[tuple[str, str, str], LedgerEntry]:
    """Extract all `(tool, version, host)` artifact tuples from *records*."""
    entries: dict[tuple[str, str, str], LedgerEntry] = {}
    for record in load_records(records):
        for delta in record.deltas:
            for host, artifact in delta.artifacts.items():
                entry = LedgerEntry(
                    record.name,
                    delta.version,
                    host,
                    _artifact_digest(record, delta.version, host, artifact),
                    delta.published_at,
                )
                entries[entry.key] = entry
    return entries


def validate_immutability_ledger(
    records: Path,
    ledger_path: Path,
    *,
    baseline_entries: Mapping[tuple[str, str, str], LedgerEntry] | None = None,
) -> list[str]:
    """Validate *records* against the append-only immutability ledger.

    Returns a list of human-readable problems (empty when valid). Catches:
    - missing or malformed ledger files,
    - removal or mutation of rows present in *baseline_entries*,
    - in-place or delete-then-readd artifact `sha256` mutation,
    - `published_at` tampering on previously recorded tuples, and
    - newly added record artifacts not yet appended to the ledger.
    """
    if not ledger_path.is_file():
        return [
            f"{ledger_path}: immutability ledger not found;"
            " run `fm toolroom.index.ledger` to generate it"
        ]
    try:
        ledger = read_immutability_ledger(ledger_path)
    except ImmutabilityError as error:
        return [str(error)]

    problems: list[str] = []
    if baseline_entries is not None:
        for key, base in sorted(baseline_entries.items()):
            current = ledger.get(key)
            if current is None:
                problems.append(
                    f"{ledger_path}: entry for {base.tool} {base.version}"
                    f" ({base.host}) was removed; immutability ledger is append-only"
                )
            elif current.sha256 != base.sha256:
                problems.append(
                    f"{ledger_path}: ledger digest for {base.tool} {base.version}"
                    f" ({base.host}) mutated from sha256:{base.sha256} to"
                    f" sha256:{current.sha256}"
                )
            elif current.published_at != base.published_at:
                problems.append(
                    f"{ledger_path}: ledger published_at for {base.tool}"
                    f" {base.version} ({base.host}) mutated from"
                    f" {base.published_at!r} to {current.published_at!r}"
                )

    current_records = record_ledger_entries(records)
    missing: list[str] = []
    for key, rec in sorted(current_records.items()):
        recorded = ledger.get(key)
        if recorded is None:
            missing.append(f"{rec.tool} {rec.version} ({rec.host})")
            continue
        if rec.sha256 != recorded.sha256:
            problems.append(
                f"{rec.tool} {rec.version} ({rec.host}): published artifact"
                f" digest is immutable; ledger holds sha256:{recorded.sha256},"
                f" record has sha256:{rec.sha256} (run `fm toolroom.yank` instead"
                " of mutating it)"
            )
        if rec.published_at != recorded.published_at:
            problems.append(
                f"{rec.tool} {rec.version} ({rec.host}): published_at is"
                f" immutable; ledger holds {recorded.published_at!r}, record has"
                f" {rec.published_at!r}"
            )
    if missing:
        sample = ", ".join(missing[:5])
        extra = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
        problems.append(
            f"{ledger_path}: {len(missing)} record artifact(s) not yet recorded"
            f" in ledger ({sample}{extra}); run `fm toolroom.index.ledger`"
        )
    return problems


def sync_immutability_ledger(records: Path, ledger_path: Path) -> tuple[int, int]:
    """Append newly recorded artifact tuples from *records* to *ledger_path*.

    Refuses with `ImmutabilityError` if any existing ledger tuple conflicts with
    *records*. Preserves all existing lines verbatim and appends new rows sorted
    deterministically.

    Returns:
        ``(added_count, total_count)``.
    """
    existing: dict[tuple[str, str, str], LedgerEntry] = {}
    existing_text = ""
    if ledger_path.is_file():
        existing_text = ledger_path.read_text(encoding="utf-8")
        existing = parse_immutability_ledger(existing_text, label=str(ledger_path))

    current = record_ledger_entries(records)
    to_append: list[LedgerEntry] = []
    for key, entry in sorted(current.items()):
        prior = existing.get(key)
        if prior is None:
            to_append.append(entry)
            continue
        if prior.sha256 != entry.sha256:
            raise ImmutabilityError(
                f"{entry.tool} {entry.version} ({entry.host}): published artifact"
                f" digest is immutable; ledger holds sha256:{prior.sha256},"
                f" attempted sha256:{entry.sha256} (yank the version instead of"
                " mutating it)"
            )
        if prior.published_at != entry.published_at:
            raise ImmutabilityError(
                f"{entry.tool} {entry.version} ({entry.host}): published_at is"
                f" immutable; ledger holds {prior.published_at!r}, attempted"
                f" {entry.published_at!r}"
            )
    if to_append or not ledger_path.is_file():
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        new_lines = "".join(
            json.dumps(item.to_json(), sort_keys=True) + "\n" for item in to_append
        )
        prefix = existing_text
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        ledger_path.write_text(prefix + new_lines, encoding="utf-8")
    return len(to_append), len(existing) + len(to_append)


def _check_ledger_immutability(loaded: list[Record], ledger_path: Path) -> None:
    """Refuse any loaded record contradicting an existing entry in *ledger_path*."""
    ledger = read_immutability_ledger(ledger_path)
    for record in loaded:
        for delta in record.deltas:
            for host, artifact in delta.artifacts.items():
                prior = ledger.get((record.name, delta.version, host))
                if prior is None:
                    continue
                digest = _artifact_digest(record, delta.version, host, artifact)
                if prior.sha256 != digest:
                    raise ImmutabilityError(
                        f"{record.name} {delta.version} ({host}): published artifact"
                        f" digest is immutable; ledger holds sha256:{prior.sha256},"
                        f" attempted sha256:{digest} (yank the version"
                        " instead of mutating it)"
                    )
                if prior.published_at != delta.published_at:
                    raise ImmutabilityError(
                        f"{record.name} {delta.version} ({host}): published_at is"
                        f" immutable; ledger holds {prior.published_at!r}, attempted"
                        f" {delta.published_at!r}"
                    )


def _safe_relative_records_path(records: Path, into: Path) -> str | None:
    """Return a portable relative path from *into* to *records*, or None.

    Only emits a relative path when *records* and *into* share a local
    ancestor strictly beneath filesystem root and the user's home directory,
    so `build.json` never leaks absolute build-machine paths or usernames.
    """
    rec = records.resolve()
    dst = into.resolve()
    try:
        common = Path(os.path.commonpath([rec, dst]))
    except ValueError:
        return None
    if common == common.parent:
        return None
    home = Path.home().resolve()
    if common == home or home.is_relative_to(common):
        return None
    rel = os.path.relpath(rec, dst).replace("\\", "/")
    if rel.startswith("/") or (len(rel) >= 2 and rel[1] == ":"):
        return None
    return rel


@dataclass(frozen=True)
class Built:
    """What one build did, as data.

    Attributes:
        into: The index root, holding the store's layout and the pointer.
        tools: Tool name to the digest of its current core blob, every tool.
        rebuilt: The tools materialised on this build.
        reused: The tools whose earlier core blob stood, their record unmoved.
        dropped: The tools the earlier pointer named and no record has.
        surfaces: Tool name to the digest of its surface tree, for tools with
            at least one observed surface.
    """

    into: str
    tools: dict[str, str]
    rebuilt: tuple[str, ...]
    reused: tuple[str, ...]
    dropped: tuple[str, ...]
    surfaces: dict[str, str] = field(default_factory=dict)


def third_party_licenses(extra: Iterable[str] = ()) -> str:
    """Render the `THIRD-PARTY-LICENSES` document emitted at the index root."""
    sections: list[str] = [
        _BASE_LICENSES.rstrip(),
        MISE_LICENSE.rstrip(),
        AQUA_REGISTRY_LICENSE.rstrip(),
    ]
    for block in extra:
        stripped = block.strip()
        if stripped:
            sections.append(stripped)
    return "\n\n---\n\n".join(sections) + "\n"


def record_digest(path: Path) -> Digest:
    """The digest of the record file *path* as authored: its name and its bytes.

    Hashed as written, never re-serialised: a record moved anywhere
    digests the same, one edited anywhere does not, and the cost is a
    read of the bytes rather than a parse and a canonical dump.
    """
    from livery.strongroom import digest_of

    return digest_of(f"{path.name}\0".encode() + path.read_bytes() + b"\0")


#: Pack threshold (4 MiB) keeping all metadata CBOR core and surface blobs inside
#: deterministic `.pack` files instead of spilling >64 KiB blobs into loose storage.
_INDEX_PACK_THRESHOLD = 4 * 1024 * 1024


def open_index(into: Path) -> Store:
    """The index store at *into*, created on first use.

    Uses `min_savings_pct=100` so packed CBOR objects stay `ENCODING_PLAIN`
    for zero-dependency browser HTTP `Range` reads in `tools-site`, and
    `_INDEX_PACK_THRESHOLD` so large CBOR tool cores and surfaces pack cleanly.

    Raises:
        ManifestError: when *into* holds a store of another layout.
    """
    from livery.strongroom import Namespace, StoragePolicy, Store

    namespaces = (
        Namespace(INDEX, "volatile", merge="lww", history="none"),
        Namespace(SURFACES, "volatile", merge="lww", history="none"),
    )
    policy = StoragePolicy(
        pack_threshold=_INDEX_PACK_THRESHOLD,
        min_savings_pct=100,
    )
    if (into / "strongroom.cbor").is_file():
        return Store.open(
            into,
            namespaces=namespaces,
            policy=policy,
            auto_seal=False,
            clock=lambda: "",
        )
    return Store.create(
        into,
        namespaces=namespaces,
        policy=policy,
        auto_seal=False,
        clock=lambda: "",
    )


def read_pointer(into: Path) -> dict[str, Any] | None:
    """The decoded pointer payload at *into*, or `None` when there is none.

    Raises:
        ValueError: when the file is there and is not a pointer this
            build understands, naming the file.
    """
    from livery.toolroom import (
        SignatureError,
        decode_envelope,
        decode_pointer_payload,
    )

    path = into / POINTER
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        payload_bytes, _sigs = decode_envelope(raw, where=str(path))
        return decode_pointer_payload(payload_bytes, where=str(path))
    except (OSError, SignatureError) as error:
        raise ValueError(f"{path}: {error}") from None


def load_records(records: Path) -> list[Record]:
    """Every record under *records*, by name.

    Raises:
        RecordError: for a record that does not validate, as the store
            refuses it.
    """
    from livery.toolroom import Record, records_in

    return [Record.load(path) for path in records_in(records)]


def _extract_tool_digests(data: object) -> dict[tuple[str, str], str]:
    """Extract ``{(version, host): sha256}`` from one parsed core tool blob.

    Normalizes legacy ``*-arm`` host keys to ``*-arm64`` and recomputes
    composite digests for multi-component deployments so historical live
    core blobs compare apples-to-apples against the current encoder.
    """
    from livery.toolroom import Component, components_digest

    if not isinstance(data, dict) or not isinstance(data.get("versions"), list):
        return {}
    per_tool: dict[tuple[str, str], str] = {}
    for ver in data["versions"]:
        if not isinstance(ver, dict) or not isinstance(ver.get("version"), str):
            continue
        version = ver["version"]
        hosts = ver.get("hosts")
        if not isinstance(hosts, dict):
            continue
        for raw_host, dep in hosts.items():
            if not isinstance(dep, dict):
                continue
            host = _LEGACY_HOST_ALIASES.get(str(raw_host), str(raw_host))
            raw_comps = dep.get("components")
            if isinstance(raw_comps, list) and raw_comps:
                try:
                    comps = tuple(
                        Component.from_json(
                            item,
                            where=f"{version} ({host}) components[{idx}]",
                        )
                        for idx, item in enumerate(raw_comps)
                    )
                    per_tool[(version, host)] = components_digest(comps)
                    continue
                except ValueError:
                    pass
            if isinstance(dep.get("sha256"), str):
                per_tool[(version, host)] = dep["sha256"]
    return per_tool


def _published_digests(
    index_dir: Path, pointer: Mapping[str, Any] | None
) -> dict[str, dict[tuple[str, str], str]]:
    """Extract ``{tool: {(version, host): sha256}}`` from an earlier published index."""
    from livery.strongroom import Digest, FormatError, MissingObject, cbor

    if not pointer or not (index_dir / "strongroom.cbor").is_file():
        return {}
    prev_store = open_index(index_dir)
    out: dict[str, dict[tuple[str, str], str]] = {}
    for name, entry in pointer.get("tools", {}).items():
        if not isinstance(entry, dict) or not isinstance(entry.get("core"), str):
            continue
        try:
            digest = Digest.parse(entry["core"])
            data = cbor.decode(prev_store.get(digest))
        except (ValueError, FormatError, MissingObject, OSError):
            continue
        per_tool = _extract_tool_digests(data)
        if per_tool:
            out[str(name)] = per_tool
    return out


def _pointer_version_of(pointer: Mapping[str, Any] | None) -> int:
    """Return positive integer ``version`` from *pointer*, or ``0`` when unversioned."""
    if pointer is None:
        return 0
    raw = pointer.get("version")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 0


def _pointer_expires_iso(*, ttl_days: int, now: datetime | None = None) -> str:
    """Compute an RFC 3339 UTC expiry timestamp *ttl_days* after *now*."""
    if ttl_days < 1:
        raise ValueError("pointer_ttl_days must be at least 1")
    instant = (now or datetime.now(tz=UTC)).astimezone(UTC).replace(microsecond=0)
    return (instant + timedelta(days=ttl_days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _published_state_from_url(
    base_url: str,
    current_digests: Mapping[str, str],
    *,
    root_keys: str | Sequence[str] | None = None,
    bootstrap: bool = False,
) -> tuple[dict[str, dict[tuple[str, str], str]], int]:
    """Fetch changed tools' verified digests and pointer version over HTTP(S)."""
    import urllib.error
    import urllib.request

    from livery.strongroom import Digest
    from livery.toolroom import (
        DEFAULT_INDEX_KEYS,
        KEYS_FILE,
        SignatureError,
        decode_envelope,
        decode_pointer_payload,
        key_id,
        parse_root_keys,
        verify_pointer,
    )

    base = base_url.rstrip("/")
    pointer_url = f"{base}/{POINTER}"
    headers = {"User-Agent": "livery-toolroom-registry/1.0"}
    try:
        req = urllib.request.Request(pointer_url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as response:
            pointer_bytes = response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            if bootstrap:
                print(f"bootstrap: {pointer_url} not yet live")
                return {}, 0
            raise ValueError(
                f"{pointer_url}: HTTP 404 (live {POINTER} not found; pass"
                " --bootstrap only for first-time index bootstrap)"
            ) from error
        raise ValueError(f"{pointer_url}: HTTP {error.code}") from error
    try:
        payload_bytes, sigs = decode_envelope(pointer_bytes, where=pointer_url)
    except SignatureError as error:
        raise ValueError(f"{pointer_url}: {error}") from error

    pinned = parse_root_keys(DEFAULT_INDEX_KEYS if root_keys is None else root_keys)
    pinned_ids = {key_id(k) for k in pinned}
    keys_bytes: bytes | None = None
    needs_keys = any(entry["keyid"] not in pinned_ids for entry in sigs)
    if needs_keys:
        keys_url = f"{base}/{KEYS_FILE}"
        try:
            keys_req = urllib.request.Request(keys_url, headers=headers)
            with urllib.request.urlopen(keys_req, timeout=30) as response:
                keys_bytes = response.read()
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise ValueError(
                    f"{keys_url}: could not fetch {KEYS_FILE} (HTTP {error.code})"
                ) from error
            keys_bytes = None
        except (urllib.error.URLError, OSError) as error:
            raise ValueError(
                f"{keys_url}: could not fetch {KEYS_FILE} ({error})"
            ) from error
    verify_pointer(pointer_bytes, pinned, keys_doc=keys_bytes)
    pointer = decode_pointer_payload(payload_bytes, where=pointer_url)

    prior_version = _pointer_version_of(pointer)
    out: dict[str, dict[tuple[str, str], str]] = {}
    import tempfile

    from livery.strongroom import HttpSource, MissingObject, Store, cbor

    with tempfile.TemporaryDirectory() as tmp:
        remote_store = Store.create(Path(tmp) / "remote", sources=[HttpSource(base)])
        try:
            for name, entry in pointer["tools"].items():
                if not isinstance(entry, dict) or not isinstance(
                    entry.get("core"), str
                ):
                    continue
                # Unchanged record digest guarantees identical versions and hashes.
                if entry.get("record") == current_digests.get(str(name)):
                    continue
                try:
                    digest = Digest.parse(entry["core"])
                except ValueError:
                    continue
                try:
                    raw = remote_store.get(digest)
                except (MissingObject, OSError, ValueError) as error:
                    raise ValueError(
                        f"{base}/{digest}: could not fetch core blob ({error})"
                    ) from error
                try:
                    data = cbor.decode(raw)
                except ValueError:
                    continue
                per_tool = _extract_tool_digests(data)
                if per_tool:
                    out[str(name)] = per_tool
        finally:
            remote_store.close()
    return out, prior_version


def _published_digests_from_url(
    base_url: str,
    current_digests: Mapping[str, str],
    *,
    root_keys: str | Sequence[str] | None = None,
    bootstrap: bool = False,
) -> dict[str, dict[tuple[str, str], str]]:
    """Fetch changed tools' verified published digests from a live HTTP(S) index."""
    digests, _prior_version = _published_state_from_url(
        base_url, current_digests, root_keys=root_keys, bootstrap=bootstrap
    )
    return digests


def _check_immutability(
    loaded: list[Record],
    published: Mapping[str, Mapping[tuple[str, str], str]],
) -> None:
    """Refuse any record edit that changes a previously published artifact SHA-256."""
    for record in loaded:
        prior = published.get(record.name)
        if not prior:
            continue
        for delta in record.deltas:
            for host, artifact in delta.artifacts.items():
                old_sha = prior.get((delta.version, host))
                if old_sha is None:
                    continue
                digest = _artifact_digest(record, delta.version, host, artifact)
                if old_sha != digest:
                    raise ImmutabilityError(
                        f"{record.name} {delta.version} ({host}): published artifact"
                        f" digest is immutable; was sha256:{old_sha}, attempted"
                        f" sha256:{digest} (yank the version instead of"
                        " mutating it)"
                    )


def build(
    records: Path,
    into: Path,
    *,
    from_genesis: bool = False,
    previous_index: Path | str | None = None,
    sign_seed: bytes | None = None,
    keys_doc: bytes | None = None,
    extra_licenses: Iterable[str] = (),
    pointer_version: int | None = None,
    pointer_ttl_days: int = DEFAULT_POINTER_TTL_DAYS,
    expires: str = "",
    now: datetime | None = None,
    root_keys: str | Sequence[str] | None = None,
    bootstrap: bool = False,
    ledger: Path | None = None,
) -> Built:
    """Materialise every record under *records* into the index at *into*.

    A tool whose record digest matches the pointer's, and whose core
    blob (and surface tree when present) still stands in the store, is
    reused; every other tool is materialised and its refs moved. A tool
    the pointer names and no record has is dropped. *from_genesis*
    ignores cached reuse and materialises every tool.

    Published versions are immutable: comparing against *previous_index*
    (or *into* when it already holds a valid pointer) and *ledger* (or an
    adjacent `immutability.jsonl`) refuses any change to an existing
    `(tool, version, host)` artifact digest.

    When *sign_seed* is provided, `pointer.cbor` is signed with Ed25519
    using a domain-separated CBOR envelope. When *keys_doc* is provided,
    `keys.cbor` is written beside `pointer.cbor`.

    Returns:
        What the build did.

    Raises:
        RecordError: for a record that does not validate.
        ImmutabilityError: when an existing version's artifact digest changed.
        ValueError: for a corrupt existing pointer or missing live pointer
            without *bootstrap*.
    """
    from livery.toolroom import (
        BUILD_FILE,
        KEYS_FILE,
        RECORD_SUFFIX,
        SSHSIG_POINTER_NAMESPACE,
        build_current,
        encode_envelope,
        encode_pointer_payload,
        sign_document,
        tree_fingerprint,
    )

    fingerprint = tree_fingerprint([str(records.resolve())])
    can_stand = (
        not from_genesis
        and previous_index is None
        and sign_seed is None
        and keys_doc is None
        and not list(extra_licenses)
        and pointer_version is None
        and not expires
        and now is None
        and root_keys is None
        and not bootstrap
        and ledger is None
    )
    if can_stand and build_current(into, records=records):
        answer = _standing(into)
        if answer is not None:
            return answer
    loaded = sorted(load_records(records), key=lambda r: r.name)
    digests = {
        record.name: str(record_digest(records / f"{record.name}{RECORD_SUFFIX}"))
        for record in loaded
    }
    previous: dict[str, Any] = {}
    prior_version = 0
    if isinstance(previous_index, str) and previous_index.startswith(
        ("http://", "https://")
    ):
        published, prior_version = _published_state_from_url(
            previous_index,
            digests,
            root_keys=root_keys,
            bootstrap=bootstrap,
        )
    else:
        prev_path = Path(previous_index) if previous_index is not None else None
        baseline_dir = prev_path if prev_path is not None else into
        baseline_pointer: dict[str, Any] | None = None
        if prev_path is not None:
            baseline_pointer = read_pointer(prev_path)
        elif not from_genesis:
            baseline_pointer = read_pointer(into)
            previous = dict(baseline_pointer["tools"]) if baseline_pointer else {}
        else:
            try:
                baseline_pointer = read_pointer(into)
            except ValueError:
                baseline_pointer = None
        prior_version = _pointer_version_of(baseline_pointer)
        published = _published_digests(baseline_dir, baseline_pointer)
    _check_immutability(loaded, published)
    ledger_path = ledger if ledger is not None else records.parent / IMMUTABILITY_LEDGER
    if ledger is not None or ledger_path.is_file():
        _check_ledger_immutability(loaded, ledger_path)

    pack_dir = into / "objects" / "pack"
    had_existing_packs = pack_dir.is_dir() and any(pack_dir.glob("*.pack"))
    store = open_index(into)
    tools: dict[str, str] = {}
    surfaces: dict[str, str] = {}
    rebuilt: list[str] = []
    reused: list[str] = []
    index_ref_updates: dict[str, tuple[Digest | None, Digest | None]] = {}
    surface_ref_updates: dict[str, tuple[Digest | None, Digest | None]] = {}
    pending_surfaces: list[tuple[str, tuple[bytes, ...]]] = []
    for record in loaded:
        current = store.ref(INDEX, record.name)
        current_surface = store.ref(SURFACES, record.name)
        held = previous.get(record.name)
        held_surface = held.get("surface") if isinstance(held, dict) else None
        surface_ok = (held_surface is None and current_surface is None) or (
            isinstance(held_surface, str)
            and current_surface is not None
            and str(current_surface) == held_surface
            and store.state(current_surface) == "present"
        )
        stood = (
            isinstance(held, dict)
            and held.get("record") == digests[record.name]
            and current is not None
            and str(current) == held.get("core")
            and store.state(current) == "present"
            and surface_ok
        )
        if stood and current is not None:
            tools[record.name] = str(current)
            if isinstance(held_surface, str):
                surfaces[record.name] = held_surface
            reused.append(record.name)
        else:
            core = materialise_core(store, record)
            if current != core:
                index_ref_updates[record.name] = (core, current)
            tools[record.name] = str(core)
            encoded_surface = _encode_surface(record, algorithm=store.algorithm.name)
            if encoded_surface is not None:
                surface_digest, surface_chunks = encoded_surface
                if current_surface != surface_digest:
                    surface_ref_updates[record.name] = (surface_digest, current_surface)
                surfaces[record.name] = str(surface_digest)
                pending_surfaces.append((record.name, surface_chunks))
            elif current_surface is not None:
                surface_ref_updates[record.name] = (None, current_surface)
            rebuilt.append(record.name)
    dropped: list[str] = []
    named = {record.name for record in loaded}
    for stale in store.refs(INDEX):
        if stale in named:
            continue
        current = store.ref(INDEX, stale)
        if current is not None:
            index_ref_updates[stale] = (None, current)
        stale_surface = store.ref(SURFACES, stale)
        if stale_surface is not None:
            surface_ref_updates[stale] = (None, stale_surface)
        dropped.append(stale)
    for stale in store.refs(SURFACES):
        if stale not in named and stale not in surface_ref_updates:
            stale_surface = store.ref(SURFACES, stale)
            if stale_surface is not None:
                surface_ref_updates[stale] = (None, stale_surface)

    # Seal all core blobs (and batched namespace refs) into one compact core pack
    # before landing each tool's surface blobs into its own deterministic pack.
    _apply_ref_updates(store, INDEX, index_ref_updates)
    _apply_ref_updates(store, SURFACES, surface_ref_updates)
    store.seal()
    if not had_existing_packs:
        store.compact(grace_ns=0)

    for _tool_name, surface_chunks in pending_surfaces:
        for chunk in surface_chunks:
            store.put(chunk)
        store.seal()

    pointer_tools: dict[str, dict[str, str]] = {}
    for record in loaded:
        entry: dict[str, str] = {
            "core": tools[record.name],
            "record": digests[record.name],
        }
        if record.name in surfaces:
            entry["surface"] = surfaces[record.name]
        pointer_tools[record.name] = entry
    next_version = pointer_version if pointer_version is not None else prior_version + 1
    if isinstance(next_version, bool) or next_version < 1:
        raise ValueError("pointer_version must be a positive integer")
    chosen_expires = expires
    if not chosen_expires and (sign_seed is not None or now is not None):
        chosen_expires = _pointer_expires_iso(ttl_days=pointer_ttl_days, now=now)
    payload = encode_pointer_payload(
        tools=pointer_tools,
        version=next_version,
        expires=chosen_expires,
        algorithm=store.algorithm.name,
        schema=SCHEMA,
    )
    envelope = (
        sign_document(payload, sign_seed, namespace=SSHSIG_POINTER_NAMESPACE)
        if sign_seed is not None
        else encode_envelope(payload, ())
    )
    (into / POINTER).write_bytes(envelope)
    if keys_doc is not None:
        (into / KEYS_FILE).write_bytes(keys_doc)
    (into / LICENSES_FILE).write_text(
        third_party_licenses(extra_licenses), encoding="utf-8"
    )
    records_meta: dict[str, str] = {"fingerprint": fingerprint}
    rel_records = _safe_relative_records_path(records, into)
    if rel_records is not None:
        records_meta["path"] = rel_records
    built_from = {
        "schema": SCHEMA,
        "records": records_meta,
    }
    (into / BUILD_FILE).write_text(
        json.dumps(built_from, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    store.seal()
    store.write_listing(include_pack_sizes=True)
    return Built(
        str(into), tools, tuple(rebuilt), tuple(reused), tuple(dropped), surfaces
    )


def _standing(into: Path) -> Built | None:
    """The last build's answer, when every core blob, surface tree, and ref stands."""
    from livery.strongroom import Digest

    if not (into / LICENSES_FILE).is_file():
        return None
    pointer = read_pointer(into)
    if pointer is None:
        return None
    store = open_index(into)
    cores: dict[str, str] = {}
    surfaces: dict[str, str] = {}
    for name, entry in pointer["tools"].items():
        if not isinstance(entry, dict) or not isinstance(entry.get("core"), str):
            return None
        core = entry["core"]
        core_digest = Digest.parse(core)
        if store.state(core_digest) != "present":
            return None
        if store.ref(INDEX, str(name)) != core_digest:
            return None
        cores[str(name)] = core
        if "surface" in entry:
            surface = entry["surface"]
            if not isinstance(surface, str):
                return None
            surf_digest = Digest.parse(surface)
            if store.state(surf_digest) != "present":
                return None
            if store.ref(SURFACES, str(name)) != surf_digest:
                return None
            surfaces[str(name)] = surface
    names = sorted(cores)
    return Built(
        str(into),
        {name: cores[name] for name in names},
        (),
        tuple(names),
        (),
        surfaces,
    )


def materialise_core(store: Store, record: Record) -> Digest:
    """Land *record*'s core tool and version deployment data as one CBOR blob."""
    from livery.strongroom import cbor

    versions: list[dict[str, Any]] = []
    for delta in record.deltas:
        item: dict[str, Any] = {
            "version": delta.version,
            "date": delta.date,
        }
        if delta.published_at:
            item["published_at"] = delta.published_at
        if delta.yanked:
            item["yanked"] = delta.yanked
        if delta.provenance:
            item["provenance"] = dict(delta.provenance)
        if delta.hosts:
            item["hosts"] = {
                host: _deployment(record, delta.version, host) for host in delta.hosts
            }
        versions.append(item)
    payload = {
        "tool": record.to_json(),
        "versions": versions,
    }
    return store.put(cbor.encode(payload))


def _compact_option(opt: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "flags": list(opt["flags"]),
        "type": opt["type"],
    }
    if opt.get("negation"):
        out["negation"] = opt["negation"]
    if opt.get("help"):
        out["help"] = opt["help"]
    if opt.get("default") is not None:
        out["default"] = opt["default"]
    if opt.get("choices"):
        out["choices"] = list(opt["choices"])
    if opt.get("optional_value"):
        out["optional_value"] = True
    return out


def _compact_verbs(verbs: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for verb_name, verb in verbs.items():
        options = verb.get("options", {})
        out[verb_name] = {
            "help": verb.get("help", ""),
            "wraps": bool(verb.get("wraps", False)),
            "positional": verb.get("positional", "any"),
            "lead": verb.get("lead", ""),
            "options": {
                opt_name: _compact_option(opt) for opt_name, opt in options.items()
            },
        }
    return out


def _apply_ref_updates(
    store: Store,
    namespace: str,
    updates: Mapping[str, tuple[Digest | None, Digest | None]],
) -> None:
    """Atomically apply a batch of ref updates and metadata rows to *namespace*."""
    from livery.strongroom import cbor

    if not updates:
        return
    raw_updates: dict[str, bytes | None] = {}
    meta_updates: dict[str, cbor.Value | None] = {}
    stamp = store.clock()
    for name, (target, previous) in updates.items():
        if target is None:
            raw_updates[name] = None
            meta_updates[name] = None
            continue
        target_raw = bytes.fromhex(target.encoded)
        raw_updates[name] = target_raw
        row: list[cbor.Value] = [target_raw, BY.kind, BY.value, stamp]
        if previous is not None:
            row.append({})
            row.append(bytes.fromhex(previous.encoded))
        meta_updates[name] = row
    store.ref_engine.set_refs(namespace, raw_updates, meta_updates=meta_updates)


def _encode_surface(
    record: Record, *, algorithm: str = "sha256"
) -> tuple[Digest, tuple[bytes, ...]] | None:
    """Encode *record*'s CLI surface tree and leaf blobs in deterministic order."""
    from livery.strongroom import Entry, Tree, cbor, digest_of
    from livery.toolroom import observations

    seen = observations(record)
    if not seen:
        return None
    chunks: list[bytes] = []
    entries: list[Entry] = []
    for found in seen:
        obs_bytes = cbor.encode(
            {
                "date": found.date,
                "help": found.help,
                "platforms": list(found.platforms),
                "extractor": found.extractor,
                "absent": {
                    verb: {option: list(who) for option, who in options.items()}
                    for verb, options in found.absent.items()
                },
            }
        )
        obs_entry = Entry(
            "observation",
            "blob",
            digest_of(obs_bytes, algorithm=algorithm),
            len(obs_bytes),
        )
        chunks.append(obs_bytes)

        surf_bytes = cbor.encode(_compact_verbs(found.verbs))
        surf_entry = Entry(
            "surface",
            "blob",
            digest_of(surf_bytes, algorithm=algorithm),
            len(surf_bytes),
        )
        chunks.append(surf_bytes)

        ver_bytes = Tree.of((obs_entry, surf_entry)).encode()
        ver_entry = Entry(
            found.version,
            "tree",
            digest_of(ver_bytes, algorithm=algorithm),
            len(ver_bytes),
        )
        chunks.append(ver_bytes)
        entries.append(ver_entry)

    root_bytes = Tree.of(entries).encode()
    root_digest = digest_of(root_bytes, algorithm=algorithm)
    chunks.append(root_bytes)
    return root_digest, tuple(chunks)


def materialise_surface(store: Store, record: Record) -> Digest | None:
    """Land *record*'s CLI surfaces as a separate tree, or `None` if unread."""
    encoded = _encode_surface(record, algorithm=store.algorithm.name)
    if encoded is None:
        return None
    root_digest, chunks = encoded
    for chunk in chunks:
        store.put(chunk)
    return root_digest


def materialise(store: Store, record: Record) -> tuple[Digest, Digest | None]:
    """Land *record* into *store* as ``(core_digest, surface_digest_or_none)``."""
    return materialise_core(store, record), materialise_surface(store, record)


def _deployment(record: Record, version: str, host: str) -> dict[str, Any]:
    from livery.toolroom import resolve

    return resolve(record, version, host).to_json()
