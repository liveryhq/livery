"""The published index: every record materialised into a store served as static files.

A client never replays a record. The build resolves every version of
every tool and lands two separate content-addressed objects per tool:

* **Core blob** (`index/<tool>`): one canonical JSON blob holding the
  tool axis and every version's metadata (`date`, `published-at`,
  `yanked`, `provenance`) and per-host resolved `Deployment` JSON.
* **Surface tree** (`surfaces/<tool>`, optional): one strongroom tree
  holding `<version>/observation` and `<version>/surface` blobs for each
  observed version. Omitted for download-only records with no surface
  observations, and never fetched by `toolroom lock` or `toolroom create`.

Beside the store, the build writes:

* `pointer.json` naming each tool's `core` blob digest, optional
  `surface` tree digest, and authored `record` digest, optionally signed
  with an algorithm-tagged Ed25519 signature envelope.
* `keys.json` (when provided) delegating rotating pointer signing keys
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
    from collections.abc import Iterable, Mapping

    from livery.strongroom import Digest, Entry, Store
    from livery.toolroom.env import Record

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from livery.strongroom import Subject

INDEX = "index"
"""The namespace of core tool blobs: `index/<tool>`; volatile."""

SURFACES = "surfaces"
"""The namespace of optional CLI surface trees: `surfaces/<tool>`; volatile."""

POINTER = "pointer.json"
"""The pointer document, beside the store's layout at the index root."""

LICENSES_FILE = "THIRD-PARTY-LICENSES"
"""Third-party license attribution file emitted at the index root."""

SCHEMA = 1
"""The pointer document's shape. Bumped when a reader must know."""

DEFAULT_POINTER_TTL_DAYS = 30
"""Default validity window in days stamped onto signed `pointer.json` documents."""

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


def open_index(into: Path) -> Store:
    """The index store at *into*, created on first use.

    Raises:
        ManifestError: when *into* holds a store of another layout.
    """
    from livery.strongroom import Namespace, Store

    namespaces = (Namespace(INDEX, "volatile"), Namespace(SURFACES, "volatile"))
    if (into / "strongroom.json").is_file():
        return Store.open(into, namespaces=namespaces)
    return Store.create(into, namespaces=namespaces)


def read_pointer(into: Path) -> dict[str, Any] | None:
    """The pointer document at *into*, or `None` when there is none.

    Raises:
        ValueError: when the file is there and is not a pointer this
            build understands, naming the file.
    """
    path = into / POINTER
    if not path.is_file():
        return None
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"{path}: not JSON ({error})") from None
    if not isinstance(found, dict) or found.get("schema") != SCHEMA:
        raise ValueError(f"{path}: not a pointer document of schema {SCHEMA}")
    tools = found.get("tools")
    if not isinstance(tools, dict):
        raise ValueError(f"{path}: the pointer names no tools object")
    return found


def load_records(records: Path) -> list[Record]:
    """Every record under *records*, by name.

    Raises:
        RecordError: for a record that does not validate, as the store
            refuses it.
    """
    from livery.toolroom.env import Record, records_in

    return [Record.load(path) for path in records_in(records)]


def _extract_tool_digests(data: object) -> dict[tuple[str, str], str]:
    """Extract ``{(version, host): sha256}`` from one parsed core tool blob."""
    if not isinstance(data, dict) or not isinstance(data.get("versions"), list):
        return {}
    per_tool: dict[tuple[str, str], str] = {}
    for ver in data["versions"]:
        if not isinstance(ver, dict) or not isinstance(ver.get("version"), str):
            continue
        hosts = ver.get("hosts")
        if not isinstance(hosts, dict):
            continue
        for host, dep in hosts.items():
            if isinstance(dep, dict) and isinstance(dep.get("sha256"), str):
                per_tool[(ver["version"], str(host))] = dep["sha256"]
    return per_tool


