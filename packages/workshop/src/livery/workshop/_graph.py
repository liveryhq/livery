"""The affected engine: which packages a change can influence.

The workspace graph is the ``[[depends]]`` edges the contracts
declare. A changed file maps to the package whose directory holds it,
and the affected set is that package plus everything that depends on
it, transitively (the dependents' closure): a change can break its
consumers, never its dependencies. A change outside every package,
the root configuration, the templates, the workspace tests, affects
everything, because the root files configure every gate. A change
can reach further than its package's dependents: a listed extension
says how far through the ``reaches`` query, as python does for a
module pytest loads as a plugin into every suite it runs.

``fm graph.affected`` prints the verdict; the quality family's
the reflex and the CI legs scope work to it.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeAlias

from livery import git
from livery.footman import group
from livery.workshop._packages import Package, discover_packages, is_platform_neutral

if TYPE_CHECKING:
    from livery.git import StateStore
    from livery.workshop._influence import Inputs
    from livery.workshop._steps import StepRecord

graph = group("graph", help="The workspace dependency graph")


def dependents_closure(
    packages: tuple[Package, ...], seeds: set[str]
) -> tuple[Package, ...]:
    """*seeds* (package paths) plus everything depending on them.

    Follows the reversed ``[[depends]]`` edges to a fixed point, and
    answers in discovery order so output stays deterministic.
    """
    dependents: dict[str, set[str]] = {package.path: set() for package in packages}
    for package in packages:
        for edge in package.depends:
            dependents.setdefault(edge.path, set()).add(package.path)
    affected = set(seeds)
    frontier = list(seeds)
    while frontier:
        for consumer in dependents.get(frontier.pop(), ()):
            if consumer not in affected:
                affected.add(consumer)
                frontier.append(consumer)
    return tuple(package for package in packages if package.path in affected)


def dependencies_closure(
    packages: tuple[Package, ...], seeds: set[str]
) -> tuple[Package, ...]:
    """*seeds* (package paths) plus everything they depend on, transitively.

    Follows the ``[[depends]]`` edges to a fixed point, and answers in
    discovery order; [livery.workshop.order_topologically][]
    puts each dependency before its dependents.
    """
    by_path = {package.path: package for package in packages}
    needed = set(seeds)
    frontier = list(seeds)
    while frontier:
        package = by_path.get(frontier.pop())
        for edge in package.depends if package is not None else ():
            if edge.path not in needed:
                needed.add(edge.path)
                frontier.append(edge.path)
    return tuple(package for package in packages if package.path in needed)


#: The prose directory: nothing under it reaches a gate.
NOTES = "notes/"

#: The site's own files at the root: its configuration and its pages.
SITE_CONFIG = "zensical.toml"
SITE_DOCS = "docs/"

#: Files at the root that configure no package's steps: the licence,
#: the CI files and the code-owners file the forge reads, the editor's
#: and the agent's settings, git's own files, the entry script, the
#: release's member list, the site's theme and the render's receipt.
#: A workspace step that reads one still judges it.
NO_PACKAGE = (
    "LICENSE",
    ".github/**",
    ".gitea/**",
    ".gitlab/**",
    ".gitlab-ci.yml",
    "CODEOWNERS",
    "docs/CODEOWNERS",
    ".vscode/**",
    ".claude/**",
    ".agents/**",
    ".gitattributes",
    ".gitignore",
    "setup.sh",
    ".release-manifests/**",
    "overrides/**",
    ".taplo.toml",
    ".workshop/**",
    ".workshop-governance.toml",
    ".workshop-pins/**",
    ".workshop-rendered",
)


def reaches_no_package(path: str) -> bool:
    """Whether *path* is a root file no package's steps read.

    A change to one gates no package; the workspace steps that read it
    still judge it ([livery.workshop._steps.selected][]).
    """
    from livery.workshop._categories import matches

    return any(matches(pattern, path) for pattern in NO_PACKAGE)


def is_site(path: str) -> bool:
    """Whether *path* is the site's own: the root ``zensical.toml`` or ``docs/`` tree.

    Only the site build reads them, and it runs on every run, so
    they reach no format, lint, type, or test gate. A package's
    ``docs/`` directory is the package's, not the site's.
    """
    return path == SITE_CONFIG or path.startswith(SITE_DOCS)


def is_prose(path: str) -> bool:
    """Whether *path* is prose: under ``notes/``, or a markdown file anywhere.

    Prose reaches no format, lint, type, or test gate. The site build
    is where markdown is judged, and it runs on every run.
    """
    return path.startswith(NOTES) or path.endswith(".md")


#: Pull-request CI narrowing tier produced by `classify_pr_changes`.
PRTier: TypeAlias = Literal["no-check", "platform-neutral", "full"]


@dataclass(frozen=True)
class PRNarrowing:
    """How a pull request's changed files narrow CI jobs and runners.

    Attributes:
        tier: One of ``no-check``, ``platform-neutral``, or ``full``.
        skip_check: Whether the ``check`` matrix can be skipped entirely.
        skip_docs: Whether the ``docs`` build job can be skipped entirely.
        single_runner: Whether the ``check`` matrix narrows to the first runner alone.
        reason: Concise human-readable explanation of the tier decision.
    """

    tier: PRTier
    skip_check: bool
    skip_docs: bool
    single_runner: bool
    reason: str = ""
    skip_test: bool = False


def _active_gated_steps(root: Path) -> tuple[StepRecord, ...]:
    """Every active gated step for *root*, from mounted steps and declarations."""
    from livery.workshop._extensions import (
        enabled_steps,
        extension_names,
        installed_declaration,
        ships_declaration,
    )
    from livery.workshop._phases import declared_phases
    from livery.workshop._steps import (
        BASE_EXTENSION,
        option_addresses,
        root_step_options,
        steps_by_name,
    )

    has_contract = (root / "workshop.toml").is_file()
    listed = extension_names(root) if has_contract else ()
    scope = frozenset(listed)
    phases = declared_phases(scope if listed else None)
    enabled_in_root = enabled_steps(root) if has_contract else frozenset()
    root_tables = dict(root_step_options(root)) if has_contract else {}

    def _root_disabled(record: StepRecord) -> bool:
        disabled = False
        for address in option_addresses(record):
            for key, value in root_tables.get(address, ()):
                if key == "enabled" and isinstance(value, bool):
                    disabled = not value
        return disabled

    by_name: dict[str, StepRecord] = {}
    for record in steps_by_name().values():
        spec = phases.get(record.phase)
        if spec is None or not spec.gated or record.isolated is True:
            continue
        if (
            record.extension != BASE_EXTENSION
            and record.extension not in scope
            and ships_declaration(record.extension)
        ):
            continue
        if _root_disabled(record):
            continue
        by_name[record.name] = record

    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        records: list[StepRecord] = [
            rec for held in decl.phases.values() for rec in held
        ]
        for target, additions in decl.targets.items():
            if target in scope:
                records.extend(additions.steps)
        for record in records:
            if record.name in by_name or record.isolated is True:
                continue
            spec = phases.get(record.phase)
            if spec is None or not spec.gated:
                continue
            if not record.enabled and record.name not in enabled_in_root:
                continue
            if _root_disabled(record):
                continue
            by_name[record.name] = record
    return tuple(by_name.values())


def _docs_job_spec(root: Path) -> tuple[bool, Inputs | None, str]:
    """Return ``(exists, inputs, contributor_extension)`` for ``pull-request/docs``."""
    from livery.workshop._extensions import extension_names, installed_declaration
    from livery.workshop._triggers import contributed_jobs

    has_contract = (root / "workshop.toml").is_file()
    listed = extension_names(root) if has_contract else ()
    scope = frozenset(listed)
    for item in contributed_jobs("pull-request"):
        if item.job.name == "docs" and (not has_contract or item.extension in scope):
            return True, item.job.inputs, item.extension
    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        for item in decl.additions.jobs:
            if item.trigger == "pull-request" and item.job.name == "docs":
                return True, item.job.inputs, ext
        for target, additions in decl.targets.items():
            if target not in scope:
                continue
            for item in additions.jobs:
                if item.trigger == "pull-request" and item.job.name == "docs":
                    return True, item.job.inputs, ext
    return False, None, ""


def _provider_closure_touched(
    packages: tuple[Package, ...],
    provider_path: str,
    changed: tuple[str, ...],
) -> bool:
    """Whether any changed path lies under *provider_path* or its workspace deps."""
    if not provider_path:
        return False
    closure_pkgs = dependencies_closure(packages, {provider_path})
    prefixes = tuple(f"{pkg.path}/src/" for pkg in closure_pkgs)
    return any(path.startswith(prefixes) for path in changed)


def _docs_should_skip(
    root: Path,
    packages: tuple[Package, ...],
    changed: tuple[str, ...],
    *,
    resolve_before: Callable[[], str],
) -> bool:
    """Whether ``docs`` can be skipped from ``[ci.jobs.pull-request.docs.inputs]``."""
    from livery.workshop._extensions import (
        extension_names,
        extension_provider,
        installed_declaration,
    )
    from livery.workshop._influence import Changes, select

    exists, docs_inputs, contributor = _docs_job_spec(root)
    if not exists:
        return False
    if docs_inputs is None or docs_inputs.always:
        return False
    provider = extension_provider(contributor, packages) if contributor else ""
    before_val = resolve_before() if docs_inputs.widen is not None else ""
    changes = Changes(root, changed, before_val)
    try:
        if select(docs_inputs, changes, provider=provider, packages=packages).runs:
            return False
    except Exception:
        return False
    if _provider_closure_touched(packages, provider, changed):
        return False
    # Extensions contributing steps to the docs phase or docs.config query also
    # drive the site build when their own sources move.
    listed = extension_names(root) if (root / "workshop.toml").is_file() else ()
    scope = frozenset(listed)
    for ext in listed:
        decl = installed_declaration(ext, within=scope)
        if decl is None:
            continue
        contributes_docs = (
            "docs" in decl.phases
            or any(q.startswith("docs.") for q in decl.queries)
            or any(
                any(rec.phase == "docs" for rec in t_add.steps)
                or any(q.startswith("docs.") for q in decl.target_queries.get(t, ()))
                for t, t_add in decl.targets.items()
                if t in scope
            )
        )
        if contributes_docs:
            ext_provider = extension_provider(ext, packages)
            if _provider_closure_touched(packages, ext_provider, changed):
                return False
    return True


def _package_contributes_to_site(pkg: Package) -> bool:
    """Whether changes inside *pkg* can alter the published documentation site."""
    from livery.workshop._composition import extension_set
    from livery.workshop._extensions import installed_declaration
    from livery.workshop._packages import WORKSPACE_TESTS, runtime_manifest_version
    from livery.workshop._phases import phase_steps

    if pkg.path == WORKSPACE_TESTS:
        return True
    if runtime_manifest_version(pkg):
        return True
    exts = extension_set(pkg)
    return any(
        phase_steps(phase_name, exts, installed_declaration)
        for phase_name in ("test", "docs", "deploy")
    )


def merge_docs_should_skip(
    root: Path,
    packages: tuple[Package, ...],
    paths: Iterable[str],
    *,
    before: str | Callable[[], str] = "",
) -> bool:
    """Whether the ``docs`` build and site publish can skip on a ``main`` push.

    Stricter than pull-request ``docs`` narrowing: skips only when neither
    the site's declared inputs, site theme overrides, package contracts or
    changelogs, root configuration, nor any package contributing API/task
    docs, generators, or coverage reports moved. Fails open (returns
    ``False``) on empty paths or unexplained roots.
    """
    changed = tuple(paths)
    if not changed:
        return False
    if isinstance(before, str):
        before_str = before

        def resolve_before() -> str:
            return before_str
    else:
        resolve_before = functools.cache(before)
    if not _docs_should_skip(root, packages, changed, resolve_before=resolve_before):
        return False
    if any(
        path.startswith("overrides/")
        or path.endswith(("/workshop.toml", "/CHANGELOG.md"))
        for path in changed
    ):
        return False
    scope = affected_from_paths(root, packages, changed, before=resolve_before)
    if scope is None or scope.examples:
        return False
    return not any(_package_contributes_to_site(pkg) for pkg in scope.packages)


def _item_owner_package(
    root: Path, packages: tuple[Package, ...], item: str
) -> Package | None:
    """Owning package (or workspace test suite) for recorded test *item*."""
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite

    best: Package | None = None
    for pkg in packages:
        if item.startswith(pkg.path + "/") and (
            best is None or len(pkg.path) > len(best.path)
        ):
            best = pkg
    if best is not None:
        return best
    if item.startswith(WORKSPACE_TESTS + "/"):
        return workspace_suite(root)
    return None


def classify_pr_changes(
    root: Path,
    packages: tuple[Package, ...],
    paths: Iterable[str],
    *,
    before: str | Callable[[], str] = "",
    store: StateStore | None = None,
    fetch_reads: bool = False,
) -> PRNarrowing:
    """Derive PR CI narrowing directly from registered step inputs and item read-sets.

    1. ``skip_docs`` follows ``[ci.jobs.pull-request.docs.inputs]`` directly
       (skipping ``docs`` iff nothing the docs job or its providers read moved).
    2. Affected gated units come from `affected_from_paths`, every active
       workspace gated step's declared inputs, and base recorded test item
       read-sets (`livery.workshop._proved.affected_recorded_items`).
    3. ``no-check``: 0 affected gated units and 0 affected recorded items ->
       ``skip_check = True``.
    4. ``platform-neutral``: at least 1 affected unit/item and every affected
       unit is ``platform-independent = true`` (step) or ``platform-neutral =
       true`` (package) -> runs ``check`` on the first runner alone.
    5. ``full``: any unexplained root change, store read error, or
       non-platform-neutral unit/item -> runs the full configured matrix.
    """
    from livery.workshop import _proved
    from livery.workshop._extensions import extension_provider
    from livery.workshop._influence import Changes, select
    from livery.workshop._steps import BASE_EXTENSION, WORKSPACE
    from livery.workshop._triggers import all_check_legs

    changed = tuple(paths)
    if not changed:
        return PRNarrowing(
            "full",
            skip_check=False,
            skip_docs=False,
            single_runner=False,
            reason="no changed paths",
        )
    if isinstance(before, str):
        before_str = before

        def resolve_before() -> str:
            return before_str
    else:
        resolve_before = functools.cache(before)
    skip_docs = _docs_should_skip(
        root, packages, changed, resolve_before=resolve_before
    )

    scope = affected_from_paths(root, packages, changed, before=resolve_before)
    if scope is None:
        return PRNarrowing(
            "full",
            skip_check=False,
            skip_docs=skip_docs,
            single_runner=False,
            reason="root or unexplained change",
        )

    affected_units: list[tuple[str, bool, bool]] = []
    for package in scope.packages:
        affected_units.append((package.path, is_platform_neutral(package), True))
    for ex_path in scope.examples:
        ex_pkg = next((p for p in packages if p.path == ex_path), None)
        affected_units.append(
            (
                f"examples@{ex_path}",
                ex_pkg is not None and is_platform_neutral(ex_pkg),
                True,
            )
        )
    for raw_path in changed:
        norm_path = raw_path.strip().replace("\\", "/").lstrip("/")
        if norm_path in (
            "setup.sh",
            ".gitlab-ci.yml",
            ".github/workflows/ci.yml",
            ".gitea/workflows/ci.yml",
        ):
            affected_units.append((norm_path, False, True))
        elif norm_path == "workshop.toml" or norm_path.startswith(
            (".github/workflows/", ".gitea/workflows/")
        ):
            affected_units.append((norm_path, True, True))

    gated_steps = _active_gated_steps(root)
    steps_by_name = {record.name: record for record in gated_steps}
    plain_changes = Changes(root, changed, "")
    widen_changes: Changes | None = None

    for record in gated_steps:
        if record.scope != WORKSPACE or record.extensions:
            continue
        if record.inputs is None or record.inputs.always:
            affected_units.append(
                (
                    record.name,
                    record.platform_independent,
                    not record.platform_independent,
                )
            )
            continue
        provider = (
            extension_provider(record.extension, packages)
            if record.extension != BASE_EXTENSION
            else ""
        )
        if _provider_closure_touched(packages, provider, changed):
            affected_units.append(
                (
                    record.name,
                    record.platform_independent,
                    not record.platform_independent,
                )
            )
            continue
        if record.inputs.widen is not None:
            if widen_changes is None:
                widen_changes = Changes(root, changed, resolve_before())
            step_changes = widen_changes
        else:
            step_changes = plain_changes
        try:
            sel = select(
                record.inputs, step_changes, provider=provider, packages=packages
            )
        except Exception:
            return PRNarrowing(
                "full",
                skip_check=False,
                skip_docs=skip_docs,
                single_runner=False,
                reason=f"{record.name} input selection failed",
            )
        if sel.runs:
            affected_units.append(
                (
                    record.name,
                    record.platform_independent,
                    not record.platform_independent,
                )
            )

    # Whenever narrowing would skip checks or narrow to a single runner, also
    # verify no base recorded test item read any changed file (for example a
    # test reading docs/ethos.md). Fail open to full on any store read error.
    if not affected_units or all(neutral for _, neutral, _ in affected_units):
        has_contract = (root / "workshop.toml").is_file()
        legs = tuple(all_check_legs(root)) if has_contract else ()
        can_query_store = (
            store is not None
            or fetch_reads
            or (
                (root / ".git").exists()
                and git.call(root, "remote", "get-url", "origin").code == 0
            )
        )
        if can_query_store:
            try:
                before_ref = resolve_before()
            except git.GitError:
                before_ref = ""
            item_hits, item_why = _proved.affected_recorded_items(
                root,
                changed,
                before=before_ref,
                store=store,
                legs=legs,
                fetch_on_miss=fetch_reads,
            )
            if item_why:
                return PRNarrowing(
                    "full",
                    skip_check=False,
                    skip_docs=skip_docs,
                    single_runner=False,
                    reason=f"recorded item read-sets unavailable ({item_why})",
                )
            for step_name, items in item_hits.items():
                step_record = steps_by_name.get(step_name)
                step_neutral = (
                    step_record.platform_independent
                    if step_record is not None
                    else False
                )
                for item in items:
                    owner = _item_owner_package(root, packages, item)
                    neutral = step_neutral or (
                        owner is not None and is_platform_neutral(owner)
                    )
                    affected_units.append(
                        (f"{step_name}@{item}", neutral, not step_neutral)
                    )

    if not affected_units:
        return PRNarrowing(
            "no-check",
            skip_check=True,
            skip_docs=skip_docs,
            single_runner=False,
            reason=f"0 affected gated units ({len(changed)} path(s) changed)",
            skip_test=True,
        )
    skip_test = not any(needs_test for _, _, needs_test in affected_units)
    if all(neutral for _, neutral, _ in affected_units):
        labels = ", ".join(dict.fromkeys(label for label, _, _ in affected_units))
        return PRNarrowing(
            "platform-neutral",
            skip_check=False,
            skip_docs=skip_docs,
            single_runner=True,
            reason=f"platform-neutral unit(s) only: {labels}",
            skip_test=skip_test,
        )
    return PRNarrowing(
        "full",
        skip_check=False,
        skip_docs=skip_docs,
        single_runner=False,
        skip_test=skip_test,
    )


def affected_packages(root: Path, *, base: str = "main") -> tuple[Package, ...] | None:
    """The packages this branch's changes can influence, and the workspace's own tests.

    None means everything: a touched file outside every package (the
    root configuration, templates) configures every gate, so no
    narrowing is honest, and the file is named. Prose (`is_prose`)
    and the site's own files (`is_site`) affect no package wherever
    they live, so a diff confined to them affects nothing. A change
    under the workspace's own ``tests/`` affects that unit alone,
    which the answer then carries as a package of its own
    ([livery.workshop.workspace_suite][]): its tests
    reach every package, and every leg that runs a suite runs them
    anyway, so no package's suite has to run for it. An empty tuple
    means the branch changes nothing a gate reads.
    """
    scope = affected_by(
        root,
        git.changed_paths(root, base),
        # Asked only for a change outside every package, or one inside a
        # package the listed extensions are asked about.
        before=lambda: git.merge_base(root, base),
    )
    return None if scope is None else scope.packages


def affected_by(
    root: Path, paths: Iterable[str], *, before: str | Callable[[], str]
) -> Scope | None:
    """What *paths*, changed since *before*, reach among the workspace's packages.

    `affected_from_paths` over the packages discovered under *root*.
    ``None`` means everything.
    """
    packages = discover_packages(root)
    return affected_from_paths(root, packages, paths, before=before)


@dataclass(frozen=True)
class Scope:
    """What a change reaches: the packages, and the tests that stand for some.

    Attributes:
        packages: The packages to gate, in discovery order, the
            workspace's own tests unit last when its files changed.
        tests: Per package, the test files that stand for its suite;
            the walk names none until a better narrowing exists, so
            every package runs its suite whole.
        examples: The package paths whose changed files are examples
            and nothing else: their examples run and no suite. A
            package reached through its source runs both.
    """

    packages: tuple[Package, ...]
    tests: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    examples: tuple[str, ...] = ()


def docs_page(packages: tuple[Package, ...], path: str) -> Package | None:
    """The package whose authored docs page *path* is, or None for any other path."""
    if not path.endswith(".md") or "/_generated/" in path:
        return None
    for package in packages:
        if path.startswith(package.path + "/docs/"):
            return package
    return None


def affected_from_paths(
    root: Path,
    packages: tuple[Package, ...],
    paths: Iterable[str],
    *,
    before: str | Callable[[], str] = "",
) -> Scope | None:
    """What a change to *paths* reaches: the packages, and the tests that stand alone.

    The classification `affected_packages` applies to a branch's
    changes, for any set of paths: the reflex hands it the paths
    between a proved tree and the working tree. Each path is
    classified by its package's kind: a test file reaches its own
    package alone, since nothing imports a test, and that package
    runs its whole suite; source, test support, and configuration
    reach the package's dependents and run the suites. A change under
    the workspace's own tests runs that unit whole. A docs page
    reaches nothing: the site build reads it. An example file reaches
    its package's examples step
    and no suite, unless source of the package changed too. A file
    outside every package reaches everything, unless *before* (the
    commit or tree the paths were taken from) shows the change is
    about the packages added or removed, or, for ``uv.lock``, about
    the members whose resolution it moves
    ([livery.workshop._root_attribution][]): then it reaches those.
    A change inside a package reaches further when a listed extension
    says so: each answer to the ``reaches`` query is called with the
    change, and every member it names for a changed path runs with
    its dependents (`_reached`).
    *before* may be a function answering it, asked once, and only
    when a path outside every package or an answer to ``reaches``
    needs it.
    ``None`` means everything, an empty scope nothing a gate reads.
    """
    from livery.workshop._categories import EXAMPLE, TEST, category_of
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite

    paths = tuple(paths)
    if not isinstance(before, str):
        before = functools.cache(before)
    seeds: set[str] = set()
    # A package whose test files changed runs its whole suite; nothing
    # imports a test, so its dependents' suites do not run. The suite
    # is not narrowed to the changed files until a better narrowing
    # exists: the tests a change reaches are more than the ones it edits.
    suites: set[str] = set()
    examples: set[str] = set()
    tests_changed = False
    inside = False
    outside: list[str] = []
    for path in paths:
        if path.startswith(WORKSPACE_TESTS + "/"):
            tests_changed = True
            continue
        if docs_page(packages, path) is not None:
            continue
        for package in packages:
            if path.startswith(package.path + "/"):
                relative = path[len(package.path) + 1 :]
                category = category_of(package, relative).name
                if category in ("prose", "readme", "notes"):
                    break
                inside = True
                if category == EXAMPLE:
                    examples.add(package.path)
                elif category == TEST:
                    suites.add(package.path)
                else:
                    seeds.add(package.path)
                break
        else:
            if (
                is_prose(path)
                or (is_site(path) and not path.endswith(".py"))
                or reaches_no_package(path)
            ):
                continue
            outside.append(path)
    if outside:
        attributed = _attribute(root, packages, outside, before=before)
        if attributed is None:
            return None
        seeds |= attributed
    if inside:
        widened = _reached(root, packages, paths, before=before)
        if widened is None:
            return None
        seeds |= widened
    reached = {package.path for package in dependents_closure(packages, seeds)}
    alone = tuple(
        sorted(path for path in examples if path not in reached and path not in suites)
    )
    members = tuple(
        package
        for package in packages
        if package.path in reached or package.path in suites or package.path in alone
    )
    if not tests_changed:
        return Scope(members, {}, alone)
    unit = workspace_suite(root)
    if unit is None:
        print(f"  {WORKSPACE_TESTS}/: changed and gone; everything runs")
        return None
    return Scope((*members, unit), {}, alone)


def _attribute(
    root: Path,
    packages: tuple[Package, ...],
    paths: list[str],
    *,
    before: str | Callable[[], str],
) -> set[str] | None:
    """The packages the changes to *paths*, all outside every package, are about.

    None means everything, and the first path that forces it is
    named: without *before* there is nothing to compare with, and a
    change the package set does not explain configures every gate.
    """
    from livery.workshop._queries import WORKSPACE_LOCKS, WorkspaceLock, answer
    from livery.workshop._root_attribution import (
        LOCK,
        explained,
        lock_affected,
        package_delta,
        workshop_toml_affected,
    )

    point = before if isinstance(before, str) else before()
    if root is None or not point:
        print(f"  {paths[0]}: outside the packages; everything runs")
        return None
    ext_locks: dict[str, WorkspaceLock] = {}
    if (root / "workshop.toml").is_file():
        try:
            ext_locks = {h.lock_file: h for h in answer(root, WORKSPACE_LOCKS)}
        except Exception:
            ext_locks = {}
    delta = package_delta(root, point, packages)
    seeds = {package.path for package in delta.added}
    for path in paths:
        if delta.holds(path):
            continue  # a removed package's own files: nothing depends on it now
        try:
            old = git.file_at(root, point, path)
            target = root / path
            new = target.read_bytes().decode("utf-8") if target.is_file() else ""
        except UnicodeDecodeError:
            print(f"  {path}: non-UTF-8 file outside the packages; everything runs")
            return None
        if path == LOCK:
            moved = lock_affected(old, new, delta)
            if moved is None:
                print(
                    f"  {path}: a resolution beyond the members moved; everything runs"
                )
                return None
            seeds |= moved
            continue
        if path in ext_locks:
            moved = ext_locks[path].affected(root, old, new, delta)
            if moved is None:
                print(
                    f"  {path}: a resolution beyond the members moved; everything runs"
                )
                return None
            seeds |= moved
            continue
        if path == "workshop.toml" and not explained(old, new, delta):
            dest_moved = workshop_toml_affected(root, old, new, delta, packages)
            if dest_moved is not None:
                print(
                    f"  {path}: destination or listed extension change attributed"
                    f" to {', '.join(sorted(dest_moved)) or 'added/removed members'}"
                )
                seeds |= dest_moved
                continue
        if not explained(old, new, delta):
            print(f"  {path}: outside the packages; everything runs")
            return None
        print(f"  {path}: names only the packages added or removed")
    return seeds


def _reached(
    root: Path,
    packages: tuple[Package, ...],
    paths: tuple[str, ...],
    *,
    before: str | Callable[[], str],
) -> set[str] | None:
    """The members the listed extensions say the change to *paths* reaches.

    Each function the extensions answer the ``reaches`` query with
    ([livery.workshop._queries.REACHES][]) is called with the change,
    *before* resolved only when one answers. Each changed path an
    answer widens is printed with why, and with how many members it
    reaches. None means everything, and the line names the extension:
    an answer raised, or named a path outside the members.
    """
    from livery.workshop._influence import Changes
    from livery.workshop._queries import REACHES, answers

    try:
        answered = answers(root, REACHES)
    except Exception as error:
        print(f"  reaches: {error}; everything runs")
        return None
    if not answered:
        return set()
    point = before if isinstance(before, str) else before()
    changes = Changes(root, paths, point)
    members = {package.path for package in packages}
    seeds: set[str] = set()
    for name, functions in answered.items():
        try:
            widened = [
                (path, why, tuple(found))
                for function in functions
                for path, (why, found) in function(changes).items()
            ]
        except Exception as error:
            print(
                f"  {name} could not say what the change reaches ({error});"
                " everything runs"
            )
            return None
        for path, why, found in widened:
            unknown = sorted(set(found) - members)
            if unknown:
                print(
                    f"  {path}: {name} says it reaches {', '.join(unknown)},"
                    " outside the members; everything runs"
                )
                return None
            print(f"  {path}: {why}; it reaches {len(found)} package(s)")
            seeds.update(found)
    return seeds


@graph.task(name="affected", effect="query")
def graph_affected(base: str = "main") -> None:
    """Print the affected packages for this branch, one per line.

    Args:
        base: the branch the change will merge into
    """
    from livery.workshop._extensions import workspace_root

    root = workspace_root()
    if root is None:
        print("  no workspace: no workshop.toml above the working directory")
        return
    git.fetch(root)
    affected = affected_packages(root, base=base)
    if affected is None:
        print("  everything: a change outside the packages configures every gate")
        return
    if not affected:
        print("  nothing: the branch changes no files")
        return
    for package in affected:
        print(f"  {package.path} ({package.name})")


def order_topologically(packages: tuple[Package, ...]) -> tuple[Package, ...]:
    """*packages* in release order: every dependency before its dependents.

    Kahn's walk over the ``[[depends]]`` edges restricted to the given
    set; ties keep the input order so the result is deterministic. A
    cycle cannot arise, the layering lint refuses one long before a
    release asks.
    """
    chosen = {p.path for p in packages}
    remaining = list(packages)
    ordered: list[Package] = []
    placed: set[str] = set()
    while remaining:
        for index, package in enumerate(remaining):
            needs = {
                edge.path
                for edge in package.depends
                if edge.path in chosen and edge.path not in placed
            }
            if not needs:
                ordered.append(package)
                placed.add(package.path)
                del remaining[index]
                break
        else:  # pragma: no cover - guarded by the layering lint
            ordered.extend(remaining)
            break
    return tuple(ordered)
