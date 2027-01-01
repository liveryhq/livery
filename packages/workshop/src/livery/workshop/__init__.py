"""The livery ecosystem's devkit.

The task surface arrives through the footman plugin
(``plugin("livery.workshop")``). The names here are for the code that
changes a repository and its forge: the change workflow, the release
train, the merge queue and the issue verbs. Every other extension uses
[livery.workshop_sdk][], which imports the standard library alone and
asks the workshop its questions through the host the workshop binds.

The workspace is what [livery.workshop.workspace_root][] finds, its
packages are what [livery.workshop.discover_packages][] answers, each a
[livery.workshop.Package][], and a contract's judged keys are what
[livery.workshop.read_contract][] reads. What the listed extensions say
about a package or the workspace is asked with
[livery.workshop.answer][].

The repository on its forge is [livery.workshop.this_repository][] on
[livery.workshop.this_forge][], whose everyday token
[livery.workshop.forge_token][] resolves. The workshop's series live on
the checkout's state store, [livery.workshop.state_store][], and the CI
run a process belongs to is [livery.workshop.ci_run][].

A release reads its members with [livery.workshop.discover_release][],
in the order [livery.workshop.order_topologically][] gives, builds each
with [livery.workshop.build_release][], and publishes to the registry
[livery.workshop.resolve_registry][] names. The members a job of the
release trigger builds before the wave are the workspace's answer to
[livery.workshop.JOB_BUILT_MEMBERS][].

[livery.workshop.run_phase_over][] runs a phase's steps over named
packages, and [livery.workshop.apply_project][] writes the workspace's
root project file. A step in code may take a
[livery.workshop.PhaseContext][] in place of the SDK's
[livery.workshop_sdk.StepInput][].
"""

