"""The livery ecosystem's devkit.

The task surface arrives through the footman plugin
(``plugin("livery.workshop")``); this module's own API is the extension
walk (livery.workshop.extension_names, livery.workshop.workspace_root),
the package contracts
(livery.workshop.discover_packages, livery.workshop.verify_workspace
over livery.workshop.Package and livery.workshop.Edge). The forge
lane belongs to
livery.forge.Forge; the workshop orchestrates local, git, and forge
steps and never hands a raw forge verb to a user.

An extension in its own wheel declares itself in an ``extension.toml``
beside the package its ``workshop.extensions`` entry point names: the
steps it adds to the gate's phases under ``[phases.<phase>.<step>]``,
each with its body under ``main``, a template of its tool's words
with ``{paths}`` where the paths the run reaches go and
``{arguments}`` where the words after ``--`` go, or the function that
runs it as ``"module:function"``. A step in code takes a
[livery.workshop.PhaseContext][]. One that narrows by paths reads them
from [livery.workshop.scoped_paths][], which answers
[livery.workshop.WHOLE][] for the tool's configured whole, and
calls its tool through [livery.workshop.run_batched][]; a workspace
step that declares no ``inputs`` narrows by packages and reads them
from [livery.workshop.scoped_packages][], and one that judges a
package at a time (``scope = "package"``) reads its files from
[livery.workshop.scoped_files][]. One that declares ``inputs`` judges
the whole workspace in every scope, and asks
[livery.workshop.selected_files][] which of them this run's change
touched, with the context its run was handed; its ``widen``
reference receives the run's [livery.workshop.Changes][]. A step
declares the options a package may set on it under its ``options``
and reads a package's value with [livery.workshop.step_option][],
which answers from the installed declaration in a process that
mounted nothing. A step names the extensions it judges packages by,
[livery.workshop.step_extensions][], and judges a package whose set
holds one of them: the extensions it lists and every one they
require, [livery.workshop.extension_set][]. A step declared
``enabled = false`` registers once the root contract turns it on at
the step's address, which [livery.workshop.step_enabled][] answers.
A step asks a package's extensions
what it needs of the package with [livery.workshop.answer][]: the
modules a type-completeness step verifies,
[livery.workshop.PUBLIC_MODULES][], or where the package's build
writes the compilation database a linter reads,
[livery.workshop.COMPILE_COMMANDS][]. The workspace's own tests, the
``tests`` directory at its root, are a unit of their own,
[livery.workshop.workspace_suite][], which holds the root's set. A
test step runs them beside the packages it judges while that set
holds an extension the step names: [livery.workshop.scoped_suite][]
returns the unit then. A step whose tool of the store is not on
``PATH`` refuses with [livery.workshop.undeployed][]: the refusal
names the tool and the sync that deploys it.

An extension reads the workspace through the names the engine reads
it by: the root of the workspace a package is a member of,
[livery.workshop.Package.root][]; a contract's judged keys,
[livery.workshop.read_contract][]; a query's answer,
[livery.workshop.answer][], asked with a package or
the workspace root through a [livery.workshop.Query][] handle; the CI
run it belongs to, [livery.workshop.ci_run][], a
[livery.workshop.RunContext][] or None at a desk; the workspace's
repository on its forge, [livery.workshop.forge_repository][], and,
connected, [livery.workshop.this_repository][] on
[livery.workshop.this_forge][], whose everyday token
[livery.workshop.forge_token][] resolves; the
registry an artifact kind goes to, [livery.workshop.registry][], a
[livery.workshop.RegistryTarget][], which a step of the ``publish``
phase reads from its ``registry-target`` key with
[livery.workshop.RegistryTarget.from_table][]; and the release
notes' provider the listed extensions answer,
[livery.workshop.release_notes][], which
answers the [livery.workshop.ReleaseNotes][] protocol. A file an extension
writes outside the engine opens with
[livery.workshop.generated_header][]. What a CI run changed
against the base it measures from is [livery.workshop.ci_changes][].
The guidance for one reader, [livery.workshop.AGENT][] or
[livery.workshop.HUMAN][], is the composed set of
[livery.workshop.Prose][] fragments [livery.workshop.guidance][]
answers; each listed extension's shipped files live where
[livery.workshop.shipped_content][] says; the gate's fixers run over
named files through [livery.workshop.fix_files][], and a phase's steps
over named packages through [livery.workshop.run_phase_over][]; and
what the listed extensions declare for an extension is
[livery.workshop.contributions_for][]. A phase the gate never runs,
one declared ``gated = false``, runs over the workspace through
[livery.workshop.run_phase][], which first removes what a step that
stopped running declared it writes under ``outputs``. The members come
in release order from [livery.workshop.order_topologically][], every
dependency before its dependents, and [livery.workshop.release_tag][]
reads the member and the version a release tag names. A query's
combine function that decides between answers by what each answering
extension requires hands the lookup it is called with to
[livery.workshop.nearest_extensions][].

An extension that keeps records of a CI run reaches them through the
names the gate's own records use. The workshop's series live on the
checkout's state store, [livery.workshop.state_store][]; on it,
[livery.workshop.RUNS][] keeps each check leg's files for one run
until the gate job collects them. A check leg's entry leaves a file
for the leg's one write with [livery.workshop.leave_leg_file][], and
reads what the gate ran on the leg, a [livery.workshop.LegScope][],
from [livery.workshop.leg_scope][]. The gate job's entry leaves a
section of the run's row with [livery.workshop.leave_section][]. The
branch whose run proved the checkout's tree, a
[livery.workshop.VerifiedBranch][], is what
[livery.workshop.verified_branch][] reads. The check legs the gate produces
are [livery.workshop.check_legs][], each shard spelled by a
[livery.workshop.Shard][] at the end of its label, which
[livery.workshop.platform_leg][] and [livery.workshop.shard_of][]
split. A shard's share of the items a test step partitions, pytest's
test files, is what [livery.workshop.partition][] packs from the medians
[livery.workshop.read_durations][] takes over the platform leg's rows
in the [livery.workshop.DURATIONS][] family, bounded by
[livery.workshop.checkout_time][]; the set it partitioned has the
digest [livery.workshop.files_digest][], and the shard leaves what it
ran with [livery.workshop.leave_shard][], a
[livery.workshop.ShardMarker][] that [livery.workshop.read_shard][]
reads back. Of a set of
units, each a member's suite or the workspace's own tests at
[livery.workshop.WORKSPACE_TESTS][], [livery.workshop.tested][] keeps
those a test step runs. Whether a package holds the extension of the
workshop's own language is [livery.workshop.holds_runtime_language][],
and what a path is to its package, a [livery.workshop.Category][], is
[livery.workshop.category_of][].

An extension that builds a release's artifacts in a CI job of its own
reaches the release through the names the release train uses. The
members a release squash releases, each with its version, are what
[livery.workshop.discover_release][] reads at a commit, and
[livery.workshop.build_release][] builds one of them as the release
train does, into its ``dist/``. The members a job of the release trigger
builds before the wave are the workspace's answer to
[livery.workshop.JOB_BUILT_MEMBERS][]. The interpreters the CI matrix
runs are [livery.workshop.python_matrix][]. What the checkout
installed of each tool is [livery.workshop.tool_receipts][], a
[livery.workshop.ToolReceipt][] per tool, and the tool store's home on
this machine is [livery.workshop.store_home][].

An extension that judges a language's sources reads what each source
references from its package's ``references`` answer: one
[livery.workshop.SourceReferences][] per source, and a
[livery.workshop.ReferencedName][] for each name the source references
and how it makes the reference. Which member owns a referenced name is
what [livery.workshop.neighbours][] answers, a
[livery.workshop.Neighbours][] made from each member's module roots. A
step over the sources runs over every one of them when
[livery.workshop.graph_changed][] says a contract, a native manifest or
a root ``src/`` changed.

An extension that runs python in a venv names its interpreter with
[livery.workshop.venv_python][] and its executables directory with
[livery.workshop.scripts_dir][]. A runner that starts pytest shares
[livery.workshop.is_example][] with the examples plugin, which says
which files are collected as documentation examples. The plugins also
read [livery.workshop.package_of][], [livery.workshop.TRIGGER_VARIABLE][],
and [livery.workshop.package_directories][].

An extension adds steps to a package's lifecycle phases under
``[phases.<phase>.<step>]``, with the keys every step takes;
each runs once per package whose set holds the extension and
receives the same [livery.workshop.PhaseContext][], which carries the
keys the steps provide and read. It
answers questions about a package under ``[queries]``: each a
[livery.workshop.Query][] the workshop defines, such as
[livery.workshop.PUBLIC_MODULES][] or [livery.workshop.EXECUTABLES][],
which [livery.workshop.answer][] asks of a package's extensions and
combines by the query's rule. Each function it answers
``requirement-writers`` with writes a requirement on a sibling into
the package's manifest, and is a [livery.workshop.RequirementWriter][].
"""

