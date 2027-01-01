"""Ask a typed question that extensions answer, combined by the query's declared rule.

A query is declared, by the base in the ``[queries]`` section of its
``contract.toml`` and by an extension under ``[queries.<name>]`` in its
``extension.toml``, in one grammar ([livery.workshop._queries.QuerySpec][]):
``combine``, how the answers make one, ``union``, ``nearest``, ``agreed``
or a function ``module:name``; ``level``, ``package`` for a question
about one package and ``workspace`` for one about the workspace;
``default``, the answer while no extension answers; and ``values``, the
only answers it takes. [livery.workshop._queries.declared_queries][] is
every declared query by name, the base's and then each installed
extension's; two extensions declaring one query refuse naming both.

An extension answers a query under ``[queries]`` in its declaration
file: ``<name> = "module:function"``, a function called with the
package or the workspace root, or a literal, ``[queries.<name>] value``.
It answers under ``[for.<target>.queries]`` the same way, and that
answer is asked only while the target is listed and the extension's
listing contributes to it, the rule
[livery.workshop.contributions_for][] reads a target's tables by.
[livery.workshop.answer][] asks a package's set, or the installed set,
in composition order, and combines the answers by the query's rule. A
handle, [livery.workshop.Query][], names a query and types its answer;
the base's handles are the constants here, and an extension names its
own with ``Query("docs.members")``.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generic, Protocol, TypeVar, cast

if TYPE_CHECKING:
    from livery.forge import PullRequest, Registry, Repository
    from livery.git import Keyed, Series
    from livery.workshop._balance import Proposal
    from livery.workshop._ci_context import RunContext
    from livery.workshop._composition import Lookup, RequiresLookup
    from livery.workshop._declaration import (
        Declaration,
        QueryAnswers,
        Reference,
    )
    from livery.workshop._footprint import PieceDigester
    from livery.workshop._graph import Delta, ManifestEdge, PartRule, SubTarget
    from livery.workshop._influence import Changes
    from livery.workshop._packages import Package, SourceReferences
    from livery.workshop._registries import RegistryTarget
    from livery.workshop._verdict import Verdict

T = TypeVar("T")
T_co = TypeVar("T_co", covariant=True)

#: The levels a query is asked at: about one package, or about the
#: workspace.
PACKAGE_LEVEL = "package"
WORKSPACE_LEVEL = "workspace"
LEVELS = (PACKAGE_LEVEL, WORKSPACE_LEVEL)

#: The rules a query may combine its answers by, beside a function.
UNION = "union"
NEAREST = "nearest"
AGREED = "agreed"

#: The extension that declares the base's queries.
BASE = "livery.workshop"

#: How answers, by extension, make one answer; the lookup reads the
#: declarations a rule needs, the requirements for ``nearest``.
Combine = Callable[[Mapping[str, Any], "Lookup"], Any]


class QueryError(RuntimeError):
    """A query asked or answered in a way its declaration cannot take.

    A name no extension declares, a question asked at the other level,
    an answer off the query's values, or answers its rule cannot
    combine; the message names the query and the extensions.
    """


@dataclass(frozen=True)
class Query(Generic[T_co]):
    """A handle naming a declared query, typed by its answer.

    The handle is covariant in its answer: one typed by a tuple serves
    a reader that takes any iterable.

    Attributes:
        name: The key an extension answers it under: ``public-modules``.
        owner: Optional extension name that declares this query when it does
            not match the query's dotted prefix, keeping lookup scoped.
    """

    name: str
    owner: str = ""


@dataclass(frozen=True)
class QuerySpec:
    """A query as its declarer declares it: one ``[queries.<name>]`` table.

    Attributes:
        name: The key an extension answers it under: ``public-modules``.
        combine: How the answers make one. ``union``: every item any
            answer holds, once each, in the order first met, each
            answer a list. ``nearest``: the answer of the one extension
            no other answering one requires. ``agreed``: the one value
            every answer that is not empty holds. Or a function, called
            with the answers by extension and the declarations' lookup,
            which raises [livery.workshop._queries.QueryError][] or
            ``ValueError`` naming the extensions when the answers break
            its rule.
        level: ``package`` for a question about one package, asked with
            the package and answered by its set in composition order;
            ``workspace`` for one about the workspace, asked with its
            root and answered by the installed set in composition order.
        default: The answer while no extension answers; None takes the
            rule's answer over no answers, an empty union, no nearest,
            no agreement, a function's answer over nothing.
        values: The only answers the query takes; None takes any.
        extension: The extension that declares it; the base for its own.
    """

    name: str
    combine: str | Reference = UNION
    level: str = PACKAGE_LEVEL
    default: object = None
    values: tuple[object, ...] | None = None
    extension: str = BASE


def _union(answers: Mapping[str, Any], lookup: RequiresLookup) -> tuple[Any, ...]:
    """Every item any answer holds, once each, in the order first met."""
    del lookup
    found: dict[Any, None] = {}
    for name, value in answers.items():
        if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
            raise QueryError(
                f"{name} answers {value!r}, and a union combines lists; answer a list"
            )
        found.update(dict.fromkeys(value))
    return tuple(found)


def _agreed(answers: Mapping[str, Any], lookup: RequiresLookup) -> Any:
    """The one value every answer that is not empty holds; empty when none does."""
    del lookup
    named = {name: value for name, value in answers.items() if value}
    if len({repr(value) for value in named.values()}) > 1:
        listed = ", ".join(f"{name} {value!r}" for name, value in named.items())
        raise QueryError(f"the answers differ, and they must agree: {listed}")
    return next(iter(named.values()), "")


def _nearest(answers: Mapping[str, Any], lookup: RequiresLookup) -> Any:
    """The answer of the one extension no other answering one requires.

    Its answer is the nearest: it builds on the others. None when no
    extension answers with a value.
    """
    from livery.workshop._composition import nearest_extensions

    named = {name: value for name, value in answers.items() if value is not None}
    nearest = nearest_extensions(named, lookup)
    if len(nearest) > 1:
        raise QueryError(
            f"{' and '.join(nearest)} both answer, and neither requires the other;"
            " one of them answers, or one requires the other"
        )
    return named[nearest[0]] if nearest else None


def merged(answers: Mapping[str, Any], lookup: Lookup) -> Mapping[str, str]:
    """Every name any answer holds, to its one value; a name valued twice refuses.

    The rule of the ``requirements``, ``test-requirements`` and
    ``job-built-members`` queries, which the base's contract file names.
    """
    del lookup
    found: dict[str, str] = {}
    by: dict[str, str] = {}
    for name, value in answers.items():
        for key, held in cast("Mapping[str, str]", value).items():
            if key in found and found[key] != held:
                raise QueryError(
                    f"{by[key]} answers {key} {found[key]!r} and {name} answers"
                    f" {held!r}; the answers name each entry once, or alike"
                )
            found[key] = held
            by.setdefault(key, name)
    return found


def owned(answers: Mapping[str, Any], lookup: Lookup) -> tuple[str, ...]:
    """Every item any answer holds; an item two extensions answer refuses.

    The ``executables`` query's rule, which the base's contract file
    names.
    """
    del lookup
    owners: dict[str, str] = {}
    for name, value in answers.items():
        for item in cast("Iterable[str]", value):
            if item in owners and owners[item] != name:
                raise QueryError(
                    f"{owners[item]} and {name} both answer {item}; one extension"
                    " of a package answers each"
                )
            owners[item] = name
    return tuple(owners)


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


#: Predicate deciding whether a directory under ``[workspace] package-roots``
#: holds a non-virtual package of an extension.
PackageDetector = Callable[[Path], bool]


def by_extension(answers: Mapping[str, Any], lookup: Lookup) -> Mapping[str, Any]:
    """Retain every non-``None`` answer keyed by answering extension name."""
    del lookup
    return {name: value for name, value in answers.items() if value is not None}


def _decl_for_targets(decl: object) -> frozenset[str]:
    """Return target extension names declared via ``[for.<target>]`` on *decl*."""
    if decl is None:
        return frozenset()
    targets = getattr(decl, "for_targets", None)
    if targets is not None:
        return frozenset(cast("Iterable[str]", targets))
    tables = getattr(decl, "target_tables", None)
    if isinstance(tables, Mapping):
        return frozenset(str(k) for k in tables)
    return frozenset()


def combine_identity(
    answers: Mapping[str, Any], lookup: Lookup
) -> ManifestIdentity | None:
    """Combine native manifest identities across a package's active extensions.

    When one extension is nearest by ``requires``, its answer wins. When
    multiple peers are nearest, they are reconciled only when every pair
    declares a ``[for.<other>]`` compatibility table, all non-empty names
    agree, and at most one peer declares ``publish = True``.
    """
    from livery.workshop._composition import nearest_extensions

    named = {
        name: cast("ManifestIdentity", value)
        for name, value in answers.items()
        if value is not None
    }
    if not named:
        return None
    nearest = nearest_extensions(named, lookup)
    if not nearest:
        return None
    if len(nearest) == 1:
        return named[nearest[0]]

    def _declares_for(left: str, right: str) -> bool:
        return right in _decl_for_targets(lookup(left)) or left in _decl_for_targets(
            lookup(right)
        )

    for idx, left in enumerate(nearest):
        for right in nearest[idx + 1 :]:
            if not _declares_for(left, right):
                raise QueryError(
                    f"{' and '.join(nearest)} both answer, and neither requires"
                    " the other; one of them answers, or one requires the other"
                )
    names = {named[name].name for name in nearest if named[name].name}
    if len(names) > 1:
        listed = ", ".join(f"{name} {named[name].name!r}" for name in nearest)
        raise QueryError(f"native manifests disagree on package name: {listed}")
    publishers = [name for name in nearest if named[name].publish]
    if len(publishers) > 1:
        raise QueryError(
            f"{' and '.join(publishers)} both publish distributions; set native"
            " publish = false on all but one"
        )
    chosen_name = next((named[name].name for name in nearest if named[name].name), "")
    pub_desc = next(
        (named[name].description for name in publishers if named[name].description), ""
    )
    chosen_desc = pub_desc or next(
        (named[name].description for name in nearest if named[name].description), ""
    )
    return ManifestIdentity(
        name=chosen_name,
        description=chosen_desc,
        publish=bool(publishers),
    )


#: Each rule by its name in a declaration.
RULES: Mapping[str, Callable[[Mapping[str, Any], RequiresLookup], Any]] = {
    UNION: _union,
    NEAREST: _nearest,
    AGREED: _agreed,
}


class RequirementWriter(Protocol):
    """Write a package's requirement on a sibling into one ecosystem's manifest.

    An extension answers the ``requirement-writers`` query with its
    writers, and the ``test-requirement-writers`` query with the writers
    of a requirement the package's tests alone have. Every writer of a
    package's set is called for each requirement. A writer takes a
    sibling of its own ecosystem alone: for any other sibling it writes
    nothing and returns None, so the requirement lands in the manifest
    of the sibling's ecosystem. A requirement no writer of the set
    takes refuses, naming the sibling's set.
    """

    def __call__(
        self, package: Package, dependency: Package, floor: str
    ) -> list[str] | None:
        """Write *dependency* at *floor* into *package*'s manifest.

        Args:
            package: The package whose manifest gains the requirement.
            dependency: The sibling it requires.
            floor: The lowest version of *dependency* the requirement
                takes.

        Returns:
            The files changed, relative to the package; empty when the
            manifest names *dependency* already. None for a sibling
            outside the writer's ecosystem, which it leaves alone.
        """
        ...


class Folder(Protocol):
    """Fold one file a check leg's shards each left into the platform leg's one file.

    An extension answers the ``ci.fold`` query with one folder per file
    its leg entry leaves in the leg's spool, by the file's name. The
    gate job calls it with the shards' files, in shard order, each as
    the per-run ref holds it, and puts what it returns on the platform
    leg's ref under the same name, where the judges read it as one
    leg's file.
    """

    def __call__(self, shards: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
        """The one file of the platform leg, from *shards*' files.

        Args:
            shards: The file as each shard left it, in shard order.

        Returns:
            The folded file.

        Raises:
            ValueError: When the shards' files cannot be one leg's,
                naming what differs; the fold is red with it.
        """
        ...


class FoldPartialHandler(Protocol):
    """Persist branch-scoped proved-parts for platforms that folded cleanly.

    Invoked by ``ci.fold`` only when at least one other platform failed to
    fold (so downstream gate judges will not run), keeping extension
    proved-parts in lockstep with the proved rows flushed for passing
    platforms.
    """

    def __call__(
        self,
        root: Path,
        run: RunContext,
        platforms: tuple[str, ...],
    ) -> None:
        """Persist proved-parts for *platforms* that completed on *run*."""
        ...


class LegExtraItems(Protocol):
    """Report extra test items a leg entry will run beyond gate selection.

    Used by ``fm ci.legs`` when sizing shards so a leg with substantial
    uncached measurement work does not shrink to a single shard.
    """

    def __call__(
        self,
        root: Path,
        *,
        leg: str,
        suites: tuple[Package, ...],
        selected: frozenset[str],
        skipped_fingerprints: Mapping[str, str],
        scope: str,
        scope_packages: tuple[str, ...],
        run: RunContext | None,
        extra_bases: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Return root-relative extra test items that will run on *leg*."""
        ...


