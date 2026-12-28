"""The pinned tool store over strongroom.

A record names a tool, every version tracked, and per version and host
the artifact's URL and sha256 with the deployment resolved through the
record's layers; the store lands the artifact by that digest, extracts
it, collects it as a tree, and names the tree under
`tools/<name>@<version>` in a machine-wide strongroom store whose home
this package lays out; a checkout's bin directory links the
executables, and a delta says what to put on PATH.

Reach for [livery.toolroom.env.Record][] to read a record,
[livery.toolroom.env.resolve][] for one host's deployment,
[livery.toolroom.env.surface_at][] for one version's command line,
[livery.toolroom.env.Catalogue][] for what a consumer resolves against,
[livery.toolroom.env.resolve_lock][] for the repository's lock,
[livery.toolroom.env.read_table][] for a directory's `[toolroom]` table,
[livery.toolroom.env.Home][] for the store's directories, and
[livery.toolroom.env.Store][] to install, link, emit and fetch.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module on first use, so a program
# that needs one name never pays for the modules it does not touch.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.toolroom.env._catalogue import BUILD_FILE as BUILD_FILE
    from livery.toolroom.env._catalogue import DEFAULT_INDEX as DEFAULT_INDEX
    from livery.toolroom.env._catalogue import DEFAULT_INDEX_KEY as DEFAULT_INDEX_KEY
    from livery.toolroom.env._catalogue import (
        DEFAULT_INDEX_KEYS as DEFAULT_INDEX_KEYS,
    )
    from livery.toolroom.env._catalogue import POINTER as POINTER
    from livery.toolroom.env._catalogue import Catalogue as Catalogue
    from livery.toolroom.env._catalogue import CatalogueError as CatalogueError
    from livery.toolroom.env._catalogue import Listed as Listed
    from livery.toolroom.env._catalogue import build_current as build_current
    from livery.toolroom.env._catalogue import index_label as index_label
    from livery.toolroom.env._catalogue import index_source as index_source
    from livery.toolroom.env._catalogue import is_records as is_records
    from livery.toolroom.env._catalogue import read_pointer as read_pointer
    from livery.toolroom.env._catalogue import records_source as records_source
    from livery.toolroom.env._catalogue import source_mark as source_mark
    from livery.toolroom.env._catalogue import (
        sources_from_table as sources_from_table,
    )
    from livery.toolroom.env._engine import DEFAULT_WORKERS as DEFAULT_WORKERS
    from livery.toolroom.env._engine import LINKS as LINKS
    from livery.toolroom.env._engine import DamagedView as DamagedView
    from livery.toolroom.env._engine import Delta as Delta
    from livery.toolroom.env._engine import Ensured as Ensured
    from livery.toolroom.env._engine import Event as Event
    from livery.toolroom.env._engine import Fetched as Fetched
    from livery.toolroom.env._engine import Progress as Progress
    from livery.toolroom.env._engine import Store as Store
    from livery.toolroom.env._engine import StoreError as StoreError
    from livery.toolroom.env._engine import SupplyRequest as SupplyRequest
    from livery.toolroom.env._engine import SupplyResult as SupplyResult
    from livery.toolroom.env._engine import bun_global_project as bun_global_project
    from livery.toolroom.env._engine import npm_cli as npm_cli
    from livery.toolroom.env._engine import silent as silent
    from livery.toolroom.env._env import DEFAULT_ENV_DIR as DEFAULT_ENV_DIR
    from livery.toolroom.env._env import ENV_META as ENV_META
    from livery.toolroom.env._env import ENV_SCHEMA as ENV_SCHEMA
    from livery.toolroom.env._env import LEGACY_ENV_DIR as LEGACY_ENV_DIR
    from livery.toolroom.env._env import LEGACY_ENV_META as LEGACY_ENV_META
    from livery.toolroom.env._env import RECEIPT_SCHEMA as RECEIPT_SCHEMA
    from livery.toolroom.env._env import STUBS_META as STUBS_META
    from livery.toolroom.env._env import Env as Env
    from livery.toolroom.env._env import EnvError as EnvError
    from livery.toolroom.env._env import Materialised as Materialised
    from livery.toolroom.env._env import ToolReceipt as ToolReceipt
    from livery.toolroom.env._env import mode_of as mode_of
    from livery.toolroom.env._env import receipt_gap as receipt_gap
    from livery.toolroom.env._fetch import FetchError as FetchError
    from livery.toolroom.env._fetch import UnpackError as UnpackError
    from livery.toolroom.env._fetch import api_headers as api_headers
    from livery.toolroom.env._fetch import fetch_bytes as fetch_bytes
    from livery.toolroom.env._fetch import fetch_file as fetch_file
    from livery.toolroom.env._fetch import fetch_json as fetch_json
    from livery.toolroom.env._fetch import unpack as unpack
    from livery.toolroom.env._fingerprint import tree_fingerprint as tree_fingerprint
    from livery.toolroom.env._graph import resolve_graph as resolve_graph
    from livery.toolroom.env._graph import resolve_npm_graph as resolve_npm_graph
    from livery.toolroom.env._graph import resolve_pypi_graph as resolve_pypi_graph
    from livery.toolroom.env._graph import runtime_of as runtime_of
    from livery.toolroom.env._graph import with_graphs as with_graphs
    from livery.toolroom.env._home import CACHE_DIRS as CACHE_DIRS
    from livery.toolroom.env._home import LAYOUT_VERSION as LAYOUT_VERSION
    from livery.toolroom.env._home import TOOLS as TOOLS
    from livery.toolroom.env._home import URLS as URLS
    from livery.toolroom.env._home import Home as Home
    from livery.toolroom.env._lock import GRAPH_FORMATS as GRAPH_FORMATS
    from livery.toolroom.env._lock import LOCK_FILE as LOCK_FILE
    from livery.toolroom.env._lock import Graph as Graph
    from livery.toolroom.env._lock import Lock as Lock
    from livery.toolroom.env._lock import Locked as Locked
    from livery.toolroom.env._lock import LockError as LockError
    from livery.toolroom.env._lock import Requirement as Requirement
    from livery.toolroom.env._lock import resolve_lock as resolve_lock
    from livery.toolroom.env._record import ARCHES as ARCHES
    from livery.toolroom.env._record import ARCHIVE_SUFFIXES as ARCHIVE_SUFFIXES
    from livery.toolroom.env._record import DOWNLOAD_KINDS as DOWNLOAD_KINDS
    from livery.toolroom.env._record import FORMATS as FORMATS
    from livery.toolroom.env._record import HOSTS as HOSTS
    from livery.toolroom.env._record import KINDS as KINDS
    from livery.toolroom.env._record import LAYOUT_KEYS as LAYOUT_KEYS
    from livery.toolroom.env._record import MODES as MODES
    from livery.toolroom.env._record import OPTION_KEYS as OPTION_KEYS
    from livery.toolroom.env._record import PACKAGE_VAR as PACKAGE_VAR
    from livery.toolroom.env._record import PLATFORMS as PLATFORMS
    from livery.toolroom.env._record import RECORD_SUFFIX as RECORD_SUFFIX
    from livery.toolroom.env._record import RUNTIMES as RUNTIMES
    from livery.toolroom.env._record import SURFACE_PLATFORMS as SURFACE_PLATFORMS
    from livery.toolroom.env._record import VERB_KEYS as VERB_KEYS
    from livery.toolroom.env._record import VERIFY_METHODS as VERIFY_METHODS
    from livery.toolroom.env._record import VERSION_VAR as VERSION_VAR
    from livery.toolroom.env._record import Artifact as Artifact
    from livery.toolroom.env._record import Component as Component
    from livery.toolroom.env._record import Delta as RecordDelta
    from livery.toolroom.env._record import Deployment as Deployment
    from livery.toolroom.env._record import Layout as Layout
    from livery.toolroom.env._record import Observation as Observation
    from livery.toolroom.env._record import Record as Record
    from livery.toolroom.env._record import RecordError as RecordError
    from livery.toolroom.env._record import Surface as Surface
    from livery.toolroom.env._record import artifact_format as artifact_format
    from livery.toolroom.env._record import default_mode as default_mode
    from livery.toolroom.env._record import export_schema as export_schema
    from livery.toolroom.env._record import host_key as host_key
    from livery.toolroom.env._record import observations as observations
    from livery.toolroom.env._record import origin_matches as origin_matches
    from livery.toolroom.env._record import records_in as records_in
    from livery.toolroom.env._record import resolve as resolve
    from livery.toolroom.env._record import schema as schema
    from livery.toolroom.env._record import surface_at as surface_at
    from livery.toolroom.env._record import validate as validate
    from livery.toolroom.env._record import version_key as version_key
    from livery.toolroom.env._requirement import Scope as Scope
    from livery.toolroom.env._requirement import Spec as Spec
    from livery.toolroom.env._requirement import SpecError as SpecError
    from livery.toolroom.env._signing import KEY_PREFIX as KEY_PREFIX
    from livery.toolroom.env._signing import KEYS_FILE as KEYS_FILE
    from livery.toolroom.env._signing import KEYS_SCHEMA as KEYS_SCHEMA
    from livery.toolroom.env._signing import SIGNATURE_ALG as SIGNATURE_ALG
    from livery.toolroom.env._signing import (
        SK_DEFAULT_APPLICATION as SK_DEFAULT_APPLICATION,
    )
    from livery.toolroom.env._signing import SK_KEY_PREFIX as SK_KEY_PREFIX
    from livery.toolroom.env._signing import SK_SIGNATURE_ALG as SK_SIGNATURE_ALG
    from livery.toolroom.env._signing import SSH_SIGNATURE_ALG as SSH_SIGNATURE_ALG
    from livery.toolroom.env._signing import (
        SSHSIG_KEYS_NAMESPACE as SSHSIG_KEYS_NAMESPACE,
    )
    from livery.toolroom.env._signing import (
        SSHSIG_POINTER_NAMESPACE as SSHSIG_POINTER_NAMESPACE,
    )
    from livery.toolroom.env._signing import DelegatedKey as DelegatedKey
    from livery.toolroom.env._signing import SignatureError as SignatureError
    from livery.toolroom.env._signing import attach_sk_sshsig as attach_sk_sshsig
    from livery.toolroom.env._signing import attach_sshsig as attach_sshsig
    from livery.toolroom.env._signing import (
        build_sk_sshsig_blob as build_sk_sshsig_blob,
    )
    from livery.toolroom.env._signing import (
        build_ssh_sshsig_blob as build_ssh_sshsig_blob,
    )
    from livery.toolroom.env._signing import decode_public_key as decode_public_key
    from livery.toolroom.env._signing import (
        decode_sk_public_key as decode_sk_public_key,
    )
    from livery.toolroom.env._signing import ed25519_public_key as ed25519_public_key
    from livery.toolroom.env._signing import ed25519_sign as ed25519_sign
    from livery.toolroom.env._signing import ed25519_verify as ed25519_verify
    from livery.toolroom.env._signing import encode_public_key as encode_public_key
    from livery.toolroom.env._signing import (
        encode_sk_public_key as encode_sk_public_key,
    )
    from livery.toolroom.env._signing import (
        extract_sshsig_blob as extract_sshsig_blob,
    )
    from livery.toolroom.env._signing import generate_keypair as generate_keypair
    from livery.toolroom.env._signing import key_id as key_id
    from livery.toolroom.env._signing import (
        parse_openssh_public_key as parse_openssh_public_key,
    )
    from livery.toolroom.env._signing import parse_root_keys as parse_root_keys
    from livery.toolroom.env._signing import sign_document as sign_document
    from livery.toolroom.env._signing import sign_keys_document as sign_keys_document
    from livery.toolroom.env._signing import (
        validate_public_key as validate_public_key,
    )
    from livery.toolroom.env._signing import (
        verify_keys_document as verify_keys_document,
    )
    from livery.toolroom.env._signing import verify_pointer as verify_pointer
    from livery.toolroom.env._signing import verify_sk_sshsig as verify_sk_sshsig
    from livery.toolroom.env._signing import verify_ssh_sshsig as verify_ssh_sshsig
    from livery.toolroom.env._table import CONFIG_FILES as CONFIG_FILES
    from livery.toolroom.env._table import SCHEMA_FRAGMENT as SCHEMA_FRAGMENT
    from livery.toolroom.env._table import TABLE as TABLE
    from livery.toolroom.env._table import TableError as TableError
    from livery.toolroom.env._table import (
        parse_exclude_newer as parse_exclude_newer,
    )
    from livery.toolroom.env._table import parse_hosts as parse_hosts
    from livery.toolroom.env._table import read_table as read_table
    from livery.toolroom.env._table import validate_table as validate_table
    from livery.toolroom.env._trampoline import is_script_target as is_script_target
    from livery.toolroom.env._trampoline import read_trampoline as read_trampoline
    from livery.toolroom.env._trampoline import write_trampoline as write_trampoline

__all__ = [
    "ARCHES",
    "ARCHIVE_SUFFIXES",
    "BUILD_FILE",
    "CACHE_DIRS",
    "CONFIG_FILES",
    "DEFAULT_ENV_DIR",
    "DEFAULT_INDEX",
    "DEFAULT_INDEX_KEY",
    "DEFAULT_INDEX_KEYS",
    "DEFAULT_WORKERS",
    "DOWNLOAD_KINDS",
    "ENV_META",
    "ENV_SCHEMA",
    "FORMATS",
    "GRAPH_FORMATS",
    "HOSTS",
    "KEYS_FILE",
    "KEYS_SCHEMA",
    "KEY_PREFIX",
    "KINDS",
    "LAYOUT_KEYS",
    "LAYOUT_VERSION",
    "LEGACY_ENV_DIR",
    "LEGACY_ENV_META",
    "LINKS",
    "LOCK_FILE",
    "MODES",
    "OPTION_KEYS",
    "PACKAGE_VAR",
    "PLATFORMS",
    "POINTER",
    "RECEIPT_SCHEMA",
    "RECORD_SUFFIX",
    "RUNTIMES",
    "SCHEMA_FRAGMENT",
    "SIGNATURE_ALG",
    "SK_DEFAULT_APPLICATION",
    "SK_KEY_PREFIX",
    "SK_SIGNATURE_ALG",
    "SSHSIG_KEYS_NAMESPACE",
    "SSHSIG_POINTER_NAMESPACE",
    "SSH_SIGNATURE_ALG",
    "STUBS_META",
    "SURFACE_PLATFORMS",
    "TABLE",
    "TOOLS",
    "URLS",
    "VERB_KEYS",
    "VERIFY_METHODS",
    "VERSION_VAR",
    "Artifact",
    "Catalogue",
    "CatalogueError",
    "Component",
    "DamagedView",
    "DelegatedKey",
    "Delta",
    "Deployment",
    "Ensured",
    "Env",
    "EnvError",
    "Event",
    "FetchError",
    "Fetched",
    "Graph",
    "Home",
    "Layout",
    "Listed",
    "Lock",
    "LockError",
    "Locked",
    "Materialised",
    "Observation",
    "Progress",
    "Record",
    "RecordDelta",
    "RecordError",
    "Requirement",
    "Scope",
    "SignatureError",
    "Spec",
    "SpecError",
    "Store",
    "StoreError",
    "SupplyRequest",
    "SupplyResult",
    "Surface",
    "TableError",
    "ToolReceipt",
    "UnpackError",
    "__version__",
    "api_headers",
    "artifact_format",
    "attach_sk_sshsig",
    "attach_sshsig",
    "build_current",
    "build_sk_sshsig_blob",
    "build_ssh_sshsig_blob",
    "bun_global_project",
    "decode_public_key",
    "decode_sk_public_key",
    "default_mode",
    "ed25519_public_key",
    "ed25519_sign",
    "ed25519_verify",
    "encode_public_key",
    "encode_sk_public_key",
    "export_schema",
    "extract_sshsig_blob",
    "fetch_bytes",
    "fetch_file",
    "fetch_json",
    "generate_keypair",
    "host_key",
    "index_label",
    "index_source",
    "is_records",
    "is_script_target",
    "key_id",
    "mode_of",
    "npm_cli",
    "observations",
    "origin_matches",
    "parse_exclude_newer",
    "parse_hosts",
    "parse_openssh_public_key",
    "parse_root_keys",
    "read_pointer",
    "read_table",
    "read_trampoline",
    "receipt_gap",
    "records_in",
    "records_source",
    "resolve",
    "resolve_graph",
    "resolve_lock",
    "resolve_npm_graph",
    "resolve_pypi_graph",
    "runtime_of",
    "schema",
    "sign_document",
    "sign_keys_document",
    "silent",
    "source_mark",
    "sources_from_table",
    "surface_at",
    "tree_fingerprint",
    "unpack",
    "validate",
    "validate_public_key",
    "validate_table",
    "verify_keys_document",
    "verify_pointer",
    "verify_sk_sshsig",
    "verify_ssh_sshsig",
    "version_key",
    "with_graphs",
    "write_trampoline",
]

__version__: str = _distribution_version("livery-toolroom-env")


# The module and attribute each lazily served name comes from.
_EXPORTS: dict[str, tuple[str, str]] = {
    "ARCHES": ("livery.toolroom.env._record", "ARCHES"),
    "ARCHIVE_SUFFIXES": ("livery.toolroom.env._record", "ARCHIVE_SUFFIXES"),
    "Artifact": ("livery.toolroom.env._record", "Artifact"),
    "BUILD_FILE": ("livery.toolroom.env._catalogue", "BUILD_FILE"),
    "CACHE_DIRS": ("livery.toolroom.env._home", "CACHE_DIRS"),
    "CONFIG_FILES": ("livery.toolroom.env._table", "CONFIG_FILES"),
    "Catalogue": ("livery.toolroom.env._catalogue", "Catalogue"),
    "CatalogueError": ("livery.toolroom.env._catalogue", "CatalogueError"),
    "Component": ("livery.toolroom.env._record", "Component"),
    "DEFAULT_ENV_DIR": ("livery.toolroom.env._env", "DEFAULT_ENV_DIR"),
    "DEFAULT_INDEX": ("livery.toolroom.env._catalogue", "DEFAULT_INDEX"),
    "DEFAULT_INDEX_KEY": ("livery.toolroom.env._catalogue", "DEFAULT_INDEX_KEY"),
    "DEFAULT_INDEX_KEYS": ("livery.toolroom.env._catalogue", "DEFAULT_INDEX_KEYS"),
    "DEFAULT_WORKERS": ("livery.toolroom.env._engine", "DEFAULT_WORKERS"),
    "DOWNLOAD_KINDS": ("livery.toolroom.env._record", "DOWNLOAD_KINDS"),
    "Delta": ("livery.toolroom.env._engine", "Delta"),
    "Deployment": ("livery.toolroom.env._record", "Deployment"),
    "DamagedView": ("livery.toolroom.env._engine", "DamagedView"),
    "DelegatedKey": ("livery.toolroom.env._signing", "DelegatedKey"),
    "ENV_META": ("livery.toolroom.env._env", "ENV_META"),
    "ENV_SCHEMA": ("livery.toolroom.env._env", "ENV_SCHEMA"),
    "Ensured": ("livery.toolroom.env._engine", "Ensured"),
    "Env": ("livery.toolroom.env._env", "Env"),
    "EnvError": ("livery.toolroom.env._env", "EnvError"),
    "Event": ("livery.toolroom.env._engine", "Event"),
    "FORMATS": ("livery.toolroom.env._record", "FORMATS"),
    "FetchError": ("livery.toolroom.env._fetch", "FetchError"),
    "Fetched": ("livery.toolroom.env._engine", "Fetched"),
    "GRAPH_FORMATS": ("livery.toolroom.env._lock", "GRAPH_FORMATS"),
    "Graph": ("livery.toolroom.env._lock", "Graph"),
    "HOSTS": ("livery.toolroom.env._record", "HOSTS"),
    "Home": ("livery.toolroom.env._home", "Home"),
    "KEYS_FILE": ("livery.toolroom.env._signing", "KEYS_FILE"),
    "KEYS_SCHEMA": ("livery.toolroom.env._signing", "KEYS_SCHEMA"),
    "KEY_PREFIX": ("livery.toolroom.env._signing", "KEY_PREFIX"),
    "KINDS": ("livery.toolroom.env._record", "KINDS"),
    "LAYOUT_KEYS": ("livery.toolroom.env._record", "LAYOUT_KEYS"),
    "LAYOUT_VERSION": ("livery.toolroom.env._home", "LAYOUT_VERSION"),
    "LEGACY_ENV_DIR": ("livery.toolroom.env._env", "LEGACY_ENV_DIR"),
    "LEGACY_ENV_META": ("livery.toolroom.env._env", "LEGACY_ENV_META"),
    "LINKS": ("livery.toolroom.env._engine", "LINKS"),
    "LOCK_FILE": ("livery.toolroom.env._lock", "LOCK_FILE"),
    "Layout": ("livery.toolroom.env._record", "Layout"),
    "Listed": ("livery.toolroom.env._catalogue", "Listed"),
    "Lock": ("livery.toolroom.env._lock", "Lock"),
    "LockError": ("livery.toolroom.env._lock", "LockError"),
    "Locked": ("livery.toolroom.env._lock", "Locked"),
    "MODES": ("livery.toolroom.env._record", "MODES"),
    "Materialised": ("livery.toolroom.env._env", "Materialised"),
    "OPTION_KEYS": ("livery.toolroom.env._record", "OPTION_KEYS"),
    "Observation": ("livery.toolroom.env._record", "Observation"),
    "PACKAGE_VAR": ("livery.toolroom.env._record", "PACKAGE_VAR"),
    "PLATFORMS": ("livery.toolroom.env._record", "PLATFORMS"),
    "POINTER": ("livery.toolroom.env._catalogue", "POINTER"),
    "Progress": ("livery.toolroom.env._engine", "Progress"),
    "RECEIPT_SCHEMA": ("livery.toolroom.env._env", "RECEIPT_SCHEMA"),
    "RECORD_SUFFIX": ("livery.toolroom.env._record", "RECORD_SUFFIX"),
    "RUNTIMES": ("livery.toolroom.env._record", "RUNTIMES"),
    "Record": ("livery.toolroom.env._record", "Record"),
    "RecordDelta": ("livery.toolroom.env._record", "Delta"),
    "RecordError": ("livery.toolroom.env._record", "RecordError"),
    "Requirement": ("livery.toolroom.env._lock", "Requirement"),
    "Scope": ("livery.toolroom.env._requirement", "Scope"),
    "Spec": ("livery.toolroom.env._requirement", "Spec"),
    "SpecError": ("livery.toolroom.env._requirement", "SpecError"),
    "SCHEMA_FRAGMENT": ("livery.toolroom.env._table", "SCHEMA_FRAGMENT"),
    "SIGNATURE_ALG": ("livery.toolroom.env._signing", "SIGNATURE_ALG"),
    "STUBS_META": ("livery.toolroom.env._env", "STUBS_META"),
    "SURFACE_PLATFORMS": ("livery.toolroom.env._record", "SURFACE_PLATFORMS"),
    "SignatureError": ("livery.toolroom.env._signing", "SignatureError"),
    "Store": ("livery.toolroom.env._engine", "Store"),
    "StoreError": ("livery.toolroom.env._engine", "StoreError"),
    "SupplyRequest": ("livery.toolroom.env._engine", "SupplyRequest"),
    "SupplyResult": ("livery.toolroom.env._engine", "SupplyResult"),
    "Surface": ("livery.toolroom.env._record", "Surface"),
    "TABLE": ("livery.toolroom.env._table", "TABLE"),
    "TableError": ("livery.toolroom.env._table", "TableError"),
    "TOOLS": ("livery.toolroom.env._home", "TOOLS"),
    "ToolReceipt": ("livery.toolroom.env._env", "ToolReceipt"),
    "URLS": ("livery.toolroom.env._home", "URLS"),
    "UnpackError": ("livery.toolroom.env._fetch", "UnpackError"),
    "VERB_KEYS": ("livery.toolroom.env._record", "VERB_KEYS"),
    "VERIFY_METHODS": ("livery.toolroom.env._record", "VERIFY_METHODS"),
    "VERSION_VAR": ("livery.toolroom.env._record", "VERSION_VAR"),
    "api_headers": ("livery.toolroom.env._fetch", "api_headers"),
    "artifact_format": ("livery.toolroom.env._record", "artifact_format"),
    "build_current": ("livery.toolroom.env._catalogue", "build_current"),
    "bun_global_project": ("livery.toolroom.env._engine", "bun_global_project"),
    "decode_public_key": ("livery.toolroom.env._signing", "decode_public_key"),
    "default_mode": ("livery.toolroom.env._record", "default_mode"),
    "ed25519_public_key": ("livery.toolroom.env._signing", "ed25519_public_key"),
    "ed25519_sign": ("livery.toolroom.env._signing", "ed25519_sign"),
    "ed25519_verify": ("livery.toolroom.env._signing", "ed25519_verify"),
    "encode_public_key": ("livery.toolroom.env._signing", "encode_public_key"),
    "export_schema": ("livery.toolroom.env._record", "export_schema"),
    "fetch_bytes": ("livery.toolroom.env._fetch", "fetch_bytes"),
    "fetch_file": ("livery.toolroom.env._fetch", "fetch_file"),
    "fetch_json": ("livery.toolroom.env._fetch", "fetch_json"),
    "generate_keypair": ("livery.toolroom.env._signing", "generate_keypair"),
    "host_key": ("livery.toolroom.env._record", "host_key"),
    "key_id": ("livery.toolroom.env._signing", "key_id"),
    "npm_cli": ("livery.toolroom.env._engine", "npm_cli"),
    "observations": ("livery.toolroom.env._record", "observations"),
    "origin_matches": ("livery.toolroom.env._record", "origin_matches"),
    "parse_exclude_newer": ("livery.toolroom.env._table", "parse_exclude_newer"),
    "parse_hosts": ("livery.toolroom.env._table", "parse_hosts"),
    "read_pointer": ("livery.toolroom.env._catalogue", "read_pointer"),
    "read_table": ("livery.toolroom.env._table", "read_table"),
    "index_label": ("livery.toolroom.env._catalogue", "index_label"),
    "index_source": ("livery.toolroom.env._catalogue", "index_source"),
    "is_records": ("livery.toolroom.env._catalogue", "is_records"),
    "is_script_target": ("livery.toolroom.env._trampoline", "is_script_target"),
    "mode_of": ("livery.toolroom.env._env", "mode_of"),
    "read_trampoline": ("livery.toolroom.env._trampoline", "read_trampoline"),
    "receipt_gap": ("livery.toolroom.env._env", "receipt_gap"),
    "records_in": ("livery.toolroom.env._record", "records_in"),
    "records_source": ("livery.toolroom.env._catalogue", "records_source"),
    "resolve": ("livery.toolroom.env._record", "resolve"),
    "resolve_graph": ("livery.toolroom.env._graph", "resolve_graph"),
    "resolve_lock": ("livery.toolroom.env._lock", "resolve_lock"),
    "resolve_npm_graph": ("livery.toolroom.env._graph", "resolve_npm_graph"),
    "resolve_pypi_graph": ("livery.toolroom.env._graph", "resolve_pypi_graph"),
    "runtime_of": ("livery.toolroom.env._graph", "runtime_of"),
    "schema": ("livery.toolroom.env._record", "schema"),
    "sign_document": ("livery.toolroom.env._signing", "sign_document"),
    "sign_keys_document": ("livery.toolroom.env._signing", "sign_keys_document"),
    "silent": ("livery.toolroom.env._engine", "silent"),
    "source_mark": ("livery.toolroom.env._catalogue", "source_mark"),
    "sources_from_table": ("livery.toolroom.env._catalogue", "sources_from_table"),
    "surface_at": ("livery.toolroom.env._record", "surface_at"),
    "tree_fingerprint": ("livery.toolroom.env._fingerprint", "tree_fingerprint"),
    "unpack": ("livery.toolroom.env._fetch", "unpack"),
    "validate": ("livery.toolroom.env._record", "validate"),
    "validate_table": ("livery.toolroom.env._table", "validate_table"),
    "verify_keys_document": ("livery.toolroom.env._signing", "verify_keys_document"),
    "verify_pointer": ("livery.toolroom.env._signing", "verify_pointer"),
    "verify_sk_sshsig": ("livery.toolroom.env._signing", "verify_sk_sshsig"),
    "verify_ssh_sshsig": ("livery.toolroom.env._signing", "verify_ssh_sshsig"),
    "SK_DEFAULT_APPLICATION": (
        "livery.toolroom.env._signing",
        "SK_DEFAULT_APPLICATION",
    ),
    "SK_KEY_PREFIX": ("livery.toolroom.env._signing", "SK_KEY_PREFIX"),
    "SK_SIGNATURE_ALG": ("livery.toolroom.env._signing", "SK_SIGNATURE_ALG"),
    "SSH_SIGNATURE_ALG": ("livery.toolroom.env._signing", "SSH_SIGNATURE_ALG"),
    "SSHSIG_KEYS_NAMESPACE": ("livery.toolroom.env._signing", "SSHSIG_KEYS_NAMESPACE"),
    "SSHSIG_POINTER_NAMESPACE": (
        "livery.toolroom.env._signing",
        "SSHSIG_POINTER_NAMESPACE",
    ),
    "attach_sk_sshsig": ("livery.toolroom.env._signing", "attach_sk_sshsig"),
    "attach_sshsig": ("livery.toolroom.env._signing", "attach_sshsig"),
    "build_sk_sshsig_blob": ("livery.toolroom.env._signing", "build_sk_sshsig_blob"),
    "build_ssh_sshsig_blob": ("livery.toolroom.env._signing", "build_ssh_sshsig_blob"),
    "decode_sk_public_key": ("livery.toolroom.env._signing", "decode_sk_public_key"),
    "encode_sk_public_key": ("livery.toolroom.env._signing", "encode_sk_public_key"),
    "extract_sshsig_blob": ("livery.toolroom.env._signing", "extract_sshsig_blob"),
    "parse_openssh_public_key": (
        "livery.toolroom.env._signing",
        "parse_openssh_public_key",
    ),
    "parse_root_keys": ("livery.toolroom.env._signing", "parse_root_keys"),
    "validate_public_key": ("livery.toolroom.env._signing", "validate_public_key"),
    "version_key": ("livery.toolroom.env._record", "version_key"),
    "with_graphs": ("livery.toolroom.env._graph", "with_graphs"),
    "write_trampoline": ("livery.toolroom.env._trampoline", "write_trampoline"),
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module on first use, then keep it."""
    found = _EXPORTS.get(name)
    if found is None:
        raise AttributeError(f"module 'livery.toolroom.env' has no attribute {name!r}")
    import importlib

    module, attribute = found
    value = getattr(importlib.import_module(module), attribute)
    globals()[name] = value
    return value
