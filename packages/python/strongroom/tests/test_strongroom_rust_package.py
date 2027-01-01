"""The public names, the version, and how the module loads."""

from __future__ import annotations

import ast
import importlib.metadata
import inspect
import subprocess
import sys
from pathlib import Path

import livery.strongroom_rust as sr
from livery.strongroom_rust import _native

SOURCE = Path(__file__).resolve().parents[1] / "src" / "livery" / "strongroom_rust"

PUBLIC = {
    "Algorithm",
    "Annotation",
    "AnnotationRule",
    "BackingSlice",
    "BinaryReader",
    "CborValue",
    "CollectedTree",
    "CompactReport",
    "ConflictChoice",
    "ConflictTerm",
    "DEFAULT_CHUNK_THRESHOLD",
    "DIGEST_SIZE",
    "DiffEntry",
    "DiffKind",
    "Digest",
    "DigestLike",
    "DigestMap",
    "DirKind",
    "DiskEntryKind",
    "DurabilityMode",
    "EntryKind",
    "ErasedObject",
    "ErrorCode",
    "EvictScope",
    "FetchedResponse",
    "FillPolicy",
    "FilterDecision",
    "FolderSource",
    "FormatError",
    "FormatErrorKind",
    "GlobWalkFilter",
    "Grant",
    "HistoryMode",
    "HttpMethod",
    "HttpSource",
    "HttpTier",
    "ImportReport",
    "IntegrityError",
    "LocalTier",
    "LockTimeout",
    "MAGIC_ANNOTATION",
    "MAGIC_PROLLY",
    "MAGIC_TREE",
    "MAGIC_VERSION",
    "MANIFEST_NAME",
    "MAX_FLAT_TREE_BYTES",
    "MAX_FLAT_TREE_ENTRIES",
    "Manifest",
    "ManifestError",
    "Map",
    "MapKind",
    "MapMutation",
    "MemoryTier",
    "MergeMode",
    "MergeResult",
    "MissingObject",
    "MutationMode",
    "Namespace",
    "NamespaceConfig",
    "NamespaceOp",
    "NotFastForward",
    "ObjectLocation",
    "ObjectMeta",
    "ObjectReader",
    "ObjectStat",
    "ObjectState",
    "OriginHint",
    "PathLike",
    "PolicyDenied",
    "Profile",
    "Quarantine",
    "QuarantinedPath",
    "ReadableBuffer",
    "RefCandidate",
    "RefConflict",
    "RefEntry",
    "RefExpect",
    "RefProtected",
    "STORE_ID_SIZE",
    "ScrubReport",
    "Source",
    "SourceLimits",
    "StoragePolicy",
    "Store",
    "StoreError",
    "StoreIOError",
    "Subject",
    "SubjectKind",
    "SweepReport",
    "Tier",
    "TierCapabilities",
    "TierListing",
    "TierReadRequest",
    "TierWrite",
    "Tombstone",
    "Tree",
    "TreeDiffEntry",
    "TreeEntry",
    "UnescapeMode",
    "UnknownNamespace",
    "Unreachable",
    "VIEW_MARKER_NAME",
    "Version",
    "View",
    "ViewConflict",
    "ViewMarker",
    "ViewRecord",
    "ViewSettings",
    "ViewStats",
    "ViewStatus",
    "WalkFilter",
    "WritableBuffer",
    "WriteBatch",
    "WriteOnceRefused",
    "__version__",
    "digest_of",
    "digest_stream",
    "escape_siblings",
    "fetch_url",
    "resolve_annotation_claims",
    "unescape_name",
    "validate_tier_key",
}


def test_the_version_is_that_of_the_distribution() -> None:
    assert sr.__version__ == importlib.metadata.version("livery-strongroom-rust")


def test_the_public_names_are_pinned() -> None:
    assert set(sr.__all__) == PUBLIC
    for name in PUBLIC:
        assert hasattr(sr, name), name


def test_every_other_module_is_private() -> None:
    modules = {path.stem for path in SOURCE.glob("*.py")} - {"__init__"}
    assert modules
    assert all(name.startswith("_") for name in modules)


def test_the_compiled_module_has_nothing_that_the_package_hides() -> None:
    hidden = {name for name in dir(_native) if not name.startswith("_")} - PUBLIC
    assert hidden == set()


def test_the_stub_documents_every_public_name() -> None:
    stub = ast.parse((SOURCE / "_native.pyi").read_text("utf-8"))
    for node in ast.walk(stub):
        if isinstance(node, ast.ClassDef | ast.FunctionDef):
            assert ast.get_docstring(node), f"{node.name} at line {node.lineno}"


def test_classes_say_where_they_are_imported_from() -> None:
    for name in PUBLIC:
        value = getattr(sr, name)
        if inspect.isclass(value) and value.__module__.endswith("strongroom_rust"):
            assert getattr(sr, value.__name__) is value


def test_the_module_does_not_turn_the_gil_on() -> None:
    code = (
        "import sys, livery.strongroom_rust;"
        "print(getattr(sys, '_is_gil_enabled', lambda: True)())"
    )
    before = getattr(sys, "_is_gil_enabled", lambda: True)()
    result = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == str(before)