from __future__ import annotations

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module when it is read, so importing
# one private module of the workshop never loads the rest.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.workshop import testing as testing
    from livery.workshop._ci_context import TRIGGER_VARIABLE as TRIGGER_VARIABLE
    from livery.workshop._ci_context import ci_run as ci_run
    from livery.workshop._ci_context import event_payload as event_payload
    from livery.workshop._ci_context import state_store as state_store
    from livery.workshop._ci_generate import DRIVER_DIST as DRIVER_DIST
    from livery.workshop._ci_tasks import RECENT_RUNS as RECENT_RUNS
    from livery.workshop._ci_tasks import (
        cancel_superseded_runs as cancel_superseded_runs,
    )
    from livery.workshop._ci_tasks import follow_run as follow_run
    from livery.workshop._contract import CONTRACT as CONTRACT
    from livery.workshop._contract import (
        effective_package_contract as effective_package_contract,
    )
    from livery.workshop._contract import load_contract as load_contract
    from livery.workshop._contract import (
        load_contract_unjudged as load_contract_unjudged,
    )
    from livery.workshop._contract import read_contract as read_contract
    from livery.workshop._contract import (
        read_package_contract as read_package_contract,
    )
    from livery.workshop._contract import unjudged as unjudged
    from livery.workshop._conventional import (
        CONVENTIONAL_TITLE_RE as CONVENTIONAL_TITLE_RE,
    )
    from livery.workshop._conventional import CONVENTIONAL_TYPES as CONVENTIONAL_TYPES
    from livery.workshop._degrade import SKIP_RUNNERS_VAR as SKIP_RUNNERS_VAR
    from livery.workshop._degrade import format_duration as format_duration
    from livery.workshop._degrade import (
        parse_degraded_runners as parse_degraded_runners,
    )
    from livery.workshop._dependencies import (
        probe_upgrade_exclude_newer_args as probe_upgrade_exclude_newer_args,
    )
    from livery.workshop._diagnostics import DIAGNOSTICS_SERIES as DIAGNOSTICS_SERIES
    from livery.workshop._diagnostics import record_diagnostic as record_diagnostic
    from livery.workshop._env_tasks import START_PATH_VARIABLE as START_PATH_VARIABLE
    from livery.workshop._extensions import (
        installed_declaration as installed_declaration,
    )
    from livery.workshop._extensions import listing as listing
    from livery.workshop._extensions import workspace_root as workspace_root
    from livery.workshop._forge_lane import admin_repository as admin_repository
    from livery.workshop._forge_lane import forge_kind as forge_kind
    from livery.workshop._forge_lane import fork_context as fork_context
    from livery.workshop._forge_lane import pull_request_for as pull_request_for
    from livery.workshop._forge_lane import this_forge as this_forge
    from livery.workshop._forge_lane import this_repository as this_repository
    from livery.workshop._fragment_engine import RENDERED_MANIFEST as RENDERED_MANIFEST
    from livery.workshop._fragment_engine import read_rendered as read_rendered
    from livery.workshop._fragment_engine import receipts_from as receipts_from
    from livery.workshop._governance import GOVERNED_PATHS as GOVERNED_PATHS
    from livery.workshop._governance import SCHEDULE_PREFIX as SCHEDULE_PREFIX
    from livery.workshop._governance import (
        SECURITY_SENSITIVE_LABEL as SECURITY_SENSITIVE_LABEL,
    )
    from livery.workshop._governance import (
        SECURITY_WARNING_MARKER as SECURITY_WARNING_MARKER,
    )
    from livery.workshop._governance import (
        apply_security_warning_banner as apply_security_warning_banner,
    )
    from livery.workshop._governance import assert_configuration as assert_configuration
    from livery.workshop._governance import contract_changed as contract_changed
    from livery.workshop._governance import contract_config as contract_config
    from livery.workshop._governance import (
        explain_privileged_diff as explain_privileged_diff,
    )
    from livery.workshop._governance import governance_entries as governance_entries
    from livery.workshop._governance import governance_paths as governance_paths
    from livery.workshop._governance import place_secret as place_secret
    from livery.workshop._governance import reconcile_schedules as reconcile_schedules
    from livery.workshop._governance import remove_secret as remove_secret
    from livery.workshop._governance import (
        required_context_string as required_context_string,
    )
    from livery.workshop._graph import order_topologically as order_topologically
    from livery.workshop._isolated import (
        validate_workshop_version as validate_workshop_version,
    )
    from livery.workshop._lifecycle import build_release as build_release
    from livery.workshop._lifecycle import current_version as current_version
    from livery.workshop._lifecycle import distributions as distributions
    from livery.workshop._lifecycle import has_isolated_test as has_isolated_test
    from livery.workshop._lifecycle import isolated_test as isolated_test
    from livery.workshop._lifecycle import package_registry as package_registry
    from livery.workshop._lifecycle import publish_package as publish_package
    from livery.workshop._lifecycle import stamp_package as stamp_package
    from livery.workshop._lifecycle import verify_package as verify_package
    from livery.workshop._lifecycle import version_files as version_files
    from livery.workshop._metrics import METRICS_SERIES as METRICS_SERIES
    from livery.workshop._packages import Package as Package
    from livery.workshop._packages import discover_packages as discover_packages
    from livery.workshop._packages import package_roots as package_roots
    from livery.workshop._packages import receipt_member as receipt_member
    from livery.workshop._packages import release_tag as release_tag
    from livery.workshop._packages import workspace_suite as workspace_suite
    from livery.workshop._phases import PhaseContext as PhaseContext
    from livery.workshop._proved import PROVED_FAMILY as PROVED_FAMILY
    from livery.workshop._proved import QUEUE_BRANCH_PREFIX as QUEUE_BRANCH_PREFIX
    from livery.workshop._proved import BatchProvenance as BatchProvenance
    from livery.workshop._proved import ProvedTree as ProvedTree
    from livery.workshop._proved import base_proved as base_proved
    from livery.workshop._proved import flaky_failing_units as flaky_failing_units
    from livery.workshop._proved import is_tree_proved as is_tree_proved
    from livery.workshop._proved import (
        promote_proved_tree_to_main as promote_proved_tree_to_main,
    )
    from livery.workshop._proved import read_batch_provenance as read_batch_provenance
    from livery.workshop._proved import read_proved_tree as read_proved_tree
    from livery.workshop._proved import (
        write_batch_provenance as write_batch_provenance,
    )
    from livery.workshop._publish import MANIFESTS_DIR as MANIFESTS_DIR
    from livery.workshop._publish import build_release_dists as build_release_dists
    from livery.workshop._publish import changelog_at as changelog_at
    from livery.workshop._publish import collected as collected
    from livery.workshop._publish import discover_release as discover_release
    from livery.workshop._publish import (
        format_manifest_trailer as format_manifest_trailer,
    )
    from livery.workshop._publish import index_target as index_target
    from livery.workshop._publish import manifest_at as manifest_at
    from livery.workshop._publish import manifest_from_message as manifest_from_message
    from livery.workshop._publish import (
        manifest_paths_in_commit as manifest_paths_in_commit,
    )
    from livery.workshop._publish import publish_release as publish_release
    from livery.workshop._publish import read_manifest as read_manifest
    from livery.workshop._publish import release_manifest_path as release_manifest_path
    from livery.workshop._publish import verify_release as verify_release
    from livery.workshop._pythons import (
        gate_pythons_unjudged as gate_pythons_unjudged,
    )
    from livery.workshop._quality import check_workspace as check_workspace
    from livery.workshop._quality import proved_decision as proved_decision
    from livery.workshop._quality import run_phase_over as run_phase_over
    from livery.workshop._quality import say_skipped as say_skipped
    from livery.workshop._queries import CURRENT_VERSION as CURRENT_VERSION
    from livery.workshop._queries import JOB_BUILT_MEMBERS as JOB_BUILT_MEMBERS
    from livery.workshop._queries import STATUS_VERDICT as STATUS_VERDICT
    from livery.workshop._queries import SUBMIT_ARM as SUBMIT_ARM
    from livery.workshop._queries import WORKSPACE_LOCKS as WORKSPACE_LOCKS
    from livery.workshop._queries import ArmHandler as ArmHandler
    from livery.workshop._queries import ChangeRequest as ChangeRequest
    from livery.workshop._queries import ChangeResult as ChangeResult
    from livery.workshop._queries import ChangeSender as ChangeSender
    from livery.workshop._queries import SyncBranchHook as SyncBranchHook
    from livery.workshop._queries import VerdictContributor as VerdictContributor
    from livery.workshop._queries import answer as answer
    from livery.workshop._rebase import merge_branch as merge_branch
    from livery.workshop._rebase import merge_in_progress as merge_in_progress
    from livery.workshop._rebase import prepare_merge_commit as prepare_merge_commit
    from livery.workshop._registries import resolve_registries as resolve_registries
    from livery.workshop._registries import resolve_registry as resolve_registry
    from livery.workshop._release_notes import (
        NO_RELEASE_NOTES_PROVIDER as NO_RELEASE_NOTES_PROVIDER,
    )
    from livery.workshop._release_notes import release_notes as release_notes
    from livery.workshop._runners import optional_runners as optional_runners
    from livery.workshop._runners import root_runners as root_runners
    from livery.workshop._scope import verified_branch as verified_branch
    from livery.workshop._series import mirrored_prefixes as mirrored_prefixes
    from livery.workshop._series import mirrored_series as mirrored_series
    from livery.workshop._shard import ONE as ONE
    from livery.workshop._shard import platform_leg as platform_leg
    from livery.workshop._shell import coding_agent as coding_agent
    from livery.workshop._shell import launch_shell as launch_shell
    from livery.workshop._stack import record_stack as record_stack
    from livery.workshop._stack import stack as stack
    from livery.workshop._sync import continue_on_moved_code as continue_on_moved_code
    from livery.workshop._sync import (
        ensure_fresh_desk_mirror as ensure_fresh_desk_mirror,
    )
    from livery.workshop._sync import restack as restack
    from livery.workshop._sync import resync_after_move as resync_after_move
    from livery.workshop._sync import stale_locks as stale_locks
    from livery.workshop._sync import store_lines as store_lines
    from livery.workshop._templates import apply_project as apply_project
    from livery.workshop._tokens import (
        configure_ci_git_push_token as configure_ci_git_push_token,
    )
    from livery.workshop._tokens import (
        connect_role_github_app as connect_role_github_app,
    )
    from livery.workshop._tokens import forge_token as forge_token
    from livery.workshop._traces import AboutRun as AboutRun
    from livery.workshop._traces import drop_chain as drop_chain
    from livery.workshop._traces import drop_run as drop_run
    from livery.workshop._traces import record_about as record_about
    from livery.workshop._traces import record_about_runs as record_about_runs
    from livery.workshop._traces import runs_about as runs_about
    from livery.workshop._triggers import main_check_policy as main_check_policy
    from livery.workshop._uv import run_uv as run_uv
    from livery.workshop._variables import workspace_variables as workspace_variables
    from livery.workshop._verdict import EXIT_BEHIND as EXIT_BEHIND
    from livery.workshop._verdict import EXIT_CI_FAILED as EXIT_CI_FAILED
    from livery.workshop._verdict import EXIT_CLOSED as EXIT_CLOSED
    from livery.workshop._verdict import EXIT_CONFLICTS as EXIT_CONFLICTS
    from livery.workshop._verdict import EXIT_DISARMED as EXIT_DISARMED
    from livery.workshop._verdict import EXIT_STALLED as EXIT_STALLED
    from livery.workshop._verdict import EXIT_TIMEOUT as EXIT_TIMEOUT
    from livery.workshop._verdict import EXIT_UNREACHABLE as EXIT_UNREACHABLE
    from livery.workshop._verdict import FollowTimedOut as FollowTimedOut
    from livery.workshop._verdict import ForgeUnreachable as ForgeUnreachable
    from livery.workshop._verdict import JobWatch as JobWatch
    from livery.workshop._verdict import Pending as Pending
    from livery.workshop._verdict import Transient as Transient
    from livery.workshop._verdict import Verdict as Verdict
    from livery.workshop._verdict import follow as follow
    from livery.workshop._versions import derive_version as derive_version
    from livery.workshop._versions import latest_released as latest_released
    from livery.workshop._versions import release_pathspecs as release_pathspecs
    from livery.workshop_sdk import TOMLDecodeError as TOMLDecodeError
    from livery.workshop_sdk import parse_toml_text as parse_toml_text
    from livery.workshop_sdk import read_toml_file as read_toml_file

