"""Zero-dependency WASM-ready guest SDK for Livery workshop extensions.

Extensions exchange CBOR/WIT-serializable value records
([livery.workshop_sdk.PackageInfo][], [livery.workshop_sdk.StepInput][],
[livery.workshop_sdk.UnitResult][], [livery.workshop_sdk.ExecRequest][],
[livery.workshop_sdk.ExecResult][], [livery.workshop_sdk.DirEntry][],
[livery.workshop_sdk.ActionRequest][], [livery.workshop_sdk.ActionResult][],
[livery.workshop_sdk.DeployTarget][], and [livery.workshop_sdk.DeployOutcome][])
with a [livery.workshop_sdk.HostBindings][] implementation bound via
[livery.workshop_sdk.bind_host][].

Runtime dependencies are the Python standard library and nothing else.

An extension declares itself in an ``extension.toml`` beside the package
its ``workshop.extensions`` entry point names. A step it adds under
``[phases.<phase>.<step>]`` runs the function its ``main`` names, which
takes a [livery.workshop_sdk.StepInput][] and returns a
[livery.workshop_sdk.UnitResult][], made with
[livery.workshop_sdk.judged][] or, where the step hands values to later
steps, [livery.workshop_sdk.provided][].

The workshop binds a host before it calls an extension, and the
functions here ask that host:

- The workspace: [livery.workshop_sdk.discover_packages][] answers its
  packages, each a [livery.workshop_sdk.Package][], and
  [livery.workshop_sdk.read_contract][] a contract's judged keys. What
  the listed extensions say about a package is asked with
  [livery.workshop_sdk.ask][] and a [livery.workshop_sdk.Query][].
- The running step: [livery.workshop_sdk.scoped_packages][] are the
  packages it judges, [livery.workshop_sdk.selected_files][] the files of
  its inputs this run's change touched, and
  [livery.workshop_sdk.step_option][] a package's value of its option.
- The CI run: [livery.workshop_sdk.ci_run][] is the run this process
  belongs to, [livery.workshop_sdk.check_legs][] the legs the gate
  produces, and [livery.workshop_sdk.leg_scope][] what the gate ran on
  this leg.
- A release: [livery.workshop_sdk.registry][] is the registry an artifact
  kind goes to, and [livery.workshop_sdk.release_notes][] the provider of
  the release's notes.
- The locked tools: [livery.workshop_sdk.deployed_tool][] is a tool's
  program on this machine.

A process the workshop did not start, such as a test runner that loads
an extension's plugin, binds a host itself with
[livery.workshop_sdk.open_host][]. Where none is bound, each of these
raises [livery.workshop_sdk.SdkError][] with ``code="unbound_host"``.
"""

from __future__ import annotations

