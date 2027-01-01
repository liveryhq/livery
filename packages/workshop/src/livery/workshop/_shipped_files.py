"""Deliver the files the listed extensions ship, through the fragment engine.

An extension ships a workspace file as a template in its wheel, under
`content/root/<path>` for a file at the workspace root and
`content/package/<path>` for that file in every package listing the
extension; a `.jinja` suffix on the source is dropped for the
target. Under `content/for/<target>/root/` and
`content/for/<target>/package/` it ships the files it adds to another
extension, delivered while its `[for.<target>]` table applies
([livery.workshop._extensions.contributing][]). `fm sync` composes them with
[livery.workshop._fragment_engine.plan][] and writes them with
[livery.workshop._fragment_engine.apply][]; the gate's ``drift.check``
judges them with [livery.workshop._fragment_engine.drift][].

For a single-owner file, when two extensions both ship or render the
same path, the extension that requires the other wins, and unrelated
owners refuse naming both.

An extension also writes files from its own code: each
`[fragments."<target>"]` table in its `extension.toml` names a render
the engine calls with the workspace root, for one file or, with a
target ending in `/`, a directory of them
([livery.workshop._shipped_files.computed_outputs][]), and a
`[for.<target>.fragments]` table does the same while it applies. An
extension's files are written while the installed set holds it, the
root's set or a package's, and withdrawn when no list holds it any
more ([livery.workshop._shipped_files.delivery_order][]).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import livery.footman as footman
from livery.footman import fail
from livery.workshop._contract import contract_eval_cache, load_contract
from livery.workshop._extensions import (
    _DECLARATION,  # pyright: ignore[reportPrivateUsage]
    SELF,
    _installed_meta,  # pyright: ignore[reportPrivateUsage]
    _requires_lookup,  # pyright: ignore[reportPrivateUsage]
    composes_per_package,
    contributing,
    declaration,
    extension_content,
    root_set,
    stack_names,
)
from livery.workshop._fragment_engine import (
    PACKAGE_PREFIX,
    Fragment,
    Output,
    apply,
    drift,
    plan,
    read_answers,
    write_root_file,
)

if TYPE_CHECKING:
    from livery.workshop._packages import Package

ROOT_CONTENT = "root"
"""The `content/` subdirectory whose files land at the workspace root."""

PACKAGE_CONTENT = "package"
"""The `content/` subdirectory whose files land in each package."""

ONCE_CONTENT = "once"
"""The `content/` subdirectory for written-once files (`once/root/`, `package/`)."""

FOR_CONTENT = "for"
"""The `content/` subdirectory holding, per target, the files an extension
adds to another: `for/<target>/root/` and `for/<target>/package/`."""

TEMPLATE = ".jinja"
"""The suffix a shipped template may carry, dropped for its target: a
template named like a tool's configuration file (`pyproject.toml`) would
otherwise be read as one by the tool that searches the tree for it."""

PROJECT_FILE = "pyproject.toml"
"""The workspace's project file, which renders from the contract's identity."""


def ownership_overrides(order: list[str]) -> dict[str, frozenset[str]]:
    """For each owner in *order*, the lower owners its written-once files may override.

    An extension may override the base and any extension it requires
    (transitively). Two unrelated extensions do not override each other.
    """
    from livery.workshop._composition import closure

    lookup = _requires_lookup()
    result: dict[str, frozenset[str]] = {}
    for extension in order:
        if extension == SELF:
            result[extension] = frozenset()
            continue
        found = lookup(extension)
        if found is None:
            result[extension] = frozenset({SELF})
            continue
        result[extension] = frozenset({SELF, *closure(found.requires, lookup)})
    return result


def _fragment_overlays(
    extension: str, targets: tuple[str, ...]
) -> dict[str, tuple[bool, str]]:
    """Declarative ``(once, when)`` overlays from ``[fragments.*]``."""
    if extension == SELF:
        return {}
    found = (
        _installed_meta(extension)
        if declaration is _DECLARATION
        else declaration(extension)
    )
    if found is None:
        return {}
    overlays: dict[str, tuple[bool, str]] = {}
    declared_outputs = list(found.fragments)
    for target in targets:
        declared_outputs += list(found.target_fragments.get(target, ()))
    for item in declared_outputs:
        if item.render is None:
            overlays[item.target] = (item.once, item.when)
    return overlays


def _fragment_executables(extension: str, targets: tuple[str, ...]) -> frozenset[str]:
    """Declarative ``executable = true`` targets from ``[fragments.*]``."""
    if extension == SELF:
        return frozenset()
    found = (
        _installed_meta(extension)
        if declaration is _DECLARATION
        else declaration(extension)
    )
    if found is None:
        return frozenset()
    declared_outputs = list(found.fragments)
    for target in targets:
        declared_outputs += list(found.target_fragments.get(target, ()))
    return frozenset(
        item.target
        for item in declared_outputs
        if item.render is None and item.executable
    )


def _shipped_from_tree(
    extension: str,
    tree: Path,
    named: str,
    overlays: dict[str, tuple[bool, str]],
    executables: frozenset[str] = frozenset(),
) -> list[Fragment]:
    """Collect kept and written-once shipped files under *tree* for *extension*."""
    fragments: list[Fragment] = []
    # Kept files under root/ and package/
    for kind, prefix in ((ROOT_CONTENT, ""), (PACKAGE_CONTENT, PACKAGE_PREFIX)):
        base = tree / kind
        if not base.is_dir():
            continue
        for source in sorted(base.rglob("*"), key=lambda p: p.as_posix()):
            if not source.is_file() or "__pycache__" in source.parts:
                continue
            relative = source.relative_to(base).as_posix().removesuffix(TEMPLATE)
            target = f"{prefix}{relative}"
            once, when = overlays.get(target, (False, ""))
            fragments.append(
                Fragment(
                    extension,
                    f"{named}{relative}",
                    target,
                    source=source,
                    once=once,
                    when=when,
                    executable=target in executables,
                )
            )
    # Written-once files under once/root/ and once/package/
    once_dirs = (
        (
            tree / ONCE_CONTENT / ROOT_CONTENT,
            "",
            f"{ONCE_CONTENT}/{ROOT_CONTENT}/",
        ),
        (
            tree / ONCE_CONTENT / PACKAGE_CONTENT,
            PACKAGE_PREFIX,
            f"{ONCE_CONTENT}/{PACKAGE_CONTENT}/",
        ),
    )
    for base, prefix, tag in once_dirs:
        if not base.is_dir():
            continue
        for source in sorted(base.rglob("*"), key=lambda p: p.as_posix()):
            if not source.is_file() or "__pycache__" in source.parts:
                continue
            relative = source.relative_to(base).as_posix().removesuffix(TEMPLATE)
            target = f"{prefix}{relative}"
            _once_flag, when = overlays.get(target, (True, ""))
            fragments.append(
                Fragment(
                    extension,
                    f"{named}{tag}{relative}",
                    target,
                    source=source,
                    once=True,
                    when=when,
                    executable=target in executables,
                )
            )
    return fragments


def delivery_order(root: Path) -> list[str]:
    """The owners whose files a sync delivers to *root*, in the order they apply.

    The stack ([livery.workshop._extensions.stack_names][]): the base,
    then every extension of the installed set in composition order,
    which holds every extension a package's set holds.
    """
    return list(stack_names(root))


def shipped(
    root: Path, *, contributes: dict[str, tuple[str, ...]] | None = None
) -> tuple[list[Fragment], list[str]]:
    """Every listed extension's shipped files as fragments, and the order they apply.

    The order is the delivery's
    ([livery.workshop._shipped_files.delivery_order][]). A file under
    `content/for/<target>/` comes while the extension's `[for.<target>]`
    table applies, named `for/<target>/<path>` among the extension's
    fragments, after its own.
    """
    order = delivery_order(root)
    active_contributes = contributes if contributes is not None else contributing(root)
    fragments: list[Fragment] = []
    for extension in order:
        content = extension_content(extension)
        if content is None:
            continue
        targets = active_contributes.get(extension, ())
        overlays = _fragment_overlays(extension, targets)
        executables = _fragment_executables(extension, targets)
        trees = [(content, "")] + [
            (content / FOR_CONTENT / target, f"{FOR_CONTENT}/{target}/")
            for target in targets
        ]
        for tree, named in trees:
            fragments += _shipped_from_tree(
                extension, tree, named, overlays, executables
            )
    fragments += _editor_contributions(order, root)
    from livery.workshop._identity import is_born

    if not is_born(root):
        # The project file and written-once starter files render from the
        # contract's identity: the name, the namespace, the authors. A
        # workspace whose contract names no project composes none of them.
        fragments = [f for f in fragments if f.target != PROJECT_FILE and not f.once]
    return fragments, order


def _requires_map(order: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """Each extension in *order* to the extensions it declares it requires."""
    lookup = _requires_lookup()
    found: dict[str, tuple[str, ...]] = {}
    for extension in order:
        if extension == SELF:
            continue
        decl = lookup(extension)
        if decl is not None and decl.requires:
            found[extension] = decl.requires
    return found


def _editor_contributions(order: list[str], root: Path) -> list[Fragment]:
    """What the steps and the listed extensions say to the editor, as contributed data.

    A step's settings land in `.vscode/settings.json`, a fragment of
    its own, so a step that is unregistered takes its lines with it;
    each listed extension's answer to the ``editor-extensions`` query
    lands in `.vscode/extensions.json`, so an extension taken off the
    list takes its recommendations with it.
    """
    from livery.workshop._queries import EDITOR_EXTENSIONS, answers
    from livery.workshop._steps import steps_by_name

    order_set = frozenset(order)
    found: list[Fragment] = []
    for extension, ids in answers(root, EDITOR_EXTENSIONS).items():
        if extension in order_set:
            found.append(
                Fragment(
                    extension,
                    f"{extension} recommendations",
                    ".vscode/extensions.json",
                    json.dumps({"recommendations": list(ids)}),
                    contributes=True,
                )
            )
    for name, record in sorted(steps_by_name().items()):
        if record.extension not in order_set:
            continue
        for fragment in record.fragments:
            if fragment.extensions or fragment.file in (
                PROJECT_FILE,
                ".vscode/settings.json",
                ".vscode/extensions.json",
            ):
                frag_name = (
                    f"step {name} settings"
                    if fragment.file == ".vscode/settings.json"
                    else f"step {name} {fragment.file}"
                )
                found.append(
                    replace(
                        fragment,
                        owner=record.extension,
                        name=frag_name,
                        step=name,
                        when=fragment.when or f"step_enabled[{name!r}]",
                    )
                )
    return found


def _data(root: Path, *, packages: tuple[Package, ...] | None = None) -> dict[str, Any]:
    """What every shipped template reads.

    The runner's name and the project's always; once the contract names
    the project, also its identity and everything the workspace's state
    gives the render: the roster, the Python floor, the queries'
    answers, the extension requirements and the registry.
    """
    from livery.workshop._identity import is_born, project_facts
    from livery.workshop._steps import steps_by_name
    from livery.workshop._templates import fragment_data, render_injections
    from livery.workshop._tools import locked_tool_versions
    from livery.workshop._variables import workspace_variables

    order_set = frozenset(delivery_order(root))
    step_enabled = {
        name: True
        for name, record in steps_by_name().items()
        if record.extension in order_set
    }
    data: dict[str, Any] = {
        "prog": footman.prog(),
        "project_name": root.resolve().name,
        "step_enabled": step_enabled,
    }
    if is_born(root):
        answers = project_facts(root, packages=packages)
        data = fragment_data(
            {
                **data,
                **answers,
                **render_injections(root, answers, packages=packages),
            }
        )
    else:
        contract_path = root / "workshop.toml"
        data["contract"] = (
            load_contract(contract_path) if contract_path.is_file() else {}
        )
        data["tool_versions"] = locked_tool_versions(root)
        data["data_dir_var"] = footman.directory_variable("DATA_DIR")
        data["workspace_env"] = [
            {
                "name": var.name,
                "always": var.always,
                "value_posix": var.render(""),
                "value_windows": var.render("", devnull="NUL"),
            }
            for var in workspace_variables(root)
            if not var.placed
        ]
    stored = read_answers(root)
    if stored:
        data = {**data, **stored}
    return data


def _preset_option_specs(
    within: Iterable[str] | None,
) -> list[tuple[Any, dict[str, Any], dict[str, Any]]]:
    """Resolve available preset option tables once across packages."""
    from livery.workshop._scaffolding import (
        available_templates,
        chain_options,
        template_chain,
    )

    try:
        available = available_templates(within=within)
    except Exception:
        return []
    specs: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []
    for name, preset in available.items():
        try:
            options, fixed = chain_options(template_chain(name, available))
        except Exception:
            continue
        specs.append((preset, options, fixed))
    return specs


def _package_option_answers_from_presets(
    directory: Path,
    held_extensions: tuple[str, ...],
    specs: Sequence[tuple[Any, dict[str, Any], dict[str, Any]]],
) -> dict[str, Any]:
    """Compute option answers for *directory* using pre-resolved preset specs."""
    answers: dict[str, Any] = {}
    held = set(held_extensions)
    for preset, options, fixed in specs:
        preset_exts = set(preset.extensions)
        exact = (preset.extension != SELF and preset.extension in held) or (
            preset_exts.issubset(held)
        )
        if not (exact or bool(preset_exts & held)):
            continue
        for option in options.values():
            if option.default is not None:
                answers.setdefault(option.variable, option.default)
            if option.read is not None:
                try:
                    traced = option.read(directory)
                except Exception:
                    traced = None
                if traced is not None:
                    answers[option.variable] = traced
        if exact:
            for opt_name, val in fixed.items():
                answers.setdefault(opt_name.replace("-", "_"), val)
    stored = read_answers(directory)
    if stored:
        answers.update(stored)
    return answers


def package_option_answers(
    directory: Path,
    held_extensions: tuple[str, ...],
    *,
    within: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Option answers for *directory*, combining defaults, file traces and receipts.

    Defaults come from available presets whose extensions are held by
    *held_extensions*; file-trace answers are read back through each
    option's ``read`` callable when declared; traceless answers come
    from the package's `.workshop-rendered` receipt (`$answers`).
    """
    return _package_option_answers_from_presets(
        directory, held_extensions, _preset_option_specs(within)
    )


