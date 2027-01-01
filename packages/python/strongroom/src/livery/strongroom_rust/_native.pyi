"""Type stubs for the compiled module ``livery.strongroom_rust._native``."""

from __future__ import annotations

import builtins
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from types import TracebackType
from typing import ClassVar, Final, Literal, Self, final

from typing_extensions import disjoint_base

from livery.strongroom_rust._protocols import Tier, WalkFilter
from livery.strongroom_rust._types import (
    Algorithm,
    BinaryReader,
    CborValue,
    ConflictChoice,
    DiffKind,
    DigestLike,
    DigestMap,
    DirKind,
    DiskEntryKind,
    DurabilityMode,
    EntryKind,
    EvictScope,
    FillPolicy,
    FilterDecision,
    HistoryMode,
    HttpMethod,
    MapKind,
    MergeMode,
    MutationMode,
    ObjectLocation,
    ObjectState,
    PathLike,
    Profile,
    ReadableBuffer,
    RefExpect,
    Source,
    SubjectKind,
    UnescapeMode,
    WritableBuffer,
)

__all__ = [
    "DEFAULT_CHUNK_THRESHOLD",
    "DIGEST_SIZE",
    "MAGIC_ANNOTATION",
    "MAGIC_PROLLY",
    "MAGIC_TREE",
    "MAGIC_VERSION",
    "MANIFEST_NAME",
    "MAX_FLAT_TREE_BYTES",
    "MAX_FLAT_TREE_ENTRIES",
    "STORE_ID_SIZE",
    "VIEW_MARKER_NAME",
    "Annotation",
    "AnnotationRule",
    "BackingSlice",
    "CollectedTree",
    "CompactReport",
    "ConflictTerm",
    "DiffEntry",
    "Digest",
    "FetchedResponse",
    "FolderSource",
    "GlobWalkFilter",
    "Grant",
    "HttpSource",
    "HttpTier",
    "ImportReport",
    "LocalTier",
    "Manifest",
    "Map",
    "MapMutation",
    "MemoryTier",
    "MergeResult",
    "Namespace",
    "NamespaceConfig",
    "NamespaceOp",
    "ObjectMeta",
    "ObjectReader",
    "ObjectStat",
    "OriginHint",
    "Quarantine",
    "QuarantinedPath",
    "RefCandidate",
    "RefEntry",
    "ScrubReport",
    "SourceLimits",
    "StoragePolicy",
    "Store",
    "Subject",
    "SweepReport",
    "TierCapabilities",
    "TierListing",
    "TierReadRequest",
    "TierWrite",
    "Tombstone",
    "Tree",
    "TreeDiffEntry",
    "TreeEntry",
    "Version",
    "View",
    "ViewConflict",
    "ViewMarker",
    "ViewRecord",
    "ViewSettings",
    "ViewStats",
    "ViewStatus",
    "WriteBatch",
    "_NativeTier",
    "_format_error_codes",
    "digest_of",
    "digest_stream",
    "escape_siblings",
    "fetch_url",
    "resolve_annotation_claims",
    "unescape_name",
    "validate_tier_key",
]

DEFAULT_CHUNK_THRESHOLD: Final[int]
"""The recommended `chunk_threshold`: files from 4 MiB are split into chunks."""

DIGEST_SIZE: Final[int]
"""The size of a digest in bytes."""

MANIFEST_NAME: Final[str]
"""The name of the file in the root of a store that describes the store."""

MAX_FLAT_TREE_BYTES: Final[int]
"""The largest encoded size of a `Tree`."""

MAX_FLAT_TREE_ENTRIES: Final[int]
"""The most entries that a `Tree` may have. A larger directory is stored as a map."""

STORE_ID_SIZE: Final[int]
"""The size of a store id in bytes."""

VIEW_MARKER_NAME: Final[str]
"""The name of the file in the root of a view that identifies the view."""

MAGIC_ANNOTATION: Final[bytes]
"""The tag at the start of an encoded `Annotation`."""

MAGIC_PROLLY: Final[bytes]
"""The tag at the start of an encoded map node."""

MAGIC_TREE: Final[bytes]
"""The tag at the start of an encoded `Tree`."""

MAGIC_VERSION: Final[bytes]
"""The tag at the start of an encoded `Version`."""

