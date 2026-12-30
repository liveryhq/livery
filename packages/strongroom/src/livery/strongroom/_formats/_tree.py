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


def _validate_non_conflict_fields(
    *,
    kind: int,
    size: int,
    digest: bytes | None,
    target: str | None,
    major: int,
    minor: int,
    aliases: dict[str, bytes],
    prefix: str,
) -> None:
    if kind in SIZED_KINDS:
        _check_uint(size, f"{prefix}.size")
        _check_digest(digest, f"{prefix}.digest")
        if target is not None:
            raise FormatError(
                f"sized {prefix} cannot carry target", code="invalid_format"
            )
        for key, val in aliases.items():
            if type(key) is not str or not key:
                raise FormatError(
                    f"{prefix}.aliases keys must be non-empty strings",
                    code="invalid_key",
                )
            if type(val) is not bytes:
                raise FormatError(
                    f"{prefix}.aliases values must be bytes", code="invalid_format"
                )
    elif kind == KIND_SYMLINK:
        if target is None or type(target) is not str:
            raise FormatError(
                f"symlink {prefix} requires a string target", code="invalid_format"
            )
        check_symlink_target(target)
        if digest is not None or aliases:
            raise FormatError(
                f"symlink {prefix} cannot carry digest or aliases",
                code="invalid_format",
            )
    elif kind in DEVICE_KINDS:
        _check_uint(major, f"{prefix}.major")
        _check_uint(minor, f"{prefix}.minor")
        if digest is not None or target is not None or aliases:
            raise FormatError(
                f"device {prefix} cannot carry digest, target, or aliases",
                code="invalid_format",
            )
    elif kind in MARKER_KINDS:
        if digest is not None or target is not None or aliases:
            raise FormatError(
                f"marker {prefix} cannot carry digest, target, or aliases",
                code="invalid_format",
            )
    else:
        raise FormatError(f"unknown tree entry kind {kind!r}", code="unknown_kind")


def _parse_non_conflict_args(
    kind: int, args: list[cbor.Value], prefix: str
) -> tuple[int, bytes | None, str | None, int, int, dict[str, bytes]]:
    if kind in SIZED_KINDS:
        if len(args) not in (2, 3):
            raise FormatError(
                f"sized {prefix} has wrong number of fields", code="wrong_arity"
            )
        size = _check_uint(args[0], f"{prefix}.size")
        digest = _check_digest(args[1], f"{prefix}.digest")
        aliases: dict[str, bytes] = {}
        if len(args) == 3:
            raw_aliases = args[2]
            if type(raw_aliases) is not dict or not raw_aliases:
                raise FormatError(
                    f"{prefix}.aliases must be a non-empty CBOR map",
                    code="empty_collection",
                )
            for key, val in raw_aliases.items():
                if type(key) is not str or not key or type(val) is not bytes:
                    raise FormatError(
                        f"{prefix}.aliases entries must be (non-empty str -> bytes)",
                        code="invalid_format",
                    )
                aliases[key] = val
        return (size, digest, None, 0, 0, aliases)
    if kind == KIND_SYMLINK:
        if len(args) != 1 or type(args[0]) is not str:
            raise FormatError(
                f"symlink {prefix} must carry a single string target",
                code="wrong_arity",
            )
        return (0, None, args[0], 0, 0, {})
    if kind in DEVICE_KINDS:
        if len(args) != 2:
            raise FormatError(
                f"device {prefix} must carry major and minor integers",
                code="wrong_arity",
            )
        return (
            0,
            None,
            None,
            _check_uint(args[0], f"{prefix}.major"),
            _check_uint(args[1], f"{prefix}.minor"),
            {},
        )
    if kind in MARKER_KINDS:
        if args:
            raise FormatError(
                f"marker {prefix} must not carry extra fields", code="wrong_arity"
            )
        return (0, None, None, 0, 0, {})
    raise FormatError(f"unknown tree entry kind {kind!r}", code="unknown_kind")


def _encode_non_conflict_tail(
    *,
    kind: int,
    size: int,
    digest: bytes | None,
    target: str | None,
    major: int,
    minor: int,
    aliases: dict[str, bytes],
) -> list[cbor.Value]:
    if kind in SIZED_KINDS:
        assert digest is not None
        row: list[cbor.Value] = [kind, size, digest]
        if aliases:
            row.append(dict(aliases))
        return row
    if kind == KIND_SYMLINK:
        assert target is not None
        return [kind, target]
    if kind in DEVICE_KINDS:
        return [kind, major, minor]
    return [kind]