def _packaged(
    root: Path,
    order: list[str],
    *,
    packages: tuple[Package, ...] | None = None,
) -> tuple[
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
    dict[str, dict[str, Any]],
]:
    """Each package's owner map, member extension map, and per-package render data."""
    from livery.workshop._composition import extension_set
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )
    from livery.workshop._steps import option_value, steps_by_name

    if packages is None:
        has_packages = any(
            (root / pkg_root).is_dir() for pkg_root in package_roots(root)
        ) or is_sparse_checkout(root)
        discovered = discover_packages(root) if has_packages else ()
    else:
        discovered = packages
    order_set = frozenset(order)
    steps = steps_by_name()
    root_step_enabled = tuple(
        name for name, rec in steps.items() if rec.extension in order_set
    )
    pkg_exts = {package.path: extension_set(package) for package in discovered}
    from livery.workshop._fragment_engine import (
        RENDERED_MANIFEST,
        read_receipts,
        receipts_book_from,
    )
    from livery.workshop._identity import identity, package_facts
    from livery.workshop._scaffolding import derived
    from livery.workshop._templates import package_injections

    # Each package receives fragments from the base, workspace-level
    # extensions (those that do not compose per-package, such as
    # changelog), and the package's own extension set. Removing a
    # per-package extension from a package therefore withdraws that
    # extension's package fragments cleanly even when another package
    # still lists it.
    workspace_wide = tuple(
        ext for ext in root_set(root) if not composes_per_package(ext, within=order)
    )
    paths: dict[str, tuple[str, ...]] = {
        package.path: tuple(
            dict.fromkeys((SELF, *workspace_wide, *pkg_exts[package.path]))
        )
        for package in discovered
    }
    root_contract_path = root / "workshop.toml"
    root_contract = (
        load_contract(root_contract_path)
        if discovered and root_contract_path.is_file()
        else None
    )
    project_identity = identity(root) if discovered else {}
    injected = (
        package_injections(
            root, contract=root_contract, project_identity=project_identity
        )
        if discovered
        else {}
    )
    preset_specs = _preset_option_specs(order) if discovered else []
    sparse = is_sparse_checkout(root) if discovered else False
    data: dict[str, dict[str, Any]] = {}
    for package in discovered:
        member_exts = pkg_exts[package.path]
        pkg_contract = load_contract(package.directory / "workshop.toml")
        release_table = pkg_contract.get("release") or {}
        raw_exclude = (
            release_table.get("exclude", []) if isinstance(release_table, dict) else []
        )
        release_baseline = (
            str(release_table.get("baseline", ""))
            if isinstance(release_table, dict)
            else ""
        )
        release_exclude = (
            tuple(str(p).strip("/") for p in raw_exclude if str(p).strip("/"))
            if isinstance(raw_exclude, list)
            else ()
        )
        facts = {
            **package_facts(
                root,
                package.directory,
                project=project_identity,
                contract=pkg_contract,
                package=package,
            ),
            **injected,
            "member_extensions": member_exts,
            "package_contract": pkg_contract,
            "step_enabled": {
                name: option_value(steps[name], package, "enabled") is not False
                for name in root_step_enabled
            },
            "release_baseline": release_baseline,
            "release_exclude": release_exclude,
        }
        default_derived = derived(facts)
        facts.update(
            _package_option_answers_from_presets(
                package.directory, member_exts, preset_specs
            )
        )
        if (package.directory / RENDERED_MANIFEST).is_file():
            once_recorded = read_receipts(package.directory).once
        elif sparse:
            from livery import git

            blobs = git.tree_glob_blobs(
                root, roots=(package.path,), filenames=(RENDERED_MANIFEST,)
            )
            raw_receipt = blobs.get(f"{package.path}/{RENDERED_MANIFEST}")
            once_recorded = (
                receipts_book_from(raw_receipt.decode("utf-8", errors="replace")).once
                if raw_receipt is not None
                else set()
            )
        else:
            once_recorded = set()
        if f"src/{default_derived['source_path']}/py.typed" in once_recorded:
            facts.update(default_derived)
        else:
            facts.update(derived(facts))
        data[package.path] = facts
    return paths, pkg_exts, data


