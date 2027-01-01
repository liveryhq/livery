"""The unit execution footprint: what one unit read, probed, listed, ran, or wrote.

Single home for `Footprint` construction, path normalization, integer-indexed
`PathTable` storage, sub-file `(path, piece)` digesting via `PieceDigester`,
canonical directory-listing digests, compact v2 serialization (with seamless v1
compatibility), static-reach containment checks (`inside`), and on-disk
matching (`footprint_matches`).

Language-neutral: extensions supply raw observed paths/pieces (for example a
test observer hook or a compiler depfile reader) and piece digesters through
the `graph.piece-digesters` query.
"""

from __future__ import annotations

import functools
import hashlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from livery import git
from livery.workshop._toml import (
    TOMLDecodeError,
    extract_dotted_toml,
    parse_toml_text,
)

#: Compact batch/blob schema version for integer-indexed footprints.
FOOTPRINT_V2_SCHEMA = 2

#: Ephemeral VCS, cache, build, and profile directory/file names ignored when
#: untracked inside directory-listing digests.
_IGNORED_ENTRIES: frozenset[str] = frozenset(
    {
        ".git",
        ".workshop",
        ".venv",
        "__pycache__",
        ".DS_Store",
        "fm-gate.json",
        "htmlcov",
        "dist",
        "build",
        "site",
        "node_modules",
        "target",
    }
)


def normalize_relpath(raw: str) -> str:
    """Normalise a relative path without stripping leading dots from dotfiles."""
    norm = raw.replace("\\", "/")
    while norm.startswith(("./", "/")):
        norm = norm[2:] if norm.startswith("./") else norm[1:]
    return "" if norm == "." else norm


def file_digest(root: Path, relative: str) -> str:
    """SHA-256 hex digest of *relative* under *root*, or ``missing``/``unreadable``."""
    path = root / relative
    if not path.is_file():
        return "missing"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "unreadable"


class PieceDigester(Protocol):
    """Compute a deterministic digest for one named *piece* of a file."""

    def __call__(self, root: Path, path: str, piece: str, content: bytes, /) -> str:
        """Return a hex digest for ``(path, piece)`` given raw *content* bytes."""
        ...


def digest_piece(
    root: Path,
    path: str,
    piece: str = "",
    *,
    content: bytes | None = None,
    digesters: Mapping[str, PieceDigester] = {},
) -> str:
    """Return the digest of ``(path, piece)`` under *root*.

    For an empty *piece*, hashes the raw file bytes. Otherwise dispatches to a
    registered `PieceDigester` matching the path's exact basename first, then
    its suffix; falls back to the whole-file digest when no digester claims the
    path. Returns ``missing`` when the file does not exist and *content* is not
    given, or ``unreadable`` when reading fails.
    """
    norm = normalize_relpath(path)
    if content is None:
        target = root / norm
        if not target.is_file():
            return "missing"
        try:
            content = target.read_bytes()
        except OSError:
            return "unreadable"
    if not piece:
        return hashlib.sha256(content).hexdigest()
    basename = norm.rsplit("/", 1)[-1]
    digester = digesters.get(basename)
    if digester is None and "." in basename:
        suffix = "." + basename.rsplit(".", 1)[1]
        digester = digesters.get(suffix)
    if digester is None:
        return hashlib.sha256(content).hexdigest()
    return digester(root, norm, piece, content)


def _extract_dotted_value(data: Mapping[str, Any], piece: str) -> tuple[bool, Any]:
    """Walk *piece* through nested mappings, preferring exact keys over dot-splits."""
    return extract_dotted_toml(data, piece)