__version__: str

__all__ = [
    "CONTRACT",
    "CONVENTIONAL_TITLE_RE",
    "CONVENTIONAL_TYPES",
    "CURRENT_VERSION",
    "DIAGNOSTICS_SERIES",
    "DRIVER_DIST",
    "EXIT_BEHIND",
    "EXIT_CI_FAILED",
    "EXIT_CLOSED",
    "EXIT_CONFLICTS",
    "EXIT_DISARMED",
    "EXIT_STALLED",
    "EXIT_TIMEOUT",
    "EXIT_UNREACHABLE",
    "GOVERNED_PATHS",
    "JOB_BUILT_MEMBERS",
    "MANIFESTS_DIR",
    "METRICS_SERIES",
    "NO_RELEASE_NOTES_PROVIDER",
    "ONE",
    "PROVED_FAMILY",
    "QUEUE_BRANCH_PREFIX",
    "RECENT_RUNS",
    "RENDERED_MANIFEST",
    "SCHEDULE_PREFIX",
    "SECURITY_SENSITIVE_LABEL",
    "SECURITY_WARNING_MARKER",
    "SKIP_RUNNERS_VAR",
    "START_PATH_VARIABLE",
    "STATUS_VERDICT",
    "SUBMIT_ARM",
    "TRIGGER_VARIABLE",
    "WORKSPACE_LOCKS",
    "AboutRun",
    "ArmHandler",
    "BatchProvenance",
    "ChangeRequest",
    "ChangeResult",
    "ChangeSender",
    "FollowTimedOut",
    "ForgeUnreachable",
    "JobWatch",
    "Package",
    "Pending",
    "PhaseContext",
    "ProvedTree",
    "SyncBranchHook",
    "TOMLDecodeError",
    "Transient",
    "Verdict",
    "VerdictContributor",
    "__version__",
    "admin_repository",
    "answer",
    "apply_project",
    "apply_security_warning_banner",
    "assert_configuration",
    "base_proved",
    "build_release",
    "build_release_dists",
    "cancel_superseded_runs",
    "changelog_at",
    "check_workspace",
    "ci_run",
    "coding_agent",
    "collected",
    "configure_ci_git_push_token",
    "connect_role_github_app",
    "continue_on_moved_code",
    "contract_changed",
    "contract_config",
    "current_version",
    "derive_version",
    "discover_packages",
    "discover_release",
    "distributions",
    "drop_chain",
    "drop_run",
    "effective_package_contract",
    "ensure_fresh_desk_mirror",
    "event_payload",
    "explain_privileged_diff",
    "flaky_failing_units",
    "follow",
    "follow_run",
    "forge_kind",
    "forge_token",
    "fork_context",
    "format_duration",
    "format_manifest_trailer",
    "gate_pythons_unjudged",
    "governance_entries",
    "governance_paths",
    "has_isolated_test",
    "index_target",
    "installed_declaration",
    "is_tree_proved",
    "isolated_test",
    "latest_released",
    "launch_shell",
    "listing",
    "load_contract",
    "load_contract_unjudged",
    "main_check_policy",
    "manifest_at",
    "manifest_from_message",
    "manifest_paths_in_commit",
    "merge_branch",
    "merge_in_progress",
    "mirrored_prefixes",
    "mirrored_series",
    "optional_runners",
    "order_topologically",
    "package_registry",
    "package_roots",
    "parse_degraded_runners",
    "parse_toml_text",
    "place_secret",
    "platform_leg",
    "prepare_merge_commit",
    "probe_upgrade_exclude_newer_args",
    "promote_proved_tree_to_main",
    "proved_decision",
    "publish_package",
    "publish_release",
    "pull_request_for",
    "read_batch_provenance",
    "read_contract",
    "read_manifest",
    "read_package_contract",
    "read_proved_tree",
    "read_rendered",
    "read_toml_file",
    "receipt_member",
    "receipts_from",
    "reconcile_schedules",
    "record_about",
    "record_about_runs",
    "record_diagnostic",
    "record_stack",
    "release_manifest_path",
    "release_notes",
    "release_pathspecs",
    "release_tag",
    "remove_secret",
    "required_context_string",
    "resolve_registries",
    "resolve_registry",
    "restack",
    "resync_after_move",
    "root_runners",
    "run_phase_over",
    "run_uv",
    "runs_about",
    "say_skipped",
    "stack",
    "stale_locks",
    "stamp_package",
    "state_store",
    "store_lines",
    "testing",
    "this_forge",
    "this_repository",
    "unjudged",
    "validate_workshop_version",
    "verified_branch",
    "verify_package",
    "verify_release",
    "version_files",
    "workspace_root",
    "workspace_suite",
    "workspace_variables",
    "write_batch_provenance",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "AboutRun": "livery.workshop._traces",
    "ArmHandler": "livery.workshop._queries",
    "BatchProvenance": "livery.workshop._proved",
    "CONTRACT": "livery.workshop._contract",
    "CONVENTIONAL_TITLE_RE": "livery.workshop._conventional",
    "CONVENTIONAL_TYPES": "livery.workshop._conventional",
    "CURRENT_VERSION": "livery.workshop._queries",
    "ChangeRequest": "livery.workshop._queries",
    "ChangeResult": "livery.workshop._queries",
    "ChangeSender": "livery.workshop._queries",
    "DIAGNOSTICS_SERIES": "livery.workshop._diagnostics",
    "DRIVER_DIST": "livery.workshop._ci_generate",
    "EXIT_BEHIND": "livery.workshop._verdict",
    "EXIT_CI_FAILED": "livery.workshop._verdict",
    "EXIT_CLOSED": "livery.workshop._verdict",
    "EXIT_CONFLICTS": "livery.workshop._verdict",
    "EXIT_DISARMED": "livery.workshop._verdict",
    "EXIT_STALLED": "livery.workshop._verdict",
    "EXIT_TIMEOUT": "livery.workshop._verdict",
    "EXIT_UNREACHABLE": "livery.workshop._verdict",
    "FollowTimedOut": "livery.workshop._verdict",
    "ForgeUnreachable": "livery.workshop._verdict",
    "GOVERNED_PATHS": "livery.workshop._governance",
    "JOB_BUILT_MEMBERS": "livery.workshop._queries",
    "JobWatch": "livery.workshop._verdict",
    "MANIFESTS_DIR": "livery.workshop._publish",
    "METRICS_SERIES": "livery.workshop._metrics",
    "NO_RELEASE_NOTES_PROVIDER": "livery.workshop._release_notes",
    "ONE": "livery.workshop._shard",
    "PROVED_FAMILY": "livery.workshop._proved",
    "QUEUE_BRANCH_PREFIX": "livery.workshop._proved",
    "Package": "livery.workshop._packages",
    "Pending": "livery.workshop._verdict",
    "PhaseContext": "livery.workshop._phases",
    "ProvedTree": "livery.workshop._proved",
    "RECENT_RUNS": "livery.workshop._ci_tasks",
    "RENDERED_MANIFEST": "livery.workshop._fragment_engine",
    "SCHEDULE_PREFIX": "livery.workshop._governance",
    "SECURITY_SENSITIVE_LABEL": "livery.workshop._governance",
    "SECURITY_WARNING_MARKER": "livery.workshop._governance",
    "SKIP_RUNNERS_VAR": "livery.workshop._degrade",
    "START_PATH_VARIABLE": "livery.workshop._env_tasks",
    "STATUS_VERDICT": "livery.workshop._queries",
    "SUBMIT_ARM": "livery.workshop._queries",
    "SyncBranchHook": "livery.workshop._queries",
    "TOMLDecodeError": "livery.workshop_sdk",
    "TRIGGER_VARIABLE": "livery.workshop._roots",
    "Transient": "livery.workshop._verdict",
    "Verdict": "livery.workshop._verdict",
    "VerdictContributor": "livery.workshop._queries",
    "WORKSPACE_LOCKS": "livery.workshop._queries",
    "admin_repository": "livery.workshop._forge_lane",
    "answer": "livery.workshop._queries",
    "apply_project": "livery.workshop._templates",
    "apply_security_warning_banner": "livery.workshop._governance",
    "assert_configuration": "livery.workshop._governance",
    "base_proved": "livery.workshop._proved",
    "build_release": "livery.workshop._lifecycle",
    "build_release_dists": "livery.workshop._publish",
    "cancel_superseded_runs": "livery.workshop._ci_tasks",
    "changelog_at": "livery.workshop._publish",
    "check_workspace": "livery.workshop._quality",
    "ci_run": "livery.workshop._ci_context",
    "coding_agent": "livery.workshop._shell",
    "collected": "livery.workshop._publish",
    "configure_ci_git_push_token": "livery.workshop._tokens",
    "connect_role_github_app": "livery.workshop._tokens",
    "continue_on_moved_code": "livery.workshop._sync",
    "contract_changed": "livery.workshop._governance",
    "contract_config": "livery.workshop._governance",
    "current_version": "livery.workshop._lifecycle",
    "derive_version": "livery.workshop._versions",
    "discover_packages": "livery.workshop._packages",
    "discover_release": "livery.workshop._publish",
    "distributions": "livery.workshop._lifecycle",
    "drop_chain": "livery.workshop._traces",
    "drop_run": "livery.workshop._traces",
    "ensure_fresh_desk_mirror": "livery.workshop._sync",
    "event_payload": "livery.workshop._ci_context",
    "explain_privileged_diff": "livery.workshop._governance",
    "flaky_failing_units": "livery.workshop._proved",
    "follow": "livery.workshop._verdict",
    "follow_run": "livery.workshop._ci_tasks",
    "forge_kind": "livery.workshop._forge_lane",
    "forge_token": "livery.workshop._tokens",
    "fork_context": "livery.workshop._forge_lane",
    "format_duration": "livery.workshop._degrade",
    "format_manifest_trailer": "livery.workshop._publish",
    "gate_pythons_unjudged": "livery.workshop._pythons",
    "governance_entries": "livery.workshop._governance",
    "governance_paths": "livery.workshop._governance",
    "has_isolated_test": "livery.workshop._lifecycle",
    "index_target": "livery.workshop._publish",
    "installed_declaration": "livery.workshop._extensions",
    "is_tree_proved": "livery.workshop._proved",
    "isolated_test": "livery.workshop._lifecycle",
    "latest_released": "livery.workshop._versions",
    "launch_shell": "livery.workshop._shell",
    "listing": "livery.workshop._extensions",
    "load_contract": "livery.workshop._contract",
    "load_contract_unjudged": "livery.workshop._contract",
    "main_check_policy": "livery.workshop._triggers",
    "manifest_at": "livery.workshop._publish",
    "manifest_from_message": "livery.workshop._publish",
    "manifest_paths_in_commit": "livery.workshop._publish",
    "merge_branch": "livery.workshop._rebase",
    "merge_in_progress": "livery.workshop._rebase",
    "mirrored_prefixes": "livery.workshop._series",
    "mirrored_series": "livery.workshop._series",
    "optional_runners": "livery.workshop._runners",
    "order_topologically": "livery.workshop._graph",
    "package_registry": "livery.workshop._lifecycle",
    "package_roots": "livery.workshop._packages",
    "parse_degraded_runners": "livery.workshop._degrade",
    "parse_toml_text": "livery.workshop_sdk",
    "place_secret": "livery.workshop._governance",
    "platform_leg": "livery.workshop._shard",
    "prepare_merge_commit": "livery.workshop._rebase",
    "probe_upgrade_exclude_newer_args": "livery.workshop._dependencies",
    "promote_proved_tree_to_main": "livery.workshop._proved",
    "proved_decision": "livery.workshop._quality",
    "publish_package": "livery.workshop._lifecycle",
    "publish_release": "livery.workshop._publish",
    "pull_request_for": "livery.workshop._forge_lane",
    "read_batch_provenance": "livery.workshop._proved",
    "read_contract": "livery.workshop._contract",
    "effective_package_contract": "livery.workshop._contract",
    "read_package_contract": "livery.workshop._contract",
    "read_manifest": "livery.workshop._publish",
    "read_proved_tree": "livery.workshop._proved",
    "read_rendered": "livery.workshop._fragment_engine",
    "read_toml_file": "livery.workshop_sdk",
    "receipt_member": "livery.workshop._packages",
    "receipts_from": "livery.workshop._fragment_engine",
    "reconcile_schedules": "livery.workshop._governance",
    "record_about": "livery.workshop._traces",
    "record_about_runs": "livery.workshop._traces",
    "record_diagnostic": "livery.workshop._diagnostics",
    "record_stack": "livery.workshop._stack",
    "release_manifest_path": "livery.workshop._publish",
    "release_notes": "livery.workshop._release_notes",
    "release_pathspecs": "livery.workshop._versions",
    "release_tag": "livery.workshop._packages",
    "remove_secret": "livery.workshop._governance",
    "required_context_string": "livery.workshop._governance",
    "resolve_registries": "livery.workshop._registries",
    "resolve_registry": "livery.workshop._registries",
    "restack": "livery.workshop._sync",
    "resync_after_move": "livery.workshop._sync",
    "root_runners": "livery.workshop._runners",
    "run_phase_over": "livery.workshop._quality",
    "run_uv": "livery.workshop._uv",
    "runs_about": "livery.workshop._traces",
    "say_skipped": "livery.workshop._quality",
    "stack": "livery.workshop._stack",
    "stale_locks": "livery.workshop._sync",
    "stamp_package": "livery.workshop._lifecycle",
    "state_store": "livery.workshop._ci_context",
    "store_lines": "livery.workshop._sync",
    "this_forge": "livery.workshop._forge_lane",
    "this_repository": "livery.workshop._forge_lane",
    "unjudged": "livery.workshop._contract",
    "validate_workshop_version": "livery.workshop._isolated",
    "verified_branch": "livery.workshop._scope",
    "verify_package": "livery.workshop._lifecycle",
    "verify_release": "livery.workshop._publish",
    "version_files": "livery.workshop._lifecycle",
    "workspace_root": "livery.workshop._extensions",
    "workspace_suite": "livery.workshop._packages",
    "workspace_variables": "livery.workshop._variables",
    "write_batch_provenance": "livery.workshop._proved",
}

#: The public packages beneath the root, served whole on first use.
_PACKAGES = ("testing",)


def __getattr__(name: str) -> object:
    """Serve a public name from its module, each time it is read.

    The value is never kept here. A kept value would be whatever the
    module held at the first read, so a test that patched the module's
    name before that read would leave its fake in this module for the
    rest of the process.
    """
    import importlib

    if name == "__version__":
        import importlib.metadata

        return importlib.metadata.version("livery-workshop")
    if name in _PACKAGES:
        value: object = importlib.import_module(f"livery.workshop.{name}")
    else:
        module = _EXPORTS.get(name)
        if module is None:
            raise AttributeError(f"module 'livery.workshop' has no attribute {name!r}")
        value = getattr(importlib.import_module(module), name)
    return value