# Literal-False spelling honoured by type checkers without importing `typing`
# at runtime; `__getattr__` loads each symbol lazily from its private module.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.workshop_sdk import testing as testing
    from livery.workshop_sdk._asking import ask_workspace as ask_workspace
    from livery.workshop_sdk._ci import allowed_runners as allowed_runners
    from livery.workshop_sdk._ci import batch_member as batch_member
    from livery.workshop_sdk._ci import batch_record_bases as batch_record_bases
    from livery.workshop_sdk._ci import check_legs as check_legs
    from livery.workshop_sdk._ci import ci_run as ci_run
    from livery.workshop_sdk._ci import default_runners as default_runners
    from livery.workshop_sdk._ci import (
        filter_test_files_for_leg as filter_test_files_for_leg,
    )
    from livery.workshop_sdk._ci import forge_repository as forge_repository
    from livery.workshop_sdk._ci import head_tree_id as head_tree_id
    from livery.workshop_sdk._ci import leave_section as leave_section
    from livery.workshop_sdk._ci import leg_scope as leg_scope
    from livery.workshop_sdk._ci import main_check_policy as main_check_policy
    from livery.workshop_sdk._ci import optional_check_legs as optional_check_legs
    from livery.workshop_sdk._ci import (
        planned_skipped_runners as planned_skipped_runners,
    )
    from livery.workshop_sdk._ci import proved_tree_branch as proved_tree_branch
    from livery.workshop_sdk._ci import python_matrix as python_matrix
    from livery.workshop_sdk._ci import read_narrowed_plan as read_narrowed_plan
    from livery.workshop_sdk._ci import read_verified_plan as read_verified_plan
    from livery.workshop_sdk._ci import skipped_runners as skipped_runners
    from livery.workshop_sdk._ci import state_store_settings as state_store_settings
    from livery.workshop_sdk._ci import verified_branch as verified_branch
    from livery.workshop_sdk._deployments import DeployResult as DeployResult
    from livery.workshop_sdk._deployments import Destination as Destination
    from livery.workshop_sdk._deployments import TargetMode as TargetMode
    from livery.workshop_sdk._deployments import (
        deploy_destination as deploy_destination,
    )
    from livery.workshop_sdk._deployments import destinations as destinations
    from livery.workshop_sdk._errors import ALL_SDK_ERROR_CODES as ALL_SDK_ERROR_CODES
    from livery.workshop_sdk._errors import SdkError as SdkError
    from livery.workshop_sdk._errors import SdkErrorCode as SdkErrorCode
    from livery.workshop_sdk._files import is_example as is_example
    from livery.workshop_sdk._files import match_route_path as match_route_path
    from livery.workshop_sdk._footprint import (
        FOOTPRINT_V2_SCHEMA as FOOTPRINT_V2_SCHEMA,
    )
    from livery.workshop_sdk._footprint import Footprint as Footprint
    from livery.workshop_sdk._footprint import PathTable as PathTable
    from livery.workshop_sdk._footprint import PieceDigester as PieceDigester
    from livery.workshop_sdk._footprint import (
        absent_piece_digest as absent_piece_digest,
    )
    from livery.workshop_sdk._footprint import clean_relpath as clean_relpath
    from livery.workshop_sdk._footprint import (
        decode_footprints_v2 as decode_footprints_v2,
    )
    from livery.workshop_sdk._footprint import (
        encode_footprints_v2 as encode_footprints_v2,
    )
    from livery.workshop_sdk._footprint import (
        json_section_digest as json_section_digest,
    )
    from livery.workshop_sdk._footprint import toml_document as toml_document
    from livery.workshop_sdk._footprint import (
        toml_section_digest as toml_section_digest,
    )
    from livery.workshop_sdk._footprint import value_piece_digest as value_piece_digest
    from livery.workshop_sdk._graph import PART_BENCHES as PART_BENCHES
    from livery.workshop_sdk._graph import PART_CONFIG as PART_CONFIG
    from livery.workshop_sdk._graph import PART_DOCS as PART_DOCS
    from livery.workshop_sdk._graph import PART_EXAMPLES as PART_EXAMPLES
    from livery.workshop_sdk._graph import PART_INTERFACE as PART_INTERFACE
    from livery.workshop_sdk._graph import PART_NAMES as PART_NAMES
    from livery.workshop_sdk._graph import PART_SOURCE as PART_SOURCE
    from livery.workshop_sdk._graph import PART_TEST_HARNESS as PART_TEST_HARNESS
    from livery.workshop_sdk._graph import PART_TESTS as PART_TESTS
    from livery.workshop_sdk._graph import ChangeSet as ChangeSet
    from livery.workshop_sdk._graph import Delta as Delta
    from livery.workshop_sdk._graph import ManifestEdge as ManifestEdge
    from livery.workshop_sdk._graph import PartRule as PartRule
    from livery.workshop_sdk._graph import SubTarget as SubTarget
    from livery.workshop_sdk._graph import node_id as node_id
    from livery.workshop_sdk._headers import format_header as format_header
    from livery.workshop_sdk._headers import generated_header as generated_header
    from livery.workshop_sdk._host import HOST_ENTRY_POINTS as HOST_ENTRY_POINTS
    from livery.workshop_sdk._host import HostBindings as HostBindings
    from livery.workshop_sdk._host import answer as answer
    from livery.workshop_sdk._host import ask as ask
    from livery.workshop_sdk._host import bind_host as bind_host
    from livery.workshop_sdk._host import bound_host as bound_host
    from livery.workshop_sdk._host import exec as exec
    from livery.workshop_sdk._host import exec_tool as exec_tool
    from livery.workshop_sdk._host import is_host_bound as is_host_bound
    from livery.workshop_sdk._host import list_dir as list_dir
    from livery.workshop_sdk._host import log as log
    from livery.workshop_sdk._host import open_host as open_host
    from livery.workshop_sdk._host import read_file as read_file
    from livery.workshop_sdk._host import read_series as read_series
    from livery.workshop_sdk._host import read_text as read_text
    from livery.workshop_sdk._host import write_series as write_series
    from livery.workshop_sdk._lock_closures import LockClosures as LockClosures
    from livery.workshop_sdk._lock_closures import LockEntry as LockEntry
    from livery.workshop_sdk._lock_closures import distribution_key as distribution_key
    from livery.workshop_sdk._lock_closures import locked_closures as locked_closures
    from livery.workshop_sdk._lock_closures import parse_lock as parse_lock
    from livery.workshop_sdk._lock_closures import (
        parse_lock_closures as parse_lock_closures,
    )
    from livery.workshop_sdk._packages import WORKSPACE_TESTS as WORKSPACE_TESTS
    from livery.workshop_sdk._packages import Edge as Edge
    from livery.workshop_sdk._packages import HasRequires as HasRequires
    from livery.workshop_sdk._packages import ManifestIdentity as ManifestIdentity
    from livery.workshop_sdk._packages import Neighbours as Neighbours
    from livery.workshop_sdk._packages import Package as Package
    from livery.workshop_sdk._packages import ReferencedName as ReferencedName
    from livery.workshop_sdk._packages import SourceReferences as SourceReferences
    from livery.workshop_sdk._packages import TestRoute as TestRoute
    from livery.workshop_sdk._packages import (
        dependencies_closure as dependencies_closure,
    )
    from livery.workshop_sdk._packages import nearest_extensions as nearest_extensions
    from livery.workshop_sdk._packages import order_topologically as order_topologically
    from livery.workshop_sdk._packages import own_source_env as own_source_env
    from livery.workshop_sdk._packages import release_tag as release_tag
    from livery.workshop_sdk._path import normalize_relpath as normalize_relpath
    from livery.workshop_sdk._path import validate_series_name as validate_series_name
    from livery.workshop_sdk._queries import MODULE_ROOTS as MODULE_ROOTS
    from livery.workshop_sdk._queries import Query as Query
    from livery.workshop_sdk._queries import RequirementWriter as RequirementWriter
    from livery.workshop_sdk._queries import WorkspaceLock as WorkspaceLock
    from livery.workshop_sdk._reach import harness_packages as harness_packages
    from livery.workshop_sdk._reach import reads_outside_reach as reads_outside_reach
    from livery.workshop_sdk._reach import tested_packages as tested_packages
    from livery.workshop_sdk._registries import CompositeRegistry as CompositeRegistry
    from livery.workshop_sdk._registries import RegistryTarget as RegistryTarget
    from livery.workshop_sdk._registries import VersionProbe as VersionProbe
    from livery.workshop_sdk._release import RELEASE_NOTES as RELEASE_NOTES
    from livery.workshop_sdk._release import ReleaseNotes as ReleaseNotes
    from livery.workshop_sdk._release import ReleaseRegistry as ReleaseRegistry
    from livery.workshop_sdk._release import registry as registry
    from livery.workshop_sdk._release import release_notes as release_notes
    from livery.workshop_sdk._release import resolve_registries as resolve_registries
    from livery.workshop_sdk._release import (
        restore_release_assets as restore_release_assets,
    )
    from livery.workshop_sdk._release import (
        upload_release_assets as upload_release_assets,
    )
    from livery.workshop_sdk._runs import ONE as ONE
    from livery.workshop_sdk._runs import QUEUE_BATCHES_SERIES as QUEUE_BATCHES_SERIES
    from livery.workshop_sdk._runs import QUEUE_BRANCH_PREFIX as QUEUE_BRANCH_PREFIX
    from livery.workshop_sdk._runs import BatchMember as BatchMember
    from livery.workshop_sdk._runs import LegScope as LegScope
    from livery.workshop_sdk._runs import NarrowedPlan as NarrowedPlan
    from livery.workshop_sdk._runs import RunContext as RunContext
    from livery.workshop_sdk._runs import Shard as Shard
    from livery.workshop_sdk._runs import VerifiedBranch as VerifiedBranch
    from livery.workshop_sdk._runs import VerifiedPlan as VerifiedPlan
    from livery.workshop_sdk._runs import is_degradable_run as is_degradable_run
    from livery.workshop_sdk._runs import is_main_push as is_main_push
    from livery.workshop_sdk._runs import is_queue_branch as is_queue_branch
    from livery.workshop_sdk._runs import platform_leg as platform_leg
    from livery.workshop_sdk._runs import runner_of_leg as runner_of_leg
    from livery.workshop_sdk._runs import shard_of as shard_of
    from livery.workshop_sdk._standalone import (
        find_workspace_root as find_workspace_root,
    )
    from livery.workshop_sdk._standalone import (
        load_standalone_contract as load_standalone_contract,
    )
    from livery.workshop_sdk._steps import claimed_files as claimed_files
    from livery.workshop_sdk._steps import judged as judged
    from livery.workshop_sdk._steps import mark_unit_skipped as mark_unit_skipped
    from livery.workshop_sdk._steps import (
        packages_reached_by_tests as packages_reached_by_tests,
    )
    from livery.workshop_sdk._steps import provided as provided
    from livery.workshop_sdk._steps import (
        record_target_verdicts as record_target_verdicts,
    )
    from livery.workshop_sdk._steps import run_phase as run_phase
    from livery.workshop_sdk._steps import scoped_packages as scoped_packages
    from livery.workshop_sdk._steps import selected_files as selected_files
    from livery.workshop_sdk._steps import step_extensions as step_extensions
    from livery.workshop_sdk._steps import step_option as step_option
    from livery.workshop_sdk._steps import step_package as step_package
    from livery.workshop_sdk._steps import step_packages as step_packages
    from livery.workshop_sdk._steps import step_reads as step_reads
    from livery.workshop_sdk._steps import workspace_dir as workspace_dir
    from livery.workshop_sdk._toml import read_toml_section as read_toml_section
    from livery.workshop_sdk._toml_files import TOMLDecodeError as TOMLDecodeError
    from livery.workshop_sdk._toml_files import TomlView as TomlView
    from livery.workshop_sdk._toml_files import clear_toml_cache as clear_toml_cache
    from livery.workshop_sdk._toml_files import (
        extract_dotted_toml as extract_dotted_toml,
    )
    from livery.workshop_sdk._toml_files import open_toml as open_toml
    from livery.workshop_sdk._toml_files import parse_toml_text as parse_toml_text
    from livery.workshop_sdk._toml_files import read_toml_file as read_toml_file
    from livery.workshop_sdk._tools import ToolStubs as ToolStubs
    from livery.workshop_sdk._tools import check_tool_stubs as check_tool_stubs
    from livery.workshop_sdk._tools import cooldown_cutoff as cooldown_cutoff
    from livery.workshop_sdk._tools import cooldown_exemptions as cooldown_exemptions
    from livery.workshop_sdk._tools import deployed_tool as deployed_tool
    from livery.workshop_sdk._tools import tool_receipts as tool_receipts
    from livery.workshop_sdk._tools import tool_stub_directory as tool_stub_directory
    from livery.workshop_sdk._tools import tool_stubs_current as tool_stubs_current
    from livery.workshop_sdk._tools import try_deployed_tool as try_deployed_tool
    from livery.workshop_sdk._tools import write_tool_stubs as write_tool_stubs
    from livery.workshop_sdk._types import ActionRequest as ActionRequest
    from livery.workshop_sdk._types import ActionResult as ActionResult
    from livery.workshop_sdk._types import DeployOutcome as DeployOutcome
    from livery.workshop_sdk._types import DeployTarget as DeployTarget
    from livery.workshop_sdk._types import DirEntry as DirEntry
    from livery.workshop_sdk._types import EntryKind as EntryKind
    from livery.workshop_sdk._types import ExecRequest as ExecRequest
    from livery.workshop_sdk._types import ExecResult as ExecResult
    from livery.workshop_sdk._types import LogLevel as LogLevel
    from livery.workshop_sdk._types import PackageInfo as PackageInfo
    from livery.workshop_sdk._types import StepInput as StepInput
    from livery.workshop_sdk._types import UnitResult as UnitResult
    from livery.workshop_sdk._types import UnitStatus as UnitStatus
    from livery.workshop_sdk._variables import (
        HIDDEN_DISTS_VARIABLE as HIDDEN_DISTS_VARIABLE,
    )
    from livery.workshop_sdk._variables import LEG_VARIABLE as LEG_VARIABLE
    from livery.workshop_sdk._variables import PACKAGES_DIR as PACKAGES_DIR
    from livery.workshop_sdk._variables import TRIGGER_VARIABLE as TRIGGER_VARIABLE
    from livery.workshop_sdk._venv import scripts_dir as scripts_dir
    from livery.workshop_sdk._venv import venv_python as venv_python
    from livery.workshop_sdk._versions import parse_semver as parse_semver
    from livery.workshop_sdk._versions import (
        semver_caret_ceiling as semver_caret_ceiling,
    )
    from livery.workshop_sdk._versions import within_semver_caret as within_semver_caret
    from livery.workshop_sdk._workspace import Guidance as Guidance
    from livery.workshop_sdk._workspace import contributions_for as contributions_for
    from livery.workshop_sdk._workspace import dir_listing_digest as dir_listing_digest
    from livery.workshop_sdk._workspace import discover_packages as discover_packages
    from livery.workshop_sdk._workspace import (
        effective_package_contract as effective_package_contract,
    )
    from livery.workshop_sdk._workspace import extension_set as extension_set
    from livery.workshop_sdk._workspace import extension_tools as extension_tools
    from livery.workshop_sdk._workspace import file_category as file_category
    from livery.workshop_sdk._workspace import graph_changed as graph_changed
    from livery.workshop_sdk._workspace import (
        holds_runtime_language as holds_runtime_language,
    )
    from livery.workshop_sdk._workspace import human_guidance as human_guidance
    from livery.workshop_sdk._workspace import (
        is_platform_neutral as is_platform_neutral,
    )
    from livery.workshop_sdk._workspace import is_sparse_checkout as is_sparse_checkout
    from livery.workshop_sdk._workspace import (
        load_contract_unjudged as load_contract_unjudged,
    )
    from livery.workshop_sdk._workspace import neighbours as neighbours
    from livery.workshop_sdk._workspace import (
        package_directories as package_directories,
    )
    from livery.workshop_sdk._workspace import package_file_bytes as package_file_bytes
    from livery.workshop_sdk._workspace import package_roots as package_roots
    from livery.workshop_sdk._workspace import piece_digests as piece_digests
    from livery.workshop_sdk._workspace import (
        platform_neutral_extensions as platform_neutral_extensions,
    )
    from livery.workshop_sdk._workspace import raw_packages as raw_packages
    from livery.workshop_sdk._workspace import read_contract as read_contract
    from livery.workshop_sdk._workspace import (
        read_package_contract as read_package_contract,
    )
    from livery.workshop_sdk._workspace import (
        rewrite_package_scalar as rewrite_package_scalar,
    )
    from livery.workshop_sdk._workspace import shipped_content as shipped_content
    from livery.workshop_sdk._workspace import sparse_file_bytes as sparse_file_bytes
    from livery.workshop_sdk._workspace import sparse_head_blobs as sparse_head_blobs
    from livery.workshop_sdk._workspace import tracked_repo_paths as tracked_repo_paths
    from livery.workshop_sdk._workspace import workspace_suite as workspace_suite