class ProvedPartsValidRows(Protocol):
    """Report valid current proved-parts row file names for a platform leg.

    Used when promoting branch ``proved-parts`` onto ``main`` so deleted or
    retired unit rows are demoted to kept rows instead of lingering on
    ``main`` when ``check`` is skipped. Returning ``None`` leaves current
    rows unpruned.
    """

    def __call__(self, root: Path, *, leg: str) -> frozenset[str] | None:
        """Return valid current row file names on *leg*, or ``None``."""
        ...


class ArmHandler(Protocol):
    """Handle arming a pull request for merge in place of ``repo.pr.arm``.

    An extension (such as ``queue``) answers ``submit.arm`` with a handler
    callable. When present, ``fm submit --armed`` and ``fm submit.arm``
    invoke it instead of calling ``repo.pr.arm``.
    """

    def __call__(
        self,
        repo: Repository,
        root: Path,
        number: int,
        *,
        title: str,
        message: str,
        urgent: bool = False,
    ) -> None:
        """Arm pull request *number* for merge.

        Args:
            repo: Forge repository handle.
            root: Workspace root directory.
            number: Pull request number to arm.
            title: Squash merge title.
            message: Squash merge message body.
            urgent: True to request urgent priority ahead of normal FIFO.
        """
        ...


class VerdictContributor(Protocol):
    """Classify a pull request into an extension-defined ``Verdict``, or None.

    Extensions answer ``status.verdict`` with classifiers invoked by
    ``fm status`` and ``follow_pull_request`` (for example ``queue`` reporting
    ``queued (#2)``). Return None to defer to the next classifier or core.
    """

    def __call__(self, repo: Repository, root: Path, pr: PullRequest) -> Verdict | None:
        """Return a `Verdict` for *pr*, or None when this extension does not claim it.

        Args:
            repo: Forge repository handle.
            root: Workspace root directory.
            pr: Open pull request being classified.
        """
        ...