@final
class Digest:
    """The name of an object: a hash function and the 32 bytes of the hash."""

    def __new__(cls, data: bytes, algorithm: Algorithm = "sha256") -> Self:
        """Create a digest from its 32 bytes."""

    @staticmethod
    def parse(text: str) -> Digest:
        """Read a digest from text such as `sha256:` and 64 lowercase hex digits."""

    @staticmethod
    def from_hex(hex: str, algorithm: Algorithm = "sha256") -> Digest:
        """Create a digest from its 64 lowercase hex digits."""

    @property
    def algorithm(self) -> Algorithm:
        """The hash function."""

    def hex(self) -> str:
        """Return the hash as 64 lowercase hex digits."""

    def path_parts(self) -> tuple[str, str, str]:
        """Return the three parts of the path of a loose object under `objects`."""

    def __bytes__(self) -> bytes:
        """Return the 32 bytes."""

    def __str__(self) -> str:
        """Return the text that `parse` reads."""

    def __lt__(self, other: Digest, /) -> bool:
        """Return whether the digest is less: hash function first, then bytes."""

    def __le__(self, other: Digest, /) -> bool:
        """Return whether the digest is less or equal."""

    def __gt__(self, other: Digest, /) -> bool:
        """Return whether the digest is greater."""

    def __ge__(self, other: Digest, /) -> bool:
        """Return whether the digest is greater or equal."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class NamespaceConfig:
    """The rules for the refs of one namespace."""

    def __new__(
        cls,
        *,
        mutation: MutationMode = "monotone",
        merge: MergeMode = "conflict",
        history: HistoryMode = "full",
        history_window: int | None = None,
        durability: DurabilityMode = "full",
        profile: Profile = "portable",
        required_annotations: Sequence[str] = ...,
    ) -> Self:
        """Create the rules, and refuse a combination that makes no sense."""

    @property
    def mutation(self) -> MutationMode:
        """How refs may change."""

    @property
    def merge(self) -> MergeMode:
        """What happens when two writers change the same ref."""

    @property
    def history(self) -> HistoryMode:
        """How much history the namespace keeps."""

    @property
    def history_window(self) -> int | None:
        """How many versions to keep when `history` is `"window"`."""

    @property
    def durability(self) -> DurabilityMode:
        """How far a write goes before it counts as done."""

    @property
    def profile(self) -> Profile:
        """Which file names the trees of the namespace may have."""

    @property
    def required_annotations(self) -> list[str]:
        """The claims that every file must have before a ref may point to it."""

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes) -> NamespaceConfig:
        """Read the value from its encoded bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class StoragePolicy:
    """How a store packs, compresses and splits objects."""

    def __new__(
        cls,
        *,
        pack_threshold: int | None = None,
        pack_target: int | None = None,
        min_savings_pct: int | None = None,
        zstd_level: int | None = None,
        default_namespace: NamespaceConfig | None = None,
        chunk_threshold: int | None = None,
    ) -> Self:
        """Create a policy. An argument that is `None` takes its default."""

    @property
    def pack_threshold(self) -> int:
        """The largest object that is stored in a pack, in bytes.

        Larger ones get their own file.
        """

    @property
    def pack_target(self) -> int:
        """The size in bytes at which a pack is full and the next one starts."""

    @property
    def min_savings_pct(self) -> int:
        """The least percentage that compression must save.

        Objects that save less are not compressed.
        """

    @property
    def zstd_level(self) -> int:
        """The level of the compression, from 1 to 22."""

    @property
    def default_namespace(self) -> NamespaceConfig:
        """The rules for a namespace that has none of its own."""

    @property
    def chunk_threshold(self) -> int | None:
        """The size in bytes from which files are split into chunks.

        `None` splits no files. `DEFAULT_CHUNK_THRESHOLD` is the recommended size.
        """

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes) -> StoragePolicy:
        """Read the value from its encoded bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class Namespace:
    """A namespace: a name and the rules for its refs."""

    def __new__(cls, name: str, config: NamespaceConfig | None = None) -> Self:
        """Create a namespace, with the default rules when *config* is absent."""

    @property
    def name(self) -> str:
        """The name."""

    @property
    def config(self) -> NamespaceConfig:
        """The rules."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class Manifest:
    """The description of a store, as its `strongroom.cbor` file has it."""

    @property
    def algorithm(self) -> Algorithm:
        """The hash function of the store."""

    @property
    def layout(self) -> int:
        """The version of the directory layout."""

    @property
    def store_id(self) -> bytes:
        """The 16 random bytes that identify the store."""

    @property
    def profile(self) -> Profile | None:
        """The profile in the file, or `None` when the file has none."""

    @property
    def effective_profile(self) -> Profile:
        """The profile that applies, which is `"portable"` when the file has none."""

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes) -> Manifest:
        """Read the value from its encoded bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class ConflictTerm:
    """One side of a conflict: a tree entry without a name."""

    def __new__(
        cls,
        kind: EntryKind,
        *,
        size: int = 0,
        digest: DigestLike | None = None,
        target: str | None = None,
        major: int = 0,
        minor: int = 0,
        aliases: dict[str, bytes] = ...,
    ) -> Self:
        """Create a term with the fields that *kind* needs."""

    @staticmethod
    def sized(kind: EntryKind, size: int, digest: DigestLike) -> ConflictTerm:
        """Create a term for a kind that has a size and a digest."""

    @staticmethod
    def symlink(target: str) -> ConflictTerm:
        """Create a term for a symbolic link."""

    @staticmethod
    def from_tree_entry(entry: TreeEntry) -> ConflictTerm:
        """Create a term from an entry that is no conflict."""

    def to_tree_entry(self, name: str) -> TreeEntry:
        """Return the term as an entry with *name*."""

    @property
    def kind(self) -> EntryKind:
        """What the term is."""

    @property
    def size(self) -> int:
        """The size in bytes. 0 for a kind without a size."""

    @property
    def digest(self) -> bytes | None:
        """The 32-byte digest, or `None` for a kind without one."""

    @property
    def target(self) -> str | None:
        """The target of a symbolic link, or `None`."""

    @property
    def major(self) -> int:
        """The major number of a device."""

    @property
    def minor(self) -> int:
        """The minor number of a device."""

    @property
    def aliases(self) -> dict[str, bytes]:
        """More digests of the same contents, by hash function."""

    def canonical_key(self) -> bytes:
        """Return the encoded bytes that sort terms and tell whether two are equal."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class TreeEntry:
    """One name in a directory, and what it stands for."""

    def __new__(
        cls,
        kind: EntryKind,
        name: str,
        *,
        size: int = 0,
        digest: DigestLike | None = None,
        target: str | None = None,
        major: int = 0,
        minor: int = 0,
        aliases: dict[str, bytes] = ...,
    ) -> Self:
        """Create an entry with the fields that *kind* needs.

        `conflict` makes conflicts.
        """

    @staticmethod
    def sized(kind: EntryKind, name: str, size: int, digest: DigestLike) -> TreeEntry:
        """Create an entry for a kind that has a size and a digest."""

    @staticmethod
    def blob(name: str, size: int, digest: DigestLike) -> TreeEntry:
        """Create an entry for a file."""

    @staticmethod
    def executable(name: str, size: int, digest: DigestLike) -> TreeEntry:
        """Create an entry for an executable file."""

    @staticmethod
    def chunked_blob(name: str, size: int, digest: DigestLike) -> TreeEntry:
        """Create an entry for a file that is stored in chunks.

        *digest* names its recipe.
        """

    @staticmethod
    def chunked_executable(name: str, size: int, digest: DigestLike) -> TreeEntry:
        """Create an entry for an executable file that is stored in chunks."""

    @staticmethod
    def symlink(name: str, target: str) -> TreeEntry:
        """Create an entry for a symbolic link with a relative *target*."""

    @staticmethod
    def device(kind: EntryKind, name: str, major: int, minor: int) -> TreeEntry:
        """Create an entry for a block or character device."""

    @staticmethod
    def marker(kind: EntryKind, name: str) -> TreeEntry:
        """Create an entry of a kind that has nothing but a name."""

    @staticmethod
    def conflict(
        name: str, removes: Sequence[ConflictTerm], adds: Sequence[ConflictTerm]
    ) -> TreeEntry:
        """Create an entry for a conflict.

        *adds* has its sides, and *removes* has what they started from.
        """

    def with_aliases(self, aliases: dict[str, bytes]) -> TreeEntry:
        """Return a copy that also has the digests *aliases*, by hash function."""

    @property
    def kind(self) -> EntryKind:
        """What the entry is."""

    @property
    def name(self) -> str:
        """The name."""

    @property
    def size(self) -> int:
        """The size in bytes. 0 for a kind without a size."""

    @property
    def digest(self) -> bytes | None:
        """The 32-byte digest, or `None` for a kind without one."""

    @property
    def target(self) -> str | None:
        """The target of a symbolic link, or `None`."""

    @property
    def removes(self) -> list[ConflictTerm]:
        """The versions that the sides of a conflict started from."""

    @property
    def adds(self) -> list[ConflictTerm]:
        """The sides of a conflict."""

    @property
    def major(self) -> int:
        """The major number of a device."""

    @property
    def minor(self) -> int:
        """The minor number of a device."""

    @property
    def aliases(self) -> dict[str, bytes]:
        """More digests of the same contents, by hash function."""

    @property
    def is_sized(self) -> bool:
        """Whether the kind has a size and a digest."""

    @property
    def is_file(self) -> bool:
        """Whether this is a file, of any of the four kinds."""

    @property
    def is_chunked(self) -> bool:
        """Whether the file is stored in chunks."""

    @property
    def is_executable(self) -> bool:
        """Whether the file is executable."""

    @property
    def is_parked(self) -> bool:
        """Whether a view keeps the entry in its record and writes nothing to disk."""

    @property
    def is_device(self) -> bool:
        """Whether this is a block or character device."""

    @property
    def is_marker(self) -> bool:
        """Whether the entry has nothing but a name."""

    def encode_prolly_value(self) -> bytes:
        """Return the entry without its name, as a directory map stores it."""

    @staticmethod
    def decode_prolly_entry(
        key: bytes, raw_value: bytes, profile: Profile = "portable"
    ) -> TreeEntry:
        """Read an entry from the key and the value in a directory map."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class Tree:
    """A directory: entries in the order of their names."""

    def __new__(cls, entries: Sequence[TreeEntry] = ...) -> Self:
        """Create a tree from entries that are already in order."""

    @staticmethod
    def from_unsorted(entries: Sequence[TreeEntry]) -> Tree:
        """Create a tree from entries in any order."""

    @property
    def entries(self) -> list[TreeEntry]:
        """The entries in order."""

    @property
    def byte_total(self) -> int:
        """The sum of the sizes of all entries."""

    def get(self, name: str) -> TreeEntry | None:
        """Return the entry with *name*, or `None`."""

    def encode(self) -> bytes:
        """Return the bytes that a store keeps. A tree that is too large is refused."""

    @staticmethod
    def decode(data: bytes, profile: Profile = "portable") -> Tree:
        """Read a tree from its bytes and check every name under *profile*."""

    def __len__(self) -> int:
        """Return the number of entries."""

    def __iter__(self) -> Iterator[TreeEntry]:
        """Iterate over the entries."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class AnnotationRule:
    """Claims about the paths under a prefix."""

    def __new__(cls, prefix: str, claims: dict[str, CborValue]) -> Self:
        """Create a rule."""

    @property
    def prefix(self) -> str:
        """The path that the claims are about, with everything under it.

        Empty for all paths.
        """

    @property
    def claims(self) -> dict[str, CborValue]:
        """The claims by name."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class Annotation:
    """Claims about the files of a tree, such as their licence or origin."""

    def __new__(cls, target: DigestLike, rules: Sequence[AnnotationRule]) -> Self:
        """Create an annotation. The rules are in the order of their prefixes."""

    @property
    def target(self) -> bytes:
        """The 32-byte digest of the tree."""

    @property
    def rules(self) -> list[AnnotationRule]:
        """The rules."""

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes) -> Annotation:
        """Read the value from its encoded bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class Version:
    """A tree with its history: the versions before it, and what is known about it."""

    def __new__(
        cls,
        tree: DigestLike,
        *,
        parents: Sequence[DigestLike] = ...,
        attachments: DigestMap = ...,
        receipt: DigestLike | None = None,
        headers: Sequence[tuple[str, CborValue]] = ...,
    ) -> Self:
        """Create a version."""

    @property
    def tree(self) -> bytes:
        """The 32-byte digest of the tree."""

    @property
    def parents(self) -> list[bytes]:
        """The digests of the versions before this one."""

    @property
    def attachments(self) -> dict[str, bytes]:
        """The digests of other objects that belong to the version, by name."""

    @property
    def receipt(self) -> bytes | None:
        """The digest of the receipt, or `None`."""

    @property
    def headers(self) -> list[tuple[str, CborValue]]:
        """The names and values that the writer added, in order."""

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes) -> Version:
        """Read the value from its encoded bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class Subject:
    """Who or what did something, such as a person or a program."""

    def __new__(cls, kind: SubjectKind, value: str) -> Self:
        """Create a subject."""

    @property
    def kind(self) -> SubjectKind:
        """What the subject is."""

    @property
    def value(self) -> str:
        """The name of the subject."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class Tombstone:
    """The record that an object was erased."""

    @property
    def digest(self) -> bytes:
        """The 32-byte digest of the erased object."""

    @property
    def at_ns(self) -> int:
        """When it was erased, in nanoseconds since 1970."""

    @property
    def by_kind(self) -> SubjectKind:
        """What the subject is that erased it."""

    @property
    def by_value(self) -> str:
        """The name of the subject that erased it."""

    @property
    def reason(self) -> str:
        """Why it was erased."""

    @property
    def superseded_by(self) -> bytes | None:
        """The digest of the object that replaces it, or `None`."""

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes) -> Tombstone:
        """Read the value from its encoded bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class TierListing:
    """The names of all packs and loose objects of a store.

    Servers that cannot list files need it.
    """

    def __new__(
        cls,
        store_id: bytes,
        packs: Sequence[str],
        loose: Sequence[DigestLike],
        pack_sizes: dict[str, int] = ...,
    ) -> Self:
        """Create a listing. Packs and loose objects are in order."""

    @property
    def store_id(self) -> bytes:
        """The 16 bytes that identify the store."""

    @property
    def packs(self) -> list[str]:
        """The names of the packs."""

    @property
    def loose(self) -> list[bytes]:
        """The digests of the loose objects."""

    @property
    def pack_sizes(self) -> dict[str, int]:
        """The size of each pack in bytes, if the listing has them."""

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes) -> TierListing:
        """Read the value from its encoded bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class ViewConflict:
    """A conflict in a view that is not resolved yet."""

    @property
    def removes(self) -> list[ConflictTerm]:
        """The versions that the sides started from."""

    @property
    def adds(self) -> list[ConflictTerm]:
        """The sides."""

    @property
    def marker_digest(self) -> bytes | None:
        """The digest of the text file with both sides, if one was written."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class ViewSettings:
    """How a view was made, as its marker and its record both store it."""

    @property
    def writable(self) -> bool:
        """Whether the files are writable."""

    @property
    def profile(self) -> Profile:
        """The profile that decides how names are written to disk."""

    @property
    def materialize_sides(self) -> bool:
        """Whether each side of a conflict is written to a file next to it."""

    @property
    def paths(self) -> list[str]:
        """The paths that a partial view has. Empty for a full view."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class ViewMarker:
    """The contents of the `.strongroom-view` file in the root of a view."""

    @property
    def view_id(self) -> str:
        """The id of the view."""

    @property
    def root(self) -> bytes:
        """The 32-byte digest of the tree in the view."""

    @property
    def store_id(self) -> bytes:
        """The 16 bytes that identify the store of the view."""

    @property
    def settings(self) -> ViewSettings:
        """The settings that the view was made with."""

    @property
    def conflicts(self) -> dict[str, ViewConflict]:
        """The unresolved conflicts by path."""

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes) -> ViewMarker:
        """Read the value from its encoded bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class ViewRecord:
    """What a store remembers about a view."""

    @property
    def id(self) -> str:
        """The id of the view."""

    @property
    def at(self) -> str:
        """The directory of the view."""

    @property
    def tree(self) -> Digest:
        """The digest of the tree in the view."""

    @property
    def settings(self) -> ViewSettings:
        """The settings that the view was made with."""

    @property
    def conflicts(self) -> dict[str, ViewConflict]:
        """The unresolved conflicts by path."""

    def encode(self) -> bytes:
        """Return the encoded bytes."""

    @staticmethod
    def decode(data: bytes, algorithm: Algorithm = "sha256") -> ViewRecord:
        """Read a record from its bytes.

        *algorithm* is the hash function of the store.
        """

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class RefCandidate:
    """One target of a ref, with its metadata."""

    def __new__(cls, target: Digest, meta: dict[str, CborValue] | None = None) -> Self:
        """Create a candidate."""

    @property
    def target(self) -> Digest:
        """The digest that the ref points to."""

    @property
    def meta(self) -> dict[str, CborValue]:
        """The metadata. Empty when there is none."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class RefEntry:
    """A ref. It has one candidate, or several when writers disagree."""

    @property
    def key(self) -> str:
        """The name of the ref in its namespace."""

    @property
    def candidates(self) -> list[RefCandidate]:
        """The candidates in order."""

    @property
    def is_conflict(self) -> bool:
        """Whether there is more than one candidate."""

    @property
    def target(self) -> Digest:
        """The digest that the ref points to.

        Raises `RefConflict` for a ref in conflict.
        """

    @property
    def meta(self) -> dict[str, CborValue]:
        """The metadata of the ref. Raises `RefConflict` for a ref in conflict."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class NamespaceOp:
    """One step in the history of a namespace."""

    @property
    def version(self) -> Digest:
        """The digest of the version that the step made."""

    @property
    def parents(self) -> list[Digest]:
        """The digests of the versions before it."""

    @property
    def refs_root(self) -> Digest:
        """The digest of the map with all refs after the step."""

    @property
    def attachments(self) -> dict[str, Digest]:
        """The digests of other objects that belong to the step, by name."""

    @property
    def receipt(self) -> Digest | None:
        """The digest of the receipt, or `None`."""

    @property
    def headers(self) -> list[tuple[str, CborValue]]:
        """The names and values that the writer added, in order."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class MapMutation:
    """One change to a map."""

    @staticmethod
    def set(key: bytes, value: CborValue) -> MapMutation:
        """Give *key* the value *value*."""

    @staticmethod
    def remove(key: bytes) -> MapMutation:
        """Remove *key*."""

    @property
    def key(self) -> bytes:
        """The key that changes."""

    @property
    def is_remove(self) -> bool:
        """Whether the change removes the key."""

    @property
    def value(self) -> CborValue:
        """The new value. `None` for a change that removes the key."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class ObjectStat:
    """The size of an object and where the store keeps it."""

    @property
    def digest(self) -> Digest:
        """The digest of the object."""

    @property
    def size(self) -> int:
        """The size in bytes before compression, or 0 for an absent object."""

    @property
    def location(self) -> ObjectLocation:
        """Where the store keeps the object."""

    @property
    def pack_name(self) -> str | None:
        """The name of the pack that has the object, or `None`."""

    @property
    def is_present(self) -> bool:
        """Whether the store has the object."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class BackingSlice:
    """The part of a file on disk that has the bytes of an object."""

    @property
    def path(self) -> Path:
        """The file."""

    @property
    def offset(self) -> int:
        """The position of the first byte."""

    @property
    def length(self) -> int:
        """The number of bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class MergeResult:
    """What a merge made."""

    @property
    def tree(self) -> Digest:
        """The digest of the merged directory."""

    @property
    def kind(self) -> DirKind:
        """How the merged directory is stored."""

    @property
    def entry_kind(self) -> EntryKind:
        """The kind of a tree entry for the merged directory."""

    @property
    def conflicts(self) -> list[str]:
        """The paths with a conflict, in order. Empty when the merge is clean."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class TreeDiffEntry:
    """One path that differs between two trees."""

    @property
    def path(self) -> str:
        """The path from the root of the trees."""

    @property
    def kind(self) -> DiffKind:
        """What happened to the path."""

    @property
    def old(self) -> TreeEntry | None:
        """The entry before, or `None` for an added path."""

    @property
    def new(self) -> TreeEntry | None:
        """The entry after, or `None` for a removed path."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class DiffEntry:
    """One key that differs between two maps."""

    @property
    def key(self) -> bytes:
        """The key."""

    @property
    def kind(self) -> DiffKind:
        """What happened to the key."""

    @property
    def old_value(self) -> CborValue:
        """The value before. `None` for an added key."""

    @property
    def new_value(self) -> CborValue:
        """The value after. `None` for a removed key."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class ImportReport:
    """What an import added."""

    @property
    def imported(self) -> int:
        """The number of objects that were checked and imported."""

    @property
    def pack_name(self) -> str | None:
        """The name of the first pack that was written, or `None` when none was."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class ScrubReport:
    """What a check of all objects found."""

    @property
    def checked(self) -> int:
        """The number of objects that were checked."""

    @property
    def corrupt(self) -> list[Digest]:
        """The digests of the damaged objects."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class CompactReport:
    """What a rewrite of the packs changed."""

    @property
    def packs_before(self) -> int:
        """The number of packs before."""

    @property
    def packs_after(self) -> int:
        """The number of packs after."""

    @property
    def bytes_before(self) -> int:
        """The size of all packs and their indexes before."""

    @property
    def bytes_after(self) -> int:
        """The size of all packs and their indexes after."""

    @property
    def dict_digest(self) -> Digest | None:
        """The digest of the new compression dictionary, or `None`.

        A dictionary is kept only when it makes the packs smaller.
        """

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class SweepReport:
    """What a sweep removed."""

    @property
    def reachable_objects(self) -> int:
        """The number of objects that are still in use."""

    @property
    def deleted_loose(self) -> int:
        """The number of loose objects that were removed, or would be in a dry run."""

    @property
    def deleted_packs(self) -> int:
        """The number of packs that were removed, or would be in a dry run."""

    @property
    def bytes_reclaimed(self) -> int:
        """The space that was freed in bytes, or would be in a dry run."""

    @property
    def live_digests(self) -> set[Digest]:
        """The digests of the objects that are still in use."""

    @property
    def kept_digests(self) -> set[Digest]:
        """The digests of the objects that the store still has after the sweep."""

    @property
    def reclaimed_digests(self) -> set[Digest]:
        """The digests of the removed objects."""

    @property
    def missing_views(self) -> list[str]:
        """The ids of the views that are not in their directory any more."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class ViewStats:
    """How the files of a view were made."""

    @property
    def entries(self) -> int:
        """The number of entries that were written."""

    @property
    def cloned(self) -> int:
        """The number of files that share their blocks with the store."""

    @property
    def hardlinked(self) -> int:
        """The number of files that are hard links to the store."""

    @property
    def copied(self) -> int:
        """The number of files that were copied or unpacked."""

    @property
    def symlinks(self) -> int:
        """The number of symbolic links."""

    @property
    def conflicts(self) -> int:
        """The number of conflicts."""

    @property
    def parked(self) -> int:
        """The number of entries that are only in the record, such as devices."""

    @property
    def escaped(self) -> dict[str, str]:
        """The path on disk of each entry whose name had to be escaped."""

    @property
    def over_limit(self) -> list[str]:
        """The paths on disk with more than 260 bytes.

        Windows refuses them by default.
        """

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class QuarantinedPath:
    """A path that is on disk and that a tree leaves out."""

    @property
    def path(self) -> str:
        """The path from the root of the directory."""

    @property
    def reason(self) -> str:
        """The reason from the filter, or what is wrong with the name."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class ViewStatus:
    """How a view on disk differs from its tree."""

    @property
    def added(self) -> list[str]:
        """The paths that are only on disk."""

    @property
    def modified(self) -> list[str]:
        """The paths with other contents or another kind on disk."""

    @property
    def removed(self) -> list[str]:
        """The paths that are only in the tree."""

    @property
    def conflicts(self) -> list[str]:
        """The paths with an unresolved conflict."""

    @property
    def quarantined(self) -> list[QuarantinedPath]:
        """The paths that `WriteBatch.collect` would leave out or refuse."""

    @property
    def is_clean(self) -> bool:
        """Whether all lists are empty."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class CollectedTree:
    """The tree that was made from a directory."""

    @property
    def digest(self) -> Digest:
        """The digest of the tree."""

    @property
    def kind(self) -> DirKind:
        """How the tree is stored."""

    @property
    def entry_kind(self) -> EntryKind:
        """The kind of a tree entry for this tree."""

    @property
    def quarantined(self) -> list[QuarantinedPath]:
        """The paths that are on disk and **not in the tree**.

        Look at them before you delete the directory.
        """

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class Quarantine:
    """The decision of a `WalkFilter` to leave out a path and report it."""

    @property
    def reason(self) -> str:
        """Why the path is left out."""

    def __new__(cls, reason: str) -> Self:
        """Create a decision."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class GlobWalkFilter:
    """A `WalkFilter` that decides by pattern and size."""

    def __new__(
        cls,
        ignore: Sequence[str] = ...,
        *,
        quarantine: Sequence[tuple[str, str]] = ...,
        max_blob_bytes: tuple[int, str] | None = None,
    ) -> Self:
        """Create a filter.

        *ignore* has patterns to leave out, and *quarantine* has pairs of a pattern and
        a reason. *max_blob_bytes* is the largest allowed file and the reason to report
        for larger ones.
        """

    def enter_dir(self, rel_dir: str, dir_path: PathLike) -> None:
        """Do nothing. The patterns are the same in every directory."""

    def leave_dir(self) -> None:
        """Do nothing."""

    def classify(
        self, rel_path: str, name: str, kind: DiskEntryKind, size: int
    ) -> FilterDecision:
        """Decide on one path."""

