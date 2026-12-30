"""Content-addressed storage: one address space, every tenant.

Strongroom stores objects in deterministic CBOR and aligned binary
pack files (`.pack` / `.idx`) with a disposable `index/midx`,
wait-free MVCC `ProllyMap` ref namespaces (`SRV1` / `SRP1` / `SRT1`),
unified `Recipe` streams (`SRR1`), path-scoped `Annotation`s (`SRA1`),
and orthogonal namespace policies (`mutation`, `merge`, `history`,
`durability`).

Reach for [livery.strongroom.Store][] for the unified local/remote
store facade, or [livery.strongroom.ObjectEngine][] and
[livery.strongroom.RefEngine][] for lower-level control. The codec
[livery.strongroom.cbor][] and conformance kit
[livery.strongroom.testing][] load only when imported explicitly.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from livery.strongroom import cbor as cbor
    from livery.strongroom import testing as testing
    from livery.strongroom._backends._fake import FakeTierBackend as FakeTierBackend
    from livery.strongroom._backends._http import HttpTierBackend as HttpTierBackend
    from livery.strongroom._backends._local import LocalTierBackend as LocalTierBackend
    from livery.strongroom._bundle import ImportReport as ImportReport
    from livery.strongroom._compact import CompactResult as CompactResult
    from livery.strongroom._compact import compact as compact
    from livery.strongroom._diff import TreeDiffEntry as TreeDiffEntry
    from livery.strongroom._digest import ALGORITHMS as ALGORITHMS
    from livery.strongroom._digest import SHA256 as SHA256
    from livery.strongroom._digest import Algorithm as Algorithm
    from livery.strongroom._digest import Digest as Digest
    from livery.strongroom._digest import HashConstructor as HashConstructor
    from livery.strongroom._digest import Hasher as Hasher
    from livery.strongroom._digest import digest_of as digest_of
    from livery.strongroom._digest import digest_stream as digest_stream
    from livery.strongroom._errors import ErasedObject as ErasedObject
    from livery.strongroom._errors import FormatError as FormatError
    from livery.strongroom._errors import IntegrityError as IntegrityError
    from livery.strongroom._errors import LockTimeout as LockTimeout
    from livery.strongroom._errors import ManifestError as ManifestError
    from livery.strongroom._errors import MissingObject as MissingObject
    from livery.strongroom._errors import NotFastForward as NotFastForward
    from livery.strongroom._errors import RefConflict as RefConflict
    from livery.strongroom._errors import RefProtected as RefProtected
    from livery.strongroom._errors import StoreError as StoreError
    from livery.strongroom._errors import UnknownNamespace as UnknownNamespace
    from livery.strongroom._errors import Unreachable as Unreachable
    from livery.strongroom._errors import WriteOnceRefused as WriteOnceRefused
    from livery.strongroom._formats._annotation import Annotation as Annotation
    from livery.strongroom._formats._annotation import AnnotationRule as AnnotationRule
    from livery.strongroom._formats._escape import NAME_BUDGET as NAME_BUDGET
    from livery.strongroom._formats._manifest import LAYOUT_VERSION as LAYOUT_VERSION
    from livery.strongroom._formats._manifest import MANIFEST_NAME as MANIFEST_NAME
    from livery.strongroom._formats._manifest import Manifest as Manifest
    from livery.strongroom._formats._policy import DurabilityMode as DurabilityMode
    from livery.strongroom._formats._policy import HistoryMode as HistoryMode
    from livery.strongroom._formats._policy import MergeMode as MergeMode
    from livery.strongroom._formats._policy import MutationMode as MutationMode
    from livery.strongroom._formats._policy import NamespaceConfig as NamespaceConfig
    from livery.strongroom._formats._policy import StoragePolicy as StoragePolicy
    from livery.strongroom._formats._prolly import SCHEMA_BLOB_MAP as SCHEMA_BLOB_MAP
    from livery.strongroom._formats._prolly import SCHEMA_GENERIC as SCHEMA_GENERIC
    from livery.strongroom._formats._prolly import ProllyChild as ProllyChild
    from livery.strongroom._formats._prolly import ProllyInternal as ProllyInternal
    from livery.strongroom._formats._prolly import ProllyLeaf as ProllyLeaf
    from livery.strongroom._formats._prolly import ProllyNode as ProllyNode
    from livery.strongroom._formats._prolly import (
        decode_prolly_node as decode_prolly_node,
    )
    from livery.strongroom._formats._recipe import ChunkSeg as ChunkSeg
    from livery.strongroom._formats._recipe import HoleSeg as HoleSeg
    from livery.strongroom._formats._recipe import LiteralSeg as LiteralSeg
    from livery.strongroom._formats._recipe import Recipe as Recipe
    from livery.strongroom._formats._recipe import SliceSeg as SliceSeg
    from livery.strongroom._formats._recipe import SpanSeg as SpanSeg
    from livery.strongroom._formats._records import Subject as Subject
    from livery.strongroom._formats._records import SubjectKind as SubjectKind
    from livery.strongroom._formats._records import TierListing as TierListing
    from livery.strongroom._formats._records import Tombstone as Tombstone
    from livery.strongroom._formats._records import ViewConflict as ViewConflict
    from livery.strongroom._formats._records import ViewMarker as ViewMarker
    from livery.strongroom._formats._records import WriterLease as WriterLease
    from livery.strongroom._formats._records import check_timestamp as check_timestamp
    from livery.strongroom._formats._tree import ConflictTerm as ConflictTerm
    from livery.strongroom._formats._tree import (
        simplify_conflict_terms as simplify_conflict_terms,
    )
    from livery.strongroom._formats._version import Version as Version
    from livery.strongroom._merge import MergeResult as MergeResult
    from livery.strongroom._objects import ObjectEngine as ObjectEngine
    from livery.strongroom._objects import ObjectStat as ObjectStat
    from livery.strongroom._objects import RecipeStream as RecipeStream
    from livery.strongroom._objects import (
        ingest_chunked_stream as ingest_chunked_stream,
    )
    from livery.strongroom._prolly_map import PROLLY_MISSING as PROLLY_MISSING
    from livery.strongroom._prolly_map import BlockStore as BlockStore
    from livery.strongroom._prolly_map import DiffEntry as DiffEntry
    from livery.strongroom._prolly_map import EngineBlockStore as EngineBlockStore
    from livery.strongroom._prolly_map import ProllyMissing as ProllyMissing
    from livery.strongroom._prolly_map import (
        prolly_apply_mutations as prolly_apply_mutations,
    )
    from livery.strongroom._prolly_map import (
        prolly_build_from_sorted as prolly_build_from_sorted,
    )
    from livery.strongroom._prolly_map import prolly_diff as prolly_diff
    from livery.strongroom._prolly_map import prolly_get as prolly_get
    from livery.strongroom._prolly_map import prolly_merge as prolly_merge
    from livery.strongroom._prolly_map import prolly_range_iter as prolly_range_iter
    from livery.strongroom._refs import RefEngine as RefEngine
    from livery.strongroom._rungs import RUNGS as RUNGS
    from livery.strongroom._rungs import MadeRung as MadeRung
    from livery.strongroom._rungs import Rung as Rung
    from livery.strongroom._rungs import RungUnavailable as RungUnavailable
    from livery.strongroom._sources import FillPolicy as FillPolicy
    from livery.strongroom._sources import FolderSource as FolderSource
    from livery.strongroom._sources import HttpSource as HttpSource
    from livery.strongroom._sources import OriginHint as OriginHint
    from livery.strongroom._sources import Progress as Progress
    from livery.strongroom._sources import Source as Source
    from livery.strongroom._sources import fetch_url as fetch_url
    from livery.strongroom._store import MUTATION_CLASSES as MUTATION_CLASSES
    from livery.strongroom._store import Clock as Clock
    from livery.strongroom._store import DropReport as DropReport
    from livery.strongroom._store import Entry as Entry
    from livery.strongroom._store import EntryKind as EntryKind
    from livery.strongroom._store import Landed as Landed
    from livery.strongroom._store import Link as Link
    from livery.strongroom._store import MutationClass as MutationClass
    from livery.strongroom._store import Namespace as Namespace
    from livery.strongroom._store import NamespaceOp as NamespaceOp
    from livery.strongroom._store import ObjectState as ObjectState
    from livery.strongroom._store import RefRecord as RefRecord
    from livery.strongroom._store import ScrubReport as ScrubReport
    from livery.strongroom._store import ShedReport as ShedReport
    from livery.strongroom._store import Store as Store
    from livery.strongroom._store import SweepReport as SweepReport
    from livery.strongroom._store import Tree as Tree
    from livery.strongroom._store import ViewEntry as ViewEntry
    from livery.strongroom._store import ViewRecord as ViewRecord
    from livery.strongroom._store import now as now
    from livery.strongroom._store import silent as silent
    from livery.strongroom._sweep import SweepResult as SweepResult
    from livery.strongroom._sweep import sweep as sweep
    from livery.strongroom._tier import Grant as Grant
    from livery.strongroom._tier import ObjectMeta as ObjectMeta
    from livery.strongroom._tier import PolicyDenied as PolicyDenied
    from livery.strongroom._tier import TierBackend as TierBackend
    from livery.strongroom._tier import TierCapabilities as TierCapabilities
    from livery.strongroom._views import ViewStatus as ViewStatus

__version__: str = _distribution_version("livery-strongroom")

_EXPORTS: dict[str, tuple[str, str]] = {
    "ALGORITHMS": ("livery.strongroom._digest", "ALGORITHMS"),
    "LAYOUT_VERSION": ("livery.strongroom._formats._manifest", "LAYOUT_VERSION"),
    "MANIFEST_NAME": ("livery.strongroom._formats._manifest", "MANIFEST_NAME"),
    "MUTATION_CLASSES": ("livery.strongroom._store", "MUTATION_CLASSES"),
    "NAME_BUDGET": ("livery.strongroom._formats._escape", "NAME_BUDGET"),
    "RUNGS": ("livery.strongroom._rungs", "RUNGS"),
    "SHA256": ("livery.strongroom._digest", "SHA256"),
    "Algorithm": ("livery.strongroom._digest", "Algorithm"),
    "Annotation": ("livery.strongroom._formats._annotation", "Annotation"),
    "AnnotationRule": ("livery.strongroom._formats._annotation", "AnnotationRule"),
    "BlockStore": ("livery.strongroom._prolly_map", "BlockStore"),
    "ChunkSeg": ("livery.strongroom._formats._recipe", "ChunkSeg"),
    "Clock": ("livery.strongroom._store", "Clock"),
    "CompactResult": ("livery.strongroom._compact", "CompactResult"),
    "ConflictTerm": ("livery.strongroom._formats._tree", "ConflictTerm"),
    "DiffEntry": ("livery.strongroom._prolly_map", "DiffEntry"),
    "Digest": ("livery.strongroom._digest", "Digest"),
    "DropReport": ("livery.strongroom._store", "DropReport"),
    "DurabilityMode": ("livery.strongroom._formats._policy", "DurabilityMode"),
    "EngineBlockStore": ("livery.strongroom._prolly_map", "EngineBlockStore"),
    "Entry": ("livery.strongroom._store", "Entry"),
    "EntryKind": ("livery.strongroom._store", "EntryKind"),
    "ErasedObject": ("livery.strongroom._errors", "ErasedObject"),
    "FakeTierBackend": ("livery.strongroom._backends._fake", "FakeTierBackend"),
    "FillPolicy": ("livery.strongroom._sources", "FillPolicy"),
    "FolderSource": ("livery.strongroom._sources", "FolderSource"),
    "FormatError": ("livery.strongroom._errors", "FormatError"),
    "Grant": ("livery.strongroom._tier", "Grant"),
    "HashConstructor": ("livery.strongroom._digest", "HashConstructor"),
    "Hasher": ("livery.strongroom._digest", "Hasher"),
    "HistoryMode": ("livery.strongroom._formats._policy", "HistoryMode"),
    "HoleSeg": ("livery.strongroom._formats._recipe", "HoleSeg"),
    "HttpSource": ("livery.strongroom._sources", "HttpSource"),
    "HttpTierBackend": ("livery.strongroom._backends._http", "HttpTierBackend"),
    "ImportReport": ("livery.strongroom._bundle", "ImportReport"),
    "IntegrityError": ("livery.strongroom._errors", "IntegrityError"),
    "Landed": ("livery.strongroom._store", "Landed"),
    "Link": ("livery.strongroom._store", "Link"),
    "LiteralSeg": ("livery.strongroom._formats._recipe", "LiteralSeg"),
    "LocalTierBackend": ("livery.strongroom._backends._local", "LocalTierBackend"),
    "LockTimeout": ("livery.strongroom._errors", "LockTimeout"),
    "MadeRung": ("livery.strongroom._rungs", "MadeRung"),
    "Manifest": ("livery.strongroom._formats._manifest", "Manifest"),
    "ManifestError": ("livery.strongroom._errors", "ManifestError"),
    "MergeMode": ("livery.strongroom._formats._policy", "MergeMode"),
    "MergeResult": ("livery.strongroom._merge", "MergeResult"),
    "MissingObject": ("livery.strongroom._errors", "MissingObject"),
    "MutationClass": ("livery.strongroom._store", "MutationClass"),
    "MutationMode": ("livery.strongroom._formats._policy", "MutationMode"),
    "Namespace": ("livery.strongroom._store", "Namespace"),
    "NamespaceConfig": ("livery.strongroom._formats._policy", "NamespaceConfig"),
    "NamespaceOp": ("livery.strongroom._store", "NamespaceOp"),
    "NotFastForward": ("livery.strongroom._errors", "NotFastForward"),
    "ObjectEngine": ("livery.strongroom._objects", "ObjectEngine"),
    "ObjectMeta": ("livery.strongroom._tier", "ObjectMeta"),
    "ObjectStat": ("livery.strongroom._objects", "ObjectStat"),
    "ObjectState": ("livery.strongroom._store", "ObjectState"),
    "OriginHint": ("livery.strongroom._sources", "OriginHint"),
    "PROLLY_MISSING": ("livery.strongroom._prolly_map", "PROLLY_MISSING"),
    "PolicyDenied": ("livery.strongroom._tier", "PolicyDenied"),
    "Progress": ("livery.strongroom._sources", "Progress"),
    "ProllyChild": ("livery.strongroom._formats._prolly", "ProllyChild"),
    "ProllyInternal": ("livery.strongroom._formats._prolly", "ProllyInternal"),
    "ProllyLeaf": ("livery.strongroom._formats._prolly", "ProllyLeaf"),
    "ProllyMissing": ("livery.strongroom._prolly_map", "ProllyMissing"),
    "ProllyNode": ("livery.strongroom._formats._prolly", "ProllyNode"),
    "Recipe": ("livery.strongroom._formats._recipe", "Recipe"),
    "RecipeStream": ("livery.strongroom._objects", "RecipeStream"),
    "RefConflict": ("livery.strongroom._errors", "RefConflict"),
    "RefEngine": ("livery.strongroom._refs", "RefEngine"),
    "RefProtected": ("livery.strongroom._errors", "RefProtected"),
    "RefRecord": ("livery.strongroom._store", "RefRecord"),
    "Rung": ("livery.strongroom._rungs", "Rung"),
    "RungUnavailable": ("livery.strongroom._rungs", "RungUnavailable"),
    "SCHEMA_BLOB_MAP": ("livery.strongroom._formats._prolly", "SCHEMA_BLOB_MAP"),
    "SCHEMA_GENERIC": ("livery.strongroom._formats._prolly", "SCHEMA_GENERIC"),
    "ScrubReport": ("livery.strongroom._store", "ScrubReport"),
    "ShedReport": ("livery.strongroom._store", "ShedReport"),
    "SliceSeg": ("livery.strongroom._formats._recipe", "SliceSeg"),
    "Source": ("livery.strongroom._sources", "Source"),
    "SpanSeg": ("livery.strongroom._formats._recipe", "SpanSeg"),
    "StoragePolicy": ("livery.strongroom._formats._policy", "StoragePolicy"),
    "Store": ("livery.strongroom._store", "Store"),
    "StoreError": ("livery.strongroom._errors", "StoreError"),
    "Subject": ("livery.strongroom._formats._records", "Subject"),
    "SubjectKind": ("livery.strongroom._formats._records", "SubjectKind"),
    "SweepReport": ("livery.strongroom._store", "SweepReport"),
    "SweepResult": ("livery.strongroom._sweep", "SweepResult"),
    "TierBackend": ("livery.strongroom._tier", "TierBackend"),
    "TierCapabilities": ("livery.strongroom._tier", "TierCapabilities"),
    "TierListing": ("livery.strongroom._formats._records", "TierListing"),
    "Tombstone": ("livery.strongroom._formats._records", "Tombstone"),
    "Tree": ("livery.strongroom._store", "Tree"),
    "TreeDiffEntry": ("livery.strongroom._diff", "TreeDiffEntry"),
    "UnknownNamespace": ("livery.strongroom._errors", "UnknownNamespace"),
    "Unreachable": ("livery.strongroom._errors", "Unreachable"),
    "Version": ("livery.strongroom._formats._version", "Version"),
    "ViewConflict": ("livery.strongroom._formats._records", "ViewConflict"),
    "ViewEntry": ("livery.strongroom._store", "ViewEntry"),
    "ViewMarker": ("livery.strongroom._formats._records", "ViewMarker"),
    "ViewRecord": ("livery.strongroom._store", "ViewRecord"),
    "ViewStatus": ("livery.strongroom._views", "ViewStatus"),
    "WriteOnceRefused": ("livery.strongroom._errors", "WriteOnceRefused"),
    "WriterLease": ("livery.strongroom._formats._records", "WriterLease"),
    "check_timestamp": ("livery.strongroom._formats._records", "check_timestamp"),
    "compact": ("livery.strongroom._compact", "compact"),
    "decode_prolly_node": ("livery.strongroom._formats._prolly", "decode_prolly_node"),
    "digest_of": ("livery.strongroom._digest", "digest_of"),
    "digest_stream": ("livery.strongroom._digest", "digest_stream"),
    "fetch_url": ("livery.strongroom._sources", "fetch_url"),
    "ingest_chunked_stream": ("livery.strongroom._objects", "ingest_chunked_stream"),
    "now": ("livery.strongroom._store", "now"),
    "prolly_apply_mutations": ("livery.strongroom._prolly_map", "apply_mutations"),
    "prolly_build_from_sorted": ("livery.strongroom._prolly_map", "build_from_sorted"),
    "prolly_diff": ("livery.strongroom._prolly_map", "diff"),
    "prolly_get": ("livery.strongroom._prolly_map", "get"),
    "prolly_merge": ("livery.strongroom._prolly_map", "merge"),
    "prolly_range_iter": ("livery.strongroom._prolly_map", "range_iter"),
    "silent": ("livery.strongroom._store", "silent"),
    "simplify_conflict_terms": (
        "livery.strongroom._formats._tree",
        "simplify_conflict_terms",
    ),
    "sweep": ("livery.strongroom._sweep", "sweep"),
}

__all__ = [
    "ALGORITHMS",
    "LAYOUT_VERSION",
    "MANIFEST_NAME",
    "MUTATION_CLASSES",
    "NAME_BUDGET",
    "PROLLY_MISSING",
    "RUNGS",
    "SCHEMA_BLOB_MAP",
    "SCHEMA_GENERIC",
    "SHA256",
    "Algorithm",
    "Annotation",
    "AnnotationRule",
    "BlockStore",
    "ChunkSeg",
    "Clock",
    "CompactResult",
    "ConflictTerm",
    "DiffEntry",
    "Digest",
    "DropReport",
    "DurabilityMode",
    "EngineBlockStore",
    "Entry",
    "EntryKind",
    "ErasedObject",
    "FakeTierBackend",
    "FillPolicy",
    "FolderSource",
    "FormatError",
    "Grant",
    "HashConstructor",
    "Hasher",
    "HistoryMode",
    "HoleSeg",
    "HttpSource",
    "HttpTierBackend",
    "ImportReport",
    "IntegrityError",
    "Landed",
    "Link",
    "LiteralSeg",
    "LocalTierBackend",
    "LockTimeout",
    "MadeRung",
    "Manifest",
    "ManifestError",
    "MergeMode",
    "MergeResult",
    "MissingObject",
    "MutationClass",
    "MutationMode",
    "Namespace",
    "NamespaceConfig",
    "NamespaceOp",
    "NotFastForward",
    "ObjectEngine",
    "ObjectMeta",
    "ObjectStat",
    "ObjectState",
    "OriginHint",
    "PolicyDenied",
    "Progress",
    "ProllyChild",
    "ProllyInternal",
    "ProllyLeaf",
    "ProllyMissing",
    "ProllyNode",
    "Recipe",
    "RecipeStream",
    "RefConflict",
    "RefEngine",
    "RefProtected",
    "RefRecord",
    "Rung",
    "RungUnavailable",
    "ScrubReport",
    "ShedReport",
    "SliceSeg",
    "Source",
    "SpanSeg",
    "StoragePolicy",
    "Store",
    "StoreError",
    "Subject",
    "SubjectKind",
    "SweepReport",
    "SweepResult",
    "TierBackend",
    "TierCapabilities",
    "TierListing",
    "Tombstone",
    "Tree",
    "TreeDiffEntry",
    "UnknownNamespace",
    "Unreachable",
    "Version",
    "ViewConflict",
    "ViewEntry",
    "ViewMarker",
    "ViewRecord",
    "ViewStatus",
    "WriteOnceRefused",
    "WriterLease",
    "__version__",
    "cbor",
    "check_timestamp",
    "compact",
    "decode_prolly_node",
    "digest_of",
    "digest_stream",
    "fetch_url",
    "ingest_chunked_stream",
    "now",
    "prolly_apply_mutations",
    "prolly_build_from_sorted",
    "prolly_diff",
    "prolly_get",
    "prolly_merge",
    "prolly_range_iter",
    "silent",
    "simplify_conflict_terms",
    "sweep",
    "testing",
]


def __getattr__(name: str) -> object:
    if name in ("cbor", "testing"):
        import importlib

        value = importlib.import_module(f"livery.strongroom.{name}")
        globals()[name] = value
        return value
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    import importlib

    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *__all__])