def outputs(
    root: Path,
    *,
    include_once: bool = True,
    packages: tuple[Package, ...] | None = None,
) -> tuple[Output, ...]:
    """The shipped files as the listed extensions render them for *root*."""
    from livery.workshop._packages import (
        discover_packages,
        discover_packages_cache,
        is_sparse_checkout,
        package_roots,
    )

    with contract_eval_cache(), discover_packages_cache():
        if packages is None:
            has_packages = any(
                (root / pkg_root).is_dir() for pkg_root in package_roots(root)
            ) or is_sparse_checkout(root)
            discovered: tuple[Package, ...] = (
                discover_packages(root) if has_packages else ()
            )
        else:
            discovered = packages
        contributes = contributing(root)
        fragments, order = shipped(root, contributes=contributes)
        pkg_map, member_exts, package_data = _packaged(root, order, packages=discovered)
        root_data = _data(root, packages=discovered)
        reqs = _requires_map(order)
        planned = plan(
            root,
            fragments,
            order,
            root_data,
            packages=pkg_map,
            member_extensions=member_exts,
            package_data=package_data,
            overrides=ownership_overrides(order),
            requires=reqs,
            include_once=include_once,
        )
        # Every output beside the composed ones: an output the list leaves
        # out is one the delivery withdraws.
        rest = _schema_outputs(root)
        taken = {output.path: output.owners[0] for output in (*planned, *rest)}
        computed = computed_outputs(
            root, order, taken, data=root_data, contributes=contributes, reqs=reqs
        )
        overridden = {output.path for output in computed}
        kept_planned = tuple(o for o in planned if o.path not in overridden)
        kept_rest = [o for o in rest if o.path not in overridden]
        return (*kept_planned, *computed, *kept_rest)