@dataclass(frozen=True)
class ConflictTerm:
    """Nameless non-conflict tree entry payload used in algebraic `KIND_CONFLICT`."""

    kind: int
    size: int = 0
    digest: bytes | None = None
    target: str | None = None
    major: int = 0
    minor: int = 0
    aliases: dict[str, bytes] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.kind) is not int:
            raise FormatError("term.kind must be an integer", code="invalid_format")
        if self.kind == KIND_CONFLICT:
            raise FormatError(
                "conflict term cannot have KIND_CONFLICT", code="invalid_format"
            )
        _validate_non_conflict_fields(
            kind=self.kind,
            size=self.size,
            digest=self.digest,
            target=self.target,
            major=self.major,
            minor=self.minor,
            aliases=self.aliases,
            prefix="term",
        )

    def to_cbor_list(self) -> list[cbor.Value]:
        """Encode the term as a nameless CBOR array matching `to_prolly_value()`."""
        return _encode_non_conflict_tail(
            kind=self.kind,
            size=self.size,
            digest=self.digest,
            target=self.target,
            major=self.major,
            minor=self.minor,
            aliases=self.aliases,
        )

    @classmethod
    def from_cbor_list(cls, raw: cbor.Value) -> ConflictTerm:
        """Decode and validate a nameless non-conflict CBOR array."""
        if type(raw) is not list or not raw:
            raise FormatError(
                "conflict term must be a non-empty CBOR array", code="wrong_arity"
            )
        kind = raw[0]
        if type(kind) is not int:
            raise FormatError("term.kind must be an integer", code="invalid_format")
        if kind == KIND_CONFLICT:
            raise FormatError(
                "conflict term cannot have KIND_CONFLICT", code="invalid_format"
            )
        size, digest, target, major, minor, aliases = _parse_non_conflict_args(
            kind, raw[1:], "term"
        )
        return cls(
            kind=kind,
            size=size,
            digest=digest,
            target=target,
            major=major,
            minor=minor,
            aliases=aliases,
        )

    def canonical_key(self) -> bytes:
        """Return deterministic CBOR bytes for sorting and multiset cancellation."""
        return cbor.encode(self.to_cbor_list())

    def to_tree_entry(self, name: str) -> TreeEntry:
        """Materialise this term as a named `TreeEntry`."""
        return TreeEntry(
            kind=self.kind,
            name=name,
            size=self.size,
            digest=self.digest,
            target=self.target,
            major=self.major,
            minor=self.minor,
            aliases=dict(self.aliases),
        )

    @classmethod
    def from_tree_entry(cls, entry: TreeEntry) -> ConflictTerm:
        """Extract a nameless `ConflictTerm` from a non-conflict `TreeEntry`."""
        if entry.kind == KIND_CONFLICT:
            raise FormatError(
                "cannot convert KIND_CONFLICT entry to ConflictTerm",
                code="invalid_format",
            )
        return cls(
            kind=entry.kind,
            size=entry.size,
            digest=entry.digest,
            target=entry.target,
            major=entry.major,
            minor=entry.minor,
            aliases=dict(entry.aliases),
        )


def simplify_conflict_terms(
    removes: Sequence[ConflictTerm],
    adds: Sequence[ConflictTerm],
) -> ConflictTerm | tuple[tuple[ConflictTerm, ...], tuple[ConflictTerm, ...]] | None:
    """Cancel matching conflict terms 1-for-1 and return the canonical result.

    Returns `None` when no positive terms remain (deleted or pure removal), a
    single `ConflictTerm` when the conflict simplifies to one resolved entry, or
    `(rem, add)` sorted by `canonical_key()` with disjoint term multisets.
    """
    rem_counts: dict[bytes, int] = {}
    add_counts: dict[bytes, int] = {}
    by_key: dict[bytes, ConflictTerm] = {}
    for term in removes:
        key = term.canonical_key()
        by_key[key] = term
        rem_counts[key] = rem_counts.get(key, 0) + 1
    for term in adds:
        key = term.canonical_key()
        by_key[key] = term
        add_counts[key] = add_counts.get(key, 0) + 1
    rem_out: list[ConflictTerm] = []
    add_out: list[ConflictTerm] = []
    for key in sorted(by_key):
        net = add_counts.get(key, 0) - rem_counts.get(key, 0)
        if net > 0:
            add_out.extend([by_key[key]] * net)
        elif net < 0:
            rem_out.extend([by_key[key]] * (-net))
    if not add_out:
        return None
    if not rem_out and len(add_out) == 1:
        return add_out[0]
    return (tuple(rem_out), tuple(add_out))