class BalanceProposer(Protocol):
    """Propose CI tuning changes for ``fm ci.balance``.

    Extensions answer ``ci.balance.proposals`` with callables returning zero
    or more ``Proposal`` records from *root* and the newest-first
    metrics *rows*.
    """

    def __call__(
        self, root: Path, rows: Sequence[Mapping[str, Any]]
    ) -> Sequence[Proposal]:
        """Return tuning proposals for *root* given metrics *rows*.

        Args:
            root: Workspace root directory.
            rows: Metrics series rows, newest first.
        """
        ...


@dataclass(frozen=True)
class ChangeRequest:
    """A proposed automated change to send to the repository.

    Attributes:
        branch: Suggested topic branch name (e.g. ``"chore/balance-20261207"``).
        type: Conventional commit type (e.g. ``"chore"``).
        subject: Imperative subject without the ``type(scope): `` prefix.
        scope: Optional conventional scope (e.g. ``"ci"``).
        body: Optional commit or pull request body text.
        apply: Optional callable receiving the workspace root that mutates
            files in place before committing.
        armed: Whether auto-merge is requested when the active workflow
            supports arming.
        armed_reason: Human-readable reason for *armed* (or why unarmed).
        urgent: Whether urgent queue priority is requested when arming.
        allow_empty: Allow an empty commit (for example a birth setup check).
        push_target: Optional git push remote name override.
        push_env: Optional subprocess environment carrying git auth config
            (for example from ``livery.git.auth_env``).
        local_check: Whether the workflow runs the local gate before sending.
        repo: Optional already-connected forge repository handle.
    """

    branch: str
    type: str
    subject: str
    scope: str = ""
    body: str = ""
    apply: Callable[[Path], None] | None = None
    armed: bool = False
    armed_reason: str = ""
    urgent: bool = False
    allow_empty: bool = False
    push_target: str = ""
    push_env: Mapping[str, str] | None = None
    local_check: bool = True
    repo: Repository | None = None


@dataclass(frozen=True)
class ChangeResult:
    """Outcome of sending a change through ``change.send``.

    Attributes:
        kind: How the change was sent: ``"pull-request"``, ``"push"``, or
            ``"noop"``.
        reference: Human-readable reference (e.g. ``"PR #42"`` or commit SHA).
        armed: Whether auto-merge was armed.
        pr_number: Pull request number when *kind* is ``"pull-request"``,
            otherwise ``0``.
    """

    kind: str
    reference: str
    armed: bool = False
    pr_number: int = 0


class ChangeSender(Protocol):
    """Send an automated workspace change according to the active workflow.

    Extensions answer ``change.send`` with a sender callable. The default
    ``workflow`` extension sends a change by branching, committing, and
    opening a pull request; a direct-push workflow commits and pushes to the
    default branch directly.
    """

    def __call__(self, root: Path, request: ChangeRequest) -> ChangeResult:
        """Send *request* from workspace *root* and return its `ChangeResult`.

        Args:
            root: Workspace root directory.
            request: Change specification to apply, commit, and deliver.
        """
        ...


class SyncBranchHook(Protocol):
    """Inspect a non-default branch before ``fm sync`` fast-forwards or rebases it.

    Extensions answer ``sync.branch`` with hooks that return ``True`` when
    they handled *branch* (for example stepping off a branch whose pull
    request merged, or leaving a reserved ``workflow/`` branch untouched).
    """

    def __call__(self, root: Path, branch: str) -> bool:
        """Handle *branch* in *root*, returning True to skip default branch sync.

        Args:
            root: Workspace root directory.
            branch: Currently checked-out branch name.
        """
        ...


def _noop_lock_update(root: Path, names: tuple[str, ...]) -> tuple[str, ...]:
    del root, names
    return ()