@final
class TierCapabilities:
    """What a `Tier` can do."""

    def __new__(
        cls,
        *,
        random_read: bool = True,
        conditional_put: bool = True,
        cas: bool = True,
        list_prefix: bool = True,
        local_path: bool = False,
        network_fs: bool = False,
    ) -> Self:
        """Create a description."""

    @property
    def random_read(self) -> bool:
        """Whether it can read a part of an object."""

    @property
    def conditional_put(self) -> bool:
        """Whether `put` can keep an existing object in one step."""

    @property
    def cas(self) -> bool:
        """Whether it has `cas`."""

    @property
    def list_prefix(self) -> bool:
        """Whether it has `list`."""

    @property
    def local_path(self) -> bool:
        """Whether objects are files on this computer."""

    @property
    def network_fs(self) -> bool:
        """Whether the files are on another computer."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class Grant:
    """HTTP headers that give access to a server. They are not sent to other servers."""

    def __new__(cls, headers: Sequence[tuple[str, str]]) -> Self:
        """Create a grant from pairs of a name and a value."""

    @property
    def headers(self) -> list[tuple[str, str]]:
        """The pairs of a name and a value."""

    def __len__(self) -> int:
        """Return the number of entries."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class ObjectMeta:
    """The key and size of something in a tier."""

    def __new__(cls, key: str, size: int) -> Self:
        """Create a description."""

    @property
    def key(self) -> str:
        """The key."""

    @property
    def size(self) -> int:
        """The size in bytes."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class SourceLimits:
    """The most bytes that a store accepts from a source in one answer."""

    def __new__(
        cls,
        *,
        object_bytes: int | None = None,
        index_bytes: int | None = None,
        origin_bytes: int | None = None,
    ) -> Self:
        """Create limits. An argument that is `None` takes its default."""

    @property
    def object_bytes(self) -> int:
        """The limit for a loose object, which is read into memory as a whole."""

    @property
    def index_bytes(self) -> int:
        """The limit for a listing and for a pack index."""

    @property
    def origin_bytes(self) -> int:
        """The limit for an object from the URL of an `OriginHint`."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class FolderSource:
    """A mirror in a folder that has the layout of a store."""

    def __new__(cls, path: PathLike, fill: FillPolicy = "copy") -> Self:
        """Create a source."""

    @property
    def path(self) -> Path:
        """The folder."""

    @property
    def fill(self) -> FillPolicy:
        """Whether objects are copied or used where they are."""

    def describe(self) -> str:
        """Return the text that progress messages use."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class HttpSource:
    """A mirror on an HTTP server that serves the files of a store."""

    def __new__(
        cls,
        base_url: str,
        *,
        connect_timeout: float = 3.0,
        transfer_timeout: float = 60.0,
    ) -> Self:
        """Create a source. The timeouts are in seconds."""

    @property
    def base_url(self) -> str:
        """The URL of the root of the store."""

    @property
    def connect_timeout(self) -> float:
        """The longest wait for a connection in seconds."""

    @property
    def transfer_timeout(self) -> float:
        """The longest wait for an answer, and then for its next bytes, in seconds."""

    def url(self, relative: str) -> str:
        """Return the URL of a file of the store."""

    def describe(self) -> str:
        """Return the text that progress messages use."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class OriginHint:
    """A URL that has one object, by its digest."""

    def __new__(
        cls,
        digest: Digest,
        url: str,
        *,
        connect_timeout: float = 3.0,
        transfer_timeout: float = 60.0,
    ) -> Self:
        """Create a hint. The timeouts are in seconds."""

    @property
    def digest(self) -> Digest:
        """The digest of the object."""

    @property
    def url(self) -> str:
        """The URL."""

    @property
    def connect_timeout(self) -> float:
        """The longest wait for a connection in seconds."""

    @property
    def transfer_timeout(self) -> float:
        """The longest wait for an answer, and then for its next bytes, in seconds."""

    def describe(self) -> str:
        """Return the text that progress messages use."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@disjoint_base
class _NativeTier:
    """A tier whose methods are compiled. See `Tier` for what each method must do."""

    def capabilities(self) -> TierCapabilities:
        """Say what the tier can do."""

    def get(self, key: str, *, grant: Grant | None = None) -> bytes:
        """Return all bytes of *key*."""

    def get_at_most(
        self, key: str, max_length: int, *, grant: Grant | None = None
    ) -> bytes:
        """Return all bytes of *key*, or refuse more than *max_length*."""

    def get_range(
        self, key: str, offset: int, length: int, *, grant: Grant | None = None
    ) -> bytes:
        """Return *length* bytes of *key* from *offset*."""

    def get_ranges(
        self, key: str, ranges: Sequence[tuple[int, int]], *, grant: Grant | None = None
    ) -> builtins.list[bytes]:
        """Return several parts of *key*, each given as its offset and length."""

    def head(self, key: str, *, grant: Grant | None = None) -> ObjectMeta:
        """Return the size of *key* without its bytes."""

    def list(
        self, prefix: str, *, grant: Grant | None = None
    ) -> builtins.list[ObjectMeta]:
        """Return every key that starts with *prefix*, in order."""

    def put(
        self,
        key: str,
        data: ReadableBuffer,
        *,
        if_none_match: bool = False,
        grant: Grant | None = None,
    ) -> bool:
        """Write *data* to *key*.

        With *if_none_match*, keep an existing object and return `False`.
        """

    def cas(
        self,
        key: str,
        expected: bytes | None,
        new_data: ReadableBuffer,
        *,
        grant: Grant | None = None,
    ) -> bool:
        """Write *new_data* if *key* still has the bytes *expected*.

        Return whether it did. `None` expects that there is no such key.
        """

    def remove(self, key: str, *, grant: Grant | None = None) -> None:
        """Remove *key*. A key that is not there is no error."""

    def local_path(self, key: str) -> Path | None:
        """Return the file that has the bytes of *key*, or `None`."""

@final
class LocalTier(_NativeTier):
    """A tier that keeps objects as files in a directory."""

    def __new__(
        cls,
        root: PathLike,
        *,
        durability: DurabilityMode = "full",
        network_fs: bool = False,
    ) -> Self:
        """Create a tier.

        *network_fs* says that the directory is on another computer.
        """

    @property
    def root(self) -> Path:
        """The directory."""

    @property
    def durability(self) -> DurabilityMode:
        """How far a write goes before it counts as done."""

@final
class TierReadRequest:
    """Something that was read from a `MemoryTier` and was not there."""

    @property
    def key(self) -> str:
        """The key that was read."""

    @property
    def range(self) -> tuple[int, int] | None:
        """The offset and length that were read, or `None` for the whole object."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    def __hash__(self) -> int:
        """Return a hash of the value."""