def validate_conflict_terms(
    removes: tuple[ConflictTerm, ...],
    adds: tuple[ConflictTerm, ...],
    *,
    prefix: str = "entry",
) -> None:
    """Validate canonical `KIND_CONFLICT` term lists (sorted, disjoint, arity)."""
    if len(adds) < 1:
        raise FormatError(
            f"{prefix} requires at least one add term",
            code="wrong_arity",
        )
    if len(removes) + len(adds) < 2:
        raise FormatError(
            f"{prefix} requires at least two total terms",
            code="wrong_arity",
        )
    rem_keys: list[bytes] = []
    for term in removes:
        if not isinstance(term, ConflictTerm):
            raise FormatError(
                f"{prefix}.removes items must be ConflictTerm",
                code="invalid_format",
            )
        rem_keys.append(term.canonical_key())
    add_keys: list[bytes] = []
    for term in adds:
        if not isinstance(term, ConflictTerm):
            raise FormatError(
                f"{prefix}.adds items must be ConflictTerm",
                code="invalid_format",
            )
        add_keys.append(term.canonical_key())
    if rem_keys != sorted(rem_keys) or add_keys != sorted(add_keys):
        raise FormatError(
            f"{prefix} conflict terms must be sorted by canonical CBOR encoding",
            code="unsorted_entries",
        )
    if set(rem_keys) & set(add_keys):
        raise FormatError(
            f"{prefix} removes and adds must be disjoint",
            code="invalid_format",
        )


@dataclass(frozen=True)
class TreeEntry:
    """One entry inside an `SRT1` tree or `SRP1` schema 1 directory leaf."""

    kind: int
    name: str
    size: int = 0
    digest: bytes | None = None
    target: str | None = None
    removes: tuple[ConflictTerm, ...] = ()
    adds: tuple[ConflictTerm, ...] = ()
    major: int = 0
    minor: int = 0
    aliases: dict[str, bytes] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.kind) is not int:
            raise FormatError("entry.kind must be an integer", code="invalid_format")
        validate_name(self.name, profile="permissive")
        if self.kind == KIND_CONFLICT:
            validate_conflict_terms(self.removes, self.adds, prefix="entry")
            if self.digest is not None or self.target is not None or self.aliases:
                raise FormatError(
                    "conflict entry cannot carry digest, target, or aliases",
                    code="invalid_format",
                )
            return
        if self.removes or self.adds:
            raise FormatError(
                "non-conflict entry cannot carry removes or adds",
                code="invalid_format",
            )
        _validate_non_conflict_fields(
            kind=self.kind,
            size=self.size,
            digest=self.digest,
            target=self.target,
            major=self.major,
            minor=self.minor,
            aliases=self.aliases,
            prefix="entry",
        )

    def to_cbor_list(self) -> list[cbor.Value]:
        """Encode the entry as a CBOR array."""
        if self.kind == KIND_CONFLICT:
            return [
                self.kind,
                self.name,
                [term.to_cbor_list() for term in self.removes],
                [term.to_cbor_list() for term in self.adds],
            ]
        tail = _encode_non_conflict_tail(
            kind=self.kind,
            size=self.size,
            digest=self.digest,
            target=self.target,
            major=self.major,
            minor=self.minor,
            aliases=self.aliases,
        )
        return [tail[0], self.name, *tail[1:]]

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
        if kind == KIND_CONFLICT:
            if len(raw) != 4 or type(raw[2]) is not list or type(raw[3]) is not list:
                raise FormatError(
                    "conflict entry must be [6, name, [removes...], [adds...]]",
                    code="wrong_arity",
                )
            removes = tuple(ConflictTerm.from_cbor_list(item) for item in raw[2])
            adds = tuple(ConflictTerm.from_cbor_list(item) for item in raw[3])
            return cls(kind=kind, name=name, removes=removes, adds=adds)
        size, digest, target, major, minor, aliases = _parse_non_conflict_args(
            kind, raw[2:], "entry"
        )
        return cls(
            kind=kind,
            name=name,
            size=size,
            digest=digest,
            target=target,
            major=major,
            minor=minor,
            aliases=aliases,
        )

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