__version__: str
"""Package version of ``livery-workshop-sdk``."""

__all__ = [
    "ALL_SDK_ERROR_CODES",
    "FOOTPRINT_V2_SCHEMA",
    "HIDDEN_DISTS_VARIABLE",
    "HOST_ENTRY_POINTS",
    "LEG_VARIABLE",
    "MODULE_ROOTS",
    "ONE",
    "PACKAGES_DIR",
    "PART_BENCHES",
    "PART_CONFIG",
    "PART_DOCS",
    "PART_EXAMPLES",
    "PART_INTERFACE",
    "PART_NAMES",
    "PART_SOURCE",
    "PART_TESTS",
    "PART_TEST_HARNESS",
    "QUEUE_BATCHES_SERIES",
    "QUEUE_BRANCH_PREFIX",
    "RELEASE_NOTES",
    "TRIGGER_VARIABLE",
    "WORKSPACE_TESTS",
    "ActionRequest",
    "ActionResult",
    "BatchMember",
    "ChangeSet",
    "CompositeRegistry",
    "Delta",
    "DeployOutcome",
    "DeployResult",
    "DeployTarget",
    "Destination",
    "DirEntry",
    "Edge",
    "EntryKind",
    "ExecRequest",
    "ExecResult",
    "Footprint",
    "Guidance",
    "HasRequires",
    "HostBindings",
    "LegScope",
    "LockClosures",
    "LockEntry",
    "LogLevel",
    "ManifestEdge",
    "ManifestIdentity",
    "NarrowedPlan",
    "Neighbours",
    "Package",
    "PackageInfo",
    "PartRule",
    "PathTable",
    "PieceDigester",
    "Query",
    "ReferencedName",
    "RegistryTarget",
    "ReleaseNotes",
    "ReleaseRegistry",
    "RequirementWriter",
    "RunContext",
    "SdkError",
    "SdkErrorCode",
    "Shard",
    "SourceReferences",
    "StepInput",
    "SubTarget",
    "TOMLDecodeError",
    "TargetMode",
    "TestRoute",
    "TomlView",
    "ToolStubs",
    "UnitResult",
    "UnitStatus",
    "VerifiedBranch",
    "VerifiedPlan",
    "VersionProbe",
    "WorkspaceLock",
    "__version__",
    "absent_piece_digest",
    "allowed_runners",
    "answer",
    "ask",
    "ask_workspace",
    "batch_member",
    "batch_record_bases",
    "bind_host",
    "bound_host",
    "check_legs",
    "check_tool_stubs",
    "ci_run",
    "claimed_files",
    "clean_relpath",
    "clear_toml_cache",
    "contributions_for",
    "cooldown_cutoff",
    "cooldown_exemptions",
    "decode_footprints_v2",
    "default_runners",
    "dependencies_closure",
    "deploy_destination",
    "deployed_tool",
    "destinations",
    "dir_listing_digest",
    "discover_packages",
    "distribution_key",
    "effective_package_contract",
    "encode_footprints_v2",
    "exec",
    "exec_tool",
    "extension_set",
    "extension_tools",
    "extract_dotted_toml",
    "file_category",
    "filter_test_files_for_leg",
    "find_workspace_root",
    "forge_repository",
    "format_header",
    "generated_header",
    "graph_changed",
    "harness_packages",
    "head_tree_id",
    "holds_runtime_language",
    "human_guidance",
    "is_degradable_run",
    "is_example",
    "is_host_bound",
    "is_main_push",
    "is_platform_neutral",
    "is_queue_branch",
    "is_sparse_checkout",
    "json_section_digest",
    "judged",
    "leave_section",
    "leg_scope",
    "list_dir",
    "load_contract_unjudged",
    "load_standalone_contract",
    "locked_closures",
    "log",
    "main_check_policy",
    "mark_unit_skipped",
    "match_route_path",
    "nearest_extensions",
    "neighbours",
    "node_id",
    "normalize_relpath",
    "open_host",
    "open_toml",
    "optional_check_legs",
    "order_topologically",
    "own_source_env",
    "package_directories",
    "package_file_bytes",
    "package_roots",
    "packages_reached_by_tests",
    "parse_lock",
    "parse_lock_closures",
    "parse_semver",
    "parse_toml_text",
    "piece_digests",
    "planned_skipped_runners",
    "platform_leg",
    "platform_neutral_extensions",
    "proved_tree_branch",
    "provided",
    "python_matrix",
    "raw_packages",
    "read_contract",
    "read_file",
    "read_narrowed_plan",
    "read_package_contract",
    "read_series",
    "read_text",
    "read_toml_file",
    "read_toml_section",
    "read_verified_plan",
    "reads_outside_reach",
    "record_target_verdicts",
    "registry",
    "release_notes",
    "release_tag",
    "resolve_registries",
    "restore_release_assets",
    "rewrite_package_scalar",
    "run_phase",
    "runner_of_leg",
    "scoped_packages",
    "scripts_dir",
    "selected_files",
    "semver_caret_ceiling",
    "shard_of",
    "shipped_content",
    "skipped_runners",
    "sparse_file_bytes",
    "sparse_head_blobs",
    "state_store_settings",
    "step_extensions",
    "step_option",
    "step_package",
    "step_packages",
    "step_reads",
    "tested_packages",
    "testing",
    "toml_document",
    "toml_section_digest",
    "tool_receipts",
    "tool_stub_directory",
    "tool_stubs_current",
    "tracked_repo_paths",
    "try_deployed_tool",
    "upload_release_assets",
    "validate_series_name",
    "value_piece_digest",
    "venv_python",
    "verified_branch",
    "within_semver_caret",
    "workspace_dir",
    "workspace_suite",
    "write_series",
    "write_tool_stubs",
]

