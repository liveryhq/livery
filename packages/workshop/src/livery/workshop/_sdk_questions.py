"""The questions about a workspace the host answers for an extension.

Each entry of `QUESTIONS` names one question, as the SDK's guest functions
ask it, and the function that answers it from the workshop's own. Every
answer is data: a path is its name, a record is one the SDK defines.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery.footman import fail
from livery.workshop_sdk import (
    BatchMember,
    Destination,
    Footprint,
    Guidance,
    RegistryTarget,
    SdkError,
    ToolStubs,
)

if TYPE_CHECKING:
    from livery.workshop._phases import PhaseContext
    from livery.workshop._sdk_host import WorkshopSdkHost

#: The payload of a question, as the guest sent it.
Asked = Mapping[str, Any]

#: Answers one question: the host, the workspace it is about, its arguments.
Question = Callable[["WorkshopSdkHost", Path, Asked], Any]


# The workspace's packages


def _package_records(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._packages import discover_packages, raw_packages

    return (
        discover_packages(root) if asked.get("manifests", True) else raw_packages(root)
    )


def _package_directories(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._packages import package_directories

    return [str(directory) for directory in package_directories(root)]


def _package_roots(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._packages import package_roots

    return package_roots(root)


def _own_suite(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._packages import workspace_suite

    return workspace_suite(root)


def _extension_set(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._composition import extension_set

    return extension_set(asked["package"])


def _platform_neutral_extensions(
    _host: WorkshopSdkHost, _root: Path, asked: Asked
) -> Any:
    from livery.workshop._extensions import installed_declaration

    return [
        name
        for name in asked["names"]
        if (declared := installed_declaration(name)) is not None
        and declared.platform_neutral
    ]


def _extension_tools(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._extensions import installed_declaration

    found: set[str] = set()
    seen: set[str] = set()
    waiting = [str(name) for name in asked["names"]]
    while waiting:
        name = waiting.pop()
        if name in seen:
            continue
        seen.add(name)
        declared = installed_declaration(name)
        if declared is None:
            continue
        waiting.extend(declared.requires)
        found.update(declared.tools)
        for steps in declared.phases.values():
            for step in steps:
                found.update(step.tools)
        for tools in declared.target_tools.values():
            found.update(tools)
    return sorted(found)


def _contributions(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._extensions import contributions_for

    return contributions_for(str(asked["target"]), root)


def _holds_runtime_language(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._packages import holds_runtime_language

    return holds_runtime_language(asked["package"])


def _is_platform_neutral(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._packages import is_platform_neutral

    return is_platform_neutral(asked["package"])


def _file_category(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._categories import category_of

    return category_of(asked["package"], str(asked["path"])).name


def _neighbours(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._packages import neighbours

    return neighbours(tuple(asked["packages"]))


# Contracts


def _directory_contract(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._contract import read_contract

    return read_contract(root)


def _unjudged_contract(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._contract import load_contract_unjudged

    return load_contract_unjudged(root / str(asked["file"]))


def _package_contract(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._contract import read_package_contract

    return read_package_contract(asked["package"])


def _effective_package_contract(
    _host: WorkshopSdkHost, root: Path, asked: Asked
) -> Any:
    from livery.workshop._contract import effective_package_contract

    return effective_package_contract(
        root if asked.get("inherits", True) else None,
        asked["package"],
        include_package=bool(asked.get("include_package", True)),
        root_contract=asked.get("root_contract"),
        package_contract=asked.get("package_contract"),
    )


# Files and the graph


def _package_file(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._packages import package_file_bytes

    return package_file_bytes(root, Path(asked["directory"]), str(asked["filename"]))


def _is_sparse_checkout(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._packages import is_sparse_checkout

    return is_sparse_checkout(root)


def _sparse_file(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._packages import sparse_file_bytes

    return sparse_file_bytes(root, str(asked["path"]))


def _sparse_files(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._packages import sparse_head_blobs

    return sparse_head_blobs(root, roots=asked["roots"], filenames=asked["filenames"])


def _tracked_paths(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._footprint import tracked_repo_paths

    files, directories = tracked_repo_paths(root)
    return [sorted(files), sorted(directories)]


def _listing_digest(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._footprint import dir_listing_digest

    return dir_listing_digest(root, str(asked["directory"]))


def _piece_digests(host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._footprint import digest_piece

    digesters = host.piece_digesters(root)
    return [
        digest_piece(root, str(path), str(piece), digesters=digesters)
        for path, piece in asked["pieces"]
    ]


def _graph_changed(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._influence import Changes
    from livery.workshop._steps import graph_changed

    return graph_changed(Changes(root, tuple(asked["changed"])))


def _content_directories(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._extensions import shipped_content

    return [[name, str(directory)] for name, directory in shipped_content(root)]


# The running step


def _running(host: WorkshopSdkHost, what: str) -> PhaseContext:
    if host.view is None:
        raise SdkError(
            f"{what} is a question about the running step, and none runs here",
            code="invalid_payload",
        )
    return host.view


def _step_packages(host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    view = _running(host, "step_packages()")
    return host.scoped_packages if asked.get("scoped") else view.packages


def _selected_files(host: WorkshopSdkHost, _root: Path, _asked: Asked) -> Any:
    from livery.workshop._steps import selected_files

    chosen = selected_files(_running(host, "selected_files()"))
    return None if chosen is None else sorted(chosen)


def _claimed_files(host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._steps import claimed_files, step_for

    view = _running(host, "claimed_files()")
    if not view.files:
        return []
    record = view.declared_step() or step_for(view.step)
    return claimed_files(record, view, str(asked["package"]))


def _packages_reached_by_tests(
    host: WorkshopSdkHost, _root: Path, _asked: Asked
) -> Any:
    view = _running(host, "packages_reached_by_tests()")
    return sorted(set(view.tests) - set(view.examples)) if view.scoped else []


def _record_verdicts(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._phases import record_target_verdicts

    record_target_verdicts(asked["verdicts"])


def _mark_skipped(_host: WorkshopSdkHost, _root: Path, _asked: Asked) -> Any:
    from livery.workshop._phases import mark_unit_skipped

    mark_unit_skipped()


def _option_value(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._steps import step_option

    return step_option(str(asked["step"]), asked["package"], str(asked["option"]))


# Tools and dependencies


def _locked_program(host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._tools import deployed_tool, try_deployed_tool

    tool, binary = str(asked["tool"]), str(asked.get("binary") or "")
    found = (
        deployed_tool(
            root,
            tool,
            binary,
            undeployed_name=str(asked.get("undeployed_name") or ""),
        )
        if asked.get("required")
        else try_deployed_tool(root, tool, binary)
    )
    if found is None:
        return None
    host.note_tool(tool, found, root)
    return str(found)


def _cooldown_exemptions(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._dependencies import dependencies_exclude_newer_allow

    return dependencies_exclude_newer_allow(root)


def _tool_stub_directory(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.toolroom import TableError, parse_stub_targets, read_table

    default = str(asked["default"])
    try:
        return parse_stub_targets(read_table(root)).get(str(asked["language"]), default)
    except TableError:
        return default


def _write_tool_stubs(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.toolroom import (
        CatalogueError,
        LockError,
        TableError,
        write_target_stubs,
    )
    from livery.workshop._tools import store_home

    try:
        made = write_target_stubs(
            root,
            str(asked["language"]),
            home=store_home(),
            default_dir=str(asked["default"]),
            offline=bool(asked.get("offline")),
            banner=str(asked.get("banner") or ""),
        )
    except (TableError, LockError, CatalogueError) as error:
        fail(str(error))
    return ToolStubs(
        out_dir=made.out_dir,
        written=made.written,
        kept=made.kept,
        skipped=made.skipped,
        removed=made.removed,
    )


def _check_tool_stubs(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.toolroom import check_target_stubs

    return check_target_stubs(
        root, str(asked["language"]), default_dir=str(asked["default"])
    )


def _tool_stubs_current(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.toolroom import target_stubs_current

    return target_stubs_current(
        root, str(asked["language"]), default_dir=str(asked["default"])
    )


# Registries and releases


def _registry_targets(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._registries import resolve_registries

    return resolve_registries(root, str(asked["kind"]))


def _release_versions(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._release_store import ReleaseRegistry

    target = asked.get("target")
    return ReleaseRegistry(
        root, target=target if isinstance(target, RegistryTarget) else None
    ).versions(str(asked["name"]))


def _attach_release_files(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._release_store import upload_release_assets

    return upload_release_assets(
        root,
        package=asked["package"],
        version=str(asked["version"]),
        files=[Path(file) for file in asked["files"]],
        body=str(asked.get("body") or ""),
        content_types=asked.get("content_types") or None,
    )


def _restore_release_files(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._release_store import restore_release_assets

    target = asked.get("target")
    return [
        str(path)
        for path in restore_release_assets(
            root,
            kind=str(asked["kind"]),
            package_name=str(asked["package_name"]),
            version=str(asked["version"]),
            dest=Path(asked["dest"]),
            wanted_names=tuple(asked.get("wanted_names") or ()),
            target=target if isinstance(target, RegistryTarget) else None,
        )
    ]


# Continuous integration


def _ci_run(_host: WorkshopSdkHost, _root: Path, _asked: Asked) -> Any:
    from livery.workshop._ci_context import ci_run

    return ci_run()


def _check_legs(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._triggers import check_legs, optional_check_legs

    return optional_check_legs(root) if asked.get("optional") else check_legs(root)


def _runners(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._contract import read_contract
    from livery.workshop._runners import allowed_runners, root_runners

    ci = read_contract(root).get("ci") or {}
    return allowed_runners(ci) if asked.get("optional") else root_runners(ci)


def _skipped_runners(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._degrade import active_degraded_runners

    return sorted({entry.runner for entry in active_degraded_runners(root)})


def _planned_skipped_runners(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._shard import read_degraded_runners

    return read_degraded_runners(
        root,
        str(asked["run_id"]),
        expected_tree=str(asked.get("expected_tree") or ""),
    )


def _main_check_policy(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._triggers import main_check_policy

    return main_check_policy(root)


def _leg_scope(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._scope import leg_scope

    return leg_scope(root)


def _leg_test_files(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._runners import filter_test_files_for_leg

    return filter_test_files_for_leg(
        root,
        asked["package"],
        asked["files"],
        run=asked.get("run"),
        leg=str(asked.get("leg") or ""),
    )


def _verified_plan(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._shard import read_verified_plan

    return read_verified_plan(root, str(asked["run_id"]))


def _narrowed_plan(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._shard import read_narrowed_plan

    return read_narrowed_plan(root, str(asked["run_id"]))


def _head_tree(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._proved import head_tree_id

    return head_tree_id(root)


def _batch_member(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._proved import is_superseded_batch_member

    found, superseded = is_superseded_batch_member(root, run=asked.get("run"))
    if found is None:
        return None
    return BatchMember(
        tree=found.tree, batch_tree=found.batch_tree, superseded=superseded
    )


def _batch_record_bases(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery import git
    from livery.workshop._ci_context import state_store
    from livery.workshop._proved import QUEUE_BATCHES, read_batch_provenance

    with git.remote_snapshot(state_store(root), fetch=(QUEUE_BATCHES.name,)):
        found, why = read_batch_provenance(root, str(asked["branch"]))
    return () if why or found is None else found.lookup_bases()


def _proved_tree_branch(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery import git
    from livery.workshop._ci_context import state_store
    from livery.workshop._proved import TREES, read_proved_tree

    tree = str(asked["tree"])
    if not tree:
        return ""
    store = state_store(root)
    with git.remote_snapshot(store, fetch=(TREES.name,)):
        found, why = read_proved_tree(root, tree, store=store)
    return "" if why or found is None else found.branch


def _verified_branch(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._scope import verified_branch

    return verified_branch(root)


def _leave_section(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._metrics import leave_section

    return leave_section(
        root,
        str(asked["name"]),
        asked["packages"],
        unit=str(asked.get("unit") or ""),
    )


def _state_store_settings(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._ci_context import state_store

    store = state_store(root)
    return {
        "in_ci": store.in_ci,
        "identity": store.identity,
        "snapshot_variable": store.snapshot_variable,
        "prog": store.prog,
    }


def _forge_repository(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._forge_lane import forge_repository

    return forge_repository(root)


def _rewrite_package_scalar(_host: WorkshopSdkHost, _root: Path, asked: Asked) -> Any:
    from livery.workshop._contract import rewrite_package_scalar

    value = asked["value"]
    return rewrite_package_scalar(
        Path(asked["file"]),
        str(asked["section"]),
        str(asked["key"]),
        None if value is None else str(value),
    )


# What a suite may use


def _tested_packages(host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._graph import build_repository_graph, packages_tested_with

    graph = (
        host.graph(root, harnesses=False)
        if asked.get("packages") is None
        else build_repository_graph(
            root,
            tuple(asked["packages"]),
            manifest_edges=asked["edges"],
            harness_map={},
        )
    )
    return {
        path: sorted(packages_tested_with(graph, path))
        for path in map(str, asked["starts"])
    }


def _harness_packages(host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._graph import harness_owners

    return sorted(harness_owners(host.graph(root)))


def _reads_outside_reach(host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._footprint import inside

    graph = host.graph(root)
    _, outside = inside(
        Footprint.from_dict(asked["footprint"]),
        host.test_reach(root, str(asked["package"])),
        graph.locate,
    )
    return [[path, graph.locate(path) or ""] for path in outside]


# The site and its destinations


def _human_guidance(_host: WorkshopSdkHost, root: Path, _asked: Asked) -> Any:
    from livery.workshop._prose import HUMAN, guidance

    return tuple(
        Guidance(
            name=prose.name,
            extension=prose.extension,
            section=prose.section,
            text=prose.text(root, HUMAN),
        )
        for prose in guidance(root, HUMAN)
    )


def _publish_destinations(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._destinations import resolve_destinations

    found: list[Destination] = []
    for item in resolve_destinations(root, kind=str(asked["kind"])):
        spec = item.provider_spec
        found.append(
            Destination(
                name=item.name,
                kind=item.kind,
                provider=item.effective_provider,
                mode=item.mode,
                skip_reason=item.skip_reason,
                published_here=item.mode == "local"
                or (spec is not None and bool(spec.main) and not spec.isolated),
            )
        )
    return tuple(found)


def _deploy_destination(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._destinations import deploy_destinations

    deploy_destinations(root, target=str(asked["name"]), kind=str(asked["kind"]))


def _run_phase(_host: WorkshopSdkHost, root: Path, asked: Asked) -> Any:
    from livery.workshop._phases import run_phase

    run_phase(root, str(asked["phase"]), outputs=tuple(asked["outputs"]))


#: Every question, by the name it is asked under.
QUESTIONS: Mapping[str, Question] = {
    "workshop.attach-release-files": _attach_release_files,
    "workshop.batch-member": _batch_member,
    "workshop.batch-record-bases": _batch_record_bases,
    "workshop.check-legs": _check_legs,
    "workshop.check-tool-stubs": _check_tool_stubs,
    "workshop.ci-run": _ci_run,
    "workshop.claimed-files": _claimed_files,
    "workshop.content-directories": _content_directories,
    "workshop.contributions": _contributions,
    "workshop.cooldown-exemptions": _cooldown_exemptions,
    "workshop.deploy-destination": _deploy_destination,
    "workshop.directory-contract": _directory_contract,
    "workshop.effective-package-contract": _effective_package_contract,
    "workshop.extension-set": _extension_set,
    "workshop.extension-tools": _extension_tools,
    "workshop.file-category": _file_category,
    "workshop.forge-repository": _forge_repository,
    "workshop.graph-changed": _graph_changed,
    "workshop.harness-packages": _harness_packages,
    "workshop.head-tree": _head_tree,
    "workshop.holds-runtime-language": _holds_runtime_language,
    "workshop.human-guidance": _human_guidance,
    "workshop.is-platform-neutral": _is_platform_neutral,
    "workshop.is-sparse-checkout": _is_sparse_checkout,
    "workshop.leave-section": _leave_section,
    "workshop.leg-scope": _leg_scope,
    "workshop.leg-test-files": _leg_test_files,
    "workshop.listing-digest": _listing_digest,
    "workshop.locked-program": _locked_program,
    "workshop.main-check-policy": _main_check_policy,
    "workshop.mark-skipped": _mark_skipped,
    "workshop.narrowed-plan": _narrowed_plan,
    "workshop.neighbours": _neighbours,
    "workshop.option-value": _option_value,
    "workshop.own-suite": _own_suite,
    "workshop.package-contract": _package_contract,
    "workshop.package-directories": _package_directories,
    "workshop.package-file": _package_file,
    "workshop.package-records": _package_records,
    "workshop.package-roots": _package_roots,
    "workshop.packages-reached-by-tests": _packages_reached_by_tests,
    "workshop.piece-digests": _piece_digests,
    "workshop.planned-skipped-runners": _planned_skipped_runners,
    "workshop.platform-neutral-extensions": _platform_neutral_extensions,
    "workshop.proved-tree-branch": _proved_tree_branch,
    "workshop.publish-destinations": _publish_destinations,
    "workshop.reads-outside-reach": _reads_outside_reach,
    "workshop.record-verdicts": _record_verdicts,
    "workshop.registry-targets": _registry_targets,
    "workshop.release-versions": _release_versions,
    "workshop.restore-release-files": _restore_release_files,
    "workshop.rewrite-package-scalar": _rewrite_package_scalar,
    "workshop.run-phase": _run_phase,
    "workshop.runners": _runners,
    "workshop.selected-files": _selected_files,
    "workshop.skipped-runners": _skipped_runners,
    "workshop.sparse-file": _sparse_file,
    "workshop.sparse-files": _sparse_files,
    "workshop.state-store-settings": _state_store_settings,
    "workshop.step-packages": _step_packages,
    "workshop.tested-packages": _tested_packages,
    "workshop.tool-stub-directory": _tool_stub_directory,
    "workshop.tool-stubs-current": _tool_stubs_current,
    "workshop.tracked-paths": _tracked_paths,
    "workshop.unjudged-contract": _unjudged_contract,
    "workshop.verified-branch": _verified_branch,
    "workshop.verified-plan": _verified_plan,
    "workshop.write-tool-stubs": _write_tool_stubs,
}