def _published_digests(
    index_dir: Path, pointer: Mapping[str, Any] | None
) -> dict[str, dict[tuple[str, str], str]]:
    """Extract ``{tool: {(version, host): sha256}}`` from an earlier published index."""
    from livery.strongroom import Digest, MissingObject

    if not pointer or not (index_dir / "strongroom.json").is_file():
        return {}
    prev_store = open_index(index_dir)
    out: dict[str, dict[tuple[str, str], str]] = {}
    for name, entry in pointer.get("tools", {}).items():
        if not isinstance(entry, dict) or not isinstance(entry.get("core"), str):
            continue
        try:
            digest = Digest.parse(entry["core"])
            data = json.loads(prev_store.fetch(digest).read_bytes())
        except (ValueError, MissingObject, OSError):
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
) -> tuple[dict[str, dict[tuple[str, str], str]], int]:
    """Fetch changed tools' published digests and live pointer version from HTTP(S)."""
    import hashlib
    import urllib.error
    import urllib.request

    from livery.strongroom import Digest

    base = base_url.rstrip("/")
    pointer_url = f"{base}/{POINTER}"
    headers = {"User-Agent": "livery-toolroom-registry/1.0"}
    try:
        req = urllib.request.Request(pointer_url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as response:
            pointer = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            print(f"bootstrap: {pointer_url} not yet live")
            return {}, 0
        raise ValueError(f"{pointer_url}: HTTP {error.code}") from error
    if not isinstance(pointer, dict) or not isinstance(pointer.get("tools"), dict):
        raise ValueError(f"{pointer_url}: pointer carries no tools object")

    prior_version = _pointer_version_of(pointer)
    out: dict[str, dict[tuple[str, str], str]] = {}
    for name, entry in pointer["tools"].items():
        if not isinstance(entry, dict) or not isinstance(entry.get("core"), str):
            continue
        # Unchanged record digest guarantees identical versions and artifact hashes.
        if entry.get("record") == current_digests.get(str(name)):
            continue
        try:
            digest = Digest.parse(entry["core"])
        except ValueError:
            continue
        obj_url = (
            f"{base}/objects/{digest.algorithm}"
            f"/{digest.encoded[:2]}/{digest.encoded[2:]}"
        )
        try:
            obj_req = urllib.request.Request(obj_url, headers=headers)
            with urllib.request.urlopen(obj_req, timeout=30) as response:
                raw = response.read()
        except (urllib.error.URLError, OSError) as error:
            raise ValueError(
                f"{obj_url}: could not fetch core blob ({error})"
            ) from error
        if hashlib.sha256(raw).hexdigest() != digest.encoded:
            raise ValueError(f"{obj_url}: object digest mismatch")
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        per_tool = _extract_tool_digests(data)
        if per_tool:
            out[str(name)] = per_tool
    return out, prior_version


def _published_digests_from_url(
    base_url: str,
    current_digests: Mapping[str, str],
) -> dict[str, dict[tuple[str, str], str]]:
    """Fetch changed tools' published digests from a live HTTP(S) index base URL.

    Returns an empty mapping on HTTP 404 for ``pointer.json`` (first-time
    bootstrap publish). Tools whose record digest matches the live pointer
    require zero object fetches.
    """
    digests, _prior_version = _published_state_from_url(base_url, current_digests)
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
                if old_sha is not None and old_sha != artifact.sha256:
                    raise ImmutabilityError(
                        f"{record.name} {delta.version} ({host}): published artifact"
                        f" digest is immutable; was sha256:{old_sha}, attempted"
                        f" sha256:{artifact.sha256} (yank the version instead of"
                        " mutating it)"
                    )


def build(
    records: Path,
    into: Path,
    *,
    from_genesis: bool = False,
    previous_index: Path | str | None = None,
    sign_seed: bytes | None = None,
    keys_doc: Mapping[str, Any] | None = None,
    extra_licenses: Iterable[str] = (),
    pointer_version: int | None = None,
    pointer_ttl_days: int = DEFAULT_POINTER_TTL_DAYS,
    expires: str = "",
    now: datetime | None = None,
) -> Built:
    """Materialise every record under *records* into the index at *into*.

    A tool whose record digest matches the pointer's, and whose core
    blob (and surface tree when present) still stands in the store, is
    reused; every other tool is materialised and its refs moved. A tool
    the pointer names and no record has is dropped. *from_genesis*
    ignores cached reuse and materialises every tool.

    Published versions are immutable: comparing against *previous_index*
    (or *into* when it already holds a valid pointer) refuses any change
    to an existing `(tool, version, host)` artifact digest.

    When *sign_seed* is provided, `pointer.json` is signed with Ed25519
    using an algorithm-tagged multi-signature envelope. When *keys_doc*
    is provided, `keys.json` is written beside `pointer.json`.

    Returns:
        What the build did.

    Raises:
        RecordError: for a record that does not validate.
        ImmutabilityError: when an existing version's artifact digest changed.
        ValueError: for a corrupt existing pointer.
    """
    from livery.strongroom import Digest
    from livery.toolroom.env import (
        BUILD_FILE,
        KEYS_FILE,
        RECORD_SUFFIX,
        build_current,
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
    )
    if can_stand and build_current(into):
        answer = _standing(into)
        if answer is not None:
            return answer
    loaded = load_records(records)
    digests = {
        record.name: str(record_digest(records / f"{record.name}{RECORD_SUFFIX}"))
        for record in loaded
    }
    previous: dict[str, Any] = {}
    prior_version = 0
    if isinstance(previous_index, str) and previous_index.startswith(
        ("http://", "https://")
    ):
        published, prior_version = _published_state_from_url(previous_index, digests)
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

    store = open_index(into)
    tools: dict[str, str] = {}
    surfaces: dict[str, str] = {}
    rebuilt: list[str] = []
    reused: list[str] = []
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
                store.set_ref(INDEX, record.name, core, previous=current, by=BY)
            tools[record.name] = str(core)
            surface = materialise_surface(store, record)
            if surface is not None:
                if current_surface != surface:
                    store.set_ref(
                        SURFACES, record.name, surface, previous=current_surface, by=BY
                    )
                surfaces[record.name] = str(surface)
            elif current_surface is not None:
                store.drop_ref(SURFACES, record.name, previous=current_surface)
            rebuilt.append(record.name)
    dropped: list[str] = []
    named = {record.name for record in loaded}
    for stale in store.refs(INDEX):
        if stale in named:
            continue
        current = store.ref(INDEX, stale)
        if current is not None:
            store.drop_ref(INDEX, stale, previous=current)
        stale_surface = store.ref(SURFACES, stale)
        if stale_surface is not None:
            store.drop_ref(SURFACES, stale, previous=stale_surface)
        dropped.append(stale)
    for stale in store.refs(SURFACES):
        if stale not in named:
            stale_surface = store.ref(SURFACES, stale)
            if stale_surface is not None:
                store.drop_ref(SURFACES, stale, previous=stale_surface)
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
    document: dict[str, Any] = {
        "schema": SCHEMA,
        "version": next_version,
        "algorithm": store.algorithm.name,
        "tools": pointer_tools,
    }
    if expires:
        document["expires"] = expires
    elif sign_seed is not None or now is not None:
        document["expires"] = _pointer_expires_iso(ttl_days=pointer_ttl_days, now=now)
    if sign_seed is not None:
        document = sign_document(document, sign_seed)
    (into / POINTER).write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if keys_doc is not None:
        (into / KEYS_FILE).write_text(
            json.dumps(dict(keys_doc), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    (into / LICENSES_FILE).write_text(
        third_party_licenses(extra_licenses), encoding="utf-8"
    )
    built_from = {
        "schema": SCHEMA,
        "records": {"path": str(records.resolve()), "fingerprint": fingerprint},
    }
    (into / BUILD_FILE).write_text(
        json.dumps(built_from, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    _ = Digest  # keep runtime import symmetrical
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
    """Land *record*'s core tool and version deployment data as one blob in *store*."""
    from livery.strongroom import canonical

    versions: list[dict[str, Any]] = []
    for delta in record.deltas:
        item: dict[str, Any] = {
            "version": delta.version,
            "date": delta.date,
        }
        if delta.published_at:
            item["published-at"] = delta.published_at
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
    return store.put(canonical(payload))


def materialise_surface(store: Store, record: Record) -> Digest | None:
    """Land *record*'s CLI surfaces as a separate tree, or `None` if unread."""
    from livery.toolroom.env import observations

    seen = observations(record)
    if not seen:
        return None
    entries: list[Entry] = []
    for found in seen:
        version_entries = [
            _blob(
                store,
                "observation",
                {
                    "date": found.date,
                    "help": found.help,
                    "platforms": list(found.platforms),
                    "extractor": found.extractor,
                    "absent": {
                        verb: {option: list(who) for option, who in options.items()}
                        for verb, options in found.absent.items()
                    },
                },
            ),
            _blob(store, "surface", found.verbs),
        ]
        entries.append(_tree(store, found.version, version_entries))
    return _tree(store, f"{record.name}.surface", entries).digest


def materialise(store: Store, record: Record) -> tuple[Digest, Digest | None]:
    """Land *record* into *store* as ``(core_digest, surface_digest_or_none)``."""
    return materialise_core(store, record), materialise_surface(store, record)


def _deployment(record: Record, version: str, host: str) -> dict[str, Any]:
    from livery.toolroom.env import resolve

    return resolve(record, version, host).to_json()


def _blob(store: Store, name: str, value: Any) -> Entry:
    from livery.strongroom import Entry, canonical

    data = canonical(value)
    return Entry(name, "blob", store.put(data), len(data))


def _tree(store: Store, name: str, entries: Iterable[Entry]) -> Entry:
    from livery.strongroom import Entry, Tree

    data = Tree.of(entries).encode()
    return Entry(name, "tree", store.put(data), len(data))