def _schema_outputs(root: Path) -> list[Output]:
    """Each contract's composed JSON Schema, this checkout's own.

    The schema follows what is installed and listed, so it is written
    for this checkout alone, as the agent's fragments are, and the
    committed ``.taplo.toml`` points the editor at it.
    """
    from livery.workshop._schema import schema_files

    return [
        Output(path, body, (f"{SELF}:{path}",), local=True)
        for path, body in schema_files(root).items()
    ]


def deliver(root: Path, *, local_only: bool = False) -> list[str]:
    """Write the shipped files into *root*; one line per file that changed.

    A pass that changed anything is followed by one more: a rendered
    fragment may read a file the same pass wrote (the verbs fragment
    reads `tasks.py`), and the second pass renders it from what is now
    on disk, so a sync leaves a tree the next sync finds settled.
    *local_only* writes only the local outputs git does not track
    ([livery.workshop._fragment_engine.apply_untracked][]): what a
    commit holds is judged by the drift check, never rewritten.
    """
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )

    if local_only:
        from livery.workshop._fragment_engine import apply_untracked

        with contract_eval_cache():
            lines = apply_untracked(root, outputs(root, include_once=False))
            if lines:
                lines += apply_untracked(root, outputs(root, include_once=False))
        return lines

    with contract_eval_cache():
        has_packages = any(
            (root / pkg_root).is_dir() for pkg_root in package_roots(root)
        ) or is_sparse_checkout(root)
        discovered = discover_packages(root) if has_packages else ()
        homes = [package.path for package in discovered]
        lines = apply(root, outputs(root, packages=discovered), packages=homes)
        if lines:
            lines += apply(root, outputs(root), packages=homes)
        if (root / "workshop.toml").is_file():
            from livery.workshop._license import sync_licenses_and_metadata

            lines += sync_licenses_and_metadata(root, discovered)
    return lines