@dataclass(frozen=True)
class WorkspaceLock:
    """An ecosystem workspace lockfile managed alongside ``uv.lock``.

    Attributes:
        lock_file: Workspace-root-relative lockfile name.
        manifest_name: Basename of root/member manifests driving this lockfile.
        write: Callable ``(root, *, upgrade=False, check=False, offline=False) -> None``
            writing, upgrading, or checking the lockfile.
        stale: Callable ``(root) -> Sequence[str]`` reporting freshness problems
            under ``--locked`` and ``fm submit``.
        affected: Callable ``(root, before, now, delta) -> set[str] | None``
            attributing a lockfile diff to affected member paths (or ``None``
            when the whole workspace must run).
        update: Callable ``(root, names) -> Sequence[str]`` running ecosystem
            dependency upgrades for ``fm workflow.update``.
        cone_dirs: Optional root-relative directories to keep materialised in
            ``fm sparse`` cones when tracked in ``HEAD`` or present on disk.
        project_sparse: Optional callable ``(root, materialized_packages) -> None``
            projecting a cone-scoped workspace under ``.workshop/sparse/``.
    """

    lock_file: str
    manifest_name: str
    write: Callable[..., None]
    stale: Callable[[Path], Sequence[str]]
    affected: Callable[[Path, str, str, Delta], set[str] | None]
    update: Callable[[Path, tuple[str, ...]], Sequence[str]] = field(
        default=_noop_lock_update
    )
    cone_dirs: tuple[str, ...] = ()
    project_sparse: Callable[[Path, tuple[Package, ...]], None] | None = None


class IsolatedPublisher(Protocol):
    """Tier-1 isolated release publisher contributed by an ecosystem extension."""

    @property
    def ecosystem(self) -> str:
        """Registry kind name resolved for packages released by this ecosystem."""
        ...

    def is_publishable(self, package: Package) -> bool:
        """Whether *package* uploads distributions to an ecosystem registry."""
        ...

    def registry_for(
        self, root: Path, package: Package, targets: tuple[RegistryTarget, ...]
    ) -> Registry:
        """Build a `Registry` probe across *targets* for *package*."""
        ...

    def validate_wave(
        self,
        root: Path,
        packages: tuple[Package, ...],
        targets: tuple[RegistryTarget, ...],
        manifest: Mapping[str, str],
    ) -> None:
        """Validate pre-wave preconditions across *packages* before any upload."""
        ...

    def upload(
        self,
        package: Package,
        root: Path,
        *,
        version: str,
        target: RegistryTarget,
    ) -> bool:
        """Upload *package* at *version* to HTTP *target*; False if already served."""
        ...


#: The modules that declare the package's public API, by import path:
#: what a type-completeness step verifies.
PUBLIC_MODULES: Query[tuple[str, ...]] = Query("public-modules")

#: Where the package's build writes its compilation database, which a
#: tool such as clang-tidy reads.
COMPILE_COMMANDS: Query[Path | None] = Query("compile-commands")

#: The names other packages reference this one's code by.
MODULE_ROOTS: Query[tuple[str, ...]] = Query("module-roots")

#: What each of the package's sources references, one record per
#: source, which the layering phase's rules over references read.
REFERENCES: Query[tuple[SourceReferences, ...]] = Query("references")

#: The version the package's own manifests declare.
CURRENT_VERSION: Query[str] = Query("current-version")

#: Every file the ``stamp`` phase may write a version into, so a caller
#: can keep and restore them.
VERSION_FILES: Query[tuple[Path, ...]] = Query("version-files")

#: What the package's native manifests require, each distribution's name
#: to its constraint.
REQUIREMENTS: Query[Mapping[str, str]] = Query("requirements")

#: The writers of a requirement on a sibling into the package's native
#: manifests, each for a sibling of its own ecosystem; every one is called.
REQUIREMENT_WRITERS: Query[tuple[RequirementWriter, ...]] = Query("requirement-writers")

#: What the package's native manifests require for its tests alone, each
#: distribution's name to its constraint. A package whose set answers it
#: has a home for its test edges.
TEST_REQUIREMENTS: Query[Mapping[str, str]] = Query("test-requirements")

#: The writers of a test requirement on a sibling into the package's
#: native manifests, each for a sibling of its own ecosystem; every one is
#: called.
TEST_REQUIREMENT_WRITERS: Query[tuple[RequirementWriter, ...]] = Query(
    "test-requirement-writers"
)

#: The distributions the package releases, each as its ecosystem and its
#: name.
DISTRIBUTIONS: Query[tuple[tuple[str, str], ...]] = Query("distributions")

#: The registry the package releases to, as a probe of the versions it
#: serves, which the release train polls until an upload is served; an
#: empty answer when no extension of the package's set releases it.
REGISTRY: Query[Registry | None] = Query("registry")

#: The executables ``fm run`` may start, by name.
EXECUTABLES: Query[tuple[str, ...]] = Query("executables")

#: What the host must provide for the package and no store installs,
#: such as a C compiler, each by the name it resolves by on ``PATH``.
HOST_TOOLS: Query[tuple[str, ...]] = Query("host-tools")

#: The marketplace ids of the editor extensions the listed extensions
#: recommend, which the rendered ``.vscode/extensions.json`` lists.
EDITOR_EXTENSIONS: Query[tuple[str, ...]] = Query("editor-extensions")

#: The state store's series the listed extensions keep beside the
#: base's own, which the janitor bounds and ``fm store.ls`` lists.
STORE_SERIES: Query[tuple[Series | Keyed, ...]] = Query("store.series")

#: The members a job of the release trigger builds before the wave, each
#: member's path (``packages/<member>``) to the job's name: the wave
#: publishes what the run collected for them, and the entry installs
#: those of them uv installs after the tools.
JOB_BUILT_MEMBERS: Query[Mapping[str, str]] = Query("job-built-members")

#: The inputs the listed extensions add to the checkout step of the
#: rendered GitHub and Gitea workflows, each name to its value.
CHECKOUT_INPUTS: Query[Mapping[str, str]] = Query("checkout-inputs")

#: How the gate job folds a file a check leg's shards each left into the
#: platform leg's one file, by the file's name: one folder per file the
#: listed extensions' leg entries leave. A file two extensions fold
#: refuses; a file nobody folds is red by name in the fold.
FOLDERS: Query[Mapping[str, Folder]] = Query("ci.fold")

#: Post-fold hooks run on partial failures (when at least one platform failed
#: to fold while other platforms folded cleanly), keyed by extension name.
FOLD_PARTIAL: Query[Mapping[str, FoldPartialHandler]] = Query("ci.fold.partial")

#: What test items each package holds for a shardable test step, by step
#: name: each callable takes a [livery.workshop.Package][] and returns
#: sorted root-relative test item paths. Used by ``fm ci.legs`` to size
#: shards to the selected items without naming any test runner in the base.
TEST_ITEMS: Query[Mapping[str, Callable[[Package], tuple[str, ...]]]] = Query(
    "ci.test-items"
)

