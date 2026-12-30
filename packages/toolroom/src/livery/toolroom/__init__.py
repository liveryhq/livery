"""The pinned tool store over strongroom.

A record names a tool, every version tracked, and per version and host
the artifact's URL and sha256 with the deployment resolved through the
record's layers; the store lands the artifact by that digest, extracts
it, collects it as a tree, and names the tree under
`tools/<name>@<version>` in a machine-wide strongroom store whose home
this package lays out; a checkout's bin directory links the
executables, and a delta says what to put on PATH.

Reach for [livery.toolroom.Record][] to read a record,
[livery.toolroom.resolve][] for one host's deployment,
[livery.toolroom.surface_at][] for one version's command line,
[livery.toolroom.Catalogue][] for what a consumer resolves against,
[livery.toolroom.resolve_lock][] for the repository's lock,
[livery.toolroom.read_table][] for a directory's `[toolroom]` table,
[livery.toolroom.Home][] for the store's directories, and
[livery.toolroom.Store][] to install, link, emit and fetch.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module on first use, so a program
# that needs one name never pays for the modules it does not touch.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.toolroom._catalogue import BUILD_FILE as BUILD_FILE
    from livery.toolroom._catalogue import DEFAULT_INDEX as DEFAULT_INDEX
    from livery.toolroom._catalogue import DEFAULT_INDEX_KEY as DEFAULT_INDEX_KEY
    from livery.toolroom._catalogue import (
        DEFAULT_INDEX_KEYS as DEFAULT_INDEX_KEYS,
    )
    from livery.toolroom._catalogue import POINTER as POINTER
    from livery.toolroom._catalogue import Catalogue as Catalogue
    from livery.toolroom._catalogue import CatalogueError as CatalogueError
    from livery.toolroom._catalogue import Listed as Listed
    from livery.toolroom._catalogue import build_current as build_current
    from livery.toolroom._catalogue import index_label as index_label
    from livery.toolroom._catalogue import index_source as index_source
    from livery.toolroom._catalogue import installer_of as installer_of
    from livery.toolroom._catalogue import is_records as is_records
    from livery.toolroom._catalogue import read_pointer as read_pointer
    from livery.toolroom._catalogue import records_source as records_source
    from livery.toolroom._catalogue import runtime_of as runtime_of
    from livery.toolroom._catalogue import source_mark as source_mark
    from livery.toolroom._catalogue import (
        sources_from_table as sources_from_table,
    )
    from livery.toolroom._elf import LIBCS as LIBCS
    from livery.toolroom._elf import ElfAbi as ElfAbi
    from livery.toolroom._elf import inspect_elf as inspect_elf
    from livery.toolroom._engine import DEFAULT_WORKERS as DEFAULT_WORKERS
    from livery.toolroom._engine import DamagedView as DamagedView
    from livery.toolroom._engine import Delta as Delta
    from livery.toolroom._engine import Ensured as Ensured
    from livery.toolroom._engine import Event as Event
    from livery.toolroom._engine import Fetched as Fetched
    from livery.toolroom._engine import Progress as Progress
    from livery.toolroom._engine import Store as Store
    from livery.toolroom._engine import StoreError as StoreError
    from livery.toolroom._engine import SupplyRequest as SupplyRequest
    from livery.toolroom._engine import SupplyResult as SupplyResult
    from livery.toolroom._engine import bun_global_project as bun_global_project
    from livery.toolroom._engine import npm_cli as npm_cli
    from livery.toolroom._engine import silent as silent
    from livery.toolroom._env import DEFAULT_ENV_DIR as DEFAULT_ENV_DIR
    from livery.toolroom._env import ENV_STATE as ENV_STATE
    from livery.toolroom._env import STATE_SCHEMA as STATE_SCHEMA
    from livery.toolroom._env import Env as Env
    from livery.toolroom._env import EnvError as EnvError
    from livery.toolroom._env import Materialised as Materialised
    from livery.toolroom._env import Stamp as Stamp
    from livery.toolroom._env import ToolReceipt as ToolReceipt
    from livery.toolroom._env import mode_of as mode_of
    from livery.toolroom._env import receipt_gap as receipt_gap
    from livery.toolroom._env import system_base_paths as system_base_paths
    from livery.toolroom._errors import ToolroomError as ToolroomError
    from livery.toolroom._fetch import FetchError as FetchError
    from livery.toolroom._fetch import PolicyDenied as PolicyDenied
    from livery.toolroom._fetch import UnpackError as UnpackError
    from livery.toolroom._fetch import api_headers as api_headers
    from livery.toolroom._fetch import fetch_bytes as fetch_bytes
    from livery.toolroom._fetch import fetch_file as fetch_file
    from livery.toolroom._fetch import fetch_json as fetch_json
    from livery.toolroom._fetch import unpack as unpack
    from livery.toolroom._fingerprint import tree_fingerprint as tree_fingerprint
    from livery.toolroom._graph import resolve_graph as resolve_graph
    from livery.toolroom._graph import resolve_npm_graph as resolve_npm_graph
    from livery.toolroom._graph import resolve_pypi_graph as resolve_pypi_graph
    from livery.toolroom._graph import with_graphs as with_graphs
    from livery.toolroom._home import CACHE_DIRS as CACHE_DIRS
    from livery.toolroom._home import LAYOUT_VERSION as LAYOUT_VERSION
    from livery.toolroom._home import ROOT_LEASE_SCHEMA as ROOT_LEASE_SCHEMA
    from livery.toolroom._home import TOOLS as TOOLS
    from livery.toolroom._home import URLS as URLS
    from livery.toolroom._home import GcReport as GcReport
    from livery.toolroom._home import Home as Home
    from livery.toolroom._home import default_home as default_home
    from livery.toolroom._lock import GRAPH_FORMATS as GRAPH_FORMATS
    from livery.toolroom._lock import LOCK_FILE as LOCK_FILE
    from livery.toolroom._lock import Graph as Graph
    from livery.toolroom._lock import Lock as Lock
    from livery.toolroom._lock import Locked as Locked
    from livery.toolroom._lock import LockError as LockError
    from livery.toolroom._lock import resolve_lock as resolve_lock
    from livery.toolroom._lock import with_runtimes as with_runtimes
    from livery.toolroom._record import ARCHES as ARCHES
    from livery.toolroom._record import ARCHIVE_SUFFIXES as ARCHIVE_SUFFIXES
    from livery.toolroom._record import DEFAULT_HOSTS as DEFAULT_HOSTS
    from livery.toolroom._record import DOWNLOAD_KINDS as DOWNLOAD_KINDS
    from livery.toolroom._record import FORMATS as FORMATS
    from livery.toolroom._record import GLIBC_LOADERS as GLIBC_LOADERS
    from livery.toolroom._record import HOSTS as HOSTS
    from livery.toolroom._record import KINDS as KINDS
    from livery.toolroom._record import LAYOUT_KEYS as LAYOUT_KEYS
    from livery.toolroom._record import MODES as MODES
    from livery.toolroom._record import OPTION_KEYS as OPTION_KEYS
    from livery.toolroom._record import PACKAGE_VAR as PACKAGE_VAR
    from livery.toolroom._record import PLATFORMS as PLATFORMS
    from livery.toolroom._record import RECORD_SUFFIX as RECORD_SUFFIX
    from livery.toolroom._record import RUNTIMES as RUNTIMES
    from livery.toolroom._record import SURFACE_PLATFORMS as SURFACE_PLATFORMS
    from livery.toolroom._record import VERB_KEYS as VERB_KEYS
    from livery.toolroom._record import VERIFY_METHODS as VERIFY_METHODS
    from livery.toolroom._record import VERSION_VAR as VERSION_VAR
    from livery.toolroom._record import Artifact as Artifact
    from livery.toolroom._record import Component as Component
    from livery.toolroom._record import Delta as RecordDelta
    from livery.toolroom._record import Deployment as Deployment
    from livery.toolroom._record import Layout as Layout
    from livery.toolroom._record import Observation as Observation
    from livery.toolroom._record import Record as Record
    from livery.toolroom._record import RecordError as RecordError
    from livery.toolroom._record import Surface as Surface
    from livery.toolroom._record import artifact_format as artifact_format
    from livery.toolroom._record import components_digest as components_digest
    from livery.toolroom._record import default_mode as default_mode
    from livery.toolroom._record import export_schema as export_schema
    from livery.toolroom._record import glibc_version as glibc_version
    from livery.toolroom._record import host_key as host_key
    from livery.toolroom._record import observations as observations
    from livery.toolroom._record import origin_matches as origin_matches
    from livery.toolroom._record import records_in as records_in
    from livery.toolroom._record import resolve as resolve
    from livery.toolroom._record import schema as schema
    from livery.toolroom._record import surface_at as surface_at
    from livery.toolroom._record import validate as validate
    from livery.toolroom._record import version_key as version_key
    from livery.toolroom._requirement import CONSTRAINT_OPS as CONSTRAINT_OPS
    from livery.toolroom._requirement import SCOPE_FAMILIES as SCOPE_FAMILIES
    from livery.toolroom._requirement import Constraint as Constraint
    from livery.toolroom._requirement import Requirement as Requirement
    from livery.toolroom._requirement import RequirementError as RequirementError
    from livery.toolroom._requirement import Scope as Scope
    from livery.toolroom._signing import KEY_PREFIX as KEY_PREFIX
    from livery.toolroom._signing import KEYS_FILE as KEYS_FILE
    from livery.toolroom._signing import KEYS_SCHEMA as KEYS_SCHEMA
    from livery.toolroom._signing import POINTER_FILE as POINTER_FILE
    from livery.toolroom._signing import POINTER_SCHEMA as POINTER_SCHEMA
    from livery.toolroom._signing import ROLE_KEYS as ROLE_KEYS
    from livery.toolroom._signing import ROLE_POINTER as ROLE_POINTER
    from livery.toolroom._signing import SIGNATURE_ALG as SIGNATURE_ALG
    from livery.toolroom._signing import (
        SK_DEFAULT_APPLICATION as SK_DEFAULT_APPLICATION,
    )
    from livery.toolroom._signing import SK_KEY_PREFIX as SK_KEY_PREFIX
    from livery.toolroom._signing import SK_SIGNATURE_ALG as SK_SIGNATURE_ALG
    from livery.toolroom._signing import SSH_SIGNATURE_ALG as SSH_SIGNATURE_ALG
    from livery.toolroom._signing import (
        SSHSIG_KEYS_NAMESPACE as SSHSIG_KEYS_NAMESPACE,
    )
    from livery.toolroom._signing import (
        SSHSIG_POINTER_NAMESPACE as SSHSIG_POINTER_NAMESPACE,
    )
    from livery.toolroom._signing import DelegatedKey as DelegatedKey
    from livery.toolroom._signing import SignatureError as SignatureError
    from livery.toolroom._signing import attach_sk_sshsig as attach_sk_sshsig
    from livery.toolroom._signing import attach_sshsig as attach_sshsig
    from livery.toolroom._signing import (
        build_sk_sshsig_blob as build_sk_sshsig_blob,
    )
    from livery.toolroom._signing import (
        build_ssh_sshsig_blob as build_ssh_sshsig_blob,
    )
    from livery.toolroom._signing import decode_envelope as decode_envelope
    from livery.toolroom._signing import (
        decode_keys_payload as decode_keys_payload,
    )
    from livery.toolroom._signing import (
        decode_pointer_payload as decode_pointer_payload,
    )
    from livery.toolroom._signing import decode_public_key as decode_public_key
    from livery.toolroom._signing import (
        decode_sk_public_key as decode_sk_public_key,
    )
    from livery.toolroom._signing import ed25519_public_key as ed25519_public_key
    from livery.toolroom._signing import ed25519_sign as ed25519_sign
    from livery.toolroom._signing import ed25519_verify as ed25519_verify
    from livery.toolroom._signing import encode_envelope as encode_envelope
    from livery.toolroom._signing import (
        encode_pointer_payload as encode_pointer_payload,
    )
    from livery.toolroom._signing import encode_public_key as encode_public_key
    from livery.toolroom._signing import (
        encode_sk_public_key as encode_sk_public_key,
    )
    from livery.toolroom._signing import (
        extract_sshsig_blob as extract_sshsig_blob,
    )
    from livery.toolroom._signing import generate_keypair as generate_keypair
    from livery.toolroom._signing import key_id as key_id
    from livery.toolroom._signing import (
        parse_openssh_public_key as parse_openssh_public_key,
    )
    from livery.toolroom._signing import parse_root_keys as parse_root_keys
    from livery.toolroom._signing import sign_document as sign_document
    from livery.toolroom._signing import sign_keys_document as sign_keys_document
    from livery.toolroom._signing import (
        validate_public_key as validate_public_key,
    )
    from livery.toolroom._signing import (
        verify_keys_document as verify_keys_document,
    )
    from livery.toolroom._signing import verify_pointer as verify_pointer
    from livery.toolroom._signing import verify_sk_sshsig as verify_sk_sshsig
    from livery.toolroom._signing import verify_ssh_sshsig as verify_ssh_sshsig
    from livery.toolroom._stubs import STUB_TARGETS as STUB_TARGETS
    from livery.toolroom._stubs import Stubbed as Stubbed
    from livery.toolroom._stubs import StubTarget as StubTarget
    from livery.toolroom._stubs import check_stubs as check_stubs
    from livery.toolroom._stubs import check_target_stubs as check_target_stubs
    from livery.toolroom._stubs import (
        patch_stub_targets_toml as patch_stub_targets_toml,
    )
    from livery.toolroom._stubs import remove_target_stubs as remove_target_stubs
    from livery.toolroom._stubs import stubs_current as stubs_current
    from livery.toolroom._stubs import target_stubs_current as target_stubs_current
    from livery.toolroom._stubs import write_stubs as write_stubs
    from livery.toolroom._stubs import write_target_stubs as write_target_stubs
    from livery.toolroom._stubs_python import (
        PYTHON_STUBS_PACKAGE as PYTHON_STUBS_PACKAGE,
    )
    from livery.toolroom._stubs_python import NameCollision as NameCollision
    from livery.toolroom._stubs_python import python_class_name as python_class_name
    from livery.toolroom._stubs_python import (
        render_python_handles as render_python_handles,
    )
    from livery.toolroom._stubs_python import (
        render_python_observation as render_python_observation,
    )
    from livery.toolroom._stubs_python import render_python_stub as render_python_stub
    from livery.toolroom._surface import OPTION_NAME_RE as OPTION_NAME_RE
    from livery.toolroom._surface import OPTION_TYPES as OPTION_TYPES
    from livery.toolroom._surface import Option as Option
    from livery.toolroom._surface import SurfaceObservation as SurfaceObservation
    from livery.toolroom._surface import ToolSpec as ToolSpec
    from livery.toolroom._surface import Verb as Verb
    from livery.toolroom._surface import platforms_phrase as platforms_phrase
    from livery.toolroom._surface import spec_from as spec_from
    from livery.toolroom._table import CONFIG_FILES as CONFIG_FILES
    from livery.toolroom._table import KNOWN_STUB_TARGETS as KNOWN_STUB_TARGETS
    from livery.toolroom._table import SCHEMA_FRAGMENT as SCHEMA_FRAGMENT
    from livery.toolroom._table import TABLE as TABLE
    from livery.toolroom._table import TableError as TableError
    from livery.toolroom._table import (
        normalize_stub_relpath as normalize_stub_relpath,
    )
    from livery.toolroom._table import (
        parse_exclude_newer as parse_exclude_newer,
    )
    from livery.toolroom._table import parse_glibc as parse_glibc
    from livery.toolroom._table import parse_hosts as parse_hosts
    from livery.toolroom._table import parse_stub_targets as parse_stub_targets
    from livery.toolroom._table import read_table as read_table
    from livery.toolroom._table import validate_table as validate_table
    from livery.toolroom._trampoline import is_script_target as is_script_target
    from livery.toolroom._trampoline import read_trampoline as read_trampoline
    from livery.toolroom._trampoline import write_trampoline as write_trampoline

__all__ = [
    "ARCHES",
    "ARCHIVE_SUFFIXES",
    "BUILD_FILE",
    "CACHE_DIRS",
    "CONFIG_FILES",
    "CONSTRAINT_OPS",
    "DEFAULT_ENV_DIR",
    "DEFAULT_HOSTS",
    "DEFAULT_INDEX",
    "DEFAULT_INDEX_KEY",
    "DEFAULT_INDEX_KEYS",
    "DEFAULT_WORKERS",
    "DOWNLOAD_KINDS",
    "ENV_STATE",
    "FORMATS",
    "GLIBC_LOADERS",
    "GRAPH_FORMATS",
    "HOSTS",
    "KEYS_FILE",
    "KEYS_SCHEMA",
    "KEY_PREFIX",
    "KINDS",
    "KNOWN_STUB_TARGETS",
    "LAYOUT_KEYS",
    "LAYOUT_VERSION",
    "LIBCS",
    "LOCK_FILE",
    "MODES",
    "OPTION_KEYS",
    "OPTION_NAME_RE",
    "OPTION_TYPES",
    "PACKAGE_VAR",
    "PLATFORMS",
    "POINTER",
    "POINTER_FILE",
    "POINTER_SCHEMA",
    "PYTHON_STUBS_PACKAGE",
    "RECORD_SUFFIX",
    "ROLE_KEYS",
    "ROLE_POINTER",
    "ROOT_LEASE_SCHEMA",
    "RUNTIMES",
    "SCHEMA_FRAGMENT",
    "SCOPE_FAMILIES",
    "SIGNATURE_ALG",
    "SK_DEFAULT_APPLICATION",
    "SK_KEY_PREFIX",
    "SK_SIGNATURE_ALG",
    "SSHSIG_KEYS_NAMESPACE",
    "SSHSIG_POINTER_NAMESPACE",
    "SSH_SIGNATURE_ALG",
    "STATE_SCHEMA",
    "STUB_TARGETS",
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
    "Constraint",
    "DamagedView",
    "DelegatedKey",
    "Delta",
    "Deployment",
    "ElfAbi",
    "Ensured",
    "Env",
    "EnvError",
    "Event",
    "FetchError",
    "Fetched",
    "GcReport",
    "Graph",
    "Home",
    "Layout",
    "Listed",
    "Lock",
    "LockError",
    "Locked",
    "Materialised",
    "NameCollision",
    "Observation",
    "Option",
    "PolicyDenied",
    "Progress",
    "Record",
    "RecordDelta",
    "RecordError",
    "Requirement",
    "RequirementError",
    "Scope",
    "SignatureError",
    "Stamp",
    "Store",
    "StoreError",
    "StubTarget",
    "Stubbed",
    "SupplyRequest",
    "SupplyResult",
    "Surface",
    "SurfaceObservation",
    "TableError",
    "ToolReceipt",
    "ToolSpec",
    "ToolroomError",
    "UnpackError",
    "Verb",
    "__version__",
    "api_headers",
    "artifact_format",
    "attach_sk_sshsig",
    "attach_sshsig",
    "build_current",
    "build_sk_sshsig_blob",
    "build_ssh_sshsig_blob",
    "bun_global_project",
    "check_stubs",
    "check_target_stubs",
    "components_digest",
    "decode_envelope",
    "decode_keys_payload",
    "decode_pointer_payload",
    "decode_public_key",
    "decode_sk_public_key",
    "default_home",
    "default_mode",
    "ed25519_public_key",
    "ed25519_sign",
    "ed25519_verify",
    "encode_envelope",
    "encode_pointer_payload",
    "encode_public_key",
    "encode_sk_public_key",
    "export_schema",
    "extract_sshsig_blob",
    "fetch_bytes",
    "fetch_file",
    "fetch_json",
    "generate_keypair",
    "glibc_version",
    "host_key",
    "index_label",
    "index_source",
    "inspect_elf",
    "installer_of",
    "is_records",
    "is_script_target",
    "key_id",
    "mode_of",
    "normalize_stub_relpath",
    "npm_cli",
    "observations",
    "origin_matches",
    "parse_exclude_newer",
    "parse_glibc",
    "parse_hosts",
    "parse_openssh_public_key",
    "parse_root_keys",
    "parse_stub_targets",
    "patch_stub_targets_toml",
    "platforms_phrase",
    "python_class_name",
    "read_pointer",
    "read_table",
    "read_trampoline",
    "receipt_gap",
    "records_in",
    "records_source",
    "remove_target_stubs",
    "render_python_handles",
    "render_python_observation",
    "render_python_stub",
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
    "spec_from",
    "stubs_current",
    "surface_at",
    "system_base_paths",
    "target_stubs_current",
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
    "with_runtimes",
    "write_stubs",
    "write_target_stubs",
    "write_trampoline",
]

__version__: str = _distribution_version("livery-toolroom")


# The module and attribute each lazily served name comes from.
_EXPORTS: dict[str, tuple[str, str]] = {
    "ARCHES": ("livery.toolroom._record", "ARCHES"),
    "ARCHIVE_SUFFIXES": ("livery.toolroom._record", "ARCHIVE_SUFFIXES"),
    "Artifact": ("livery.toolroom._record", "Artifact"),
    "BUILD_FILE": ("livery.toolroom._catalogue", "BUILD_FILE"),
    "CACHE_DIRS": ("livery.toolroom._home", "CACHE_DIRS"),
    "CONFIG_FILES": ("livery.toolroom._table", "CONFIG_FILES"),
    "CONSTRAINT_OPS": ("livery.toolroom._requirement", "CONSTRAINT_OPS"),
    "Catalogue": ("livery.toolroom._catalogue", "Catalogue"),
    "CatalogueError": ("livery.toolroom._catalogue", "CatalogueError"),
    "Component": ("livery.toolroom._record", "Component"),
    "Constraint": ("livery.toolroom._requirement", "Constraint"),
    "DEFAULT_ENV_DIR": ("livery.toolroom._env", "DEFAULT_ENV_DIR"),
    "DEFAULT_HOSTS": ("livery.toolroom._record", "DEFAULT_HOSTS"),
    "DEFAULT_INDEX": ("livery.toolroom._catalogue", "DEFAULT_INDEX"),
    "DEFAULT_INDEX_KEY": ("livery.toolroom._catalogue", "DEFAULT_INDEX_KEY"),
    "DEFAULT_INDEX_KEYS": ("livery.toolroom._catalogue", "DEFAULT_INDEX_KEYS"),
    "DEFAULT_WORKERS": ("livery.toolroom._engine", "DEFAULT_WORKERS"),
    "DOWNLOAD_KINDS": ("livery.toolroom._record", "DOWNLOAD_KINDS"),
    "Delta": ("livery.toolroom._engine", "Delta"),
    "Deployment": ("livery.toolroom._record", "Deployment"),
    "DamagedView": ("livery.toolroom._engine", "DamagedView"),
    "DelegatedKey": ("livery.toolroom._signing", "DelegatedKey"),
    "ENV_STATE": ("livery.toolroom._env", "ENV_STATE"),
    "ElfAbi": ("livery.toolroom._elf", "ElfAbi"),
    "Ensured": ("livery.toolroom._engine", "Ensured"),
    "Env": ("livery.toolroom._env", "Env"),
    "EnvError": ("livery.toolroom._env", "EnvError"),
    "Event": ("livery.toolroom._engine", "Event"),
    "FORMATS": ("livery.toolroom._record", "FORMATS"),
    "FetchError": ("livery.toolroom._fetch", "FetchError"),
    "Fetched": ("livery.toolroom._engine", "Fetched"),
    "GLIBC_LOADERS": ("livery.toolroom._record", "GLIBC_LOADERS"),
    "GRAPH_FORMATS": ("livery.toolroom._lock", "GRAPH_FORMATS"),
    "GcReport": ("livery.toolroom._home", "GcReport"),
    "Graph": ("livery.toolroom._lock", "Graph"),
    "HOSTS": ("livery.toolroom._record", "HOSTS"),
    "Home": ("livery.toolroom._home", "Home"),
    "KEYS_FILE": ("livery.toolroom._signing", "KEYS_FILE"),
    "KEYS_SCHEMA": ("livery.toolroom._signing", "KEYS_SCHEMA"),
    "KEY_PREFIX": ("livery.toolroom._signing", "KEY_PREFIX"),
    "KINDS": ("livery.toolroom._record", "KINDS"),
    "KNOWN_STUB_TARGETS": ("livery.toolroom._table", "KNOWN_STUB_TARGETS"),
    "LAYOUT_KEYS": ("livery.toolroom._record", "LAYOUT_KEYS"),
    "LAYOUT_VERSION": ("livery.toolroom._home", "LAYOUT_VERSION"),
    "LIBCS": ("livery.toolroom._elf", "LIBCS"),
    "LOCK_FILE": ("livery.toolroom._lock", "LOCK_FILE"),
    "Layout": ("livery.toolroom._record", "Layout"),
    "Listed": ("livery.toolroom._catalogue", "Listed"),
    "Lock": ("livery.toolroom._lock", "Lock"),
    "LockError": ("livery.toolroom._lock", "LockError"),
    "Locked": ("livery.toolroom._lock", "Locked"),
    "MODES": ("livery.toolroom._record", "MODES"),
    "Materialised": ("livery.toolroom._env", "Materialised"),
    "OPTION_KEYS": ("livery.toolroom._record", "OPTION_KEYS"),
    "OPTION_NAME_RE": ("livery.toolroom._surface", "OPTION_NAME_RE"),
    "OPTION_TYPES": ("livery.toolroom._surface", "OPTION_TYPES"),
    "NameCollision": ("livery.toolroom._stubs_python", "NameCollision"),
    "Observation": ("livery.toolroom._record", "Observation"),
    "Option": ("livery.toolroom._surface", "Option"),
    "PACKAGE_VAR": ("livery.toolroom._record", "PACKAGE_VAR"),
    "PLATFORMS": ("livery.toolroom._record", "PLATFORMS"),
    "POINTER": ("livery.toolroom._catalogue", "POINTER"),
    "POINTER_FILE": ("livery.toolroom._signing", "POINTER_FILE"),
    "POINTER_SCHEMA": ("livery.toolroom._signing", "POINTER_SCHEMA"),
    "PolicyDenied": ("livery.toolroom._fetch", "PolicyDenied"),
    "ROLE_KEYS": ("livery.toolroom._signing", "ROLE_KEYS"),
    "ROLE_POINTER": ("livery.toolroom._signing", "ROLE_POINTER"),
    "ROOT_LEASE_SCHEMA": ("livery.toolroom._home", "ROOT_LEASE_SCHEMA"),
    "PYTHON_STUBS_PACKAGE": ("livery.toolroom._stubs_python", "PYTHON_STUBS_PACKAGE"),
    "Progress": ("livery.toolroom._engine", "Progress"),
    "RECORD_SUFFIX": ("livery.toolroom._record", "RECORD_SUFFIX"),
    "RUNTIMES": ("livery.toolroom._record", "RUNTIMES"),
    "Record": ("livery.toolroom._record", "Record"),
    "RecordDelta": ("livery.toolroom._record", "Delta"),
    "RecordError": ("livery.toolroom._record", "RecordError"),
    "Requirement": ("livery.toolroom._requirement", "Requirement"),
    "RequirementError": ("livery.toolroom._requirement", "RequirementError"),
    "Scope": ("livery.toolroom._requirement", "Scope"),
    "SCOPE_FAMILIES": ("livery.toolroom._requirement", "SCOPE_FAMILIES"),
    "SCHEMA_FRAGMENT": ("livery.toolroom._table", "SCHEMA_FRAGMENT"),
    "SIGNATURE_ALG": ("livery.toolroom._signing", "SIGNATURE_ALG"),
    "STATE_SCHEMA": ("livery.toolroom._env", "STATE_SCHEMA"),
    "STUB_TARGETS": ("livery.toolroom._stubs", "STUB_TARGETS"),
    "SURFACE_PLATFORMS": ("livery.toolroom._record", "SURFACE_PLATFORMS"),
    "SignatureError": ("livery.toolroom._signing", "SignatureError"),
    "Stamp": ("livery.toolroom._env", "Stamp"),
    "Store": ("livery.toolroom._engine", "Store"),
    "StoreError": ("livery.toolroom._engine", "StoreError"),
    "StubTarget": ("livery.toolroom._stubs", "StubTarget"),
    "Stubbed": ("livery.toolroom._stubs", "Stubbed"),
    "SupplyRequest": ("livery.toolroom._engine", "SupplyRequest"),
    "SupplyResult": ("livery.toolroom._engine", "SupplyResult"),
    "Surface": ("livery.toolroom._record", "Surface"),
    "SurfaceObservation": ("livery.toolroom._surface", "SurfaceObservation"),
    "TABLE": ("livery.toolroom._table", "TABLE"),
    "TableError": ("livery.toolroom._table", "TableError"),
    "TOOLS": ("livery.toolroom._home", "TOOLS"),
    "ToolReceipt": ("livery.toolroom._env", "ToolReceipt"),
    "ToolSpec": ("livery.toolroom._surface", "ToolSpec"),
    "ToolroomError": ("livery.toolroom._errors", "ToolroomError"),
    "URLS": ("livery.toolroom._home", "URLS"),
    "UnpackError": ("livery.toolroom._fetch", "UnpackError"),
    "Verb": ("livery.toolroom._surface", "Verb"),
    "VERB_KEYS": ("livery.toolroom._record", "VERB_KEYS"),
    "VERIFY_METHODS": ("livery.toolroom._record", "VERIFY_METHODS"),
    "VERSION_VAR": ("livery.toolroom._record", "VERSION_VAR"),
    "api_headers": ("livery.toolroom._fetch", "api_headers"),
    "artifact_format": ("livery.toolroom._record", "artifact_format"),
    "build_current": ("livery.toolroom._catalogue", "build_current"),
    "bun_global_project": ("livery.toolroom._engine", "bun_global_project"),
    "check_stubs": ("livery.toolroom._stubs", "check_stubs"),
    "check_target_stubs": ("livery.toolroom._stubs", "check_target_stubs"),
    "components_digest": ("livery.toolroom._record", "components_digest"),
    "decode_envelope": ("livery.toolroom._signing", "decode_envelope"),
    "decode_keys_payload": ("livery.toolroom._signing", "decode_keys_payload"),
    "decode_pointer_payload": ("livery.toolroom._signing", "decode_pointer_payload"),
    "decode_public_key": ("livery.toolroom._signing", "decode_public_key"),
    "default_home": ("livery.toolroom._home", "default_home"),
    "default_mode": ("livery.toolroom._record", "default_mode"),
    "ed25519_public_key": ("livery.toolroom._signing", "ed25519_public_key"),
    "ed25519_sign": ("livery.toolroom._signing", "ed25519_sign"),
    "ed25519_verify": ("livery.toolroom._signing", "ed25519_verify"),
    "encode_envelope": ("livery.toolroom._signing", "encode_envelope"),
    "encode_pointer_payload": ("livery.toolroom._signing", "encode_pointer_payload"),
    "encode_public_key": ("livery.toolroom._signing", "encode_public_key"),
    "export_schema": ("livery.toolroom._record", "export_schema"),
    "fetch_bytes": ("livery.toolroom._fetch", "fetch_bytes"),
    "fetch_file": ("livery.toolroom._fetch", "fetch_file"),
    "fetch_json": ("livery.toolroom._fetch", "fetch_json"),
    "generate_keypair": ("livery.toolroom._signing", "generate_keypair"),
    "glibc_version": ("livery.toolroom._record", "glibc_version"),
    "host_key": ("livery.toolroom._record", "host_key"),
    "inspect_elf": ("livery.toolroom._elf", "inspect_elf"),
    "installer_of": ("livery.toolroom._catalogue", "installer_of"),
    "key_id": ("livery.toolroom._signing", "key_id"),
    "npm_cli": ("livery.toolroom._engine", "npm_cli"),
    "observations": ("livery.toolroom._record", "observations"),
    "origin_matches": ("livery.toolroom._record", "origin_matches"),
    "parse_exclude_newer": ("livery.toolroom._table", "parse_exclude_newer"),
    "parse_glibc": ("livery.toolroom._table", "parse_glibc"),
    "parse_hosts": ("livery.toolroom._table", "parse_hosts"),
    "parse_stub_targets": ("livery.toolroom._table", "parse_stub_targets"),
    "patch_stub_targets_toml": ("livery.toolroom._stubs", "patch_stub_targets_toml"),
    "read_pointer": ("livery.toolroom._catalogue", "read_pointer"),
    "read_table": ("livery.toolroom._table", "read_table"),
    "index_label": ("livery.toolroom._catalogue", "index_label"),
    "index_source": ("livery.toolroom._catalogue", "index_source"),
    "is_records": ("livery.toolroom._catalogue", "is_records"),
    "is_script_target": ("livery.toolroom._trampoline", "is_script_target"),
    "mode_of": ("livery.toolroom._env", "mode_of"),
    "normalize_stub_relpath": ("livery.toolroom._table", "normalize_stub_relpath"),
    "platforms_phrase": ("livery.toolroom._surface", "platforms_phrase"),
    "python_class_name": ("livery.toolroom._stubs_python", "python_class_name"),
    "read_trampoline": ("livery.toolroom._trampoline", "read_trampoline"),
    "receipt_gap": ("livery.toolroom._env", "receipt_gap"),
    "records_in": ("livery.toolroom._record", "records_in"),
    "records_source": ("livery.toolroom._catalogue", "records_source"),
    "remove_target_stubs": ("livery.toolroom._stubs", "remove_target_stubs"),
    "render_python_handles": (
        "livery.toolroom._stubs_python",
        "render_python_handles",
    ),
    "render_python_observation": (
        "livery.toolroom._stubs_python",
        "render_python_observation",
    ),
    "render_python_stub": ("livery.toolroom._stubs_python", "render_python_stub"),
    "resolve": ("livery.toolroom._record", "resolve"),
    "resolve_graph": ("livery.toolroom._graph", "resolve_graph"),
    "resolve_lock": ("livery.toolroom._lock", "resolve_lock"),
    "resolve_npm_graph": ("livery.toolroom._graph", "resolve_npm_graph"),
    "resolve_pypi_graph": ("livery.toolroom._graph", "resolve_pypi_graph"),
    "runtime_of": ("livery.toolroom._catalogue", "runtime_of"),
    "schema": ("livery.toolroom._record", "schema"),
    "sign_document": ("livery.toolroom._signing", "sign_document"),
    "sign_keys_document": ("livery.toolroom._signing", "sign_keys_document"),
    "silent": ("livery.toolroom._engine", "silent"),
    "source_mark": ("livery.toolroom._catalogue", "source_mark"),
    "sources_from_table": ("livery.toolroom._catalogue", "sources_from_table"),
    "spec_from": ("livery.toolroom._surface", "spec_from"),
    "stubs_current": ("livery.toolroom._stubs", "stubs_current"),
    "surface_at": ("livery.toolroom._record", "surface_at"),
    "system_base_paths": ("livery.toolroom._env", "system_base_paths"),
    "target_stubs_current": ("livery.toolroom._stubs", "target_stubs_current"),
    "tree_fingerprint": ("livery.toolroom._fingerprint", "tree_fingerprint"),
    "unpack": ("livery.toolroom._fetch", "unpack"),
    "validate": ("livery.toolroom._record", "validate"),
    "validate_table": ("livery.toolroom._table", "validate_table"),
    "verify_keys_document": ("livery.toolroom._signing", "verify_keys_document"),
    "verify_pointer": ("livery.toolroom._signing", "verify_pointer"),
    "verify_sk_sshsig": ("livery.toolroom._signing", "verify_sk_sshsig"),
    "verify_ssh_sshsig": ("livery.toolroom._signing", "verify_ssh_sshsig"),
    "SK_DEFAULT_APPLICATION": (
        "livery.toolroom._signing",
        "SK_DEFAULT_APPLICATION",
    ),
    "SK_KEY_PREFIX": ("livery.toolroom._signing", "SK_KEY_PREFIX"),
    "SK_SIGNATURE_ALG": ("livery.toolroom._signing", "SK_SIGNATURE_ALG"),
    "SSH_SIGNATURE_ALG": ("livery.toolroom._signing", "SSH_SIGNATURE_ALG"),
    "SSHSIG_KEYS_NAMESPACE": ("livery.toolroom._signing", "SSHSIG_KEYS_NAMESPACE"),
    "SSHSIG_POINTER_NAMESPACE": (
        "livery.toolroom._signing",
        "SSHSIG_POINTER_NAMESPACE",
    ),
    "attach_sk_sshsig": ("livery.toolroom._signing", "attach_sk_sshsig"),
    "attach_sshsig": ("livery.toolroom._signing", "attach_sshsig"),
    "build_sk_sshsig_blob": ("livery.toolroom._signing", "build_sk_sshsig_blob"),
    "build_ssh_sshsig_blob": ("livery.toolroom._signing", "build_ssh_sshsig_blob"),
    "decode_sk_public_key": ("livery.toolroom._signing", "decode_sk_public_key"),
    "encode_sk_public_key": ("livery.toolroom._signing", "encode_sk_public_key"),
    "extract_sshsig_blob": ("livery.toolroom._signing", "extract_sshsig_blob"),
    "parse_openssh_public_key": (
        "livery.toolroom._signing",
        "parse_openssh_public_key",
    ),
    "parse_root_keys": ("livery.toolroom._signing", "parse_root_keys"),
    "validate_public_key": ("livery.toolroom._signing", "validate_public_key"),
    "version_key": ("livery.toolroom._record", "version_key"),
    "with_graphs": ("livery.toolroom._graph", "with_graphs"),
    "with_runtimes": ("livery.toolroom._lock", "with_runtimes"),
    "write_stubs": ("livery.toolroom._stubs", "write_stubs"),
    "write_target_stubs": ("livery.toolroom._stubs", "write_target_stubs"),
    "write_trampoline": ("livery.toolroom._trampoline", "write_trampoline"),
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module on first use, then keep it."""
    found = _EXPORTS.get(name)
    if found is None:
        raise AttributeError(f"module 'livery.toolroom' has no attribute {name!r}")
    import importlib

    module, attribute = found
    value = getattr(importlib.import_module(module), attribute)
    globals()[name] = value
    return value