def deliver_project_file(root: Path) -> list[str]:
    """Write the workspace's project file alone, as the installed set renders it now.

    The dev group the file renders names the distribution of each
    extension of the installed set, one no installed distribution
    declares yet among them, so a ``uv sync`` after this write locks
    and installs that distribution through the file's
    ``[tool.uv.sources]`` and indexes. No other file is written or
    withdrawn: a whole delivery while a listed extension is not
    installed would withdraw that extension's files. A file edited
    here is kept and named, as a delivery keeps it, and a workspace
    whose contract names no project renders no project file.

    Returns:
        The line for the file when it changed or was kept; empty when
        it already held the render or none renders.
    """
    fragments, order = shipped(root)
    for output in plan(
        root, fragments, order, _data(root), requires=_requires_map(order)
    ):
        if output.path == PROJECT_FILE:
            return write_root_file(root, output)
    return []


def shipped_drift(root: Path) -> list[str]:
    """One line per shipped file whose committed bytes are not its render."""
    from livery.workshop._fragment_engine import tracked_local
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )

    with contract_eval_cache():
        has_packages = any(
            (root / pkg_root).is_dir() for pkg_root in package_roots(root)
        ) or is_sparse_checkout(root)
        discovered = discover_packages(root) if has_packages else ()
        homes = [package.path for package in discovered]
        found = outputs(root, include_once=False, packages=discovered)
        lines = [line.strip() for line in drift(root, found, packages=homes)]
        return lines + [
            f"{path}: written for this checkout alone, and git tracks it;"
            f" `git rm --cached {path}` stops tracking it, and its directory's"
            " .gitignore keeps it out"
            for path in tracked_local(root, found)
        ]