#: Extra test items a leg entry will run beyond gate selection, keyed by each
#: answering extension's proved-parts namespace. Used by ``fm ci.legs`` to
#: prefetch proved-parts and size shards accurately.
LEG_EXTRA_ITEMS: Query[Mapping[str, LegExtraItems]] = Query("ci.leg.extra-items")

#: Valid current proved-parts row file names for a platform leg at HEAD, keyed
#: by each answering extension's proved-parts namespace. Used when promoting
#: branch ``proved-parts`` onto ``main`` to prune deleted or retired units.
PROVED_PARTS_VALID_ROWS: Query[Mapping[str, ProvedPartsValidRows]] = Query(
    "ci.proved-parts.valid-rows"
)

#: What one answer to `REACHES` says of a change: each changed path it
#: widens, to why it widens and the paths of the members it reaches.
Reached = Mapping[str, tuple[str, tuple[str, ...]]]

#: What a change reaches beyond its own packages and their dependents:
#: the functions the listed extensions answer with, each called with the
#: run's [livery.workshop.Changes][]. The affected engine
#: ([livery.workshop._graph.affected_from_paths][]) runs every member
#: they name, with its dependents.
REACHES: Query[tuple[Callable[[Changes], Reached], ...]] = Query("reaches")

#: Post-sync hooks run after tool materialisation or lock writes (e.g.
#: Python `.pyi` stub refresh).
TOOLROOM_POST_SYNC: Query[tuple[Callable[..., list[str]], ...]] = Query(
    "toolroom.post-sync"
)

#: Verification hooks run during `fm env.check` for extension-owned tool
#: artifacts (returning ``(ok_lines, problem_lines)``).
TOOLROOM_CHECK: Query[tuple[Callable[[Path], tuple[list[str], list[str]]], ...]] = (
    Query("toolroom.check")
)

#: Fast local currency hooks run during checkout reconciliation for
#: extension-owned tool artifacts.
TOOLROOM_CURRENT: Query[tuple[Callable[[Path], str], ...]] = Query("toolroom.current")

#: Arming handler replacing ``repo.pr.arm`` when ``fm submit --armed`` or
#: ``fm submit.arm`` arms a pull request for merge.
SUBMIT_ARM: Query[ArmHandler | None] = Query("submit.arm")

#: Pull request state classifiers extensions contribute to ``fm status`` and
#: ``follow_pull_request``.
STATUS_VERDICT: Query[tuple[VerdictContributor, ...]] = Query("status.verdict")

#: Tuning proposals extensions contribute to ``fm ci.balance`` beside the
#: builtin shard balancer.
BALANCE_PROPOSALS: Query[tuple[BalanceProposer, ...]] = Query("ci.balance.proposals")

#: Automated change delivery seam answered by the active workflow extension.
CHANGE_SEND: Query[ChangeSender | None] = Query("change.send")

#: Non-default branch hooks run before ``fm sync`` fast-forwards or rebases.
SYNC_BRANCH_HOOK: Query[tuple[SyncBranchHook, ...]] = Query("sync.branch")

#: Ecosystem workspace lockfile handlers managed alongside ``uv.lock``.
WORKSPACE_LOCKS: Query[tuple[WorkspaceLock, ...]] = Query("workspace.locks")

#: Tier-1 isolated release publisher contributed by an ecosystem extension.
ISOLATED_PUBLISH: Query[IsolatedPublisher | None] = Query("publish.isolated")

#: Sibling dependency edges extracted from a package's native manifests.
GRAPH_MANIFEST_EDGES: Query[tuple[ManifestEdge, ...]] = Query("graph.manifest-edges")

#: Precedence-ordered part ownership rules contributed by extensions.
GRAPH_PART_RULES: Query[tuple[PartRule, ...]] = Query("graph.part-rules")

#: Extension-projected sub-targets inside a package.
GRAPH_SUBTARGETS: Query[tuple[SubTarget, ...]] = Query("graph.subtargets")

#: Sub-file piece digesters keyed by exact basename or suffix.
GRAPH_PIECE_DIGESTERS: Query[Mapping[str, PieceDigester]] = Query(
    "graph.piece-digesters"
)

#: Per-extension package detector predicates ``(directory: Path) -> bool``.
PACKAGE_DETECT: Query[Mapping[str, PackageDetector]] = Query("package.detect")

#: Native manifest identity facts read from a package's active extensions.
PACKAGE_IDENTITY: Query[ManifestIdentity | None] = Query("package.identity")

#: Per-tool runtime environment providers mapping toolroom tool name to
#: ``(root: Path, packages: tuple[Package, ...]) -> Mapping[str, str]``.
ToolEnvProvider = Callable[["Path", "tuple[Package, ...]"], Mapping[str, str]]
TOOL_ENV: Query[Mapping[str, ToolEnvProvider]] = Query("tool.env")


def send_change(root: Path, request: ChangeRequest) -> ChangeResult:
    """Send *request* through the active workflow's ``change.send`` seam.

    Asks the workspace's listed extensions for [livery.workshop._queries.CHANGE_SEND][].
    Refuses cleanly when no extension answers it, naming the seam so a caller
    or custom workflow knows what to register.
    """
    from livery.footman import fail

    sender = answer(root, CHANGE_SEND)
    if sender is None:
        fail(
            "no workflow extension answers `change.send`: list `workflow` in"
            " `[workspace] extensions` (or register a custom `change.send`"
            " provider) to send automated changes"
        )
    return sender(root, request)


@functools.cache
def base_queries() -> dict[str, QuerySpec]:
    """The base's queries, read from the ``[queries]`` section of its contract file.

    In the file's order, each spec naming the base as its declarer.

    Raises:
        DeclarationError: when a section is off the shape a query's
            declaration has.
    """
    from livery.workshop._contract_keys import BASE_FILE, base_contract
    from livery.workshop._declaration import query_specs_of

    return query_specs_of(base_contract(), BASE_FILE, extension=BASE, package=BASE)


@functools.cache
def declared_queries(
    within: frozenset[str] | None = None,
) -> dict[str, QuerySpec]:
    """Every declared query by name: the base's, then each installed extension's.

    When *within* is given, only installed extensions whose names appear in
    *within* are read. When ``None`` (the default), every installed
    extension's declaration is read whether the workspace lists it or not, so
    an answer to its query reads the same anywhere; a query nobody listed
    declares is asked by nobody.

    Raises:
        DeclarationError: when two extensions declare one query.
    """
    from livery.footman import installed_entry_points
    from livery.workshop._declaration import DeclarationError, query_declarations

    found = dict(base_queries())
    for entry in installed_entry_points("workshop.extensions"):
        if within is not None and entry.name not in within:
            continue
        for spec in query_declarations(entry.name, entry.value.partition(":")[0]):
            held = found.get(spec.name)
            if held is not None and held.extension != spec.extension:
                both = " and ".join(sorted((held.extension, spec.extension)))
                raise DeclarationError(
                    f"the {spec.name} query is declared by both {both}; one"
                    " extension declares a query"
                )
            found[spec.name] = spec
    return found