@final
class TierWrite:
    """A change that a store made to a `MemoryTier`."""

    @property
    def op(self) -> Literal["put", "cas", "remove"]:
        """The method that made the change."""

    @property
    def key(self) -> str:
        """The key that changed."""

    @property
    def data(self) -> bytes | None:
        """The new bytes, or `None` for a removed key."""

    @property
    def expected(self) -> bytes | None:
        """The bytes that `cas` expected, or `None`."""

    @property
    def if_none_match(self) -> bool:
        """Whether `put` was asked to keep an existing object."""

    def __eq__(self, other: object, /) -> bool:
        """Return whether both have the same value."""

    __hash__: ClassVar[None]  # type: ignore[assignment]

@final
class MemoryTier(_NativeTier):
    """A tier that keeps objects in memory.

    It also records what was missing and what changed, so a program can do the real
    reads and writes itself.
    """

    def __new__(cls, capabilities: TierCapabilities | None = None) -> Self:
        """Create an empty tier."""

    def seed(self, key: str, data: bytes) -> None:
        """Add an object without recording a change."""

    def seed_range(self, key: str, offset: int, total_size: int, data: bytes) -> None:
        """Add a part of an object of *total_size* bytes without recording a change."""

    def take_missing_reads(self) -> builtins.list[TierReadRequest]:
        """Return the reads that found nothing since the last call."""

    def take_writes(self) -> builtins.list[TierWrite]:
        """Return the changes since the last call."""