def relocate(root: Path) -> list[str]:
    """Move what a composed JSON file has and its render lacks into its region.

    VS Code writes a setting changed through its UI into `settings.json`
    just before the closing brace, and a recommendation into the list,
    both outside the repository's region. A top-level key the render does
    not produce, or an item a list holds that the render's list does not,
    is the repository's: it moves into the file's first region, and the
    file is written as the render with that region. A key the render does
    produce, set here to another value, is an override of an extension's
    or a step's setting; it refuses, naming the key and both values,
    since which one should stand is a person's call.

    Returns:
        One line per key or item moved.

    Raises:
        Failed: for a key the render owns that is set to another value.
    """
    from livery.workshop._regions import regions_in

    lines: list[str] = []
    for output in outputs(root):
        target = root / output.path
        if not output.path.endswith(".json") or not target.is_file():
            continue
        rendered = output.body.decode()
        regions = regions_in(rendered)
        theirs = _jsonc(target.read_text(encoding="utf-8"))
        ours = _jsonc(rendered)
        if not regions or theirs is None or ours is None:
            continue
        added: list[str] = []
        clashes: list[str] = []
        for key, value in theirs.items():
            if key not in ours:
                body = json.dumps(value, indent=2).replace("\n", "\n  ")
                added.append(f"  {json.dumps(key)}: {body},")
                lines.append(f"  {output.path}: moved {key} into the region")
            elif isinstance(value, list) and isinstance(ours[key], list):
                for item in cast("list[object]", value):
                    if item not in ours[key]:
                        added.append(f"    {json.dumps(item)},")
                        lines.append(f"  {output.path}: moved {item} into the region")
            elif value != ours[key]:
                clashes.append(
                    f"{key}: the render sets {json.dumps(ours[key])}, the file"
                    f" {json.dumps(value)}"
                )
        if clashes:
            fail(
                f"{output.path}: a setting the render owns was changed here; keep"
                " the render's value, or change it where its extension takes"
                " configuration:\n  " + "\n  ".join(clashes)
            )
        if not added:
            continue
        text = rendered.split("\n")
        text[regions[0].last - 1 : regions[0].last - 1] = added
        target.write_text("\n".join(text), encoding="utf-8", newline="\n")
    return lines