def _declared_queries_light(
    within: frozenset[str] | None = None,
) -> dict[str, QuerySpec]:
    """Declared queries without AST-parsing ``combine`` modules."""
    from livery.footman import installed_entry_points
    from livery.workshop._declaration import DeclarationError, query_declarations_light

    found = dict(base_queries())
    for entry in installed_entry_points("workshop.extensions"):
        if within is not None and entry.name not in within:
            continue
        for spec in query_declarations_light(entry.name, entry.value.partition(":")[0]):
            held = found.get(spec.name)
            if held is not None and held.extension != spec.extension:
                both = " and ".join(sorted((held.extension, spec.extension)))
                raise DeclarationError(
                    f"the {spec.name} query is declared by both {both}; one"
                    " extension declares a query"
                )
            found[spec.name] = spec
    return found


_DEFAULT_DECLARED_QUERIES = declared_queries


def _declared_queries_in(
    within: frozenset[str] | None, *, verify_symbols: bool = True
) -> dict[str, QuerySpec]:
    """Call ``declared_queries`` scoped to *within*, respecting 0-arg test patches."""
    if (
        declared_queries is _DEFAULT_DECLARED_QUERIES
        or getattr(declared_queries, "__wrapped__", None)
        is _DEFAULT_DECLARED_QUERIES.__wrapped__
    ):
        if not verify_symbols:
            return _declared_queries_light(within)
        return declared_queries(within)
    return declared_queries()


def query_spec(
    name: str, *, within: frozenset[str] | None = None, verify_symbols: bool = False
) -> QuerySpec:
    """The declared query *name*; refuses naming the declared ones.

    Raises:
        QueryError: when no extension declares *name*.
    """
    base = base_queries()
    if name in base:
        return base[name]
    if within is not None:
        scoped = _declared_queries_in(within, verify_symbols=verify_symbols)
        if name in scoped:
            return scoped[name]
    if "." in name:
        owner = name.partition(".")[0]
        if owner:
            hinted = _declared_queries_in(
                frozenset({owner}), verify_symbols=verify_symbols
            )
            if name in hinted:
                return hinted[name]
    specs = _declared_queries_in(None, verify_symbols=verify_symbols)
    found = specs.get(name)
    if found is None:
        raise QueryError(
            f"{name} is not a declared query; the queries are {', '.join(specs)}"
        )
    return found


def _walk(subject: Package | Path, spec: QuerySpec, lookup: Lookup) -> tuple[str, ...]:
    """The extensions asked *spec* about *subject*, in the order they answer.

    A package's set, or the installed set, in composition order; a set
    whose declared order has no start is asked
    alphabetically, and ``layering.graph`` names the cycle.

    Raises:
        QueryError: when *subject* is at the other level from the query.
    """
    if isinstance(subject, Path):
        if spec.level != WORKSPACE_LEVEL:
            raise QueryError(
                f"{spec.name} is a question about a package, which {spec.extension}"
                " declares at the package level; ask it with the package"
            )
        from livery.workshop._extensions import extension_names

        return extension_names(subject)
    if spec.level != PACKAGE_LEVEL:
        raise QueryError(
            f"{spec.name} is a question about the workspace, which {spec.extension}"
            " declares at the workspace level; ask it with the workspace root"
        )
    from livery.workshop._composition import OrderCycle, closure, extension_set, order
    from livery.workshop._extensions import (
        _DECLARATION,  # pyright: ignore[reportPrivateUsage]
        _INSTALLED_DECLARATION,  # pyright: ignore[reportPrivateUsage]
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        declaration,
        installed_declaration,
    )

    if (
        lookup is _INSTALLED_DECLARATION
        and installed_declaration is _INSTALLED_DECLARATION
        and declaration is _DECLARATION
    ):
        return extension_set(subject) if subject.extensions else ()
    req_lookup = _requires_lookup() if lookup is installed_declaration else lookup
    members = closure(subject.extensions, req_lookup)
    try:
        return order(members, req_lookup)
    except OrderCycle:
        return tuple(sorted(members))


def _contributed(subject: Package | Path, extension: str) -> frozenset[str]:
    """The listed targets *extension*'s listing contributes to in *subject*'s workspace.

    The rule [livery.workshop.contributions_for][] reads a target's
    tables by: every listed target the extension declares a
    ``[for.<target>]`` table for, except those its root entry's
    ``without`` names.
    """
    from livery.workshop._extensions import extension_names, resolved_targets

    start = subject if isinstance(subject, Path) else subject.directory
    listed = frozenset(extension_names(start))
    return listed.intersection(resolved_targets(start).get(extension, ()))


def answered_at(
    subject: Package | Path,
    extension: str,
    declared: Declaration | QueryAnswers,
    query: str,
) -> list[tuple[tuple[str, ...], Any]]:
    """Where *extension* answers *query* about *subject* now, each place and answer.

    A place is a key path in *declared*'s file: the top level,
    ``queries.<query>``, always, and a ``[for.<target>]`` table's,
    ``for.<target>.queries.<query>``, while *target* is listed and the
    extension's listing contributes to it. Decided from the
    declarations and the contracts' lists alone, asking nothing; empty
    when no place answers now. [livery.workshop._queries.answers][]
    asks the places it names.
    """
    held: list[tuple[tuple[str, ...], Any]] = []
    if query in declared.queries:
        held.append((("queries", query), declared.queries[query]))
    targets = [
        target
        for target, answered in declared.target_queries.items()
        if query in answered
    ]
    if targets:
        # The lists are read only when a [for] table answers the query.
        contributed = _contributed(subject, extension)
        held += [
            (("for", target, "queries", query), declared.target_queries[target][query])
            for target in targets
            if target in contributed
        ]
    return held


_OMITTED = object()


class _PhaseStepOptionsMap(Mapping[str, Mapping[str, Any]]):
    """Lookup ``step_options['<phase>.<step>']`` falling back to phase-wide defaults."""

    def __init__(
        self,
        by_step: dict[str, dict[str, Any]],
        by_phase: dict[str, dict[str, Any]],
    ) -> None:
        self._by_step = by_step
        self._by_phase = by_phase

    def __getitem__(self, key: str) -> Mapping[str, Any]:
        found = self._by_step.get(key)
        if found is not None:
            return found
        phase = key.partition(".")[0]
        if phase in self._by_phase:
            return self._by_phase[phase]
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_step)

    def __len__(self) -> int:
        return len(self._by_step)