@final
class HttpTier(_NativeTier):
    """A tier that reads a store from an HTTP server. It cannot write."""

    def __new__(
        cls,
        base_url: str,
        *,
        connect_timeout: float = 10.0,
        transfer_timeout: float = 10.0,
        grant: Grant | None = None,
        max_redirects: int = 5,
        coalesce_gap: int = 4096,
        max_body_bytes: int | None = None,
    ) -> Self:
        """Create a tier.

        The timeouts are in seconds. Parts of a file that are at most *coalesce_gap*
        bytes apart are read in one request.
        """

    @property
    def base_url(self) -> str:
        """The URL of the root of the store."""

    def read_manifest(self, *, grant: Grant | None = None) -> Manifest:
        """Read the manifest of the store. The tier remembers it."""

    def read_listing(
        self, key: str = "listing.cbor", *, grant: Grant | None = None
    ) -> TierListing:
        """Read the listing at *key*. The tier remembers it."""

@final
class FetchedResponse:
    """The answer to an HTTP request, with a body to read."""

    @property
    def status(self) -> int:
        """The HTTP status."""

    @property
    def headers(self) -> list[tuple[str, str]]:
        """The headers as pairs of a lowercase name and a value."""

    def header(self, name: str) -> str | None:
        """Return the value of a header, or `None`. Case does not matter."""

    def read(self, size: int | None = None) -> bytes:
        """Return up to *size* bytes of the body.

        Without *size*, or with a negative one, return the rest.
        """