def _jsonc(text: str) -> dict[str, Any] | None:
    """*text* read as JSON with whole-line comments and trailing commas, or None."""
    import re

    kept = "\n".join(
        line for line in text.split("\n") if not line.lstrip().startswith("//")
    )
    kept = re.sub(r",(\s*[}\]])", r"\1", kept)
    try:
        loaded = json.loads(kept)
    except ValueError:
        return None
    return cast("dict[str, Any]", loaded) if isinstance(loaded, dict) else None


def _package_outputs(member: Path, extensions: tuple[str, ...]) -> tuple[Output, ...]:
    """The per-package files a package holding *extensions* renders, under *member*."""
    from livery.workshop._steps import steps_by_name

    held = frozenset(extensions)
    fragments: list[Fragment] = []
    owners: list[str] = []
    step_enabled: dict[str, bool] = {}
    for name, record in sorted(steps_by_name().items()):
        for fragment in record.fragments:
            if fragment.extensions and held.intersection(fragment.extensions):
                owners.append(record.extension)
                step_enabled[name] = True
                fragments.append(
                    replace(
                        fragment,
                        owner=record.extension,
                        step=name,
                        target=fragment.file,
                        when=f"step_enabled[{name!r}]",
                    )
                )
    return plan(
        member,
        fragments,
        list(dict.fromkeys(owners)),
        {"step_enabled": step_enabled},
    )


def settle_package(member: Path, extensions: tuple[str, ...]) -> list[str]:
    """Compose the per-package files of a package holding *extensions*, at *member*.

    What a sync does for one package, without a workspace around it: the
    conformance kit and a birth's probe settle a package directory this
    way. *extensions* is the set the package holds, its list completed.
    """
    return apply(member, _package_outputs(member, extensions), write_local=False)