def guard_context(subject: Package | Path | None) -> dict[str, Any]:
    """Build evaluation data for `[queries]` and `[toolroom]` `when` guards."""
    from livery.workshop._contract import load_contract_unjudged
    from livery.workshop._extensions import enabled_steps, workspace_root
    from livery.workshop._steps import steps_by_name

    if subject is None:
        root = workspace_root()
        pkg: Package | None = None
    elif isinstance(subject, Path):
        root = workspace_root(subject) or subject
        pkg = None
    else:
        pkg = subject
        root = workspace_root(subject.directory) or subject.directory

    root_contract: dict[str, Any] = {}
    if root is not None and (root / "workshop.toml").is_file():
        root_contract = load_contract_unjudged(root / "workshop.toml")

    pkg_contract: dict[str, Any] = {}
    if pkg is not None and (pkg.directory / "workshop.toml").is_file():
        pkg_contract = load_contract_unjudged(pkg.directory / "workshop.toml")

    by_step: dict[str, dict[str, Any]] = {
        rec.name: {opt.name: opt.default for opt in rec.options}
        for rec in steps_by_name().values()
    }
    by_phase: dict[str, dict[str, Any]] = {}

    def _fold_phases(phases_raw: object) -> None:
        if not isinstance(phases_raw, Mapping):
            return
        for phase_key, phase_val in phases_raw.items():
            if not isinstance(phase_val, Mapping):
                continue
            phase_name = str(phase_key)
            phase_defaults = by_phase.setdefault(phase_name, {})
            for k, v in phase_val.items():
                if not isinstance(v, Mapping):
                    phase_defaults[str(k)] = v
            for existing_name, existing_opts in by_step.items():
                if existing_name.startswith(f"{phase_name}."):
                    for dk, dv in phase_defaults.items():
                        existing_opts.setdefault(dk, dv)
            for k, v in phase_val.items():
                if isinstance(v, Mapping):
                    full = f"{phase_name}.{k}"
                    merged = {
                        **by_step.get(full, {}),
                        **phase_defaults,
                        **{str(sk): sv for sk, sv in v.items()},
                    }
                    by_step[full] = merged

    _fold_phases(root_contract.get("phases"))
    if pkg is not None:
        _fold_phases(pkg_contract.get("phases"))
        for raw_addr, kvs in pkg.step_options:
            addr = raw_addr.removeprefix("phases.")
            phase_name = addr.partition(".")[0]
            merged = {
                **by_phase.get(phase_name, {}),
                **by_step.get(addr, {}),
                **dict(kvs),
            }
            by_step[addr] = merged

    step_enabled: dict[str, bool] = dict.fromkeys(steps_by_name(), True)
    if root is not None:
        for enabled_name in enabled_steps(root):
            step_enabled[enabled_name] = True
    for step_addr, opts in by_step.items():
        enabled_val = opts.get("enabled")
        if isinstance(enabled_val, bool):
            step_enabled[step_addr] = enabled_val

    return {
        "contract": root_contract,
        "package_contract": pkg_contract,
        "step_options": _PhaseStepOptionsMap(by_step, by_phase),
        "step_enabled": step_enabled,
    }


def _one_answer(
    name: str,
    held: list[tuple[tuple[str, ...], Any]],
    subject: Package | Path,
    spec: QuerySpec,
) -> object:
    """The answer of the extension *name* from each place *held* names.

    Each place is a key path in the declaration file and the answer
    there, asked and judged against the query's values. Answers from
    two places make one for a ``union`` query, every item once in the
    order first met; for a query of any other rule they refuse.
    """
    from livery.workshop import _sdk_host
    from livery.workshop._contract_keys import shown
    from livery.workshop._declaration import DeclaredValue, Reference
    from livery.workshop._fragment_engine import (
        _evaluate_when,  # pyright: ignore[reportPrivateUsage]
    )

    guard_data: dict[str, Any] | None = None
    values: dict[str, object] = {}
    for place, answered in held:
        if isinstance(answered, DeclaredValue) and answered.when:
            if guard_data is None:
                guard_data = guard_context(subject)
            if not _evaluate_when(
                answered.when,
                guard_data,
                f"{name}:{shown(place)}",
                kind="query",
            ):
                continue
        if isinstance(answered, DeclaredValue):
            value = _sdk_host.normalize_query_answer(
                spec.name, answered.value, subject=subject, extension=name
            )
        elif isinstance(answered, _sdk_host.EcosystemQueryAnswer):
            value = _sdk_host.invoke_ecosystem_query_answer(
                name, spec, answered, subject
            )
        elif isinstance(answered, Reference):
            value = _sdk_host.invoke_query_reference(name, spec, answered, subject)
        else:
            value = _sdk_host.normalize_query_answer(
                spec.name, answered(subject), subject=subject, extension=name
            )
        if spec.values is not None and value not in spec.values:
            listed = ", ".join(repr(known) for known in spec.values)
            at = f" at {shown(place)}" if place[0] == "for" else ""
            raise QueryError(
                f"{name} answers {spec.name} with {value!r}{at}, whose values are"
                f" {listed}"
            )
        values[shown(place)] = value
    if not values:
        return _OMITTED
    if len(values) == 1:
        return next(iter(values.values()))
    if spec.combine != UNION:
        raise QueryError(
            f"{name} answers {spec.name} at {' and at '.join(values)}; only a"
            " union query takes two answers from one extension, so answer it in"
            " one place"
        )
    items: dict[object, None] = {}
    for where, value in values.items():
        if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
            raise QueryError(
                f"{name} answers {spec.name} with {value!r} at {where}, and a union"
                " combines lists; answer a list"
            )
        items.update(dict.fromkeys(cast("Iterable[object]", value)))
    return tuple(items)


def _subject_scope(subject: Package | Path, lookup: Lookup) -> frozenset[str]:
    """The extensions in play for *subject*, used to scope query lookup."""
    if isinstance(subject, Path):
        from livery.workshop._extensions import extension_names

        return frozenset(extension_names(subject))
    if not subject.extensions:
        return frozenset()
    from livery.workshop._composition import closure, extension_set
    from livery.workshop._extensions import (
        _DECLARATION,  # pyright: ignore[reportPrivateUsage]
        _INSTALLED_DECLARATION,  # pyright: ignore[reportPrivateUsage]
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        declaration,
        installed_declaration,
    )

    if (
        lookup is _INSTALLED_DECLARATION
        and installed_declaration is _INSTALLED_DECLARATION
        and declaration is _DECLARATION
    ):
        return frozenset(extension_set(subject))
    req_lookup = _requires_lookup() if lookup is installed_declaration else lookup
    return frozenset(closure(subject.extensions, req_lookup))


