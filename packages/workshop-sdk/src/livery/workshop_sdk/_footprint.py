"""The record of what one unit read while it ran, and the digests it is made of."""

from __future__ import annotations

import functools
import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from livery.workshop_sdk._toml_files import (
    TOMLDecodeError,
    extract_dotted_toml,
    parse_toml_text,
)

#: Compact batch/blob schema version for integer-indexed footprints.
FOOTPRINT_V2_SCHEMA = 2


def clean_relpath(raw: str) -> str:
    """Normalise a relative path without stripping leading dots from dotfiles."""
    norm = raw.replace("\\", "/")
    while norm.startswith(("./", "/")):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return "" if norm == "." else norm


class PieceDigester(Protocol):
    """Compute a deterministic digest for one named *piece* of a file."""

    def __call__(self, root: Path, path: str, piece: str, content: bytes, /) -> str:
        """Return a hex digest for ``(path, piece)`` given raw *content* bytes."""
        ...


def value_piece_digest(piece: str, value: Any) -> str:
    """Return the deterministic SHA-256 hex digest of ``(piece, value)``."""
    canonical = json.dumps(
        {"piece": piece, "value": value},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def absent_piece_digest(label: str) -> str:
    """Return the deterministic SHA-256 hex digest for an absent named piece."""
    return hashlib.sha256(f"ABSENT:{label}".encode()).hexdigest()


@functools.lru_cache(maxsize=256)
def toml_document(content: bytes) -> Mapping[str, Any] | None:
    """*content* parsed as TOML, None when it is not; shared, so never written to.

    One contract is digested once for each of its sections a reader
    names, and the parse costs far more than the digest.
    """
    try:
        return parse_toml_text(content.decode("utf-8"))
    except (UnicodeDecodeError, TOMLDecodeError):
        return None


def toml_section_digest(content: bytes, piece: str) -> str:
    """Digest a dotted key/section *piece* inside TOML *content* bytes."""
    data = toml_document(content)
    if data is None:
        return hashlib.sha256(content).hexdigest()
    found, value = extract_dotted_toml(data, piece)
    if not found:
        return absent_piece_digest(piece)
    return value_piece_digest(piece, value)


def json_section_digest(content: bytes, piece: str) -> str:
    """Digest a dotted key/section *piece* inside JSON *content* bytes."""
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()
    found, value = extract_dotted_toml(data, piece)
    if not found:
        return absent_piece_digest(piece)
    return value_piece_digest(piece, value)


class PathTable:
    """Bidirectional repository-relative POSIX path <-> integer ID table."""

    def __init__(self, paths: Iterable[str] = ()) -> None:
        self._paths: list[str] = []
        self._ids: dict[str, int] = {}
        for path in paths:
            self.intern(path)

    def __len__(self) -> int:
        return len(self._paths)

    def __contains__(self, path: object) -> bool:
        return isinstance(path, str) and clean_relpath(path) in self._ids

    def intern(self, path: str) -> int:
        """Return the compact integer ID for *path*, assigning one if new."""
        norm = clean_relpath(path)
        existing = self._ids.get(norm)
        if existing is not None:
            return existing
        idx = len(self._paths)
        self._paths.append(norm)
        self._ids[norm] = idx
        return idx

    def path_of(self, idx: int) -> str:
        """Return the normalized path stored at *idx*."""
        return self._paths[idx]

    def get_id(self, path: str) -> int | None:
        """Return the ID for *path* if interned, else ``None``."""
        return self._ids.get(clean_relpath(path))

    def to_list(self) -> list[str]:
        """Serialize the table as an ordered list of paths."""
        return list(self._paths)

    @classmethod
    def from_list(cls, paths: Sequence[str]) -> PathTable:
        """Reconstruct a `PathTable` preserving exact index order."""
        return cls(paths)


@dataclass(frozen=True)
class Footprint:
    """What one unit read, probed, listed, executed, or wrote while running.

    Language-agnostic: attaches to test items, benchmarks, or build targets.
    """

    files: Mapping[str, str] = field(default_factory=dict)
    absent: tuple[str, ...] = ()
    dirs: Mapping[str, str] = field(default_factory=dict)
    dists: Mapping[str, str] = field(default_factory=dict)
    native_tools: tuple[str, ...] = ()
    native_tool_versions: Mapping[str, str] = field(default_factory=dict)
    unrecorded: bool = False
    fallback_fingerprint: str = ""
    pieces: Mapping[tuple[str, str], str] = field(default_factory=dict)
    writes: tuple[str, ...] = ()
    env_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.dists, Mapping):
            object.__setattr__(
                self,
                "dists",
                {str(name): "" for name in sorted(self.dists)},
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a canonical JSON-compatible v1-compatible dictionary.

        Omits ``pieces``, ``writes``, and ``env-keys`` when empty so existing
        v1 dictionaries stay compatible.
        """
        out: dict[str, Any] = {
            "absent": sorted(self.absent),
            "dirs": dict(sorted(self.dirs.items())),
            "dists": dict(sorted(self.dists.items())),
            "files": dict(sorted(self.files.items())),
            "native-tools": sorted(self.native_tools),
            "unrecorded": self.unrecorded,
        }
        if self.native_tool_versions:
            out["native-tool-versions"] = dict(
                sorted(self.native_tool_versions.items())
            )
        if self.fallback_fingerprint:
            out["fallback-fingerprint"] = self.fallback_fingerprint
        if self.pieces:
            out["pieces"] = [
                [path, piece, digest]
                for (path, piece), digest in sorted(self.pieces.items())
            ]
        if self.writes:
            out["writes"] = sorted(self.writes)
        if self.env_keys:
            out["env-keys"] = sorted(self.env_keys)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Footprint:
        """Deserialize from a canonical v1 dictionary payload."""
        raw_files = data.get("files")
        raw_dirs = data.get("dirs")
        raw_dists = data.get("dists")
        raw_absent = data.get("absent")
        raw_tools = data.get("native-tools")
        raw_tool_versions = data.get("native-tool-versions")
        raw_pieces = data.get("pieces")
        raw_writes = data.get("writes")
        raw_env_keys = data.get("env-keys")
        if raw_env_keys is None:
            raw_env_keys = data.get("env_keys")
        parsed_pieces: dict[tuple[str, str], str] = {}
        if isinstance(raw_pieces, list):
            for item in raw_pieces:
                if isinstance(item, list) and len(item) == 3:
                    parsed_pieces[(str(item[0]), str(item[1]))] = str(item[2])
        if isinstance(raw_dists, Mapping):
            parsed_dists = {str(k): str(v) for k, v in raw_dists.items()}
        elif isinstance(raw_dists, list):
            parsed_dists = {str(item): "" for item in sorted(raw_dists)}
        else:
            parsed_dists = {}
        return cls(
            files={str(k): str(v) for k, v in raw_files.items()}
            if isinstance(raw_files, Mapping)
            else {},
            absent=tuple(sorted(str(item) for item in raw_absent))
            if isinstance(raw_absent, list)
            else (),
            dirs={str(k): str(v) for k, v in raw_dirs.items()}
            if isinstance(raw_dirs, Mapping)
            else {},
            dists=parsed_dists,
            native_tools=tuple(sorted(str(item) for item in raw_tools))
            if isinstance(raw_tools, list)
            else (),
            native_tool_versions={str(k): str(v) for k, v in raw_tool_versions.items()}
            if isinstance(raw_tool_versions, Mapping)
            else {},
            unrecorded=bool(data.get("unrecorded", False)),
            fallback_fingerprint=str(data.get("fallback-fingerprint", "")),
            pieces=parsed_pieces,
            writes=tuple(sorted(str(item) for item in raw_writes))
            if isinstance(raw_writes, list)
            else (),
            env_keys=tuple(sorted(str(item) for item in raw_env_keys))
            if isinstance(raw_env_keys, list)
            else (),
        )

    def to_compact_dict(self) -> dict[str, Any]:
        """Serialize this footprint using the compact integer-indexed v2 layout."""
        batch = encode_footprints_v2({"": self})
        return {
            "schema": FOOTPRINT_V2_SCHEMA,
            "paths": batch["paths"],
            "digests": batch["digests"],
            "pieces": batch["pieces"],
            "entry": batch["entries"][""],
        }

    @classmethod
    def from_compact_dict(cls, data: Mapping[str, Any]) -> Footprint:
        """Deserialize a single-footprint compact v2 payload."""
        decoded = decode_footprints_v2(
            {
                "schema": data["schema"],
                "paths": data["paths"],
                "digests": data["digests"],
                "pieces": data["pieces"],
                "entries": {"": data["entry"]},
            }
        )
        return decoded[""]

    def fingerprint(self) -> str:
        """Deterministic SHA-256 hex digest (`input_fp`) of this footprint.

        Version strings live in `HermeticDescriptor` (`hermetic_fp`) rather
        than per-item footprints, so `input_fp` hashes only the touched
        distribution, tool, and env key names alongside file/piece/dir/absent
        digests. Unrecorded footprints key on ``unrecorded`` and
        ``fallback-fingerprint`` alone, ignoring partial fields captured before
        observation was lost.
        """
        if self.unrecorded:
            payload: dict[str, Any] = {
                "fallback-fingerprint": self.fallback_fingerprint,
                "unrecorded": True,
            }
        else:
            payload = {
                "absent": sorted(self.absent),
                "dirs": dict(sorted(self.dirs.items())),
                "dists": sorted(self.dists),
                "files": dict(sorted(self.files.items())),
                "native-tools": sorted(self.native_tools),
                "unrecorded": False,
            }
            if self.fallback_fingerprint:
                payload["fallback-fingerprint"] = self.fallback_fingerprint
            if self.pieces:
                payload["pieces"] = [
                    [path, piece, digest]
                    for (path, piece), digest in sorted(self.pieces.items())
                ]
            if self.writes:
                payload["writes"] = sorted(self.writes)
            if self.env_keys:
                payload["env-keys"] = sorted(self.env_keys)
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def input_fp_bytes(self) -> bytes:
        """Return `fingerprint()` as raw 32-byte `bstr(32)`."""
        return bytes.fromhex(self.fingerprint())


def _intern_value(value: str, items: list[str], index: dict[str, int]) -> int:
    existing = index.get(value)
    if existing is not None:
        return existing
    idx = len(items)
    items.append(value)
    index[value] = idx
    return idx


def encode_footprints_v2(
    footprints: Mapping[str, Footprint],
    *,
    table: PathTable | None = None,
) -> dict[str, Any]:
    """Encode multiple footprints with shared path, digest, and piece tables."""
    paths = PathTable(table.to_list()) if table is not None else PathTable()
    digests: list[str] = []
    digest_ids: dict[str, int] = {}
    piece_names: list[str] = []
    piece_ids: dict[str, int] = {}

    entries: dict[str, dict[str, Any]] = {}
    for key in sorted(footprints):
        fp = footprints[key]
        entry: dict[str, Any] = {}
        if fp.files:
            entry["f"] = [
                [paths.intern(path), _intern_value(digest, digests, digest_ids)]
                for path, digest in sorted(fp.files.items())
            ]
        if fp.absent:
            entry["a"] = [paths.intern(path) for path in sorted(fp.absent)]
        if fp.dirs:
            entry["d"] = [
                [paths.intern(path), _intern_value(digest, digests, digest_ids)]
                for path, digest in sorted(fp.dirs.items())
            ]
        if fp.dists:
            entry["x"] = dict(sorted(fp.dists.items()))
        if fp.native_tools:
            entry["t"] = sorted(fp.native_tools)
        if fp.native_tool_versions:
            entry["tv"] = dict(sorted(fp.native_tool_versions.items()))
        if fp.unrecorded:
            entry["u"] = True
        if fp.fallback_fingerprint:
            entry["ff"] = _intern_value(fp.fallback_fingerprint, digests, digest_ids)
        if fp.pieces:
            entry["p"] = [
                [
                    paths.intern(path),
                    _intern_value(piece, piece_names, piece_ids),
                    _intern_value(digest, digests, digest_ids),
                ]
                for (path, piece), digest in sorted(fp.pieces.items())
            ]
        if fp.writes:
            entry["w"] = [paths.intern(path) for path in sorted(fp.writes)]
        if fp.env_keys:
            entry["ek"] = sorted(fp.env_keys)
        entries[key] = entry

    return {
        "schema": FOOTPRINT_V2_SCHEMA,
        "paths": paths.to_list(),
        "digests": digests,
        "pieces": piece_names,
        "entries": entries,
    }


def decode_footprints_v2(data: Mapping[str, Any]) -> dict[str, Footprint]:
    """Decode a v2 compact footprint batch produced by `encode_footprints_v2`."""
    schema = data.get("schema")
    if schema != FOOTPRINT_V2_SCHEMA:
        raise ValueError(
            f"unsupported footprint schema {schema!r}; expected {FOOTPRINT_V2_SCHEMA}"
        )
    paths = [str(p) for p in data["paths"]]
    digests = [str(d) for d in data["digests"]]
    piece_names = [str(n) for n in data.get("pieces", ())]
    raw_entries = data["entries"]
    out: dict[str, Footprint] = {}
    for key, entry in raw_entries.items():
        files = {paths[int(p)]: digests[int(d)] for p, d in entry.get("f", ())}
        absent = tuple(sorted(paths[int(p)] for p in entry.get("a", ())))
        dirs = {paths[int(p)]: digests[int(d)] for p, d in entry.get("d", ())}
        raw_dists = entry.get("x")
        dists = (
            {str(k): str(v) for k, v in raw_dists.items()}
            if isinstance(raw_dists, Mapping)
            else {}
        )
        tools = tuple(sorted(str(t) for t in entry.get("t", ())))
        raw_tv = entry.get("tv")
        tool_versions = (
            {str(k): str(v) for k, v in raw_tv.items()}
            if isinstance(raw_tv, Mapping)
            else {}
        )
        unrecorded = bool(entry.get("u", False))
        ff_idx = entry.get("ff")
        fallback_fp = digests[int(ff_idx)] if ff_idx is not None else ""
        pieces = {
            (paths[int(p)], piece_names[int(n)]): digests[int(d)]
            for p, n, d in entry.get("p", ())
        }
        writes = tuple(sorted(paths[int(p)] for p in entry.get("w", ())))
        env_keys = tuple(sorted(str(k) for k in entry.get("ek", ())))
        out[str(key)] = Footprint(
            files=files,
            absent=absent,
            dirs=dirs,
            dists=dists,
            native_tools=tools,
            native_tool_versions=tool_versions,
            unrecorded=unrecorded,
            fallback_fingerprint=fallback_fp,
            pieces=pieces,
            writes=writes,
            env_keys=env_keys,
        )
    return out
