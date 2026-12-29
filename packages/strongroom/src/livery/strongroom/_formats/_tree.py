"""Flat directory tree codec (`SRT1`) for strongroom (`layout = 1`)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from livery.strongroom import cbor
from livery.strongroom._errors import FormatError
from livery.strongroom._formats._check import check_digest as _check_digest
from livery.strongroom._formats._check import check_uint as _check_uint
from livery.strongroom._formats._escape import Profile, validate_name

MAGIC_TREE: Final = b"SRT1"
MAX_FLAT_TREE_ENTRIES: Final = 256
MAX_FLAT_TREE_BYTES: Final = 16384

KIND_BLOB: Final = 0
KIND_EXECUTABLE: Final = 1
KIND_TREE: Final = 2
KIND_SYMLINK: Final = 3
KIND_VERSION: Final = 4
KIND_LARGE_DIR: Final = 5
KIND_CONFLICT: Final = 6
KIND_BLOCK_DEV: Final = 16
KIND_CHAR_DEV: Final = 17
KIND_FIFO: Final = 18
KIND_SOCKET: Final = 19
KIND_WHITEOUT: Final = 20

SIZED_KINDS: Final[frozenset[int]] = frozenset(
    {KIND_BLOB, KIND_EXECUTABLE, KIND_TREE, KIND_VERSION, KIND_LARGE_DIR}
)
DEVICE_KINDS: Final[frozenset[int]] = frozenset({KIND_BLOCK_DEV, KIND_CHAR_DEV})
MARKER_KINDS: Final[frozenset[int]] = frozenset({KIND_FIFO, KIND_SOCKET, KIND_WHITEOUT})


def check_symlink_target(target: str) -> str:
    """Validate a relative NFC symlink target with no NUL bytes."""
    import unicodedata

    if not target:
        raise FormatError("symlink target is empty", code="invalid_path")
    if "\x00" in target:
        raise FormatError("symlink target contains NUL", code="forbidden_char")
    if target.startswith("/"):
        raise FormatError(f"symlink target {target!r} is absolute", code="invalid_path")
    if unicodedata.normalize("NFC", target) != target:
        raise FormatError(
            f"symlink target {target!r} is not in Unicode NFC", code="not_nfc"
        )
    return target


@dataclass(frozen=True)
class TreeEntry:
    """One entry inside an `SRT1` tree or `SRP1` schema 1 directory leaf."""

    kind: int
    name: str
    size: int = 0
    digest: bytes | None = None
    target: str | None = None
    candidates: tuple[bytes, ...] = ()
    major: int = 0
    minor: int = 0
    aliases: dict[str, bytes] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.kind) is not int:
            raise FormatError("entry.kind must be an integer", code="invalid_format")
        validate_name(self.name, profile="permissive")
        if self.kind in SIZED_KINDS:
            _check_uint(self.size, "entry.size")
            _check_digest(self.digest, "entry.digest")
            if self.target is not None or self.candidates:
                raise FormatError(
                    "sized entry cannot carry target or candidates",
                    code="invalid_format",
                )
            for key, val in self.aliases.items():
                if type(key) is not str or not key:
                    raise FormatError(
                        "entry.aliases keys must be non-empty strings",
                        code="invalid_key",
                    )
                if type(val) is not bytes:
                    raise FormatError(
                        "entry.aliases values must be bytes", code="invalid_format"
                    )
        elif self.kind == KIND_SYMLINK:
            if self.target is None or type(self.target) is not str:
                raise FormatError(
                    "symlink entry requires a string target", code="invalid_format"
                )
            check_symlink_target(self.target)
            if self.digest is not None or self.candidates or self.aliases:
                raise FormatError(
                    "symlink entry cannot carry digest, candidates, or aliases",
                    code="invalid_format",
                )
        elif self.kind == KIND_CONFLICT:
            if len(self.candidates) < 2:
                raise FormatError(
                    "conflict entry requires at least two candidates",
                    code="wrong_arity",
                )
            for cand in self.candidates:
                _check_digest(cand, "entry.candidates[]")
            if list(self.candidates) != sorted(set(self.candidates)):
                raise FormatError(
                    "conflict candidates must be strictly sorted and unique",
                    code="unsorted_entries",
                )
            if self.digest is not None or self.target is not None or self.aliases:
                raise FormatError(
                    "conflict entry cannot carry digest, target, or aliases",
                    code="invalid_format",
                )
        elif self.kind in DEVICE_KINDS:
            _check_uint(self.major, "entry.major")
            _check_uint(self.minor, "entry.minor")
            if (
                self.digest is not None
                or self.target is not None
                or self.candidates
                or self.aliases
            ):
                raise FormatError(
                    "device entry cannot carry digest, target, candidates, or aliases",
                    code="invalid_format",
                )
        elif self.kind in MARKER_KINDS:
            if (
                self.digest is not None
                or self.target is not None
                or self.candidates
                or self.aliases
            ):
                raise FormatError(
                    "marker entry cannot carry digest, target, candidates, or aliases",
                    code="invalid_format",
                )
        else:
            raise FormatError(
                f"unknown tree entry kind {self.kind!r}", code="unknown_kind"
            )

    def to_cbor_list(self) -> list[cbor.Value]:
        """Encode the entry as a CBOR array."""
        if self.kind in SIZED_KINDS:
            assert self.digest is not None
            row: list[cbor.Value] = [self.kind, self.name, self.size, self.digest]
            if self.aliases:
                row.append(dict(self.aliases))
            return row
        if self.kind == KIND_SYMLINK:
            assert self.target is not None
            return [self.kind, self.name, self.target]
        if self.kind == KIND_CONFLICT:
            return [self.kind, self.name, list(self.candidates)]
        if self.kind in DEVICE_KINDS:
            return [self.kind, self.name, self.major, self.minor]
        return [self.kind, self.name]

    def to_prolly_value(self) -> list[cbor.Value]:
        """Encode the entry tail (without `name`) for `SRP1` schema 1."""
        full = self.to_cbor_list()
        return [full[0], *full[2:]]

    @classmethod
    def from_cbor_list(
        cls, raw: cbor.Value, *, profile: Profile = "permissive"
    ) -> TreeEntry:
        """Decode and validate an entry array."""
        if type(raw) is not list or len(raw) < 2:
            raise FormatError(
                "tree entry must be an array of at least 2 elements", code="wrong_arity"
            )
        kind = raw[0]
        name = raw[1]
        if type(kind) is not int or type(name) is not str:
            raise FormatError(
                "tree entry kind must be int and name must be str",
                code="invalid_format",
            )
        validate_name(name, profile=profile)
        if kind in SIZED_KINDS:
            if len(raw) not in (4, 5):
                raise FormatError(
                    "sized tree entry must have 4 or 5 elements", code="wrong_arity"
                )
            size = _check_uint(raw[2], "entry.size")
            digest = _check_digest(raw[3], "entry.digest")
            aliases: dict[str, bytes] = {}
            if len(raw) == 5:
                raw_aliases = raw[4]
                if type(raw_aliases) is not dict or not raw_aliases:
                    raise FormatError(
                        "entry.aliases must be a non-empty CBOR map",
                        code="empty_collection",
                    )
                for key, val in raw_aliases.items():
                    if type(key) is not str or not key or type(val) is not bytes:
                        raise FormatError(
                            "entry.aliases entries must be (non-empty str -> bytes)",
                            code="invalid_format",
                        )
                    aliases[key] = val
            return cls(kind=kind, name=name, size=size, digest=digest, aliases=aliases)
        if kind == KIND_SYMLINK:
            if len(raw) != 3 or type(raw[2]) is not str:
                raise FormatError(
                    "symlink entry must be [3, name, target]", code="wrong_arity"
                )
            return cls(kind=kind, name=name, target=raw[2])
        if kind == KIND_CONFLICT:
            if len(raw) != 3 or type(raw[2]) is not list:
                raise FormatError(
                    "conflict entry must be [6, name, [digests...]]",
                    code="wrong_arity",
                )
            candidates: list[bytes] = []
            for item in raw[2]:
                candidates.append(_check_digest(item, "entry.candidates[]"))
            return cls(kind=kind, name=name, candidates=tuple(candidates))
        if kind in DEVICE_KINDS:
            if len(raw) != 4:
                raise FormatError(
                    "device entry must be [kind, name, major, minor]",
                    code="wrong_arity",
                )
            return cls(
                kind=kind,
                name=name,
                major=_check_uint(raw[2], "entry.major"),
                minor=_check_uint(raw[3], "entry.minor"),
            )
        if kind in MARKER_KINDS:
            if len(raw) != 2:
                raise FormatError(
                    "marker entry must be [kind, name]", code="wrong_arity"
                )
            return cls(kind=kind, name=name)
        raise FormatError(f"unknown tree entry kind {kind!r}", code="unknown_kind")

    @classmethod
    def from_prolly_entry(
        cls, key: bytes, value: cbor.Value, *, profile: Profile = "permissive"
    ) -> TreeEntry:
        """Decode an entry from an `SRP1` schema 1 `(name_utf8, tail)` pair."""
        try:
            name = key.decode("utf-8")
        except UnicodeDecodeError as error:
            raise FormatError(
                f"directory prolly key is not UTF-8: {error}", code="invalid_utf8"
            ) from None
        if type(value) is not list or not value:
            raise FormatError(
                "directory prolly value must be a non-empty array",
                code="invalid_format",
            )
        return cls.from_cbor_list([value[0], name, *value[1:]], profile=profile)


@dataclass(frozen=True)
class Tree:
    """A flat sorted directory tree (`SRT1`)."""

    entries: tuple[TreeEntry, ...]

    def __post_init__(self) -> None:
        if len(self.entries) > MAX_FLAT_TREE_ENTRIES:
            raise FormatError(
                f"flat tree has {len(self.entries)} entries"
                f" (max {MAX_FLAT_TREE_ENTRIES})",
                code="size_mismatch",
            )
        prev_key: bytes | None = None
        for entry in self.entries:
            key = entry.name.encode("utf-8")
            if prev_key is not None and key <= prev_key:
                raise FormatError(
                    "tree entries must be strictly sorted by UTF-8 name bytes",
                    code="unsorted_entries",
                )
            prev_key = key

    @classmethod
    def of(cls, entries: Sequence[TreeEntry]) -> Tree:
        """Build a `Tree` with entries sorted by UTF-8 name bytes."""
        ordered = tuple(sorted(entries, key=lambda entry: entry.name.encode("utf-8")))
        return cls(entries=ordered)

    @property
    def entry_count(self) -> int:
        return len(self.entries)

    @property
    def byte_total(self) -> int:
        return sum(entry.size for entry in self.entries if entry.kind in SIZED_KINDS)

    def encode(self) -> bytes:
        """Encode as deterministic `SRT1` CBOR bytes, enforcing the flat byte cap."""
        data = cbor.encode(
            [
                MAGIC_TREE,
                self.entry_count,
                self.byte_total,
                [entry.to_cbor_list() for entry in self.entries],
            ]
        )
        if len(data) > MAX_FLAT_TREE_BYTES:
            raise FormatError(
                f"flat tree encodes to {len(data)} bytes (max {MAX_FLAT_TREE_BYTES})",
                code="size_mismatch",
            )
        return data

    @classmethod
    def decode(cls, data: bytes, *, profile: Profile = "permissive") -> Tree:
        """Decode and validate an `SRT1` flat tree."""
        if len(data) > MAX_FLAT_TREE_BYTES:
            raise FormatError(
                f"flat tree exceeds {MAX_FLAT_TREE_BYTES} bytes ({len(data)})",
                code="size_mismatch",
            )
        try:
            raw = cbor.decode(data)
        except cbor.CodecError as error:
            raise FormatError(
                f"tree CBOR is invalid: {error}", code="invalid_cbor"
            ) from None
        if type(raw) is not list or len(raw) != 4:
            raise FormatError("tree must be a 4-element CBOR array", code="wrong_arity")
        if raw[0] != MAGIC_TREE:
            raise FormatError("tree magic tag must be b'SRT1'", code="bad_magic")
        entry_count = _check_uint(raw[1], "tree.entry_count")
        byte_total = _check_uint(raw[2], "tree.byte_total")
        entries_raw = raw[3]
        if type(entries_raw) is not list:
            raise FormatError("tree.entries must be an array", code="invalid_format")
        if entry_count != len(entries_raw):
            raise FormatError(
                f"tree.entry_count {entry_count} != entries length {len(entries_raw)}",
                code="size_mismatch",
            )
        entries = tuple(
            TreeEntry.from_cbor_list(item, profile=profile) for item in entries_raw
        )
        tree = cls(entries=entries)
        if byte_total != tree.byte_total:
            raise FormatError(
                f"tree.byte_total {byte_total} != size sum {tree.byte_total}",
                code="size_mismatch",
            )
        return tree