def judge_package(member: Path, extensions: tuple[str, ...]) -> list[str]:
    """The drift lines for the per-package files of a package holding *extensions*."""
    outputs = _package_outputs(member, extensions)
    return [line.strip() for line in drift(member, outputs)]


def computed_outputs(
    root: Path,
    order: list[str],
    taken: dict[str, str] | None = None,
    *,
    data: dict[str, Any] | None = None,
    contributes: dict[str, tuple[str, ...]] | None = None,
    reqs: dict[str, tuple[str, ...]] | None = None,
) -> list[Output]:
    """The files the listed extensions' code writes, in *order*.

    *order* is the delivery's
    ([livery.workshop._shipped_files.delivery_order][]), so an
    extension's files are written while the installed set holds it and
    withdrawn when no list holds it any more.
    Each ``[fragments."<target>"]`` table names a render the engine
    calls with *root*, and so does each ``[for.<target>.fragments]``
    table while its ``[for.<target>]`` table applies. For a file target
    the render answers the text, or nothing for no file; for a target
    ending in ``/`` it answers each file's path under the target, to its
    text or to the shipped file or directory the file links to. Every
    file is owned ``<extension>:<target>``, and a ``local`` table's files
    belong to this checkout alone.

    Raises:
        Failed: for a path two writers claim: another extension's
            render, or a file *taken* names by its owner.
    """
    from livery.workshop._fragment_engine import (
        _requires_transitive,  # pyright: ignore[reportPrivateUsage]
    )

    held = dict(taken or {})
    active_reqs = reqs if reqs is not None else _requires_map(order)
    outputs_by_path: dict[str, Output] = {}
    active_contributes = contributes if contributes is not None else contributing(root)
    cached_data = data
    for extension in order:
        found = (
            None
            if extension == SELF
            else (
                _installed_meta(extension)
                if declaration is _DECLARATION
                else declaration(extension)
            )
        )
        if found is None:
            continue
        renders = [*found.fragments]
        for target in active_contributes.get(extension, ()):
            renders += found.target_fragments.get(target, ())
        for fragment in renders:
            if fragment.render is None:
                continue
            if fragment.when:
                from livery.workshop._fragment_engine import (
                    _evaluate_when,  # pyright: ignore[reportPrivateUsage]
                )

                if cached_data is None:
                    cached_data = _data(root)
                if not _evaluate_when(
                    fragment.when, cached_data, f"{extension}:{fragment.target}"
                ):
                    continue
            from livery.workshop import _sdk_host

            owner = f"{extension}:{fragment.target}"
            answer = _sdk_host.invoke_fragment_render(extension, fragment, root)
            written: list[tuple[str, object]]
            if fragment.target.endswith("/"):
                files = dict(answer) if isinstance(answer, Mapping) else {}
                written = [(fragment.target + str(name), files[name]) for name in files]
            else:
                written = [(fragment.target, answer)] if answer else []
            for path, value in sorted(written, key=itemgetter(0)):
                if path in held:
                    prior_ext = held[path].partition(":")[0]
                    if not _requires_transitive(extension, prior_ext, active_reqs):
                        fail(
                            f"{path} has one writer, and {held[path]} and {owner}"
                            " both write it"
                        )
                held[path] = owner
                if isinstance(value, Path):
                    outputs_by_path[path] = Output(
                        path,
                        b"",
                        (owner,),
                        link=value,
                        local=fragment.local,
                        once=fragment.once,
                    )
                else:
                    rendered_text = str(value)
                    if (
                        not fragment.local
                        and not fragment.once
                        and "-- workshop: region " in rendered_text
                        and (root / path).is_file()
                    ):
                        from livery.workshop._fragment_engine import (
                            _splice,  # pyright: ignore[reportPrivateUsage]
                        )

                        rendered_text = _splice(
                            rendered_text,
                            (root / path).read_text(encoding="utf-8"),
                        )
                    body = rendered_text.encode("utf-8")
                    outputs_by_path[path] = Output(
                        path,
                        body,
                        (owner,),
                        local=fragment.local,
                        once=fragment.once,
                        executable=fragment.executable,
                    )
    return list(outputs_by_path.values())