@final
class Store:
    """A content-addressed store for files, directories and versioned data.

    One store can be used from several threads. Use it in a `with` statement to close it
    at the end of the block.
    """

    @classmethod
    def create(
        cls,
        root: PathLike,
        algorithm: Algorithm = "sha256",
        *,
        namespaces: Sequence[Namespace] = ...,
        sources: Sequence[Source] = ...,
        extra_tiers: Sequence[Tier] = ...,
        offline: bool = False,
        progress: Callable[[str], object] | None = None,
        policy: StoragePolicy | None = None,
        profile: Profile | None = None,
        durability: DurabilityMode | None = None,
        ref_lock_timeout: float = 60.0,
        index_lock_timeout: float = 60.0,
        max_pack_entry_bytes: int | None = None,
        source_limits: SourceLimits | None = None,
        clock_ns: Callable[[], int] | None = None,
    ) -> Store:
        """Create a store in the directory *root*."""

    @classmethod
    def open(
        cls,
        root: PathLike,
        *,
        namespaces: Sequence[Namespace] = ...,
        sources: Sequence[Source] = ...,
        extra_tiers: Sequence[Tier] = ...,
        offline: bool = False,
        progress: Callable[[str], object] | None = None,
        policy: StoragePolicy | None = None,
        profile: Profile | None = None,
        durability: DurabilityMode | None = None,
        ref_lock_timeout: float = 60.0,
        index_lock_timeout: float = 60.0,
        max_pack_entry_bytes: int | None = None,
        source_limits: SourceLimits | None = None,
        clock_ns: Callable[[], int] | None = None,
    ) -> Store:
        """Open the store in the directory *root*."""

    @classmethod
    def create_in(
        cls,
        tier: Tier,
        algorithm: Algorithm = "sha256",
        *,
        namespaces: Sequence[Namespace] = ...,
        sources: Sequence[Source] = ...,
        extra_tiers: Sequence[Tier] = ...,
        offline: bool = False,
        progress: Callable[[str], object] | None = None,
        policy: StoragePolicy | None = None,
        profile: Profile | None = None,
        durability: DurabilityMode | None = None,
        ref_lock_timeout: float = 60.0,
        index_lock_timeout: float = 60.0,
        max_pack_entry_bytes: int | None = None,
        source_limits: SourceLimits | None = None,
        clock_ns: Callable[[], int] | None = None,
    ) -> Store:
        """Create a store in a `Tier`."""

    @classmethod
    def open_in(
        cls,
        tier: Tier,
        *,
        namespaces: Sequence[Namespace] = ...,
        sources: Sequence[Source] = ...,
        extra_tiers: Sequence[Tier] = ...,
        offline: bool = False,
        progress: Callable[[str], object] | None = None,
        policy: StoragePolicy | None = None,
        profile: Profile | None = None,
        durability: DurabilityMode | None = None,
        ref_lock_timeout: float = 60.0,
        index_lock_timeout: float = 60.0,
        max_pack_entry_bytes: int | None = None,
        source_limits: SourceLimits | None = None,
        clock_ns: Callable[[], int] | None = None,
    ) -> Store:
        """Open the store in a `Tier`."""

    def close(self) -> None:
        """Let go of the store.

        Batches, views, maps and readers that are open keep working.
        """

    @property
    def closed(self) -> bool:
        """Whether `close` or `remove` was called."""

    def __enter__(self) -> Self:
        """Return the store."""

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> None:
        """Close the store."""

    def remove(self) -> None:
        """Delete the store with everything in it, and close it.

        Refused while a batch, view or map of the store is open.
        """

    @property
    def tier(self) -> Tier:
        """The tier that keeps the objects."""

    @property
    def root(self) -> Path | None:
        """The directory of the store, or `None` for a store in a tier.

        `create_in` and `open_in` give stores in a tier.
        """

    @property
    def manifest(self) -> Manifest:
        """The description of the store."""

    @property
    def algorithm(self) -> Algorithm:
        """The hash function of the store."""

    @property
    def policy(self) -> StoragePolicy:
        """How the store packs, compresses and splits objects."""

    @property
    def namespaces(self) -> dict[str, Namespace]:
        """The namespaces that the store was opened with, by name."""

    @property
    def sources(self) -> list[Source]:
        """The mirrors that the store reads from."""

    @property
    def offline(self) -> bool:
        """Whether the store may not use the network."""

    def batch(self) -> WriteBatch:
        """Start a batch of writes.

        In a `with` statement, the batch is committed at the end of the block, or
        dropped when the block raises.
        """

    def get(self, digest: DigestLike) -> bytes:
        """Return the bytes of an object, after checking them.

        For a file in chunks these are the bytes of its recipe.
        """

    def open_object(self, digest: DigestLike) -> ObjectReader:
        """Open an object to read parts of it."""

    def open_recipe(self, digest: DigestLike) -> ObjectReader:
        """Open a file that is stored in chunks, to read parts of it.

        *digest* names its recipe.
        """

    def stat(self, digest: DigestLike) -> ObjectStat:
        """Return the size of an object and where the store keeps it."""

    def state(self, digest: DigestLike) -> ObjectState:
        """Return whether the store has an object."""

    def path(self, digest: DigestLike) -> Path:
        """Return a read-only file with the bytes of an object, after checking them."""

    def fetch(self, digest: DigestLike, origin: OriginHint | None = None) -> Path:
        """Return a read-only file with the bytes of an object.

        An object that the store does not have comes from a mirror or from *origin*.
        """

    def objects(self) -> list[Digest]:
        """Return the digests of all objects in order."""

    def reachable(self, root: DigestLike) -> set[Digest]:
        """Return the digests of all objects that *root* needs, and *root* itself."""

    def map(self, root: DigestLike) -> Map:
        """Open the map with the root *root*."""

    def refs(self, namespace: str, prefix: str | None = None) -> dict[str, RefEntry]:
        """Return the refs of a namespace by name, or those that start with *prefix*."""

    def ref_entry(self, namespace: str, key: str) -> RefEntry | None:
        """Return one ref, or `None`."""

    def head_version(self, namespace: str) -> Digest | None:
        """Return the digest of the current version of a namespace.

        `None` when the namespace has no refs yet.
        """

    def namespace_history(
        self, namespace: str, limit: int | None = None
    ) -> list[NamespaceOp]:
        """Return the steps that changed a namespace, the newest first."""

    def merge_base(self, ours: DigestLike, theirs: DigestLike) -> list[Digest]:
        """Return the newest versions that both *ours* and *theirs* descend from."""

    def first_parent_may_touch(self, version: DigestLike, rel_path: str) -> bool:
        """Return whether *version* may have changed something at *rel_path*.

        `False` is certain: nothing changed there or under it. This compares no trees,
        so it is fast.
        """

    def diff_trees(
        self,
        old_tree: DigestLike | None,
        new_tree: DigestLike | None,
        *,
        paths: Sequence[str] | None = None,
        max_entries: int | None = None,
    ) -> list[TreeDiffEntry]:
        """Return the paths that differ between two trees, in order.

        `None` stands for an empty tree.
        """

    def merge_trees(
        self,
        base_tree: DigestLike | None,
        ours_tree: DigestLike,
        theirs_tree: DigestLike,
        *,
        text_merge: bool = False,
    ) -> MergeResult:
        """Merge two trees that both started from *base_tree*, and keep the result.

        Conflicts are entries of the merged tree, so a merge always succeeds.
        """

    def merge_versions(
        self,
        ours_version: DigestLike,
        theirs_version: DigestLike,
        *,
        text_merge: bool = False,
    ) -> MergeResult:
        """Merge the trees of two versions, starting from their common ancestor."""

    def missing_objects(
        self, want_roots: Sequence[DigestLike], have_roots: Sequence[DigestLike] = ...
    ) -> list[Digest]:
        """Return the objects that *want_roots* need and *have_roots* do not.

        Each comes after the objects that it needs.
        """

    def export_pack(
        self,
        want_roots: Sequence[DigestLike],
        have_roots: Sequence[DigestLike] = ...,
        *,
        thin: bool = False,
        max_delta_base_bytes: int | None = None,
    ) -> bytes:
        """Return the objects that *want_roots* need and *have_roots* do not, as a pack.

        A *thin* pack is smaller, and only a store that has *have_roots* can import it.
        """

    def import_pack(self, data: ReadableBuffer) -> ImportReport:
        """Check every object in a pack and add it to the store."""

    def view(
        self,
        tree: DigestLike,
        at: PathLike,
        *,
        writable: bool = True,
        profile: Profile | None = None,
        max_workers: int = 4,
        paths: Sequence[str] | None = None,
        materialize_sides: bool = False,
        id: str | None = None,
    ) -> tuple[View, ViewStats]:
        """Write *tree* to the directory *at* and remember it as a view.

        Files share their blocks with the store when the file system can do that.
        """

    def open_view(self, id_or_path: PathLike) -> View:
        """Open a view by its id or its directory."""

    def forget_view(self, id: str) -> bool:
        """Forget a view and leave its directory. Return whether there was one."""

    def views(self) -> list[ViewRecord]:
        """Return the record of every view."""

    def prefetch(self, tree: DigestLike, paths: Sequence[str] | None = None) -> int:
        """Get the directories of *tree* without its files.

        Return how many there are.
        """

    def evict(self, digest: DigestLike, scope: EvictScope = "loose_only") -> bool:
        """Remove the copies of an object that the store can get again.

        Return whether there were any.
        """

    def erase(self, digest: DigestLike, by: Subject, reason: str) -> Tombstone:
        """Remove an object for good, and leave a tombstone with the reason.

        The store refuses the object from then on.
        """

    def sweep(
        self,
        *,
        extra_roots: Sequence[DigestLike] = ...,
        dry_run: bool = False,
        grace_ns: int = 0,
        forget_missing_views: bool = False,
    ) -> SweepReport:
        """Remove the objects that no ref, view, open batch or *extra_roots* needs.

        Objects that are younger than *grace_ns* nanoseconds stay.
        """

    def compact(
        self,
        *,
        live_digests: Iterable[DigestLike] | None = None,
        train_dict: bool = False,
        delta_pairs: Sequence[tuple[DigestLike, DigestLike]] = ...,
        auto_delta: bool = False,
        delta_window: int | None = None,
        dict_size: int | None = None,
        grace_ns: int = 0,
        cutoff_ns: int | None = None,
    ) -> CompactReport:
        """Write the packs again without the removed objects.

        This can also improve their compression.
        """

    def scrub(self) -> ScrubReport:
        """Read and check every object, and report the damaged ones."""

    def build_listing(
        self, key: str = "listing.cbor", *, include_pack_sizes: bool = False
    ) -> TierListing:
        """Write a listing of the store to *key* and return it."""

    def write_listing(
        self, key: str = "listing.cbor", *, include_pack_sizes: bool = False
    ) -> Path:
        """Write a listing of the store to *key* and return its file."""

    def check_required_annotations(
        self, tree: DigestLike, annotation: Annotation, required_keys: Sequence[str]
    ) -> None:
        """Raise `FormatError` unless every file of *tree* has all *required_keys*."""