_EXPORTS: dict[str, str] = {
    "ALL_SDK_ERROR_CODES": "livery.workshop_sdk._errors",
    "ActionRequest": "livery.workshop_sdk._types",
    "ActionResult": "livery.workshop_sdk._types",
    "BatchMember": "livery.workshop_sdk._runs",
    "ChangeSet": "livery.workshop_sdk._graph",
    "CompositeRegistry": "livery.workshop_sdk._registries",
    "Delta": "livery.workshop_sdk._graph",
    "DeployOutcome": "livery.workshop_sdk._types",
    "DeployResult": "livery.workshop_sdk._deployments",
    "DeployTarget": "livery.workshop_sdk._types",
    "Destination": "livery.workshop_sdk._deployments",
    "DirEntry": "livery.workshop_sdk._types",
    "Edge": "livery.workshop_sdk._packages",
    "EntryKind": "livery.workshop_sdk._types",
    "ExecRequest": "livery.workshop_sdk._types",
    "ExecResult": "livery.workshop_sdk._types",
    "FOOTPRINT_V2_SCHEMA": "livery.workshop_sdk._footprint",
    "Footprint": "livery.workshop_sdk._footprint",
    "Guidance": "livery.workshop_sdk._workspace",
    "HIDDEN_DISTS_VARIABLE": "livery.workshop_sdk._variables",
    "HOST_ENTRY_POINTS": "livery.workshop_sdk._host",
    "HasRequires": "livery.workshop_sdk._packages",
    "HostBindings": "livery.workshop_sdk._host",
    "LEG_VARIABLE": "livery.workshop_sdk._variables",
    "LegScope": "livery.workshop_sdk._runs",
    "LockClosures": "livery.workshop_sdk._lock_closures",
    "LockEntry": "livery.workshop_sdk._lock_closures",
    "LogLevel": "livery.workshop_sdk._types",
    "MODULE_ROOTS": "livery.workshop_sdk._queries",
    "ManifestEdge": "livery.workshop_sdk._graph",
    "ManifestIdentity": "livery.workshop_sdk._packages",
    "NarrowedPlan": "livery.workshop_sdk._runs",
    "Neighbours": "livery.workshop_sdk._packages",
    "ONE": "livery.workshop_sdk._runs",
    "PACKAGES_DIR": "livery.workshop_sdk._variables",
    "PART_BENCHES": "livery.workshop_sdk._graph",
    "PART_CONFIG": "livery.workshop_sdk._graph",
    "PART_DOCS": "livery.workshop_sdk._graph",
    "PART_EXAMPLES": "livery.workshop_sdk._graph",
    "PART_INTERFACE": "livery.workshop_sdk._graph",
    "PART_NAMES": "livery.workshop_sdk._graph",
    "PART_SOURCE": "livery.workshop_sdk._graph",
    "PART_TESTS": "livery.workshop_sdk._graph",
    "PART_TEST_HARNESS": "livery.workshop_sdk._graph",
    "Package": "livery.workshop_sdk._packages",
    "PackageInfo": "livery.workshop_sdk._types",
    "PartRule": "livery.workshop_sdk._graph",
    "PathTable": "livery.workshop_sdk._footprint",
    "PieceDigester": "livery.workshop_sdk._footprint",
    "QUEUE_BATCHES_SERIES": "livery.workshop_sdk._runs",
    "QUEUE_BRANCH_PREFIX": "livery.workshop_sdk._runs",
    "Query": "livery.workshop_sdk._queries",
    "RELEASE_NOTES": "livery.workshop_sdk._release",
    "ReferencedName": "livery.workshop_sdk._packages",
    "RegistryTarget": "livery.workshop_sdk._registries",
    "ReleaseNotes": "livery.workshop_sdk._release",
    "ReleaseRegistry": "livery.workshop_sdk._release",
    "RequirementWriter": "livery.workshop_sdk._queries",
    "RunContext": "livery.workshop_sdk._runs",
    "SdkError": "livery.workshop_sdk._errors",
    "SdkErrorCode": "livery.workshop_sdk._errors",
    "Shard": "livery.workshop_sdk._runs",
    "SourceReferences": "livery.workshop_sdk._packages",
    "StepInput": "livery.workshop_sdk._types",
    "SubTarget": "livery.workshop_sdk._graph",
    "TOMLDecodeError": "livery.workshop_sdk._toml_files",
    "TRIGGER_VARIABLE": "livery.workshop_sdk._variables",
    "TargetMode": "livery.workshop_sdk._deployments",
    "TestRoute": "livery.workshop_sdk._packages",
    "TomlView": "livery.workshop_sdk._toml_files",
    "ToolStubs": "livery.workshop_sdk._tools",
    "UnitResult": "livery.workshop_sdk._types",
    "UnitStatus": "livery.workshop_sdk._types",
    "VerifiedBranch": "livery.workshop_sdk._runs",
    "VerifiedPlan": "livery.workshop_sdk._runs",
    "VersionProbe": "livery.workshop_sdk._registries",
    "WORKSPACE_TESTS": "livery.workshop_sdk._packages",
    "WorkspaceLock": "livery.workshop_sdk._queries",
    "absent_piece_digest": "livery.workshop_sdk._footprint",
    "allowed_runners": "livery.workshop_sdk._ci",
    "answer": "livery.workshop_sdk._host",
    "ask": "livery.workshop_sdk._host",
    "ask_workspace": "livery.workshop_sdk._asking",
    "batch_member": "livery.workshop_sdk._ci",
    "batch_record_bases": "livery.workshop_sdk._ci",
    "bind_host": "livery.workshop_sdk._host",
    "bound_host": "livery.workshop_sdk._host",
    "check_legs": "livery.workshop_sdk._ci",
    "check_tool_stubs": "livery.workshop_sdk._tools",
    "ci_run": "livery.workshop_sdk._ci",
    "claimed_files": "livery.workshop_sdk._steps",
    "clean_relpath": "livery.workshop_sdk._footprint",
    "clear_toml_cache": "livery.workshop_sdk._toml_files",
    "contributions_for": "livery.workshop_sdk._workspace",
    "cooldown_cutoff": "livery.workshop_sdk._tools",
    "cooldown_exemptions": "livery.workshop_sdk._tools",
    "decode_footprints_v2": "livery.workshop_sdk._footprint",
    "default_runners": "livery.workshop_sdk._ci",
    "dependencies_closure": "livery.workshop_sdk._packages",
    "deploy_destination": "livery.workshop_sdk._deployments",
    "deployed_tool": "livery.workshop_sdk._tools",
    "destinations": "livery.workshop_sdk._deployments",
    "dir_listing_digest": "livery.workshop_sdk._workspace",
    "discover_packages": "livery.workshop_sdk._workspace",
    "distribution_key": "livery.workshop_sdk._lock_closures",
    "effective_package_contract": "livery.workshop_sdk._workspace",
    "encode_footprints_v2": "livery.workshop_sdk._footprint",
    "exec": "livery.workshop_sdk._host",
    "exec_tool": "livery.workshop_sdk._host",
    "extension_set": "livery.workshop_sdk._workspace",
    "extension_tools": "livery.workshop_sdk._workspace",
    "extract_dotted_toml": "livery.workshop_sdk._toml_files",
    "file_category": "livery.workshop_sdk._workspace",
    "filter_test_files_for_leg": "livery.workshop_sdk._ci",
    "find_workspace_root": "livery.workshop_sdk._standalone",
    "forge_repository": "livery.workshop_sdk._ci",
    "format_header": "livery.workshop_sdk._headers",
    "generated_header": "livery.workshop_sdk._headers",
    "graph_changed": "livery.workshop_sdk._workspace",
    "harness_packages": "livery.workshop_sdk._reach",
    "head_tree_id": "livery.workshop_sdk._ci",
    "holds_runtime_language": "livery.workshop_sdk._workspace",
    "human_guidance": "livery.workshop_sdk._workspace",
    "is_degradable_run": "livery.workshop_sdk._runs",
    "is_example": "livery.workshop_sdk._files",
    "is_host_bound": "livery.workshop_sdk._host",
    "is_main_push": "livery.workshop_sdk._runs",
    "is_platform_neutral": "livery.workshop_sdk._workspace",
    "is_queue_branch": "livery.workshop_sdk._runs",
    "is_sparse_checkout": "livery.workshop_sdk._workspace",
    "json_section_digest": "livery.workshop_sdk._footprint",
    "judged": "livery.workshop_sdk._steps",
    "leave_section": "livery.workshop_sdk._ci",
    "leg_scope": "livery.workshop_sdk._ci",
    "list_dir": "livery.workshop_sdk._host",
    "load_contract_unjudged": "livery.workshop_sdk._workspace",
    "load_standalone_contract": "livery.workshop_sdk._standalone",
    "locked_closures": "livery.workshop_sdk._lock_closures",
    "log": "livery.workshop_sdk._host",
    "main_check_policy": "livery.workshop_sdk._ci",
    "mark_unit_skipped": "livery.workshop_sdk._steps",
    "match_route_path": "livery.workshop_sdk._files",
    "nearest_extensions": "livery.workshop_sdk._packages",
    "neighbours": "livery.workshop_sdk._workspace",
    "node_id": "livery.workshop_sdk._graph",
    "normalize_relpath": "livery.workshop_sdk._path",
    "open_host": "livery.workshop_sdk._host",
    "open_toml": "livery.workshop_sdk._toml_files",
    "optional_check_legs": "livery.workshop_sdk._ci",
    "order_topologically": "livery.workshop_sdk._packages",
    "own_source_env": "livery.workshop_sdk._packages",
    "package_directories": "livery.workshop_sdk._workspace",
    "package_file_bytes": "livery.workshop_sdk._workspace",
    "package_roots": "livery.workshop_sdk._workspace",
    "packages_reached_by_tests": "livery.workshop_sdk._steps",
    "parse_lock": "livery.workshop_sdk._lock_closures",
    "parse_lock_closures": "livery.workshop_sdk._lock_closures",
    "parse_semver": "livery.workshop_sdk._versions",
    "parse_toml_text": "livery.workshop_sdk._toml_files",
    "piece_digests": "livery.workshop_sdk._workspace",
    "planned_skipped_runners": "livery.workshop_sdk._ci",
    "platform_leg": "livery.workshop_sdk._runs",
    "platform_neutral_extensions": "livery.workshop_sdk._workspace",
    "proved_tree_branch": "livery.workshop_sdk._ci",
    "provided": "livery.workshop_sdk._steps",
    "python_matrix": "livery.workshop_sdk._ci",
    "raw_packages": "livery.workshop_sdk._workspace",
    "read_contract": "livery.workshop_sdk._workspace",
    "read_file": "livery.workshop_sdk._host",
    "read_narrowed_plan": "livery.workshop_sdk._ci",
    "read_package_contract": "livery.workshop_sdk._workspace",
    "read_series": "livery.workshop_sdk._host",
    "read_text": "livery.workshop_sdk._host",
    "read_toml_file": "livery.workshop_sdk._toml_files",
    "read_toml_section": "livery.workshop_sdk._toml",
    "read_verified_plan": "livery.workshop_sdk._ci",
    "reads_outside_reach": "livery.workshop_sdk._reach",
    "record_target_verdicts": "livery.workshop_sdk._steps",
    "registry": "livery.workshop_sdk._release",
    "release_notes": "livery.workshop_sdk._release",
    "release_tag": "livery.workshop_sdk._packages",
    "resolve_registries": "livery.workshop_sdk._release",
    "restore_release_assets": "livery.workshop_sdk._release",
    "rewrite_package_scalar": "livery.workshop_sdk._workspace",
    "run_phase": "livery.workshop_sdk._steps",
    "runner_of_leg": "livery.workshop_sdk._runs",
    "scoped_packages": "livery.workshop_sdk._steps",
    "scripts_dir": "livery.workshop_sdk._venv",
    "selected_files": "livery.workshop_sdk._steps",
    "semver_caret_ceiling": "livery.workshop_sdk._versions",
    "shard_of": "livery.workshop_sdk._runs",
    "shipped_content": "livery.workshop_sdk._workspace",
    "skipped_runners": "livery.workshop_sdk._ci",
    "sparse_file_bytes": "livery.workshop_sdk._workspace",
    "sparse_head_blobs": "livery.workshop_sdk._workspace",
    "state_store_settings": "livery.workshop_sdk._ci",
    "step_extensions": "livery.workshop_sdk._steps",
    "step_option": "livery.workshop_sdk._steps",
    "step_package": "livery.workshop_sdk._steps",
    "step_packages": "livery.workshop_sdk._steps",
    "step_reads": "livery.workshop_sdk._steps",
    "tested_packages": "livery.workshop_sdk._reach",
    "toml_document": "livery.workshop_sdk._footprint",
    "toml_section_digest": "livery.workshop_sdk._footprint",
    "tool_receipts": "livery.workshop_sdk._tools",
    "tool_stub_directory": "livery.workshop_sdk._tools",
    "tool_stubs_current": "livery.workshop_sdk._tools",
    "tracked_repo_paths": "livery.workshop_sdk._workspace",
    "try_deployed_tool": "livery.workshop_sdk._tools",
    "upload_release_assets": "livery.workshop_sdk._release",
    "validate_series_name": "livery.workshop_sdk._path",
    "value_piece_digest": "livery.workshop_sdk._footprint",
    "venv_python": "livery.workshop_sdk._venv",
    "verified_branch": "livery.workshop_sdk._ci",
    "within_semver_caret": "livery.workshop_sdk._versions",
    "workspace_dir": "livery.workshop_sdk._steps",
    "workspace_suite": "livery.workshop_sdk._workspace",
    "write_series": "livery.workshop_sdk._host",
    "write_tool_stubs": "livery.workshop_sdk._tools",
}

_PACKAGES = ("testing",)


def __getattr__(name: str) -> object:
    """Serve a public name from its private module on first use, then cache it."""
    import importlib

    if name == "__version__":
        import importlib.metadata

        value: object = importlib.metadata.version("livery-workshop-sdk")
    elif name in _PACKAGES:
        value = importlib.import_module(f"livery.workshop_sdk.{name}")
    else:
        module = _EXPORTS.get(name)
        if module is None:
            raise AttributeError(
                f"module 'livery.workshop_sdk' has no attribute {name!r}"
            )
        value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