from __future__ import annotations

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module when it is read, so importing
# one private module of the workshop never loads the rest.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.workshop import testing as testing
    from livery.workshop._balance import Proposal as Proposal
    from livery.workshop._categories import Category as Category
    from livery.workshop._categories import category_of as category_of
    from livery.workshop._ci_context import TRIGGER_VARIABLE as TRIGGER_VARIABLE
    from livery.workshop._ci_context import RunContext as RunContext
    from livery.workshop._ci_context import ci_run as ci_run
    from livery.workshop._ci_context import event_payload as event_payload
    from livery.workshop._ci_context import is_main_push as is_main_push
    from livery.workshop._ci_context import state_store as state_store
    from livery.workshop._ci_generate import DRIVER_DIST as DRIVER_DIST
    from livery.workshop._ci_generate import (
        compiled_watch_paths as compiled_watch_paths,
    )
    from livery.workshop._ci_tasks import AUDIT_VERDICT_REF as AUDIT_VERDICT_REF
    from livery.workshop._ci_tasks import RECENT_RUNS as RECENT_RUNS
    from livery.workshop._ci_tasks import (
        cancel_superseded_runs as cancel_superseded_runs,
    )
    from livery.workshop._ci_tasks import follow_run as follow_run
    from livery.workshop._ci_tasks import trigger_runs as trigger_runs
    from livery.workshop._composition import canonical as canonical
    from livery.workshop._composition import closure as closure
    from livery.workshop._composition import extension_set as extension_set
    from livery.workshop._composition import nearest_extensions as nearest_extensions
    from livery.workshop._contract import CONTRACT as CONTRACT
    from livery.workshop._contract import (
        effective_package_contract as effective_package_contract,
    )
    from livery.workshop._contract import (
        is_empty_contract_toml as is_empty_contract_toml,
    )
    from livery.workshop._contract import load_contract as load_contract
    from livery.workshop._contract import (
        load_contract_unjudged as load_contract_unjudged,
    )
    from livery.workshop._contract import read_contract as read_contract
    from livery.workshop._contract import (
        read_package_contract as read_package_contract,
    )
    from livery.workshop._contract import (
        rewrite_package_scalar as rewrite_package_scalar,
    )
    from livery.workshop._contract import unjudged as unjudged
    from livery.workshop._contract import (
        write_or_unlink_package_contract as write_or_unlink_package_contract,
    )
    from livery.workshop._conventional import (
        CONVENTIONAL_TITLE_RE as CONVENTIONAL_TITLE_RE,
    )
    from livery.workshop._conventional import CONVENTIONAL_TYPES as CONVENTIONAL_TYPES
    from livery.workshop._degrade import MAX_DEGRADE_HOURS as MAX_DEGRADE_HOURS
    from livery.workshop._degrade import SKIP_RUNNERS_VAR as SKIP_RUNNERS_VAR
    from livery.workshop._degrade import DegradedRunner as DegradedRunner
    from livery.workshop._degrade import (
        active_degraded_runners as active_degraded_runners,
    )
    from livery.workshop._degrade import (
        format_degraded_runners as format_degraded_runners,
    )
    from livery.workshop._degrade import format_duration as format_duration
    from livery.workshop._degrade import (
        is_degradable_run as is_degradable_run,
    )
    from livery.workshop._degrade import (
        parse_degraded_runners as parse_degraded_runners,
    )
    from livery.workshop._degrade import parse_duration as parse_duration
    from livery.workshop._dependencies import (
        dependencies_cooldown as dependencies_cooldown,
    )
    from livery.workshop._dependencies import (
        dependencies_exclude_newer_allow as dependencies_exclude_newer_allow,
    )
    from livery.workshop._dependencies import (
        probe_upgrade_exclude_newer_args as probe_upgrade_exclude_newer_args,
    )
    from livery.workshop._destinations import (
        LOCAL_FOLDER_PROVIDER as LOCAL_FOLDER_PROVIDER,
    )
    from livery.workshop._destinations import DeployPolicy as DeployPolicy
    from livery.workshop._destinations import DeployResult as DeployResult
    from livery.workshop._destinations import (
        DestinationFieldSpec as DestinationFieldSpec,
    )
    from livery.workshop._destinations import (
        DestinationKindSpec as DestinationKindSpec,
    )
    from livery.workshop._destinations import (
        DestinationProviderSpec as DestinationProviderSpec,
    )
    from livery.workshop._destinations import (
        ResolvedDestination as ResolvedDestination,
    )
    from livery.workshop._destinations import (
        deploy_destinations as deploy_destinations,
    )
    from livery.workshop._destinations import (
        read_deploy_policy as read_deploy_policy,
    )
    from livery.workshop._destinations import (
        register_destination_kind as register_destination_kind,
    )
    from livery.workshop._destinations import (
        register_destination_provider as register_destination_provider,
    )
    from livery.workshop._destinations import (
        resolve_destinations as resolve_destinations,
    )
    from livery.workshop._destinations import (
        skipped_destinations as skipped_destinations,
    )
    from livery.workshop._diagnostics import DIAGNOSTICS_SERIES as DIAGNOSTICS_SERIES
    from livery.workshop._diagnostics import record_diagnostic as record_diagnostic
    from livery.workshop._env_tasks import START_PATH_VARIABLE as START_PATH_VARIABLE
    from livery.workshop._examples import is_example as is_example
    from livery.workshop._extensions import (
        HIDDEN_DISTS_VARIABLE as HIDDEN_DISTS_VARIABLE,
    )
    from livery.workshop._extensions import SELF as SELF
    from livery.workshop._extensions import contributions_for as contributions_for
    from livery.workshop._extensions import declaration as declaration
    from livery.workshop._extensions import distribution_of as distribution_of
    from livery.workshop._extensions import extension_names as extension_names
    from livery.workshop._extensions import (
        installed_declaration as installed_declaration,
    )
    from livery.workshop._extensions import installed_extensions as installed_extensions
    from livery.workshop._extensions import list_in_root as list_in_root
    from livery.workshop._extensions import listing as listing
    from livery.workshop._extensions import root_set as root_set
    from livery.workshop._extensions import shipped_content as shipped_content
    from livery.workshop._extensions import workspace_root as workspace_root
    from livery.workshop._footprint import (
        BUILTIN_PIECE_DIGESTERS as BUILTIN_PIECE_DIGESTERS,
    )
    from livery.workshop._footprint import Footprint as Footprint
    from livery.workshop._footprint import ItemReadSet as ItemReadSet
    from livery.workshop._footprint import PathTable as PathTable
    from livery.workshop._footprint import PieceDigester as PieceDigester
    from livery.workshop._footprint import (
        decode_footprint_blob as decode_footprint_blob,
    )
    from livery.workshop._footprint import digest_piece as digest_piece
    from livery.workshop._footprint import dir_listing_digest as dir_listing_digest
    from livery.workshop._footprint import footprint_matches as footprint_matches
    from livery.workshop._footprint import (
        footprint_matches_cached as footprint_matches_cached,
    )
    from livery.workshop._footprint import inside as inside
    from livery.workshop._footprint import json_section_digest as json_section_digest
    from livery.workshop._footprint import normalize_relpath as normalize_relpath
    from livery.workshop._footprint import toml_section_digest as toml_section_digest
    from livery.workshop._footprint import tracked_repo_paths as tracked_repo_paths
    from livery.workshop._footprint import (
        workspace_piece_digesters as workspace_piece_digesters,
    )
    from livery.workshop._forge_config import ActiveForgeConfig as ActiveForgeConfig
    from livery.workshop._forge_config import ForgeConfigEntry as ForgeConfigEntry
    from livery.workshop._forge_config import (
        active_forge_config as active_forge_config,
    )
    from livery.workshop._forge_config import (
        refresh_forge_config as refresh_forge_config,
    )
    from livery.workshop._forge_lane import admin_repository as admin_repository
    from livery.workshop._forge_lane import connect_forge as connect_forge
    from livery.workshop._forge_lane import forge_kind as forge_kind
    from livery.workshop._forge_lane import forge_repository as forge_repository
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
        SECURITY_WARNING_END as SECURITY_WARNING_END,
    )
    from livery.workshop._governance import (
        SECURITY_WARNING_MARKER as SECURITY_WARNING_MARKER,
    )
    from livery.workshop._governance import DeclaredFeatures as DeclaredFeatures
    from livery.workshop._governance import DeclaredLabel as DeclaredLabel
    from livery.workshop._governance import DeclaredProtection as DeclaredProtection
    from livery.workshop._governance import (
        GovernanceContribution as GovernanceContribution,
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
    from livery.workshop._governance import extension_governance as extension_governance
    from livery.workshop._governance import governance_entries as governance_entries
    from livery.workshop._governance import governance_paths as governance_paths
    from livery.workshop._governance import place_secret as place_secret
    from livery.workshop._governance import reconcile_schedules as reconcile_schedules
    from livery.workshop._governance import remove_secret as remove_secret
    from livery.workshop._governance import (
        render_security_warning_banner as render_security_warning_banner,
    )
    from livery.workshop._governance import (
        required_context_string as required_context_string,
    )
    from livery.workshop._governance import (
        strip_security_warning_banner as strip_security_warning_banner,
    )
    from livery.workshop._graph import PART_BENCHES as PART_BENCHES
    from livery.workshop._graph import PART_CONFIG as PART_CONFIG
    from livery.workshop._graph import PART_INTERFACE as PART_INTERFACE
    from livery.workshop._graph import PART_SOURCE as PART_SOURCE
    from livery.workshop._graph import PART_TEST_HARNESS as PART_TEST_HARNESS
    from livery.workshop._graph import PART_TESTS as PART_TESTS
    from livery.workshop._graph import Delta as Delta
    from livery.workshop._graph import ManifestEdge as ManifestEdge
    from livery.workshop._graph import PartRule as PartRule
    from livery.workshop._graph import RepositoryGraph as RepositoryGraph
    from livery.workshop._graph import SubTarget as SubTarget
    from livery.workshop._graph import (
        build_repository_graph as build_repository_graph,
    )
    from livery.workshop._graph import (
        cold_narrow_package_tests as cold_narrow_package_tests,
    )
    from livery.workshop._graph import dependencies_closure as dependencies_closure
    from livery.workshop._graph import node_id as node_id
    from livery.workshop._graph import order_topologically as order_topologically
    from livery.workshop._graph import parse_lock_closures as parse_lock_closures
    from livery.workshop._graph import unit_test_reach as unit_test_reach
    from livery.workshop._influence import Changes as Changes
    from livery.workshop._invoke import run_batched as run_batched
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
    from livery.workshop._local_strongroom import CoverageStore as CoverageStore
    from livery.workshop._local_strongroom import ProofStore as ProofStore
    from livery.workshop._local_strongroom import (
        resolve_local_strongroom as resolve_local_strongroom,
    )
    from livery.workshop._metrics import METRICS_SERIES as METRICS_SERIES
    from livery.workshop._metrics import RUN_LEGS as RUN_LEGS
    from livery.workshop._metrics import RUNS as RUNS
    from livery.workshop._metrics import leave_leg_file as leave_leg_file
    from livery.workshop._metrics import leave_section as leave_section
    from livery.workshop._metrics import read_leg_json as read_leg_json
    from livery.workshop._metrics import run_file as run_file
    from livery.workshop._metrics import run_leg_dirs as run_leg_dirs
    from livery.workshop._new_project import SETUP_BRANCH as SETUP_BRANCH
    from livery.workshop._new_project import birth_extensions as birth_extensions
    from livery.workshop._new_project import (
        canonical_extensions as canonical_extensions,
    )
    from livery.workshop._packages import WORKSPACE_TESTS as WORKSPACE_TESTS
    from livery.workshop._packages import Edge as Edge
    from livery.workshop._packages import Neighbours as Neighbours
    from livery.workshop._packages import Package as Package
    from livery.workshop._packages import ReferencedName as ReferencedName
    from livery.workshop._packages import SourceReferences as SourceReferences
    from livery.workshop._packages import TestRoute as TestRoute
    from livery.workshop._packages import declare_edge as declare_edge
    from livery.workshop._packages import discover_packages as discover_packages
    from livery.workshop._packages import (
        holds_runtime_language as holds_runtime_language,
    )
    from livery.workshop._packages import is_platform_neutral as is_platform_neutral
    from livery.workshop._packages import is_sparse_checkout as is_sparse_checkout
    from livery.workshop._packages import neighbours as neighbours
    from livery.workshop._packages import package_file_bytes as package_file_bytes
    from livery.workshop._packages import (
        package_identity_problems as package_identity_problems,
    )
    from livery.workshop._packages import package_roots as package_roots
    from livery.workshop._packages import raw_packages as raw_packages
    from livery.workshop._packages import receipt_member as receipt_member
    from livery.workshop._packages import release_tag as release_tag
    from livery.workshop._packages import remove_edge as remove_edge
    from livery.workshop._packages import sparse_file_bytes as sparse_file_bytes
    from livery.workshop._packages import sparse_head_blobs as sparse_head_blobs
    from livery.workshop._packages import verify_workspace as verify_workspace
    from livery.workshop._packages import workspace_suite as workspace_suite
    from livery.workshop._phases import PhaseContext as PhaseContext
    from livery.workshop._phases import mark_unit_skipped as mark_unit_skipped
    from livery.workshop._phases import (
        record_target_verdicts as record_target_verdicts,
    )
    from livery.workshop._phases import run_phase as run_phase
    from livery.workshop._plan import LegPlan as LegPlan
    from livery.workshop._plan import RunPlan as RunPlan
    from livery.workshop._plan import RunPolicy as RunPolicy
    from livery.workshop._plan import plan_ci as plan_ci
    from livery.workshop._plan import plan_run as plan_run
    from livery.workshop._plan import read_run_plan as read_run_plan
    from livery.workshop._plan import write_run_plan as write_run_plan
    from livery.workshop._prose import AGENT as AGENT
    from livery.workshop._prose import HUMAN as HUMAN
    from livery.workshop._prose import Prose as Prose
    from livery.workshop._prose import guidance as guidance
    from livery.workshop._proved import NO_SELECT_VARIABLE as NO_SELECT_VARIABLE
    from livery.workshop._proved import PROVED_FAMILY as PROVED_FAMILY
    from livery.workshop._proved import PROVED_PARTS as PROVED_PARTS
    from livery.workshop._proved import QUEUE_BATCHES as QUEUE_BATCHES
    from livery.workshop._proved import QUEUE_BRANCH_PREFIX as QUEUE_BRANCH_PREFIX
    from livery.workshop._proved import TREES as TREES
    from livery.workshop._proved import (
        UNRECORDED_FALLBACK_MODES as UNRECORDED_FALLBACK_MODES,
    )
    from livery.workshop._proved import BatchProvenance as BatchProvenance
    from livery.workshop._proved import Escape as Escape
    from livery.workshop._proved import ItemSelection as ItemSelection
    from livery.workshop._proved import ProvedTree as ProvedTree
    from livery.workshop._proved import RanItems as RanItems
    from livery.workshop._proved import ReadSetEntry as ReadSetEntry
    from livery.workshop._proved import UnitRow as UnitRow
    from livery.workshop._proved import (
        active_escaped_packages as active_escaped_packages,
    )
    from livery.workshop._proved import base_proved as base_proved
    from livery.workshop._proved import clear_ratchet_series as clear_ratchet_series
    from livery.workshop._proved import detect_item_escapes as detect_item_escapes
    from livery.workshop._proved import flaky_failing_units as flaky_failing_units
    from livery.workshop._proved import head_tree_id as head_tree_id
    from livery.workshop._proved import is_queue_branch as is_queue_branch
    from livery.workshop._proved import (
        is_superseded_batch_member as is_superseded_batch_member,
    )
    from livery.workshop._proved import is_superseded_on_main as is_superseded_on_main
    from livery.workshop._proved import is_tree_proved as is_tree_proved
    from livery.workshop._proved import item_read_set_matches as item_read_set_matches
    from livery.workshop._proved import (
        item_selection_disabled as item_selection_disabled,
    )
    from livery.workshop._proved import leave_ratchet_series as leave_ratchet_series
    from livery.workshop._proved import (
        native_tool_versions_for as native_tool_versions_for,
    )
    from livery.workshop._proved import (
        promote_proved_tree_to_main as promote_proved_tree_to_main,
    )
    from livery.workshop._proved import proved_item_keys as proved_item_keys
    from livery.workshop._proved import proved_parts_prefixes as proved_parts_prefixes
    from livery.workshop._proved import proved_parts_series as proved_parts_series
    from livery.workshop._proved import proved_unit_key as proved_unit_key
    from livery.workshop._proved import proved_unit_keys as proved_unit_keys
    from livery.workshop._proved import put_proved_part as put_proved_part
    from livery.workshop._proved import read_batch_provenance as read_batch_provenance
    from livery.workshop._proved import read_proved_part as read_proved_part
    from livery.workshop._proved import read_proved_tree as read_proved_tree
    from livery.workshop._proved import read_ran_items as read_ran_items
    from livery.workshop._proved import read_ratchet_series as read_ratchet_series
    from livery.workshop._proved import record_escapes as record_escapes
    from livery.workshop._proved import (
        record_item_observations as record_item_observations,
    )
    from livery.workshop._proved import record_ran_items as record_ran_items
    from livery.workshop._proved import (
        record_selection_measure as record_selection_measure,
    )
    from livery.workshop._proved import rows_for_run as rows_for_run
    from livery.workshop._proved import shadow_select_items as shadow_select_items
    from livery.workshop._proved import (
        stamp_batch_proved_trees as stamp_batch_proved_trees,
    )
    from livery.workshop._proved import (
        unrecorded_fallback_fingerprint as unrecorded_fallback_fingerprint,
    )
    from livery.workshop._proved import (
        unrecorded_fallback_mode as unrecorded_fallback_mode,
    )
    from livery.workshop._proved import (
        write_batch_provenance as write_batch_provenance,
    )
    from livery.workshop._provenance import generated_header as generated_header
    from livery.workshop._publish import MANIFEST_TRAILER as MANIFEST_TRAILER
    from livery.workshop._publish import MANIFESTS_DIR as MANIFESTS_DIR
    from livery.workshop._publish import ReleasePlan as ReleasePlan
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
    from livery.workshop._publish import mined_at as mined_at
    from livery.workshop._publish import publish_release as publish_release
    from livery.workshop._publish import read_manifest as read_manifest
    from livery.workshop._publish import release_manifest_path as release_manifest_path
    from livery.workshop._publish import verify_release as verify_release
    from livery.workshop._pythons import (
        gate_pythons_unjudged as gate_pythons_unjudged,
    )
    from livery.workshop._pythons import python_matrix as python_matrix
    from livery.workshop._pythons import scripts_dir as scripts_dir
    from livery.workshop._pythons import venv_python as venv_python
    from livery.workshop._quality import check_workspace as check_workspace
    from livery.workshop._quality import ci_changes as ci_changes
    from livery.workshop._quality import fix_files as fix_files
    from livery.workshop._quality import proved_decision as proved_decision
    from livery.workshop._quality import run_phase_over as run_phase_over
    from livery.workshop._quality import say_skipped as say_skipped
    from livery.workshop._queries import BALANCE_PROPOSALS as BALANCE_PROPOSALS
    from livery.workshop._queries import CHANGE_SEND as CHANGE_SEND
    from livery.workshop._queries import COMPILE_COMMANDS as COMPILE_COMMANDS
    from livery.workshop._queries import CURRENT_VERSION as CURRENT_VERSION
    from livery.workshop._queries import DISTRIBUTIONS as DISTRIBUTIONS
    from livery.workshop._queries import EXECUTABLES as EXECUTABLES
    from livery.workshop._queries import GRAPH_MANIFEST_EDGES as GRAPH_MANIFEST_EDGES
    from livery.workshop._queries import GRAPH_PART_RULES as GRAPH_PART_RULES
    from livery.workshop._queries import (
        GRAPH_PIECE_DIGESTERS as GRAPH_PIECE_DIGESTERS,
    )
    from livery.workshop._queries import GRAPH_SUBTARGETS as GRAPH_SUBTARGETS
    from livery.workshop._queries import ISOLATED_PUBLISH as ISOLATED_PUBLISH
    from livery.workshop._queries import JOB_BUILT_MEMBERS as JOB_BUILT_MEMBERS
    from livery.workshop._queries import MODULE_ROOTS as MODULE_ROOTS
    from livery.workshop._queries import PACKAGE_DETECT as PACKAGE_DETECT
    from livery.workshop._queries import PACKAGE_IDENTITY as PACKAGE_IDENTITY
    from livery.workshop._queries import PUBLIC_MODULES as PUBLIC_MODULES
    from livery.workshop._queries import REQUIREMENTS as REQUIREMENTS
    from livery.workshop._queries import STATUS_VERDICT as STATUS_VERDICT
    from livery.workshop._queries import SUBMIT_ARM as SUBMIT_ARM
    from livery.workshop._queries import SYNC_BRANCH_HOOK as SYNC_BRANCH_HOOK
    from livery.workshop._queries import TEST_ITEMS as TEST_ITEMS
    from livery.workshop._queries import VERSION_FILES as VERSION_FILES
    from livery.workshop._queries import WORKSPACE_LOCKS as WORKSPACE_LOCKS
    from livery.workshop._queries import ArmHandler as ArmHandler
    from livery.workshop._queries import BalanceProposer as BalanceProposer
    from livery.workshop._queries import ChangeRequest as ChangeRequest
    from livery.workshop._queries import ChangeResult as ChangeResult
    from livery.workshop._queries import ChangeSender as ChangeSender
    from livery.workshop._queries import IsolatedPublisher as IsolatedPublisher
    from livery.workshop._queries import ManifestIdentity as ManifestIdentity
    from livery.workshop._queries import Query as Query
    from livery.workshop._queries import RequirementWriter as RequirementWriter
    from livery.workshop._queries import SyncBranchHook as SyncBranchHook
    from livery.workshop._queries import VerdictContributor as VerdictContributor
    from livery.workshop._queries import WorkspaceLock as WorkspaceLock
    from livery.workshop._queries import answer as answer
    from livery.workshop._queries import send_change as send_change
    from livery.workshop._rebase import RebaseResult as RebaseResult
    from livery.workshop._rebase import continue_rebase as continue_rebase
    from livery.workshop._rebase import merge_branch as merge_branch
    from livery.workshop._rebase import merge_in_progress as merge_in_progress
    from livery.workshop._rebase import prepare_merge_commit as prepare_merge_commit
    from livery.workshop._registries import RegistryTarget as RegistryTarget
    from livery.workshop._registries import registry as registry
    from livery.workshop._registries import resolve_registries as resolve_registries
    from livery.workshop._registries import resolve_registry as resolve_registry
    from livery.workshop._release_notes import (
        NO_RELEASE_NOTES_PROVIDER as NO_RELEASE_NOTES_PROVIDER,
    )
    from livery.workshop._release_notes import ReleaseNotes as ReleaseNotes
    from livery.workshop._release_notes import release_notes as release_notes
    from livery.workshop._release_store import (
        RELEASE_MANIFEST_ASSET as RELEASE_MANIFEST_ASSET,
    )
    from livery.workshop._release_store import (
        RELEASE_SIGN_MODES as RELEASE_SIGN_MODES,
    )
    from livery.workshop._release_store import (
        RELEASE_SIGNING_KEY_ENV as RELEASE_SIGNING_KEY_ENV,
    )
    from livery.workshop._release_store import (
        RELEASE_SSHSIG_NAMESPACE as RELEASE_SSHSIG_NAMESPACE,
    )
    from livery.workshop._release_store import (
        SIGSTORE_BUNDLE_ASSET as SIGSTORE_BUNDLE_ASSET,
    )
    from livery.workshop._release_store import SSH_SIG_ASSET as SSH_SIG_ASSET
    from livery.workshop._release_store import CompositeRegistry as CompositeRegistry
    from livery.workshop._release_store import ReleaseBinding as ReleaseBinding
    from livery.workshop._release_store import ReleaseManifest as ReleaseManifest
    from livery.workshop._release_store import ReleaseRegistry as ReleaseRegistry
    from livery.workshop._release_store import (
        build_release_manifest as build_release_manifest,
    )
    from livery.workshop._release_store import (
        parse_release_manifest as parse_release_manifest,
    )
    from livery.workshop._release_store import release_sign_mode as release_sign_mode
    from livery.workshop._release_store import (
        restore_release_assets as restore_release_assets,
    )
    from livery.workshop._release_store import (
        sign_manifest_sigstore as sign_manifest_sigstore,
    )
    from livery.workshop._release_store import sign_manifest_ssh as sign_manifest_ssh
    from livery.workshop._release_store import (
        upload_release_assets as upload_release_assets,
    )
    from livery.workshop._release_store import (
        verify_asset_digest as verify_asset_digest,
    )
    from livery.workshop._release_store import (
        verify_manifest_sigstore as verify_manifest_sigstore,
    )
    from livery.workshop._release_store import (
        verify_manifest_ssh as verify_manifest_ssh,
    )
    from livery.workshop._roots import package_directories as package_directories
    from livery.workshop._runners import (
        DEFAULT_PLATFORM_RUNNERS as DEFAULT_PLATFORM_RUNNERS,
    )
    from livery.workshop._runners import (
        LOCAL_RUNNER_VARIABLE as LOCAL_RUNNER_VARIABLE,
    )
    from livery.workshop._runners import RUNNER_VARIABLE as RUNNER_VARIABLE
    from livery.workshop._runners import allowed_runners as allowed_runners
    from livery.workshop._runners import (
        effective_package_runners as effective_package_runners,
    )
    from livery.workshop._runners import (
        filter_packages_for_leg as filter_packages_for_leg,
    )
    from livery.workshop._runners import (
        filter_test_files_for_leg as filter_test_files_for_leg,
    )
    from livery.workshop._runners import match_route_path as match_route_path
    from livery.workshop._runners import optional_runners as optional_runners
    from livery.workshop._runners import package_all_runners as package_all_runners
    from livery.workshop._runners import package_runs_on_leg as package_runs_on_leg
    from livery.workshop._runners import (
        package_runs_test_routes_only_on_leg as package_runs_test_routes_only_on_leg,
    )
    from livery.workshop._runners import (
        package_test_route_runners as package_test_route_runners,
    )
    from livery.workshop._runners import platform_runners as platform_runners
    from livery.workshop._runners import resolve_runner_labels as resolve_runner_labels
    from livery.workshop._runners import root_runners as root_runners
    from livery.workshop._runners import runner_of_leg as runner_of_leg
    from livery.workshop._runners import suite_runs_on_leg as suite_runs_on_leg
    from livery.workshop._runners import (
        targeted_optional_runners as targeted_optional_runners,
    )
    from livery.workshop._runners import test_file_route as test_file_route
    from livery.workshop._runners import test_file_runners as test_file_runners
    from livery.workshop._runners import test_file_runs_on_leg as test_file_runs_on_leg
    from livery.workshop._runners import (
        validate_package_test_routes as validate_package_test_routes,
    )
    from livery.workshop._runs import successor as successor
    from livery.workshop._scaffolding import available_templates as available_templates
    from livery.workshop._scaffolding import chain_needs as chain_needs
    from livery.workshop._scaffolding import template_chain as template_chain
    from livery.workshop._scope import LegScope as LegScope
    from livery.workshop._scope import VerifiedBranch as VerifiedBranch
    from livery.workshop._scope import leg_scope as leg_scope
    from livery.workshop._scope import verified_branch as verified_branch
    from livery.workshop._series import LOOP as LOOP
    from livery.workshop._series import mirrored_prefixes as mirrored_prefixes
    from livery.workshop._series import mirrored_series as mirrored_series
    from livery.workshop._shard import DURATIONS as DURATIONS
    from livery.workshop._shard import ONE as ONE
    from livery.workshop._shard import NarrowedPlan as NarrowedPlan
    from livery.workshop._shard import Shard as Shard
    from livery.workshop._shard import ShardMarker as ShardMarker
    from livery.workshop._shard import VerifiedPlan as VerifiedPlan
    from livery.workshop._shard import checkout_time as checkout_time
    from livery.workshop._shard import files_digest as files_digest
    from livery.workshop._shard import leave_shard as leave_shard
    from livery.workshop._shard import partition as partition
    from livery.workshop._shard import platform_leg as platform_leg
    from livery.workshop._shard import (
        read_degraded_runners as read_degraded_runners,
    )
    from livery.workshop._shard import read_durations as read_durations
    from livery.workshop._shard import read_narrowed_plan as read_narrowed_plan
    from livery.workshop._shard import read_shard as read_shard
    from livery.workshop._shard import read_shard_plan as read_shard_plan
    from livery.workshop._shard import read_verified_plan as read_verified_plan
    from livery.workshop._shard import shard_of as shard_of
    from livery.workshop._shard import write_plan_meta as write_plan_meta
    from livery.workshop._shell import coding_agent as coding_agent
    from livery.workshop._shell import launch_shell as launch_shell
    from livery.workshop._sparse import (
        is_package_materialized as is_package_materialized,
    )
    from livery.workshop._speed import forge_shard_row as forge_shard_row
    from livery.workshop._speed import package_of as package_of
    from livery.workshop._stack import record_stack as record_stack
    from livery.workshop._stack import stack as stack
    from livery.workshop._steps import NONE as NONE
    from livery.workshop._steps import PACKAGE as PACKAGE
    from livery.workshop._steps import PACKAGES as PACKAGES
    from livery.workshop._steps import PATHS as PATHS
    from livery.workshop._steps import WHOLE as WHOLE
    from livery.workshop._steps import graph_changed as graph_changed
    from livery.workshop._steps import scoped_files as scoped_files
    from livery.workshop._steps import scoped_packages as scoped_packages
    from livery.workshop._steps import scoped_paths as scoped_paths
    from livery.workshop._steps import scoped_suite as scoped_suite
    from livery.workshop._steps import selected_files as selected_files
    from livery.workshop._steps import step_enabled as step_enabled
    from livery.workshop._steps import step_extensions as step_extensions
    from livery.workshop._steps import step_option as step_option
    from livery.workshop._steps import tested as tested
    from livery.workshop._sync import continue_on_moved_code as continue_on_moved_code
    from livery.workshop._sync import (
        ensure_fresh_desk_mirror as ensure_fresh_desk_mirror,
    )
    from livery.workshop._sync import restack as restack
    from livery.workshop._sync import resync_after_move as resync_after_move
    from livery.workshop._sync import stale_locks as stale_locks
    from livery.workshop._sync import store_lines as store_lines
    from livery.workshop._templates import apply_project as apply_project
    from livery.workshop._templates import render_member as render_member
    from livery.workshop._tokens import (
        configure_ci_git_push_token as configure_ci_git_push_token,
    )
    from livery.workshop._tokens import (
        connect_role_github_app as connect_role_github_app,
    )
    from livery.workshop._tokens import forge_token as forge_token
    from livery.workshop._tools import ToolReceipt as ToolReceipt
    from livery.workshop._tools import catalogue as catalogue
    from livery.workshop._tools import deployed_tool as deployed_tool
    from livery.workshop._tools import materialise as materialise
    from livery.workshop._tools import (
        redundant_extension_tool_warnings as redundant_extension_tool_warnings,
    )
    from livery.workshop._tools import sources as sources
    from livery.workshop._tools import store_home as store_home
    from livery.workshop._tools import this_host as this_host
    from livery.workshop._tools import tool_receipts as tool_receipts
    from livery.workshop._tools import try_deployed_tool as try_deployed_tool
    from livery.workshop._tools import undeployed as undeployed
    from livery.workshop._traces import Caused as Caused
    from livery.workshop._traces import drop_chain as drop_chain
    from livery.workshop._traces import drop_run as drop_run
    from livery.workshop._traces import record_about as record_about
    from livery.workshop._traces import runs_about as runs_about
    from livery.workshop._triggers import check_legs as check_legs
    from livery.workshop._triggers import check_shards as check_shards
    from livery.workshop._triggers import main_check_policy as main_check_policy
    from livery.workshop._triggers import optional_check_legs as optional_check_legs
    from livery.workshop._uv import run_uv as run_uv
    from livery.workshop._variables import declared_variables as declared_variables
    from livery.workshop._variables import placed as placed
    from livery.workshop._variables import workspace_variables as workspace_variables
    from livery.workshop._verdict import EXIT_BEHIND as EXIT_BEHIND
    from livery.workshop._verdict import EXIT_CI_FAILED as EXIT_CI_FAILED
    from livery.workshop._verdict import EXIT_CLOSED as EXIT_CLOSED
    from livery.workshop._verdict import EXIT_CONFLICTS as EXIT_CONFLICTS
    from livery.workshop._verdict import EXIT_DISARMED as EXIT_DISARMED
    from livery.workshop._verdict import EXIT_PENDING as EXIT_PENDING
    from livery.workshop._verdict import EXIT_STALLED as EXIT_STALLED
    from livery.workshop._verdict import EXIT_TIMEOUT as EXIT_TIMEOUT
    from livery.workshop._verdict import EXIT_UNREACHABLE as EXIT_UNREACHABLE
    from livery.workshop._verdict import FollowTimedOut as FollowTimedOut
    from livery.workshop._verdict import ForgeUnreachable as ForgeUnreachable
    from livery.workshop._verdict import JobWatch as JobWatch
    from livery.workshop._verdict import Pace as Pace
    from livery.workshop._verdict import Pending as Pending
    from livery.workshop._verdict import Transient as Transient
    from livery.workshop._verdict import Verdict as Verdict
    from livery.workshop._verdict import elapsed_label as elapsed_label
    from livery.workshop._verdict import follow as follow
    from livery.workshop._verdict import paced as paced
    from livery.workshop._verdict import wait_for_reset as wait_for_reset
    from livery.workshop._versions import derive_version as derive_version
    from livery.workshop._versions import latest_released as latest_released
    from livery.workshop._versions import release_pathspecs as release_pathspecs
    from livery.workshop._versions import (
        semver_caret_ceiling as semver_caret_ceiling,
    )
    from livery.workshop._versions import (
        within_semver_caret as within_semver_caret,
    )

__version__: str

__all__ = [
    "AGENT",
    "AUDIT_VERDICT_REF",
    "BALANCE_PROPOSALS",
    "BUILTIN_PIECE_DIGESTERS",
    "CHANGE_SEND",
    "COMPILE_COMMANDS",
    "CONTRACT",
    "CONVENTIONAL_TITLE_RE",
    "CONVENTIONAL_TYPES",
    "CURRENT_VERSION",
    "DEFAULT_PLATFORM_RUNNERS",
    "DIAGNOSTICS_SERIES",
    "DISTRIBUTIONS",
    "DRIVER_DIST",
    "DURATIONS",
    "EXECUTABLES",
    "EXIT_BEHIND",
    "EXIT_CI_FAILED",
    "EXIT_CLOSED",
    "EXIT_CONFLICTS",
    "EXIT_DISARMED",
    "EXIT_PENDING",
    "EXIT_STALLED",
    "EXIT_TIMEOUT",
    "EXIT_UNREACHABLE",
    "GOVERNED_PATHS",
    "GRAPH_MANIFEST_EDGES",
    "GRAPH_PART_RULES",
    "GRAPH_PIECE_DIGESTERS",
    "GRAPH_SUBTARGETS",
    "HIDDEN_DISTS_VARIABLE",
    "HUMAN",
    "ISOLATED_PUBLISH",
    "JOB_BUILT_MEMBERS",
    "LOCAL_FOLDER_PROVIDER",
    "LOCAL_RUNNER_VARIABLE",
    "LOOP",
    "MANIFESTS_DIR",
    "MANIFEST_TRAILER",
    "MAX_DEGRADE_HOURS",
    "METRICS_SERIES",
    "MODULE_ROOTS",
    "NONE",
    "NO_RELEASE_NOTES_PROVIDER",
    "NO_SELECT_VARIABLE",
    "ONE",
    "PACKAGE",
    "PACKAGES",
    "PACKAGE_DETECT",
    "PACKAGE_IDENTITY",
    "PART_BENCHES",
    "PART_CONFIG",
    "PART_INTERFACE",
    "PART_SOURCE",
    "PART_TESTS",
    "PART_TEST_HARNESS",
    "PATHS",
    "PROVED_FAMILY",
    "PROVED_PARTS",
    "PUBLIC_MODULES",
    "QUEUE_BATCHES",
    "QUEUE_BRANCH_PREFIX",
    "RECENT_RUNS",
    "RELEASE_MANIFEST_ASSET",
    "RELEASE_SIGNING_KEY_ENV",
    "RELEASE_SIGN_MODES",
    "RELEASE_SSHSIG_NAMESPACE",
    "RENDERED_MANIFEST",
    "REQUIREMENTS",
    "RUNNER_VARIABLE",
    "RUNS",
    "RUN_LEGS",
    "SCHEDULE_PREFIX",
    "SECURITY_SENSITIVE_LABEL",
    "SECURITY_WARNING_END",
    "SECURITY_WARNING_MARKER",
    "SELF",
    "SETUP_BRANCH",
    "SIGSTORE_BUNDLE_ASSET",
    "SKIP_RUNNERS_VAR",
    "SSH_SIG_ASSET",
    "START_PATH_VARIABLE",
    "STATUS_VERDICT",
    "SUBMIT_ARM",
    "SYNC_BRANCH_HOOK",
    "TEST_ITEMS",
    "TREES",
    "TRIGGER_VARIABLE",
    "UNRECORDED_FALLBACK_MODES",
    "VERSION_FILES",
    "WHOLE",
    "WORKSPACE_LOCKS",
    "WORKSPACE_TESTS",
    "ActiveForgeConfig",
    "ArmHandler",
    "BalanceProposer",
    "BatchProvenance",
    "Category",
    "Caused",
    "ChangeRequest",
    "ChangeResult",
    "ChangeSender",
    "Changes",
    "CompositeRegistry",
    "DeclaredFeatures",
    "DeclaredLabel",
    "DeclaredProtection",
    "DegradedRunner",
    "Delta",
    "DeployPolicy",
    "DeployResult",
    "DestinationFieldSpec",
    "DestinationKindSpec",
    "DestinationProviderSpec",
    "Edge",
    "Escape",
    "FollowTimedOut",
    "Footprint",
    "ForgeConfigEntry",
    "ForgeUnreachable",
    "GovernanceContribution",
    "IsolatedPublisher",
    "ItemReadSet",
    "ItemSelection",
    "JobWatch",
    "LegPlan",
    "LegScope",
    "ManifestEdge",
    "ManifestIdentity",
    "NarrowedPlan",
    "Neighbours",
    "Pace",
    "Package",
    "PartRule",
    "PathTable",
    "Pending",
    "PhaseContext",
    "PieceDigester",
    "Proposal",
    "Prose",
    "ProvedTree",
    "Query",
    "RanItems",
    "ReadSetEntry",
    "RebaseResult",
    "ReferencedName",
    "RegistryTarget",
    "ReleaseBinding",
    "ReleaseManifest",
    "ReleaseNotes",
    "ReleasePlan",
    "ReleaseRegistry",
    "RepositoryGraph",
    "RequirementWriter",
    "ResolvedDestination",
    "RunContext",
    "RunPlan",
    "RunPolicy",
    "Shard",
    "ShardMarker",
    "SourceReferences",
    "SubTarget",
    "SyncBranchHook",
    "TestRoute",
    "ToolReceipt",
    "Transient",
    "UnitRow",
    "Verdict",
    "VerdictContributor",
    "VerifiedBranch",
    "VerifiedPlan",
    "WorkspaceLock",
    "__version__",
    "active_degraded_runners",
    "active_escaped_packages",
    "active_forge_config",
    "admin_repository",
    "allowed_runners",
    "answer",
    "apply_project",
    "apply_security_warning_banner",
    "assert_configuration",
    "available_templates",
    "base_proved",
    "birth_extensions",
    "build_release",
    "build_release_dists",
    "build_release_manifest",
    "build_repository_graph",
    "cancel_superseded_runs",
    "canonical",
    "canonical_extensions",
    "catalogue",
    "category_of",
    "chain_needs",
    "changelog_at",
    "check_legs",
    "check_shards",
    "check_workspace",
    "checkout_time",
    "ci_changes",
    "ci_run",
    "clear_ratchet_series",
    "closure",
    "coding_agent",
    "cold_narrow_package_tests",
    "collected",
    "compiled_watch_paths",
    "configure_ci_git_push_token",
    "connect_forge",
    "connect_role_github_app",
    "continue_on_moved_code",
    "continue_rebase",
    "contract_changed",
    "contract_config",
    "contributions_for",
    "current_version",
    "declaration",
    "declare_edge",
    "declared_variables",
    "decode_footprint_blob",
    "dependencies_closure",
    "dependencies_cooldown",
    "dependencies_exclude_newer_allow",
    "deploy_destinations",
    "deployed_tool",
    "derive_version",
    "detect_item_escapes",
    "digest_piece",
    "dir_listing_digest",
    "discover_packages",
    "discover_release",
    "distribution_of",
    "distributions",
    "drop_chain",
    "drop_run",
    "effective_package_contract",
    "effective_package_runners",
    "elapsed_label",
    "ensure_fresh_desk_mirror",
    "event_payload",
    "explain_privileged_diff",
    "extension_governance",
    "extension_names",
    "extension_set",
    "files_digest",
    "filter_packages_for_leg",
    "filter_test_files_for_leg",
    "fix_files",
    "flaky_failing_units",
    "follow",
    "follow_run",
    "footprint_matches",
    "footprint_matches_cached",
    "forge_kind",
    "forge_repository",
    "forge_shard_row",
    "forge_token",
    "fork_context",
    "format_degraded_runners",
    "format_duration",
    "format_manifest_trailer",
    "gate_pythons_unjudged",
    "generated_header",
    "governance_entries",
    "governance_paths",
    "graph_changed",
    "guidance",
    "has_isolated_test",
    "head_tree_id",
    "holds_runtime_language",
    "index_target",
    "inside",
    "installed_declaration",
    "installed_extensions",
    "is_degradable_run",
    "is_empty_contract_toml",
    "is_example",
    "is_main_push",
    "is_package_materialized",
    "is_platform_neutral",
    "is_queue_branch",
    "is_sparse_checkout",
    "is_superseded_batch_member",
    "is_superseded_on_main",
    "is_tree_proved",
    "isolated_test",
    "item_read_set_matches",
    "item_selection_disabled",
    "json_section_digest",
    "latest_released",
    "launch_shell",
    "leave_leg_file",
    "leave_ratchet_series",
    "leave_section",
    "leave_shard",
    "leg_scope",
    "list_in_root",
    "listing",
    "load_contract",
    "load_contract_unjudged",
    "main_check_policy",
    "manifest_at",
    "manifest_from_message",
    "manifest_paths_in_commit",
    "mark_unit_skipped",
    "match_route_path",
    "materialise",
    "merge_branch",
    "merge_in_progress",
    "mined_at",
    "mirrored_prefixes",
    "mirrored_series",
    "native_tool_versions_for",
    "nearest_extensions",
    "neighbours",
    "node_id",
    "normalize_relpath",
    "optional_check_legs",
    "optional_runners",
    "order_topologically",
    "paced",
    "package_all_runners",
    "package_directories",
    "package_file_bytes",
    "package_identity_problems",
    "package_of",
    "package_registry",
    "package_roots",
    "package_runs_on_leg",
    "package_runs_test_routes_only_on_leg",
    "package_test_route_runners",
    "parse_degraded_runners",
    "parse_duration",
    "parse_lock_closures",
    "parse_release_manifest",
    "partition",
    "place_secret",
    "placed",
    "plan_ci",
    "plan_run",
    "platform_leg",
    "platform_runners",
    "prepare_merge_commit",
    "probe_upgrade_exclude_newer_args",
    "promote_proved_tree_to_main",
    "proved_decision",
    "proved_item_keys",
    "proved_parts_prefixes",
    "proved_parts_series",
    "proved_unit_key",
    "proved_unit_keys",
    "publish_package",
    "publish_release",
    "pull_request_for",
    "put_proved_part",
    "python_matrix",
    "raw_packages",
    "read_batch_provenance",
    "read_contract",
    "read_degraded_runners",
    "read_deploy_policy",
    "read_durations",
    "read_leg_json",
    "read_manifest",
    "read_narrowed_plan",
    "read_package_contract",
    "read_proved_part",
    "read_proved_tree",
    "read_ran_items",
    "read_ratchet_series",
    "read_rendered",
    "read_run_plan",
    "read_shard",
    "read_shard_plan",
    "read_verified_plan",
    "receipt_member",
    "receipts_from",
    "reconcile_schedules",
    "record_about",
    "record_diagnostic",
    "record_escapes",
    "record_item_observations",
    "record_ran_items",
    "record_selection_measure",
    "record_stack",
    "redundant_extension_tool_warnings",
    "refresh_forge_config",
    "register_destination_kind",
    "register_destination_provider",
    "registry",
    "release_manifest_path",
    "release_notes",
    "release_pathspecs",
    "release_sign_mode",
    "release_tag",
    "remove_edge",
    "remove_secret",
    "render_member",
    "render_security_warning_banner",
    "required_context_string",
    "resolve_destinations",
    "resolve_registries",
    "resolve_registry",
    "resolve_runner_labels",
    "restack",
    "restore_release_assets",
    "resync_after_move",
    "rewrite_package_scalar",
    "root_runners",
    "root_set",
    "rows_for_run",
    "run_batched",
    "run_file",
    "run_leg_dirs",
    "run_phase",
    "run_phase_over",
    "run_uv",
    "runner_of_leg",
    "runs_about",
    "say_skipped",
    "scoped_files",
    "scoped_packages",
    "scoped_paths",
    "scoped_suite",
    "scripts_dir",
    "selected_files",
    "semver_caret_ceiling",
    "send_change",
    "shadow_select_items",
    "shard_of",
    "shipped_content",
    "sign_manifest_sigstore",
    "sign_manifest_ssh",
    "skipped_destinations",
    "sources",
    "sparse_file_bytes",
    "sparse_head_blobs",
    "stack",
    "stale_locks",
    "stamp_batch_proved_trees",
    "stamp_package",
    "state_store",
    "step_enabled",
    "step_extensions",
    "step_option",
    "store_home",
    "store_lines",
    "strip_security_warning_banner",
    "successor",
    "suite_runs_on_leg",
    "targeted_optional_runners",
    "template_chain",
    "test_file_route",
    "test_file_runners",
    "test_file_runs_on_leg",
    "tested",
    "testing",
    "this_forge",
    "this_host",
    "this_repository",
    "toml_section_digest",
    "tool_receipts",
    "tracked_repo_paths",
    "trigger_runs",
    "try_deployed_tool",
    "undeployed",
    "unit_test_reach",
    "unjudged",
    "unrecorded_fallback_fingerprint",
    "unrecorded_fallback_mode",
    "upload_release_assets",
    "validate_package_test_routes",
    "validate_workshop_version",
    "venv_python",
    "verified_branch",
    "verify_asset_digest",
    "verify_manifest_sigstore",
    "verify_manifest_ssh",
    "verify_package",
    "verify_release",
    "verify_workspace",
    "version_files",
    "wait_for_reset",
    "within_semver_caret",
    "workspace_piece_digesters",
    "workspace_root",
    "workspace_suite",
    "workspace_variables",
    "write_batch_provenance",
    "write_or_unlink_package_contract",
    "write_plan_meta",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "AGENT": "livery.workshop._prose",
    "AUDIT_VERDICT_REF": "livery.workshop._ci_tasks",
    "ActiveForgeConfig": "livery.workshop._forge_config",
    "ArmHandler": "livery.workshop._queries",
    "BALANCE_PROPOSALS": "livery.workshop._queries",
    "BalanceProposer": "livery.workshop._queries",
    "BatchProvenance": "livery.workshop._proved",
    "CHANGE_SEND": "livery.workshop._queries",
    "COMPILE_COMMANDS": "livery.workshop._queries",
    "CONTRACT": "livery.workshop._contract",
    "CONVENTIONAL_TITLE_RE": "livery.workshop._conventional",
    "CONVENTIONAL_TYPES": "livery.workshop._conventional",
    "CURRENT_VERSION": "livery.workshop._queries",
    "Category": "livery.workshop._categories",
    "Caused": "livery.workshop._traces",
    "ChangeRequest": "livery.workshop._queries",
    "ChangeResult": "livery.workshop._queries",
    "ChangeSender": "livery.workshop._queries",
    "Changes": "livery.workshop._influence",
    "CompositeRegistry": "livery.workshop._release_store",
    "DEFAULT_PLATFORM_RUNNERS": "livery.workshop._runners",
    "DIAGNOSTICS_SERIES": "livery.workshop._diagnostics",
    "DISTRIBUTIONS": "livery.workshop._queries",
    "DRIVER_DIST": "livery.workshop._ci_generate",
    "DURATIONS": "livery.workshop._shard",
    "DeclaredFeatures": "livery.workshop._governance",
    "DeclaredLabel": "livery.workshop._governance",
    "DeclaredProtection": "livery.workshop._governance",
    "DegradedRunner": "livery.workshop._degrade",
    "Delta": "livery.workshop._graph",
    "DeployPolicy": "livery.workshop._destinations",
    "DeployResult": "livery.workshop._destinations",
    "DestinationFieldSpec": "livery.workshop._destinations",
    "DestinationKindSpec": "livery.workshop._destinations",
    "DestinationProviderSpec": "livery.workshop._destinations",
    "EXECUTABLES": "livery.workshop._queries",
    "EXIT_BEHIND": "livery.workshop._verdict",
    "EXIT_CI_FAILED": "livery.workshop._verdict",
    "EXIT_CLOSED": "livery.workshop._verdict",
    "EXIT_CONFLICTS": "livery.workshop._verdict",
    "EXIT_DISARMED": "livery.workshop._verdict",
    "EXIT_PENDING": "livery.workshop._verdict",
    "EXIT_STALLED": "livery.workshop._verdict",
    "EXIT_TIMEOUT": "livery.workshop._verdict",
    "EXIT_UNREACHABLE": "livery.workshop._verdict",
    "Edge": "livery.workshop._packages",
    "Escape": "livery.workshop._proved",
    "FollowTimedOut": "livery.workshop._verdict",
    "ForgeConfigEntry": "livery.workshop._forge_config",
    "ForgeUnreachable": "livery.workshop._verdict",
    "GOVERNED_PATHS": "livery.workshop._governance",
    "GovernanceContribution": "livery.workshop._governance",
    "HUMAN": "livery.workshop._prose",
    "Footprint": "livery.workshop._footprint",
    "GRAPH_MANIFEST_EDGES": "livery.workshop._queries",
    "GRAPH_PART_RULES": "livery.workshop._queries",
    "GRAPH_PIECE_DIGESTERS": "livery.workshop._queries",
    "GRAPH_SUBTARGETS": "livery.workshop._queries",
    "HIDDEN_DISTS_VARIABLE": "livery.workshop._extensions",
    "ISOLATED_PUBLISH": "livery.workshop._queries",
    "IsolatedPublisher": "livery.workshop._queries",
    "ItemReadSet": "livery.workshop._footprint",
    "ManifestEdge": "livery.workshop._graph",
    "ManifestIdentity": "livery.workshop._queries",
    "PartRule": "livery.workshop._graph",
    "PathTable": "livery.workshop._footprint",
    "PieceDigester": "livery.workshop._footprint",
    "RepositoryGraph": "livery.workshop._graph",
    "SubTarget": "livery.workshop._graph",
    "build_repository_graph": "livery.workshop._graph",
    "ItemSelection": "livery.workshop._proved",
    "JOB_BUILT_MEMBERS": "livery.workshop._queries",
    "JobWatch": "livery.workshop._verdict",
    "LOCAL_FOLDER_PROVIDER": "livery.workshop._destinations",
    "LOCAL_RUNNER_VARIABLE": "livery.workshop._runners",
    "LOOP": "livery.workshop._series",
    "MANIFESTS_DIR": "livery.workshop._publish",
    "MANIFEST_TRAILER": "livery.workshop._publish",
    "MAX_DEGRADE_HOURS": "livery.workshop._degrade",
    "LegPlan": "livery.workshop._plan",
    "LegScope": "livery.workshop._scope",
    "METRICS_SERIES": "livery.workshop._metrics",
    "MODULE_ROOTS": "livery.workshop._queries",
    "PACKAGE_DETECT": "livery.workshop._queries",
    "PACKAGE_IDENTITY": "livery.workshop._queries",
    "NONE": "livery.workshop._steps",
    "NO_RELEASE_NOTES_PROVIDER": "livery.workshop._release_notes",
    "NO_SELECT_VARIABLE": "livery.workshop._proved",
    "NarrowedPlan": "livery.workshop._shard",
    "Neighbours": "livery.workshop._packages",
    "ONE": "livery.workshop._shard",
    "PACKAGE": "livery.workshop._steps",
    "PACKAGES": "livery.workshop._steps",
    "PATHS": "livery.workshop._steps",
    "PROVED_FAMILY": "livery.workshop._proved",
    "PROVED_PARTS": "livery.workshop._proved",
    "PUBLIC_MODULES": "livery.workshop._queries",
    "QUEUE_BATCHES": "livery.workshop._proved",
    "QUEUE_BRANCH_PREFIX": "livery.workshop._proved",
    "Pace": "livery.workshop._verdict",
    "Package": "livery.workshop._packages",
    "Pending": "livery.workshop._verdict",
    "PhaseContext": "livery.workshop._phases",
    "Proposal": "livery.workshop._balance",
    "Prose": "livery.workshop._prose",
    "ProvedTree": "livery.workshop._proved",
    "Query": "livery.workshop._queries",
    "RECENT_RUNS": "livery.workshop._ci_tasks",
    "RELEASE_MANIFEST_ASSET": "livery.workshop._release_store",
    "RELEASE_SIGNING_KEY_ENV": "livery.workshop._release_store",
    "RELEASE_SIGN_MODES": "livery.workshop._release_store",
    "RELEASE_SSHSIG_NAMESPACE": "livery.workshop._release_store",
    "RENDERED_MANIFEST": "livery.workshop._fragment_engine",
    "REQUIREMENTS": "livery.workshop._queries",
    "RUNNER_VARIABLE": "livery.workshop._runners",
    "RUNS": "livery.workshop._metrics",
    "RUN_LEGS": "livery.workshop._metrics",
    "RanItems": "livery.workshop._proved",
    "ReadSetEntry": "livery.workshop._proved",
    "RebaseResult": "livery.workshop._rebase",
    "ReferencedName": "livery.workshop._packages",
    "RegistryTarget": "livery.workshop._registries",
    "ReleaseBinding": "livery.workshop._release_store",
    "ReleaseManifest": "livery.workshop._release_store",
    "ReleaseNotes": "livery.workshop._release_notes",
    "ReleasePlan": "livery.workshop._publish",
    "ReleaseRegistry": "livery.workshop._release_store",
    "RequirementWriter": "livery.workshop._queries",
    "ResolvedDestination": "livery.workshop._destinations",
    "RunContext": "livery.workshop._ci_context",
    "SCHEDULE_PREFIX": "livery.workshop._governance",
    "SECURITY_SENSITIVE_LABEL": "livery.workshop._governance",
    "SECURITY_WARNING_END": "livery.workshop._governance",
    "SECURITY_WARNING_MARKER": "livery.workshop._governance",
    "SELF": "livery.workshop._extensions",
    "SETUP_BRANCH": "livery.workshop._new_project",
    "SIGSTORE_BUNDLE_ASSET": "livery.workshop._release_store",
    "SKIP_RUNNERS_VAR": "livery.workshop._degrade",
    "SSH_SIG_ASSET": "livery.workshop._release_store",
    "START_PATH_VARIABLE": "livery.workshop._env_tasks",
    "STATUS_VERDICT": "livery.workshop._queries",
    "SUBMIT_ARM": "livery.workshop._queries",
    "SYNC_BRANCH_HOOK": "livery.workshop._queries",
    "Shard": "livery.workshop._shard",
    "ShardMarker": "livery.workshop._shard",
    "SourceReferences": "livery.workshop._packages",
    "SyncBranchHook": "livery.workshop._queries",
    "TEST_ITEMS": "livery.workshop._queries",
    "TREES": "livery.workshop._proved",
    "TRIGGER_VARIABLE": "livery.workshop._roots",
    "TestRoute": "livery.workshop._packages",
    "ToolReceipt": "livery.workshop._tools",
    "Transient": "livery.workshop._verdict",
    "UNRECORDED_FALLBACK_MODES": "livery.workshop._proved",
    "UnitRow": "livery.workshop._proved",
    "VERSION_FILES": "livery.workshop._queries",
    "Verdict": "livery.workshop._verdict",
    "VerdictContributor": "livery.workshop._queries",
    "VerifiedBranch": "livery.workshop._scope",
    "VerifiedPlan": "livery.workshop._shard",
    "WHOLE": "livery.workshop._steps",
    "CoverageStore": "livery.workshop._local_strongroom",
    "ProofStore": "livery.workshop._local_strongroom",
    "resolve_local_strongroom": "livery.workshop._local_strongroom",
    "WORKSPACE_LOCKS": "livery.workshop._queries",
    "WORKSPACE_TESTS": "livery.workshop._packages",
    "WorkspaceLock": "livery.workshop._queries",
    "active_degraded_runners": "livery.workshop._degrade",
    "is_degradable_run": "livery.workshop._degrade",
    "active_escaped_packages": "livery.workshop._proved",
    "active_forge_config": "livery.workshop._forge_config",
    "admin_repository": "livery.workshop._forge_lane",
    "allowed_runners": "livery.workshop._runners",
    "answer": "livery.workshop._queries",
    "apply_project": "livery.workshop._templates",
    "apply_security_warning_banner": "livery.workshop._governance",
    "assert_configuration": "livery.workshop._governance",
    "available_templates": "livery.workshop._scaffolding",
    "base_proved": "livery.workshop._proved",
    "birth_extensions": "livery.workshop._new_project",
    "build_release": "livery.workshop._lifecycle",
    "build_release_dists": "livery.workshop._publish",
    "build_release_manifest": "livery.workshop._release_store",
    "cancel_superseded_runs": "livery.workshop._ci_tasks",
    "canonical": "livery.workshop._composition",
    "canonical_extensions": "livery.workshop._new_project",
    "catalogue": "livery.workshop._tools",
    "category_of": "livery.workshop._categories",
    "chain_needs": "livery.workshop._scaffolding",
    "changelog_at": "livery.workshop._publish",
    "check_legs": "livery.workshop._triggers",
    "check_shards": "livery.workshop._triggers",
    "check_workspace": "livery.workshop._quality",
    "checkout_time": "livery.workshop._shard",
    "ci_changes": "livery.workshop._quality",
    "ci_run": "livery.workshop._ci_context",
    "clear_ratchet_series": "livery.workshop._proved",
    "closure": "livery.workshop._composition",
    "coding_agent": "livery.workshop._shell",
    "collected": "livery.workshop._publish",
    "compiled_watch_paths": "livery.workshop._ci_generate",
    "configure_ci_git_push_token": "livery.workshop._tokens",
    "connect_forge": "livery.workshop._forge_lane",
    "connect_role_github_app": "livery.workshop._tokens",
    "continue_on_moved_code": "livery.workshop._sync",
    "continue_rebase": "livery.workshop._rebase",
    "contract_changed": "livery.workshop._governance",
    "contract_config": "livery.workshop._governance",
    "contributions_for": "livery.workshop._extensions",
    "current_version": "livery.workshop._lifecycle",
    "dependencies_cooldown": "livery.workshop._dependencies",
    "dependencies_exclude_newer_allow": "livery.workshop._dependencies",
    "declaration": "livery.workshop._extensions",
    "declare_edge": "livery.workshop._packages",
    "remove_edge": "livery.workshop._packages",
    "declared_variables": "livery.workshop._variables",
    "deploy_destinations": "livery.workshop._destinations",
    "deployed_tool": "livery.workshop._tools",
    "derive_version": "livery.workshop._versions",
    "detect_item_escapes": "livery.workshop._proved",
    "BUILTIN_PIECE_DIGESTERS": "livery.workshop._footprint",
    "decode_footprint_blob": "livery.workshop._footprint",
    "digest_piece": "livery.workshop._footprint",
    "footprint_matches": "livery.workshop._footprint",
    "footprint_matches_cached": "livery.workshop._footprint",
    "inside": "livery.workshop._footprint",
    "json_section_digest": "livery.workshop._footprint",
    "normalize_relpath": "livery.workshop._footprint",
    "toml_section_digest": "livery.workshop._footprint",
    "workspace_piece_digesters": "livery.workshop._footprint",
    "PART_BENCHES": "livery.workshop._graph",
    "PART_CONFIG": "livery.workshop._graph",
    "PART_INTERFACE": "livery.workshop._graph",
    "PART_SOURCE": "livery.workshop._graph",
    "PART_TEST_HARNESS": "livery.workshop._graph",
    "PART_TESTS": "livery.workshop._graph",
    "cold_narrow_package_tests": "livery.workshop._graph",
    "dependencies_closure": "livery.workshop._graph",
    "node_id": "livery.workshop._graph",
    "parse_lock_closures": "livery.workshop._graph",
    "dir_listing_digest": "livery.workshop._footprint",
    "tracked_repo_paths": "livery.workshop._footprint",
    "discover_packages": "livery.workshop._packages",
    "discover_release": "livery.workshop._publish",
    "distribution_of": "livery.workshop._extensions",
    "distributions": "livery.workshop._lifecycle",
    "drop_chain": "livery.workshop._traces",
    "drop_run": "livery.workshop._traces",
    "effective_package_runners": "livery.workshop._runners",
    "elapsed_label": "livery.workshop._verdict",
    "ensure_fresh_desk_mirror": "livery.workshop._sync",
    "event_payload": "livery.workshop._ci_context",
    "explain_privileged_diff": "livery.workshop._governance",
    "extension_governance": "livery.workshop._governance",
    "extension_names": "livery.workshop._extensions",
    "extension_set": "livery.workshop._composition",
    "files_digest": "livery.workshop._shard",
    "filter_packages_for_leg": "livery.workshop._runners",
    "filter_test_files_for_leg": "livery.workshop._runners",
    "fix_files": "livery.workshop._quality",
    "flaky_failing_units": "livery.workshop._proved",
    "follow": "livery.workshop._verdict",
    "follow_run": "livery.workshop._ci_tasks",
    "forge_kind": "livery.workshop._forge_lane",
    "forge_repository": "livery.workshop._forge_lane",
    "forge_shard_row": "livery.workshop._speed",
    "forge_token": "livery.workshop._tokens",
    "fork_context": "livery.workshop._forge_lane",
    "format_degraded_runners": "livery.workshop._degrade",
    "format_duration": "livery.workshop._degrade",
    "format_manifest_trailer": "livery.workshop._publish",
    "gate_pythons_unjudged": "livery.workshop._pythons",
    "generated_header": "livery.workshop._provenance",
    "governance_entries": "livery.workshop._governance",
    "governance_paths": "livery.workshop._governance",
    "graph_changed": "livery.workshop._steps",
    "guidance": "livery.workshop._prose",
    "has_isolated_test": "livery.workshop._lifecycle",
    "head_tree_id": "livery.workshop._proved",
    "holds_runtime_language": "livery.workshop._packages",
    "index_target": "livery.workshop._publish",
    "installed_declaration": "livery.workshop._extensions",
    "installed_extensions": "livery.workshop._extensions",
    "is_example": "livery.workshop._examples",
    "is_main_push": "livery.workshop._ci_context",
    "is_package_materialized": "livery.workshop._sparse",
    "is_platform_neutral": "livery.workshop._packages",
    "is_queue_branch": "livery.workshop._proved",
    "is_sparse_checkout": "livery.workshop._packages",
    "is_superseded_batch_member": "livery.workshop._proved",
    "is_superseded_on_main": "livery.workshop._proved",
    "is_tree_proved": "livery.workshop._proved",
    "isolated_test": "livery.workshop._lifecycle",
    "item_read_set_matches": "livery.workshop._proved",
    "item_selection_disabled": "livery.workshop._proved",
    "latest_released": "livery.workshop._versions",
    "launch_shell": "livery.workshop._shell",
    "leave_leg_file": "livery.workshop._metrics",
    "leave_ratchet_series": "livery.workshop._proved",
    "leave_section": "livery.workshop._metrics",
    "leave_shard": "livery.workshop._shard",
    "leg_scope": "livery.workshop._scope",
    "list_in_root": "livery.workshop._extensions",
    "listing": "livery.workshop._extensions",
    "load_contract": "livery.workshop._contract",
    "load_contract_unjudged": "livery.workshop._contract",
    "main_check_policy": "livery.workshop._triggers",
    "manifest_at": "livery.workshop._publish",
    "manifest_from_message": "livery.workshop._publish",
    "manifest_paths_in_commit": "livery.workshop._publish",
    "mark_unit_skipped": "livery.workshop._phases",
    "match_route_path": "livery.workshop._runners",
    "materialise": "livery.workshop._tools",
    "merge_branch": "livery.workshop._rebase",
    "merge_in_progress": "livery.workshop._rebase",
    "mined_at": "livery.workshop._publish",
    "mirrored_prefixes": "livery.workshop._series",
    "mirrored_series": "livery.workshop._series",
    "native_tool_versions_for": "livery.workshop._proved",
    "nearest_extensions": "livery.workshop._composition",
    "neighbours": "livery.workshop._packages",
    "optional_check_legs": "livery.workshop._triggers",
    "optional_runners": "livery.workshop._runners",
    "order_topologically": "livery.workshop._graph",
    "paced": "livery.workshop._verdict",
    "package_all_runners": "livery.workshop._runners",
    "package_directories": "livery.workshop._roots",
    "package_file_bytes": "livery.workshop._packages",
    "package_identity_problems": "livery.workshop._packages",
    "package_of": "livery.workshop._roots",
    "package_registry": "livery.workshop._lifecycle",
    "package_roots": "livery.workshop._packages",
    "package_runs_on_leg": "livery.workshop._runners",
    "package_runs_test_routes_only_on_leg": "livery.workshop._runners",
    "package_test_route_runners": "livery.workshop._runners",
    "parse_degraded_runners": "livery.workshop._degrade",
    "parse_duration": "livery.workshop._degrade",
    "parse_release_manifest": "livery.workshop._release_store",
    "partition": "livery.workshop._shard",
    "place_secret": "livery.workshop._governance",
    "placed": "livery.workshop._variables",
    "RunPlan": "livery.workshop._plan",
    "RunPolicy": "livery.workshop._plan",
    "plan_ci": "livery.workshop._plan",
    "plan_run": "livery.workshop._plan",
    "platform_leg": "livery.workshop._shard",
    "platform_runners": "livery.workshop._runners",
    "prepare_merge_commit": "livery.workshop._rebase",
    "probe_upgrade_exclude_newer_args": "livery.workshop._dependencies",
    "promote_proved_tree_to_main": "livery.workshop._proved",
    "proved_decision": "livery.workshop._quality",
    "proved_item_keys": "livery.workshop._proved",
    "proved_parts_prefixes": "livery.workshop._proved",
    "proved_parts_series": "livery.workshop._proved",
    "proved_unit_key": "livery.workshop._proved",
    "proved_unit_keys": "livery.workshop._proved",
    "publish_package": "livery.workshop._lifecycle",
    "publish_release": "livery.workshop._publish",
    "pull_request_for": "livery.workshop._forge_lane",
    "put_proved_part": "livery.workshop._proved",
    "python_matrix": "livery.workshop._pythons",
    "raw_packages": "livery.workshop._packages",
    "is_empty_contract_toml": "livery.workshop._contract",
    "read_batch_provenance": "livery.workshop._proved",
    "read_contract": "livery.workshop._contract",
    "effective_package_contract": "livery.workshop._contract",
    "read_package_contract": "livery.workshop._contract",
    "rewrite_package_scalar": "livery.workshop._contract",
    "write_or_unlink_package_contract": "livery.workshop._contract",
    "read_degraded_runners": "livery.workshop._shard",
    "read_deploy_policy": "livery.workshop._destinations",
    "read_run_plan": "livery.workshop._plan",
    "read_durations": "livery.workshop._shard",
    "read_leg_json": "livery.workshop._metrics",
    "read_manifest": "livery.workshop._publish",
    "read_narrowed_plan": "livery.workshop._shard",
    "read_proved_part": "livery.workshop._proved",
    "read_proved_tree": "livery.workshop._proved",
    "read_ran_items": "livery.workshop._proved",
    "read_ratchet_series": "livery.workshop._proved",
    "read_rendered": "livery.workshop._fragment_engine",
    "read_shard": "livery.workshop._shard",
    "read_shard_plan": "livery.workshop._shard",
    "read_verified_plan": "livery.workshop._shard",
    "receipt_member": "livery.workshop._packages",
    "receipts_from": "livery.workshop._fragment_engine",
    "reconcile_schedules": "livery.workshop._governance",
    "record_about": "livery.workshop._traces",
    "record_diagnostic": "livery.workshop._diagnostics",
    "record_escapes": "livery.workshop._proved",
    "record_item_observations": "livery.workshop._proved",
    "record_ran_items": "livery.workshop._proved",
    "record_selection_measure": "livery.workshop._proved",
    "record_stack": "livery.workshop._stack",
    "record_target_verdicts": "livery.workshop._phases",
    "redundant_extension_tool_warnings": "livery.workshop._tools",
    "refresh_forge_config": "livery.workshop._forge_config",
    "register_destination_kind": "livery.workshop._destinations",
    "register_destination_provider": "livery.workshop._destinations",
    "registry": "livery.workshop._registries",
    "release_manifest_path": "livery.workshop._publish",
    "release_notes": "livery.workshop._release_notes",
    "release_pathspecs": "livery.workshop._versions",
    "release_sign_mode": "livery.workshop._release_store",
    "release_tag": "livery.workshop._packages",
    "remove_secret": "livery.workshop._governance",
    "render_member": "livery.workshop._templates",
    "render_security_warning_banner": "livery.workshop._governance",
    "required_context_string": "livery.workshop._governance",
    "resolve_destinations": "livery.workshop._destinations",
    "resolve_registries": "livery.workshop._registries",
    "resolve_registry": "livery.workshop._registries",
    "resolve_runner_labels": "livery.workshop._runners",
    "restack": "livery.workshop._sync",
    "restore_release_assets": "livery.workshop._release_store",
    "resync_after_move": "livery.workshop._sync",
    "root_runners": "livery.workshop._runners",
    "root_set": "livery.workshop._extensions",
    "rows_for_run": "livery.workshop._proved",
    "run_batched": "livery.workshop._invoke",
    "run_file": "livery.workshop._metrics",
    "run_leg_dirs": "livery.workshop._metrics",
    "run_phase": "livery.workshop._phases",
    "run_phase_over": "livery.workshop._quality",
    "run_uv": "livery.workshop._uv",
    "runner_of_leg": "livery.workshop._runners",
    "runs_about": "livery.workshop._traces",
    "say_skipped": "livery.workshop._quality",
    "scoped_files": "livery.workshop._steps",
    "scoped_packages": "livery.workshop._steps",
    "scoped_paths": "livery.workshop._steps",
    "scoped_suite": "livery.workshop._steps",
    "scripts_dir": "livery.workshop._pythons",
    "selected_files": "livery.workshop._steps",
    "semver_caret_ceiling": "livery.workshop._versions",
    "send_change": "livery.workshop._queries",
    "shadow_select_items": "livery.workshop._proved",
    "shard_of": "livery.workshop._shard",
    "shipped_content": "livery.workshop._extensions",
    "sign_manifest_sigstore": "livery.workshop._release_store",
    "sign_manifest_ssh": "livery.workshop._release_store",
    "skipped_destinations": "livery.workshop._destinations",
    "sources": "livery.workshop._tools",
    "sparse_file_bytes": "livery.workshop._packages",
    "sparse_head_blobs": "livery.workshop._packages",
    "stack": "livery.workshop._stack",
    "stale_locks": "livery.workshop._sync",
    "stamp_batch_proved_trees": "livery.workshop._proved",
    "stamp_package": "livery.workshop._lifecycle",
    "state_store": "livery.workshop._ci_context",
    "step_enabled": "livery.workshop._steps",
    "step_extensions": "livery.workshop._steps",
    "step_option": "livery.workshop._steps",
    "store_home": "livery.workshop._tools",
    "store_lines": "livery.workshop._sync",
    "strip_security_warning_banner": "livery.workshop._governance",
    "successor": "livery.workshop._runs",
    "suite_runs_on_leg": "livery.workshop._runners",
    "targeted_optional_runners": "livery.workshop._runners",
    "template_chain": "livery.workshop._scaffolding",
    "test_file_route": "livery.workshop._runners",
    "test_file_runners": "livery.workshop._runners",
    "test_file_runs_on_leg": "livery.workshop._runners",
    "tested": "livery.workshop._steps",
    "this_forge": "livery.workshop._forge_lane",
    "this_host": "livery.workshop._tools",
    "this_repository": "livery.workshop._forge_lane",
    "tool_receipts": "livery.workshop._tools",
    "trigger_runs": "livery.workshop._ci_tasks",
    "try_deployed_tool": "livery.workshop._tools",
    "undeployed": "livery.workshop._tools",
    "unit_test_reach": "livery.workshop._graph",
    "unjudged": "livery.workshop._contract",
    "unrecorded_fallback_fingerprint": "livery.workshop._proved",
    "unrecorded_fallback_mode": "livery.workshop._proved",
    "upload_release_assets": "livery.workshop._release_store",
    "validate_package_test_routes": "livery.workshop._runners",
    "validate_workshop_version": "livery.workshop._isolated",
    "venv_python": "livery.workshop._pythons",
    "verified_branch": "livery.workshop._scope",
    "verify_asset_digest": "livery.workshop._release_store",
    "verify_manifest_sigstore": "livery.workshop._release_store",
    "verify_manifest_ssh": "livery.workshop._release_store",
    "verify_package": "livery.workshop._lifecycle",
    "verify_release": "livery.workshop._publish",
    "verify_workspace": "livery.workshop._packages",
    "version_files": "livery.workshop._lifecycle",
    "wait_for_reset": "livery.workshop._verdict",
    "within_semver_caret": "livery.workshop._versions",
    "workspace_root": "livery.workshop._extensions",
    "workspace_suite": "livery.workshop._packages",
    "workspace_variables": "livery.workshop._variables",
    "write_batch_provenance": "livery.workshop._proved",
    "write_plan_meta": "livery.workshop._shard",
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