def answers(
    subject: Package | Path, query: Query[T], *, lookup: Lookup | None = None
) -> dict[str, T]:
    """Each extension that answers *query* about *subject*, to its answer.

    *subject* is the package for a package-level query, and the
    workspace root, or a directory in the workspace, for a
    workspace-level one. Each declaration is read through *lookup*,
    the installed ones when absent. An extension answers at the top
    level of its declaration file, and in a ``[for.<target>]`` table
    while *target* is listed and the extension's listing contributes to
    it ([livery.workshop._queries.answered_at][]); answering in two of
    those places, it answers a ``union`` query with every item of both.

    Raises:
        QueryError: when no extension declares the query, when *subject*
            is at the other level, when an answer is off the query's
            values, naming the extension, or when an extension answers a
            query of another rule in two places, naming both.
    """
    from livery.workshop._extensions import (
        _installed_query_answers,  # pyright: ignore[reportPrivateUsage]
        installed_declaration,
    )

    if lookup is None:
        lookup = installed_declaration
    use_lightweight = lookup is installed_declaration
    base = base_queries()
    if query.name in base:
        spec = base[query.name]
    else:
        scope = _subject_scope(subject, lookup)
        if query.owner:
            scope = (
                (scope | {query.owner})
                if scope is not None
                else frozenset({query.owner})
            )
        spec = query_spec(query.name, within=scope)
    found: dict[str, T] = {}
    for name in _walk(subject, spec, lookup):
        declared = (
            _installed_query_answers(name, query.name, spec)
            if use_lightweight
            else lookup(name)
        )
        if declared is None:
            continue
        held = answered_at(subject, name, declared, query.name)
        if held:
            resolved = _one_answer(name, held, subject, spec)
            if resolved is not _OMITTED:
                found[name] = cast("T", resolved)
    return found


def answer(
    subject: Package | Path, query: Query[T], *, lookup: Lookup | None = None
) -> T:
    """The answer to *query* about *subject*: the extensions' answers, combined.

    *subject* is the package for a package-level query, answered by its
    set in composition order, and the workspace root, or a directory in
    the workspace, for a workspace-level one, answered by the installed
    set in composition order. With no extension answering, the query's
    declared default, or its rule's answer over nothing.

    Raises:
        QueryError: when no extension declares the query, when *subject*
            is at the other level, when an answer is off the query's
            values, or when the answers break the query's rule; the
            message names the query and the extensions, and a package's
            path for a package-level query.
    """
    from livery.workshop._extensions import (
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        installed_declaration,
    )

    if lookup is None:
        lookup = installed_declaration
    base = base_queries()
    if query.name in base:
        spec = base[query.name]
    else:
        scope = _subject_scope(subject, lookup)
        if query.owner:
            scope = (
                (scope | {query.owner})
                if scope is not None
                else frozenset({query.owner})
            )
        spec = query_spec(query.name, within=scope)
    found = answers(subject, query, lookup=lookup)
    if not found and spec.default is not None:
        return cast("T", spec.default)
    where = "" if isinstance(subject, Path) else f"{subject.path}: "
    try:
        if isinstance(spec.combine, str):
            combine_lookup = (
                _requires_lookup() if lookup is installed_declaration else lookup
            )
            return cast("T", RULES[spec.combine](found, combine_lookup))
        return cast("T", spec.combine(found, lookup))
    except (QueryError, ValueError) as error:
        raise QueryError(f"{where}{query.name}: {error}") from None


class _LazyWorkspaceAnswers(Mapping[str, object]):
    """Lazy mapping of workspace-level query answers, evaluated per key on demand."""

    def __init__(
        self,
        root: Path,
        names: tuple[str, ...],
        lookup: Lookup | None,
    ) -> None:
        self._root = root
        self._names = names
        self._known = frozenset(names)
        self._lookup = lookup
        self._cache: dict[str, object] = {}

    def __getitem__(self, key: str) -> object:
        if key not in self._known:
            raise KeyError(key)
        if key not in self._cache:
            self._cache[key] = answer(self._root, Query(key), lookup=self._lookup)
        return self._cache[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)

    def __contains__(self, key: object) -> bool:
        return key in self._known


_QUERY_REF = re.compile(r"\bqueries\b")
_QUERY_SUBSCRIPT = re.compile(r"\s*\[\s*(['\"])([^'\"]+)\1\s*\]")
_QUERY_GET = re.compile(r"\s*\.\s*get\s*\(\s*(['\"])([^'\"]+)\1")
_QUERY_ATTR = re.compile(r"\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\b(?!\s*\()")


def materialize_for_template(data: Mapping[str, Any], source: str) -> Mapping[str, Any]:
    """Resolve only the ``queries`` entries referenced by *source*."""
    raw = data.get("queries")
    if not isinstance(raw, _LazyWorkspaceAnswers):
        return data
    if "queries" not in source:
        return {**data, "queries": {}}
    needed: list[str] = []
    for match in _QUERY_REF.finditer(source):
        tail = source[match.end() :]
        if sub := _QUERY_SUBSCRIPT.match(tail):
            needed.append(sub.group(2))
        elif get := _QUERY_GET.match(tail):
            needed.append(get.group(2))
        elif attr := _QUERY_ATTR.match(tail):
            needed.append(attr.group(1))
        else:
            return {**data, "queries": dict(raw)}
    return {
        **data,
        "queries": {name: raw[name] for name in dict.fromkeys(needed) if name in raw},
    }


def workspace_answers(
    root: Path, *, lookup: Lookup | None = None
) -> Mapping[str, object]:
    """Every workspace-level query's answer about *root*, evaluated on demand.

    A rendered template reads ``queries["python.dev-group"]`` through
    it; a name no extension declares at the workspace level is absent,
    and unasked queries are never evaluated or imported.
    """
    from livery.workshop._extensions import extension_names

    scope = frozenset(extension_names(root))
    names = tuple(
        name
        for name, spec in _declared_queries_in(scope, verify_symbols=False).items()
        if spec.level == WORKSPACE_LEVEL
    )
    return _LazyWorkspaceAnswers(root, names, lookup)