@final
class WriteBatch:
    """Writes that become visible together when the batch is committed.

    One thread can use a batch at a time.
    """

    def put(self, data: ReadableBuffer) -> Digest:
        """Add bytes and return their digest."""

    def put_structured(self, data: ReadableBuffer) -> Digest:
        """Check and add an encoded tree, map, version, recipe or annotation."""

    def put_tree(self, tree: Tree) -> Digest:
        """Add a tree."""

    def put_version(self, version: Version) -> Digest:
        """Add a version."""

    def put_annotation(self, annotation: Annotation) -> Digest:
        """Add an annotation."""

    def put_reader(self, reader: BinaryReader) -> Digest:
        """Add everything that *reader* returns, without keeping it in memory."""

    def put_file(self, path: PathLike) -> Digest:
        """Add the contents of a file."""

    def collect(
        self,
        path: PathLike,
        *,
        filter: WalkFilter | None = None,
        names: Sequence[str] | None = None,
        executable: Sequence[str] = ...,
        profile: Profile | None = None,
        use_stat_cache: bool = True,
        unescape: UnescapeMode = "auto",
        chunk_threshold: int | None = None,
        allow_conflicts: bool = False,
        skip_unstorable: bool = False,
    ) -> CollectedTree:
        """Add a directory with everything in it, and return its tree."""

    def build_map(
        self, map_kind: MapKind, entries: Sequence[tuple[bytes, CborValue]]
    ) -> Digest:
        """Add a map with *entries* and return its root."""

    def edit_map(
        self,
        root: DigestLike | None,
        map_kind: MapKind,
        mutations: Sequence[MapMutation],
    ) -> Digest:
        """Change a map and return its new root. `None` starts from an empty map."""

    def merge_trees(
        self,
        base_tree: DigestLike | None,
        ours_tree: DigestLike,
        theirs_tree: DigestLike,
        *,
        text_merge: bool = False,
    ) -> MergeResult:
        """Merge two trees that both started from *base_tree*.

        The result is part of this batch.
        """

    def merge_versions(
        self,
        ours_version: DigestLike,
        theirs_version: DigestLike,
        *,
        text_merge: bool = False,
    ) -> MergeResult:
        """Merge the trees of two versions, starting from their common ancestor.

        The versions can be in this batch, and the result is part of it.
        """

    def set_ref(
        self,
        key: str,
        target: DigestLike,
        *,
        meta: dict[str, CborValue] | None = None,
        expect: RefExpect | None = None,
    ) -> None:
        """Point a ref to *target* when `commit_refs` is called.

        *expect* says what the ref must be at that time.
        """

    def remove_ref(self, key: str, *, expect: RefExpect | None = None) -> None:
        """Remove a ref when `commit_refs` is called.

        *expect* says what the ref must be at that time.
        """

    def resolve_ref(
        self, key: str, target: DigestLike, *, meta: dict[str, CborValue] | None = None
    ) -> None:
        """Point a ref in conflict to *target* when `commit_refs` is called."""

    def commit(self) -> None:
        """Make the objects of the batch part of the store, and finish the batch."""

    def commit_refs(
        self,
        namespace: str,
        *,
        base_version: DigestLike | None = None,
        headers: Sequence[tuple[str, CborValue]] = ...,
        attachments: DigestMap = ...,
        receipt: DigestLike | None = None,
        restore_version: DigestLike | None = None,
    ) -> Digest:
        """Commit the objects, and change the refs of *namespace* in one step.

        This finishes the batch. Return the digest of the new version of the namespace.
        """

    def abort(self) -> None:
        """Drop everything in the batch and finish it."""

    @property
    def finished(self) -> bool:
        """Whether the batch was committed or dropped."""

    def __enter__(self) -> Self:
        """Return the batch."""

    def __exit__(
        self,
        exc_type: type[BaseException],
        exc: BaseException | None,
        traceback: TracebackType | None,
        /,
    ) -> None:
        """Commit the batch if it is not finished, or drop it when the block raised."""

