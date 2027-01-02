"""Workspace packages as value records, and the orders and closures over them."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

from livery.workshop_sdk._records import value_record
from livery.workshop_sdk._variables import PACKAGES_DIR

#: The workspace's own test directory, a unit of the gate like a
#: package's suite. It holds the root's set. Its tests reach any
#: package, so every run of a test step that judges them runs them, and
#: a change under it affects that unit alone.
WORKSPACE_TESTS = "tests"


@value_record
@dataclass(frozen=True)
class Edge:
    """One declared dependency edge of a package.

    Attributes:
        path: The dependency's identity: its directory path from the
            workspace root, as the tags spell it.
        kind: ``runtime``, ``build``, ``test``, or ``tool``. It
            decides one thing: a ``runtime`` or ``build`` edge must
            appear in the native manifest with a constraint carrying
            its floor, and the other two have no native home. Every
            edge counts everywhere else, whatever its kind: the
            acyclicity check, the dependents' closure the gate
            narrows by, the order the release wave publishes in, and
            the floor bump.
        floor: The released version the native manifest must require.
    """

    path: str
    kind: str
    floor: str


@value_record
@dataclass(frozen=True)
class TestRoute:
    """One per-test-file runner routing rule declared under ``[[ci.test-routes]]``.

    Attributes:
        paths: Package-relative POSIX glob patterns matching test files.
        runners: Logical runner names matching test files run on.
    """

    __test__ = False

    paths: tuple[str, ...]
    runners: tuple[str, ...]


@value_record
@dataclass(frozen=True)
class Package:
    """One package, as its contract declares it.

    Attributes:
        directory: The package directory.
        path: The identity path from the workspace root
            (``packages/forge``, or ``packages/extensions/widgets`` for a
            package in a group directory).
        name: The distribution name (``livery-forge``).
        depends: The declared edges, in contract order.
        step_options: The options the package sets on its steps, by
            the table that sets them: ``phases.<phase>`` (every step of
            the phase) and ``phases.<phase>.<step>`` (one step), each to
            its ``(option, value)`` pairs; the step registry validates
            them against what the steps they reach declare.
        categories: The package's own reassignments of its paths
            among the categories, ``[categories] vendored =
            ["docs/assets/vendor/**"]``: a fact about the package in
            the narrow shape a coverage floor has, on the category
            axis alone, winning over every extension's rule.
        publish: Whether the release train uploads the package's
            artifact to its registry. ``[release] publish = false``
            keeps an internal tool versioned, tagged and built by the
            train and never uploaded; the default is true.
        extensions: The extensions the package lists, in its contract's
            order: its canonical list, which the extensions it requires
            complete into its set.
        test_reads: Extra paths or globs declared under ``[tests] reads``
            that tests read outside the Python observer hook (package-relative,
            or workspace-root-relative when prefixed with ``//``).
        test_env: Declared environment variable names under ``[tests] env``
            opted into passing into per-item test subprocesses.
        test_selection: Per-item test selection mode declared under
            ``[tests] selection`` (``off``, ``shadow``, or ``on``; default
            ``shadow``).
        platform_neutral: Optional explicit ``[ci] platform-neutral``
            override from the package's contract; ``None`` defers to the
            package's extensions.
        runners: Optional explicit ``[ci] runners`` logical runner list
            from the package's contract; empty inherits root ``[ci] runners``.
        test_routes: Per-test-file runner routing overrides declared under
            ``[[ci.test-routes]]``; empty when absent.
        use_release: Whether the workspace's other packages use the
            package's released distribution, as they use any package
            from a registry, instead of its source here. The package is
            then no sibling to them: no edge of the graph leads to it,
            and only its own tests import its source.
    """

    directory: Path
    path: str
    name: str
    depends: tuple[Edge, ...]
    description: str = ""
    publish: bool = True
    categories: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Left out of the hash, so a package stays a set member and a key:
    # an option's value may be a list, a strs option's, or anything a
    # contract holds before the registry judges it.
    step_options: tuple[tuple[str, tuple[tuple[str, object], ...]], ...] = field(
        default=(), hash=False
    )
    extensions: tuple[str, ...] = ()
    test_reads: tuple[str, ...] = ()
    test_env: tuple[str, ...] = ()
    test_selection: str = "shadow"
    platform_neutral: bool | None = None
    runners: tuple[str, ...] = ()
    test_routes: tuple[TestRoute, ...] = ()
    use_release: bool = False
    contract_depends: tuple[Edge, ...] = ()

    @property
    def member(self) -> str:
        """The package's member address: ``forge``, ``extensions/widgets``, or path.

        Strips the leading ``packages/`` prefix for packages under the
        default ``packages`` root and keeps the full root-relative path
        for packages under any other root.
        """
        if self.path.startswith(f"{PACKAGES_DIR}/"):
            return self.path.removeprefix(f"{PACKAGES_DIR}/")
        return self.path

    @property
    def root(self) -> Path:
        """The root of the workspace the package is a member of.

        The package's directory with its path's parts taken off, read
        from the two fields alone, without touching the disk: the root
        is two directories above ``packages/forge``, three above
        ``packages/extensions/widgets``, and one above the workspace's
        own tests (`workspace_suite`). A package whose
        path is ``.`` is at the root, so its directory is the root.

        Raises:
            ValueError: when the directory does not end with the path,
                naming both.
        """
        parts = PurePosixPath(self.path).parts
        if not parts:
            return self.directory
        if self.directory.parts[-len(parts) :] != parts:
            raise ValueError(
                f"{self.directory} does not end with the package's path"
                f" {self.path}, so it names no workspace root: a package's"
                " directory is its path under the root"
            )
        return self.directory.parents[len(parts) - 1]


@value_record
@dataclass(frozen=True)
class ReferencedName:
    """One name a source references, and how the source makes the reference.

    A record of [livery.workshop_sdk.SourceReferences][]: an extension that
    answers the ``references`` query makes one for each name a source
    references, once for each way the source makes the reference.

    Attributes:
        name: The dotted name, as the source spells it.
        lazy: Whether only a function or a method body makes the
            reference, so importing the source does not.
        type_checking: Whether only a type checker makes it, so no run
            of the source does.
        optional: Whether the source handles the name being absent, so
            it runs without it.
    """

    name: str
    lazy: bool = False
    type_checking: bool = False
    optional: bool = False


@value_record
@dataclass(frozen=True)
class SourceReferences:
    """What one source references: one record of a package's ``references`` answer.

    An extension that reads a language's sources answers the
    ``references`` query with one record for each source file of the
    package, and the layering steps resolve each name to the member
    that owns it with [livery.workshop_sdk.neighbours][].

    Attributes:
        path: The source, relative to the workspace root, posix: a file
            inside the package the answer is about.
        module: The name other code references the source by; empty for
            a source nothing references by name, such as a test.
        references: Every name the source references, in source order,
            once for each way the source makes the reference.
        accounted: The names among them that the conventions of the
            source's language account for, so they need no dependency
            edge.
    """

    path: str
    module: str = ""
    references: tuple[ReferencedName, ...] = ()
    accounted: tuple[str, ...] = ()


@value_record
@dataclass(frozen=True)
class Neighbours:
    """Who owns each name the workspace's members reference each other by.

    [livery.workshop_sdk.neighbours][] makes it from the members; a rule
    over the sources asks it which member a referenced name belongs to.

    Attributes:
        owners: Each module root a member ships, to the member's path.
            Each member's extensions answer its roots
            (the ``module-roots`` query), so a reference resolves
            the same way whichever extension made it.
        by_path: Every member by its path.
    """

    owners: Mapping[str, str]
    by_path: Mapping[str, Package]

    def owner_of(self, reference: str) -> str:
        """The package path owning *reference*, longest prefix winning.

        Empty when no package owns it: a third-party name, or the
        standard library. Longest prefix, because three distributions
        share the ``livery.toolroom`` namespace and the shortest match
        would attribute two of them to the third.
        """
        prefix = reference
        while prefix:
            owner = self.owners.get(prefix)
            if owner is not None:
                return owner
            prefix = prefix.rpartition(".")[0]
        return ""


def own_source_env(
    env: Mapping[str, str], packages: Iterable[Package]
) -> dict[str, str]:
    """*env* in which python imports the source of *packages*, not their release.

    For each of *packages* the workspace uses from its release
    (``use-release = true``), its ``src`` directory goes first on
    ``PYTHONPATH``, before the environment's installed distributions.
    Whatever runs such a package's own tests or checks starts its process
    with this environment. Any other package is installed from its source,
    so it changes nothing.
    """
    sources = [str(pkg.directory / "src") for pkg in packages if pkg.use_release]
    if not sources:
        return dict(env)
    prior = [item for item in env.get("PYTHONPATH", "").split(os.pathsep) if item]
    return {**env, "PYTHONPATH": os.pathsep.join(dict.fromkeys((*sources, *prior)))}


def release_tag(tag: str) -> tuple[str, str] | None:
    """The package path and version a release *tag* names; None for another tag.

    A release tag is ``<package.path>/v<major>.<minor>.<patch>``, where
    ``<package.path>`` carries at least a root and package name:
    ``packages/extensions/widgets/v1.2.0`` names
    ``("packages/extensions/widgets", "1.2.0")`` and
    ``apps/billing/invoices/api/v1.2.3`` names
    ``("apps/billing/invoices/api", "1.2.3")``. Every reader of release
    tags parses them here, so a package at any depth under any
    configured root releases like any other.
    """
    match = _RELEASE_TAG.fullmatch(tag)
    return (match.group(1), match.group(2)) if match else None


_RELEASE_TAG = re.compile(r"([^/]+(?:/[^/]+)+)/v(\d+\.\d+\.\d+)")


def dependencies_closure(
    packages: tuple[Package, ...], seeds: set[str]
) -> tuple[Package, ...]:
    """*seeds* (package paths) plus everything they depend on, transitively.

    Follows all edge kinds on the first hop from *seeds*, and only
    ``runtime``, ``build``, and ``tool`` edges transitively beyond. Answers
    in discovery order; [livery.workshop_sdk.order_topologically][] puts each
    dependency before its dependents.
    """
    by_path = {package.path: package for package in packages}
    needed = set(seeds)
    frontier: list[tuple[str, bool]] = [(seed, True) for seed in seeds]
    while frontier:
        path, is_seed = frontier.pop()
        package = by_path.get(path)
        for edge in package.depends if package is not None else ():
            is_test = edge.kind == "test" or edge.kind.startswith("extra:")
            if is_test and not is_seed:
                continue
            if edge.path not in needed:
                needed.add(edge.path)
                frontier.append((edge.path, False))
    return tuple(package for package in packages if package.path in needed)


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
                if edge.kind in ("runtime", "build")
                and edge.path in chosen
                and edge.path not in placed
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


@value_record
@dataclass(frozen=True)
class ManifestIdentity:
    """Package identity facts read from a package's native manifest.

    Attributes:
        name: The distribution or crate name declared natively.
        description: The package's one-line description, or empty.
        publish: Whether the native manifest allows registry publishing
            (``False`` for private/unpublishable native flags).
    """

    name: str
    description: str = ""
    publish: bool = True


class HasRequires(Protocol):
    """What an extension's declaration says it requires."""

    @property
    def requires(self) -> tuple[str, ...]:
        """The extensions it requires."""
        ...


def nearest_extensions(
    names: Iterable[str], lookup: Callable[[str], HasRequires | None]
) -> tuple[str, ...]:
    """Of the extensions *names*, the ones no other of them requires: the nearest.

    The rule a query's ``nearest`` combine applies, for a combine function
    that decides between answers by what each answering extension requires,
    transitively. The nearest come in the order of *names*; two of them
    means neither requires the other. Answers whose requires close a cycle
    leave none nearest, and ``layering.graph`` names the cycle.

    Args:
        names: The extensions to choose among.
        lookup: How a name's declaration is found, as the combine function
            received it.
    """
    named = tuple(dict.fromkeys(names))
    required: set[str] = set()
    waiting = [need for name in named for need in _requires(name, lookup)]
    while waiting:
        need = waiting.pop()
        if need not in required:
            required.add(need)
            waiting.extend(_requires(need, lookup))
    return tuple(name for name in named if name not in required)


def _requires(
    name: str, lookup: Callable[[str], HasRequires | None]
) -> tuple[str, ...]:
    declared = lookup(name)
    return () if declared is None else declared.requires