def _canonical_piece_digest(piece: str, value: Any) -> str:
    """Return the deterministic SHA-256 hex digest of ``(piece, value)``."""
    canonical = json.dumps(
        {"piece": piece, "value": value},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _absent_piece_digest(label: str) -> str:
    """Return the deterministic SHA-256 hex digest for an absent named piece."""
    return hashlib.sha256(f"ABSENT:{label}".encode()).hexdigest()


@functools.lru_cache(maxsize=256)
def _toml_document(content: bytes) -> Mapping[str, Any] | None:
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
    data = _toml_document(content)
    if data is None:
        return hashlib.sha256(content).hexdigest()
    found, value = _extract_dotted_value(data, piece)
    if not found:
        return _absent_piece_digest(piece)
    return _canonical_piece_digest(piece, value)


def json_section_digest(content: bytes, piece: str) -> str:
    """Digest a dotted key/section *piece* inside JSON *content* bytes."""
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()
    found, value = _extract_dotted_value(data, piece)
    if not found:
        return _absent_piece_digest(piece)
    return _canonical_piece_digest(piece, value)


def digest_workshop_toml_piece(
    root: Path, path: str, piece: str, content: bytes
) -> str:
    """Digest one named *piece* of a ``workshop.toml`` contract.

    ``piece == "depends"`` normalizes each table entry by dropping ``"floor"``
    so release floor bumps do not invalidate test footprints while adding,
    removing, or changing an edge's ``path`` or ``kind`` does.
    """
    del root, path
    if piece == "depends":
        data = _toml_document(content)
        if data is None:
            return hashlib.sha256(content).hexdigest()
        raw_depends = data.get("depends")
        if raw_depends is None:
            return _absent_piece_digest("depends")
        if isinstance(raw_depends, list):
            normalized = [
                {str(k): v for k, v in item.items() if k != "floor"}
                if isinstance(item, Mapping)
                else item
                for item in raw_depends
            ]
            return _canonical_piece_digest("depends", normalized)
        return _canonical_piece_digest("depends", raw_depends)
    return toml_section_digest(content, piece)


def digest_toolroom_lock_piece(
    root: Path, path: str, piece: str, content: bytes
) -> str:
    """Digest one named tool entry (or dotted section) inside ``toolroom.lock``."""
    del root, path
    data = _toml_document(content)
    if data is None:
        return hashlib.sha256(content).hexdigest()
    tools = data.get("tools")
    if isinstance(tools, Mapping) and piece in tools:
        canonical = json.dumps(
            {"schema": data.get("schema"), "tool": piece, "entry": tools[piece]},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if piece not in data and "." not in piece:
        return _absent_piece_digest(f"tool:{piece}")
    return toml_section_digest(content, piece)


def digest_generic_toml_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest a dotted section *piece* of any generic ``.toml`` file."""
    del root, path
    return toml_section_digest(content, piece)


#: Built-in language-neutral piece digesters shipped by `livery.workshop`.
BUILTIN_PIECE_DIGESTERS: Mapping[str, PieceDigester] = {
    "workshop.toml": digest_workshop_toml_piece,
    "toolroom.lock": digest_toolroom_lock_piece,
    ".toml": digest_generic_toml_piece,
}


def workspace_piece_digesters(root: Path) -> dict[str, PieceDigester]:
    """Return built-in plus extension-contributed `graph.piece-digesters` for *root*."""
    out: dict[str, PieceDigester] = dict(BUILTIN_PIECE_DIGESTERS)
    if (root / "workshop.toml").is_file():
        from livery.workshop._queries import GRAPH_PIECE_DIGESTERS, answer

        try:
            extra = answer(root, GRAPH_PIECE_DIGESTERS)
        except Exception:
            extra = {}
        if isinstance(extra, Mapping):
            out.update(extra)
    return out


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
        return isinstance(path, str) and normalize_relpath(path) in self._ids

    def intern(self, path: str) -> int:
        """Return the compact integer ID for *path*, assigning one if new."""
        norm = normalize_relpath(path)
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
        return self._ids.get(normalize_relpath(path))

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


#: Compatibility alias for callers still naming `ItemReadSet`.
ItemReadSet = Footprint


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


_SENTINEL_MISSING_DIGEST = b"missing"
_SENTINEL_UNREADABLE_DIGEST = b"unreadable"


def _encode_digest_bstr(hex_or_tag: str) -> bytes | str:
    """Encode a 64-hex SHA-256 digest as raw `bstr(32)`, or a sentinel tag as `tstr`."""
    if len(hex_or_tag) == 64:
        try:
            return bytes.fromhex(hex_or_tag)
        except ValueError:
            pass
    return hex_or_tag


def _decode_digest_bstr(raw: object) -> str:
    """Decode a CBOR digest `bstr(32)` (or sentinel `tstr`/`bstr`) back into `str`."""
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, bytes):
        raise ValueError(
            f"footprint CBOR digest must be bstr or tstr, got {type(raw).__name__}"
        )
    if raw == _SENTINEL_MISSING_DIGEST:
        return "missing"
    if raw == _SENTINEL_UNREADABLE_DIGEST:
        return "unreadable"
    if len(raw) != 32:
        raise ValueError(f"footprint CBOR digest must be 32 bytes, got {len(raw)}")
    return raw.hex()


def _intern_digest(
    value: bytes | str, items: list[bytes | str], index: dict[bytes | str, int]
) -> int:
    existing = index.get(value)
    if existing is not None:
        return existing
    idx = len(items)
    items.append(value)
    index[value] = idx
    return idx


def encode_footprint_cbor(fp: Footprint) -> bytes:
    """Encode *fp* as deterministic `Footprint` v2 CBOR (`reads/<hex>.cbor`).

    Stores raw 32-byte `bstr(32)` SHA-256 digests and sorted `dists`,
    `native_tools`, and `env_keys` name lists without version strings.
    """
    from livery.strongroom import cbor

    paths = PathTable()
    digests: list[bytes | str] = []
    digest_ids: dict[bytes | str, int] = {}
    doc: dict[str, Any] = {"schema": FOOTPRINT_V2_SCHEMA}
    if fp.files:
        doc["files"] = [
            [
                paths.intern(path),
                _intern_digest(_encode_digest_bstr(digest), digests, digest_ids),
            ]
            for path, digest in sorted(fp.files.items())
        ]
    if fp.absent:
        doc["absent"] = [paths.intern(path) for path in sorted(fp.absent)]
    if fp.dirs:
        doc["dirs"] = [
            [
                paths.intern(path),
                _intern_digest(_encode_digest_bstr(digest), digests, digest_ids),
            ]
            for path, digest in sorted(fp.dirs.items())
        ]
    if fp.pieces:
        doc["pieces"] = [
            [
                paths.intern(path),
                piece,
                _intern_digest(_encode_digest_bstr(digest), digests, digest_ids),
            ]
            for (path, piece), digest in sorted(fp.pieces.items())
        ]
    if fp.dists:
        doc["dists"] = sorted(fp.dists)
    if fp.native_tools:
        doc["native_tools"] = sorted(fp.native_tools)
    if fp.env_keys:
        doc["env_keys"] = sorted(fp.env_keys)
    if fp.unrecorded:
        doc["unrecorded"] = True
    if fp.fallback_fingerprint:
        doc["fallback_fp"] = _encode_digest_bstr(fp.fallback_fingerprint)
    if fp.writes:
        doc["writes"] = [paths.intern(path) for path in sorted(fp.writes)]
    path_list = paths.to_list()
    if path_list:
        doc["paths"] = path_list
    if digests:
        doc["digests"] = digests
    return cbor.encode(doc)


def decode_footprint_cbor(raw: bytes) -> Footprint:
    """Decode `Footprint` v2 CBOR bytes produced by `encode_footprint_cbor`."""
    from livery.strongroom import cbor

    decoded = cbor.decode(raw)
    if not isinstance(decoded, dict):
        raise ValueError("footprint CBOR root must be a map")
    schema = decoded.get("schema")
    if schema != FOOTPRINT_V2_SCHEMA:
        raise ValueError(
            f"unsupported footprint CBOR schema {schema!r};"
            f" expected {FOOTPRINT_V2_SCHEMA}"
        )
    raw_paths = decoded.get("paths", ())
    raw_digests = decoded.get("digests", ())
    if not isinstance(raw_paths, (list, tuple)) or not isinstance(
        raw_digests, (list, tuple)
    ):
        raise ValueError("footprint CBOR paths/digests must be lists")
    paths = [str(p) for p in raw_paths]
    digests = [_decode_digest_bstr(d) for d in raw_digests]
    raw_files = decoded.get("files", ())
    files = (
        {paths[int(p)]: digests[int(d)] for p, d in raw_files}
        if isinstance(raw_files, list)
        else {}
    )
    raw_absent = decoded.get("absent", ())
    absent = (
        tuple(sorted(paths[int(p)] for p in raw_absent))
        if isinstance(raw_absent, list)
        else ()
    )
    raw_dirs = decoded.get("dirs", ())
    dirs = (
        {paths[int(p)]: digests[int(d)] for p, d in raw_dirs}
        if isinstance(raw_dirs, list)
        else {}
    )
    raw_pieces = decoded.get("pieces", ())
    pieces = (
        {(paths[int(p)], str(piece)): digests[int(d)] for p, piece, d in raw_pieces}
        if isinstance(raw_pieces, list)
        else {}
    )
    raw_dists = decoded.get("dists", ())
    dists = (
        dict.fromkeys(sorted(str(x) for x in raw_dists), "")
        if isinstance(raw_dists, list)
        else {}
    )
    raw_tools = decoded.get("native_tools", ())
    tools = (
        tuple(sorted(str(x) for x in raw_tools)) if isinstance(raw_tools, list) else ()
    )
    raw_env_keys = decoded.get("env_keys", ())
    env_keys = (
        tuple(sorted(str(x) for x in raw_env_keys))
        if isinstance(raw_env_keys, list)
        else ()
    )
    unrecorded = bool(decoded.get("unrecorded", False))
    raw_ff = decoded.get("fallback_fp")
    fallback_fp = _decode_digest_bstr(raw_ff) if raw_ff is not None else ""
    raw_writes = decoded.get("writes", ())
    writes = (
        tuple(sorted(paths[int(p)] for p in raw_writes))
        if isinstance(raw_writes, list)
        else ()
    )
    return Footprint(
        files=files,
        absent=absent,
        dirs=dirs,
        dists=dists,
        native_tools=tools,
        unrecorded=unrecorded,
        fallback_fingerprint=fallback_fp,
        pieces=pieces,
        writes=writes,
        env_keys=env_keys,
    )


def decode_footprint_blob(data: bytes | Mapping[str, Any]) -> Footprint:
    """Decode a CBOR `Footprint` v2 blob, v1 `to_dict()`, or compact v2 dict."""
    if isinstance(data, bytes):
        return decode_footprint_cbor(data)
    if data.get("schema") == FOOTPRINT_V2_SCHEMA and "entry" in data:
        return Footprint.from_compact_dict(data)
    return Footprint.from_dict(data)


def _is_ignored_dir_entry(name: str) -> bool:
    """Whether *name* is an ephemeral VCS, cache, build, or profile entry."""
    return (
        name in _IGNORED_ENTRIES
        or (name.startswith(".") and name.endswith("_cache"))
        or name == ".coverage"
        or name.startswith(".coverage.")
        or name.startswith("fm-profile")
    )


_TRACKED_CACHE: dict[
    Path, tuple[tuple[int, int, int], frozenset[str], frozenset[str]]
] = {}


def _git_index_stamp(root: Path) -> tuple[int, int, int] | None:
    """Cache stamp ``(ino, mtime_ns, size)`` for *root*'s git index, or ``None``."""
    dot_git = root / ".git"
    if dot_git.is_dir():
        index = dot_git / "index"
    elif dot_git.is_file():
        try:
            text = dot_git.read_text("utf-8").strip()
        except OSError:
            return None
        if not text.startswith("gitdir:"):
            return None
        raw_dir = text.partition(":")[2].strip()
        gitdir = Path(raw_dir)
        if not gitdir.is_absolute():
            gitdir = (root / gitdir).resolve()
        index = gitdir / "index"
    else:
        return None
    try:
        st = index.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _ancestor_dirs(paths: Iterable[str]) -> frozenset[str]:
    """All non-empty POSIX ancestor directory paths of *paths*."""
    dirs: set[str] = set()
    for rel in paths:
        cur = rel.rpartition("/")[0]
        while cur and cur not in dirs:
            dirs.add(cur)
            cur = cur.rpartition("/")[0]
    return frozenset(dirs)


def tracked_repo_paths(root: Path) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(tracked_files, tracked_dirs)`` for git repo *root*.

    Returns empty sets when *root* is not a git repository or ``git ls-files``
    cannot run. Cached per resolved root and git index stat stamp.
    """
    if not (root / ".git").exists():
        return frozenset(), frozenset()
    resolved = root.resolve()
    stamp = _git_index_stamp(resolved)
    if stamp is not None:
        cached = _TRACKED_CACHE.get(resolved)
        if cached is not None and cached[0] == stamp:
            return cached[1], cached[2]
    res = git.call(resolved, "ls-files", "-z", "--cached")
    if res.code != 0:
        return frozenset(), frozenset()
    tracked_files = frozenset(
        norm
        for raw in res.stdout.split("\0")
        if raw and (norm := normalize_relpath(raw))
    )
    tracked_dirs = _ancestor_dirs(tracked_files)
    if stamp is not None:
        if len(_TRACKED_CACHE) >= 64:
            _TRACKED_CACHE.clear()
        _TRACKED_CACHE[resolved] = (stamp, tracked_files, tracked_dirs)
    return tracked_files, tracked_dirs


def _gitignore_dir_names(
    root: Path, *, include_root_anchored: bool = False
) -> frozenset[str]:
    """Simple directory-name patterns declared in *root*'s ``.gitignore``."""
    gitignore = root / ".gitignore"
    if not gitignore.is_file():
        return frozenset()
    try:
        lines = gitignore.read_text("utf-8").splitlines()
    except OSError:
        return frozenset()
    names: set[str] = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", "!")) or not line.endswith("/"):
            continue
        if line.startswith("/"):
            if include_root_anchored:
                anchored = line[1:].rstrip("/")
                if (
                    anchored
                    and "/" not in anchored
                    and not any(ch in anchored for ch in "*?[")
                ):
                    names.add(anchored)
            continue
        body = line.rstrip("/")
        if "/" not in body and not any(ch in body for ch in "*?["):
            names.add(body)
        elif "/**/" in body:
            tail = body.rsplit("/**/", 1)[1]
            if tail and "/" not in tail and not any(ch in tail for ch in "*?["):
                names.add(tail)
    return frozenset(names)


def dir_listing_digest(
    root: Path,
    relative: str,
    *,
    tracked: Collection[str] | None = None,
) -> str:
    """SHA-256 of sorted direct entry names under ``root / relative``.

    Drops only untracked ephemeral/ignored entries; tracked files and
    directories containing tracked files are always retained.
    """
    norm_rel = normalize_relpath(relative)
    target = root if not norm_rel else root / norm_rel
    if not target.is_dir():
        return "missing"
    if tracked is not None:
        tracked_files = frozenset(
            norm for raw in tracked if raw and (norm := normalize_relpath(raw))
        )
        tracked_dirs = _ancestor_dirs(tracked_files)
    else:
        tracked_files, tracked_dirs = tracked_repo_paths(root)
    extra_ignored = _gitignore_dir_names(root, include_root_anchored=(not norm_rel))
    try:
        names: list[str] = []
        for entry in target.iterdir():
            name = entry.name
            entry_rel = name if not norm_rel else f"{norm_rel}/{name}"
            if (
                entry_rel in tracked_files
                or entry_rel in tracked_dirs
                or (not _is_ignored_dir_entry(name) and name not in extra_ignored)
            ):
                names.append(name)
        names.sort()
    except OSError:
        return "unreadable"
    return hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()


def inside(
    footprint: Footprint,
    reach_nodes: Collection[str],
    locate: Callable[[str], str | None],
) -> tuple[bool, tuple[str, ...]]:
    """Verify every path in *footprint* locates to a node inside *reach_nodes*.

    Returns ``(ok, violations)`` where *violations* is the sorted tuple of
    out-of-reach repository-relative paths. The repository root directory
    listing (``""``) is allowed only when the owning unit explicitly holds the
    root config node or passes it in *reach_nodes*.
    """
    checked: set[str] = set()
    checked.update(footprint.files)
    checked.update(path for path, _piece in footprint.pieces)
    checked.update(footprint.absent)
    for dir_path in footprint.dirs:
        if dir_path:
            checked.add(dir_path)
    violations: list[str] = []
    for raw_path in sorted(checked):
        norm = normalize_relpath(raw_path)
        if norm == ".vscode" or norm.startswith(".vscode/"):
            violations.append(norm)
            continue
        if not norm:
            if ".:config" not in reach_nodes:
                violations.append(".")
            continue
        owner = locate(norm)
        if owner is None or owner not in reach_nodes:
            violations.append(norm)
    return (not violations, tuple(violations))


def footprint_matches_cached(
    footprint: Footprint,
    root: Path,
    *,
    file_cache: dict[str, str],
    dir_cache: dict[str, str],
    piece_cache: dict[tuple[str, str], str] | None = None,
    digesters: Mapping[str, PieceDigester] = {},
    installed_dists: Mapping[str, str] | None = None,
    installed_dists_loader: Callable[[], Mapping[str, str]] | None = None,
    tool_versions: Mapping[str, str] | None = None,
    tool_versions_loader: Callable[[Path], Mapping[str, str]] | None = None,
    tool_lookup: Callable[[str, Mapping[str, str]], str] | None = None,
    check_missing_dists: bool = True,
    check_hermetic: bool = True,
    unrecorded_check: Callable[[Footprint], tuple[bool, str]] | None = None,
) -> tuple[bool, str]:
    """Check whether *footprint* still matches *root* on disk.

    Returns ``(True, "")`` when every recorded file, piece, absent path,
    directory listing, and (when *check_hermetic* is ``True``) distribution and
    native tool version matches; otherwise returns ``(False, first_mismatch)``.
    """
    if footprint.unrecorded:
        if unrecorded_check is not None:
            return unrecorded_check(footprint)
        return False, "unrecorded (child lost observer hook)"
    for path, expected in sorted(footprint.files.items()):
        actual = file_cache.get(path)
        if actual is None:
            actual = file_digest(root, path)
            file_cache[path] = actual
        if actual != expected:
            return False, path
    if footprint.pieces:
        p_cache = {} if piece_cache is None else piece_cache
        for (path, piece), expected in sorted(footprint.pieces.items()):
            key = (path, piece)
            actual_piece = p_cache.get(key)
            if actual_piece is None:
                actual_piece = digest_piece(root, path, piece, digesters=digesters)
                p_cache[key] = actual_piece
            if actual_piece != expected:
                return False, f"{path}#{piece}"
    for path in sorted(footprint.absent):
        if (root / path).exists():
            return False, path
    for dir_path, expected in sorted(footprint.dirs.items()):
        actual_dir = dir_cache.get(dir_path)
        if actual_dir is None:
            actual_dir = dir_listing_digest(root, dir_path)
            dir_cache[dir_path] = actual_dir
        if actual_dir != expected:
            return False, dir_path
    if not check_hermetic:
        return True, ""
    if footprint.dists and any(footprint.dists.values()):
        versions = (
            installed_dists
            if installed_dists is not None
            else (
                installed_dists_loader() if installed_dists_loader is not None else {}
            )
        )
        for dist, expected in sorted(footprint.dists.items()):
            if not expected:
                continue
            actual_ver = versions.get(dist, "")
            if not actual_ver and not check_missing_dists:
                continue
            if actual_ver != expected:
                return False, f"dist:{dist}"
    if footprint.native_tools or footprint.native_tool_versions:
        current_tools = (
            tool_versions
            if tool_versions is not None
            else (
                tool_versions_loader(root) if tool_versions_loader is not None else {}
            )
        )
        for tool in sorted(
            set(footprint.native_tools) | set(footprint.native_tool_versions)
        ):
            expected_tool = footprint.native_tool_versions.get(tool, "")
            actual_tool = (
                tool_lookup(tool, current_tools)
                if tool_lookup is not None
                else current_tools.get(tool, "")
            )
            if actual_tool != expected_tool:
                return False, f"tool:{tool}"
    return True, ""


def footprint_matches(
    footprint: Footprint,
    root: Path,
    *,
    digesters: Mapping[str, PieceDigester] = {},
    installed_dists: Mapping[str, str] | None = None,
    tool_versions: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Uncached convenience wrapper around `footprint_matches_cached`."""
    return footprint_matches_cached(
        footprint,
        root,
        file_cache={},
        dir_cache={},
        digesters=digesters,
        installed_dists=installed_dists,
        tool_versions=tool_versions,
    )