@final
class ObjectReader:
    """An open object. Several threads can read it at the same time."""

    def __len__(self) -> int:
        """Return the size in bytes."""

    @property
    def size(self) -> int:
        """The size in bytes."""

    def read_at(self, offset: int, size: int) -> bytes:
        """Return up to *size* bytes from *offset*.

        Fewer bytes come back only at the end.
        """

    def read_into_at(self, offset: int, buffer: WritableBuffer) -> int:
        """Fill *buffer* with the bytes from *offset*. Return how many there were."""

    def backing_file(self) -> BackingSlice | None:
        """Return the file that has the bytes, or `None`.

        There is none when the object is compressed.
        """

@final
class Map:
    """A sorted map from bytes to values, which stays fast when it is large.

    It cannot change. `edit` makes a new map that shares most of its parts.
    """

    @property
    def root(self) -> Digest:
        """The digest of the map."""

    @property
    def map_kind(self) -> MapKind:
        """What the map is used for."""

    def __len__(self) -> int:
        """Return the number of entries."""

    def get(self, key: bytes, default: CborValue | None = None) -> CborValue:
        """Return the value of *key*, or *default*."""

    def __contains__(self, key: bytes, /) -> bool:
        """Return whether the map has *key*."""

    def range(
        self, start: bytes | None = None, end: bytes | None = None
    ) -> list[tuple[bytes, CborValue]]:
        """Return the keys and values from *start* up to, and without, *end*."""

    def rank(self, index: int) -> tuple[bytes, CborValue] | None:
        """Return the key and value at position *index*, or `None`."""

    def diff(self, other: Map) -> list[DiffEntry]:
        """Return the keys that differ in *other*.

        Parts that both maps share are skipped.
        """

    def edit(self, batch: WriteBatch, mutations: Sequence[MapMutation]) -> Digest:
        """Change the map in *batch* and return the root of the new map."""

@final
class View:
    """A tree that is written to a directory.

    Several threads can read a view, and one can change it.
    """

    @property
    def id(self) -> str:
        """The id of the view."""

    @property
    def path(self) -> Path:
        """The directory."""

    @property
    def tree(self) -> Digest:
        """The digest of the tree in the view."""

    @property
    def writable(self) -> bool:
        """Whether the files are writable."""

    @property
    def paths(self) -> list[str]:
        """The paths that a partial view has. Empty for a full view."""

    @property
    def conflicts(self) -> dict[str, ViewConflict]:
        """The unresolved conflicts by path."""

    @property
    def record(self) -> ViewRecord:
        """What the store remembers about the view."""

    def status(self, *, filter: WalkFilter | None = None) -> ViewStatus:
        """Compare the files on disk with the tree."""

    def update(
        self,
        tree: DigestLike,
        *,
        paths: Sequence[str] | None = None,
        force: bool = False,
    ) -> ViewStats:
        """Change the directory to another tree.

        Raises `FormatError` with the code `dirty_view` when files were changed, unless
        *force* is true.
        """

    def resolve_conflict(self, rel_path: str, choice: ConflictChoice) -> None:
        """Resolve the conflict at *rel_path* with *choice*."""

    def materialize_conflict_sides(self, rel_path: str) -> None:
        """Write each side of the conflict at *rel_path* to a file next to it."""

    def remove(self) -> None:
        """Delete the directory and forget the view."""

def digest_of(data: ReadableBuffer, algorithm: Algorithm = "sha256") -> Digest:
    """Return the digest of *data*."""

def digest_stream(reader: BinaryReader, algorithm: Algorithm = "sha256") -> Digest:
    """Return the digest of everything that *reader* returns.

    Only a small part is in memory at a time.
    """

def escape_siblings(names: Sequence[str]) -> dict[str, str]:
    """Return the escaped form of each name in a directory.

    Names that differ only by case get different forms.
    """

def fetch_url(
    url: str,
    method: HttpMethod = "GET",
    *,
    connect_timeout: float = 10.0,
    transfer_timeout: float = 60.0,
    headers: Sequence[tuple[str, str]] = ...,
) -> FetchedResponse:
    """Send an HTTP request, follow its redirects, and return the answer."""

def resolve_annotation_claims(
    annotation: Annotation, rel_path: str
) -> dict[str, CborValue]:
    """Return the claims about *rel_path*.

    For each claim, the rule with the longest prefix wins.
    """

def unescape_name(escaped: str) -> str:
    """Turn an escaped name back into the original."""

def validate_tier_key(key: str) -> str:
    """Return *key* if a tier accepts it, and raise `FormatError` otherwise."""

def _format_error_codes() -> list[str]:
    """Return every code of a `FormatError`, for the tests of this package."""
