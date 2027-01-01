"""The declared phases, the context a step receives, and the walk that runs steps.

A phase is declared, by the base in the ``[phases]`` section of its
``contract.toml`` and by an extension under ``[phases.<phase>]`` in its
``extension.toml``, in one grammar ([livery.workshop._phases.PhaseSpec][]):
the keys the engine running it gives its steps, typed; its level,
``package`` for a phase whose steps run once per package and
``workspace`` for one whose steps run once; whether ``fm check`` runs
it; the phases it follows in the train's order; and whether a verb is
generated for it. [livery.workshop._phases.declared_phases][] is every
declared phase by name, the base's and then each installed
extension's; a phase nobody declares refuses naming the declared ones,
and two extensions declaring one phase refuse naming both.

Every phase's steps run through the one walk,
[livery.workshop._phases.walk_steps][]: each step a footman step inside
one ``parallel()`` block, a workspace step once and a package step
once per package in scope, independent steps concurrently, a step
after the steps it names in ``after`` and after the providers of the
keys it ``reads``. The gate runs its phases through it with its own
engine around it ([livery.workshop._quality.walk][]); the release
train and ``fm run`` run a package's lifecycle phases through it
([livery.workshop._lifecycle][]), the steps those of the package's set
([livery.workshop._phases.phase_steps][]); ``fm sync`` runs the sync
phase's registered steps through it over the workspace, and
[livery.workshop._phases.run_phase][] those of any phase the gate never runs,
first removing what a step that stopped running declared it writes.
Each step receives the one context, [livery.workshop.PhaseContext][].

A step's ``provides`` names the typed outputs it writes inside its
phase (such as ``python-distributions`` or ``conan-package``). One
provider per output per package: when two extensions provide the same
output for a package, the step of the extension that requires the other
wins, and unrelated providers refuse naming both. A step runs only when
every key it ``reads`` is provided; a read no installed extension could
provide refuses statically, and a step skipped for a missing provider
shows in ``fm explain``.

The engine running a walk gives each phase its keys, by phase. The
train builds on the isolated side in the ``release`` configuration and
tests on the isolated side once per resolution it proves; the gate
builds on the tree side in the ``instrumented`` configuration, and
``fm run`` on the tree side in ``debug``. A phase whose declaration
holds ``isolated`` has two sides: the tree, and the isolated one, from
a copy of the sources in a fresh environment. A step that declares
``isolated`` serves the side it names alone, and one that declares
nothing serves both ([livery.workshop._phases.serves][]).

Two steps providing one key, a key nobody provides, a step declaring a
side of a phase that has one side, and an order with no start refuse
before any step runs ([livery.workshop._phases.phase_problems][]);
``layering.graph`` names them for each package.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import os
import threading
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from livery.footman import dry_run, fail, parallel, step
from livery.workshop._shard import ONE, Shard

if TYPE_CHECKING:
    from livery.workshop._composition import Lookup, RequiresLookup
    from livery.workshop._influence import Changes
    from livery.workshop._packages import Package
    from livery.workshop._steps import StepRecord

#: The levels a phase runs at: over one package at a time, or over the
#: workspace once.
PACKAGE_LEVEL = "package"
WORKSPACE_LEVEL = "workspace"
LEVELS = (PACKAGE_LEVEL, WORKSPACE_LEVEL)

#: The types an engine key or a context key may take.
TYPES = ("str", "int", "bool", "path", "strs", "paths", "table")

#: The extension that declares the base's phases.
BASE = "livery.workshop"


@dataclass(frozen=True)
class PhaseSpec:
    """A phase as its declarer declares it: one ``[phases.<phase>]`` table.

    Attributes:
        name: The phase's name, ``build``.
        keys: The keys the engine running the phase gives its steps,
            each to its type; a step reads one like any key, and no
            step provides one.
        level: ``package`` for a phase whose steps run once per
            package in scope; ``workspace`` for one whose steps run
            once over the workspace.
        gated: Whether ``fm check`` runs the phase.
        after: The phases this one follows in the train's order.
        verb: Whether a verb is generated for the phase, ``fm <phase>``
            with a sub-task per step.
        extension: The extension that declares the phase; the base for
            its own.
    """

    name: str
    keys: Mapping[str, str] = field(default_factory=dict[str, str])
    level: str = PACKAGE_LEVEL
    gated: bool = False
    after: tuple[str, ...] = ()
    verb: bool = False
    extension: str = BASE


class PhaseError(RuntimeError):
    """A phase whose steps cannot run as declared, or a step's misuse of the context.

    Raised before any step runs for the phase's own problems, and from
    [livery.workshop.PhaseContext.provide][] or
    [livery.workshop.PhaseContext.read][] for a key the running step's
    table does not declare, or a value of another type.
    """


@functools.cache
def base_phases() -> dict[str, PhaseSpec]:
    """The base's phases, read from the ``[phases]`` section of its contract file.

    In the file's order, each spec naming the base as its declarer.

    Raises:
        DeclarationError: when a section is off the shape a phase's
            declaration has.
    """
    from livery.workshop._contract_keys import BASE_FILE, base_contract
    from livery.workshop._declaration import phase_specs_of

    return phase_specs_of(base_contract(), BASE_FILE, extension=BASE)


@functools.cache
def declared_phases(
    within: frozenset[str] | None = None,
) -> dict[str, PhaseSpec]:
    """Every declared phase by name: the base's, then each installed extension's.

    When *within* is given, only installed extensions whose names appear in
    *within* are read. When ``None`` (the default), every installed
    extension's declaration is read whether the workspace lists it or not, so
    a step into its phase reads the same anywhere; the mount refuses the step
    while the declarer is not listed. Each phase's ``after`` names declared
    phases, and the order they give has a start.

    Raises:
        DeclarationError: when two extensions declare one phase, a
            phase follows one nobody declares, or the order has no
            start.
    """
    from livery.footman import installed_entry_points
    from livery.workshop._declaration import DeclarationError, phase_declarations

    found = dict(base_phases())
    for entry in installed_entry_points("workshop.extensions"):
        if within is not None and entry.name not in within:
            continue
        for spec in phase_declarations(entry.name, entry.value.partition(":")[0]):
            held = found.get(spec.name)
            if held is not None and held.extension != spec.extension:
                both = " and ".join(sorted((held.extension, spec.extension)))
                raise DeclarationError(
                    f"the {spec.name} phase is declared by both {both}; one extension"
                    " declares a phase"
                )
            found[spec.name] = spec
    _judge_after(found)
    return found


_DEFAULT_DECLARED_PHASES = declared_phases


def _declared_phases_in(within: frozenset[str] | None) -> dict[str, PhaseSpec]:
    """Call ``declared_phases`` scoped to *within*, respecting 0-arg test patches."""
    if (
        declared_phases is _DEFAULT_DECLARED_PHASES
        or getattr(declared_phases, "__wrapped__", None)
        is _DEFAULT_DECLARED_PHASES.__wrapped__
    ):
        return declared_phases(within)
    return declared_phases()


def _judge_after(specs: Mapping[str, PhaseSpec]) -> None:
    """Refuse an ``after`` naming no declared phase, and an order with no start."""
    from livery.workshop._declaration import DeclarationError

    for spec in specs.values():
        for name in spec.after:
            if name not in specs:
                raise DeclarationError(
                    f"{spec.extension} declares the {spec.name} phase after {name},"
                    f" which no extension declares; the phases are"
                    f" {', '.join(specs)}"
                )
    done: set[str] = set()
    path: list[str] = []

    def visit(name: str) -> None:
        if name in done:
            return
        if name in path:
            cycle = path[path.index(name) :]
            raise DeclarationError(
                "the phases' order has no start: "
                + " after ".join((name, *reversed(cycle)))
                + "; remove an after among them"
            )
        path.append(name)
        for earlier in specs[name].after:
            visit(earlier)
        path.pop()
        done.add(name)

    for name in specs:
        visit(name)


def phase_spec(name: str, *, within: frozenset[str] | None = None) -> PhaseSpec:
    """The declared phase *name*; refuses naming the declared ones.

    Raises:
        PhaseError: when no extension declares *name*.
    """
    base = base_phases()
    if name in base:
        return base[name]
    if within is not None:
        scoped = _declared_phases_in(within)
        if name in scoped:
            return scoped[name]
    owner = name.partition(".")[0]
    if owner:
        hinted = _declared_phases_in(frozenset({owner}))
        if name in hinted:
            return hinted[name]
    specs = declared_phases()
    found = specs.get(name)
    if found is None:
        raise PhaseError(
            f"{name} is not a declared phase; the phases are {', '.join(specs)}"
        )
    return found


def lifecycle_phases(*, within: frozenset[str] | None = None) -> tuple[str, ...]:
    """The package-level phases, in declaration order: a package's lifecycle."""
    return tuple(
        name
        for name, spec in _declared_phases_in(within).items()
        if spec.level == PACKAGE_LEVEL
    )


def _holds(kind: str, value: object) -> bool:
    """Whether *value* is of the context type *kind*."""
    if kind == "str":
        return isinstance(value, str)
    if kind == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "path":
        return isinstance(value, Path)
    if kind in ("strs", "paths"):
        member = str if kind == "strs" else Path
        return isinstance(value, (list, tuple)) and all(
            isinstance(item, member) for item in value
        )
    return isinstance(value, dict)


@dataclass
class _Shared:
    """What every view of one walk's context writes and reads.

    Attributes:
        values: The keys the steps provided, by the package they ran
            over (an empty path for a workspace step), each to its
            value.
        exit_code: The exit code the ``run`` phase's step recorded.
        lock: Held around a write, since the steps run concurrently.
    """

    values: dict[str, dict[str, object]] = field(
        default_factory=dict[str, dict[str, object]]
    )
    exit_code: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class PhaseContext:
    """What a run hands a step: the workspace, the run's scope, and the phase's keys.

    One context serves one walk, and every step receives its own view
    of it, with the step named in ``step`` and, for a package step,
    the package it runs over in ``package``. A step writes the keys its
    table ``provides`` with [livery.workshop.PhaseContext.provide][]
    and reads the ones it ``reads`` with
    [livery.workshop.PhaseContext.read][]; the views share what is
    written, so the engine reads a provided key back from the context
    the walk returns ([livery.workshop.PhaseContext.result][]). The
    ``run`` phase's step that starts the executable records its exit
    code with [livery.workshop.PhaseContext.exit][]. A view is frozen:
    a step that assigns an attribute changes a copy nobody reads, so
    the keys and the exit code go through the methods.

    Attributes:
        root: The workspace root.
        packages: Every package the workspace carries.
        subset: The packages a scoped gate judges, or None for the
            whole gate.
        tests: Per package path, the test files that stand for the
            package's suite in this run.
        examples: The package paths whose changed files are examples
            and nothing else: their examples run and no suite.
        fix: Whether the rewriters run in their fix mode.
        files: The files the run is limited to, root-relative, from
            `fm check <paths>`; empty when the scope decides.
        safe: Whether the fixers run in their in-flight mode, which
            removes no code: ``--safe-fix``.
        trigger: The CI trigger whose tests the test phase selects; empty
            for ``pull-request``.
        shard: The shard of a sharded check leg this run is, as
            ``fm check --shard`` or the leg's label names it
            ([livery.workshop_sdk.Shard][]); one shard of one for a run
            that is not split. A step that declares ``shard`` among
            its flags runs its share of it, and the walk runs every
            other step on the first shard alone
            (`livery.workshop._steps.on_this_shard`).
        catalogue: Every file the run may read, by unit, each with its
            category, listed once per walk by
            `livery.workshop._steps.catalogue`; None when there is
            no listing, and then every step that applies runs.
        package: The package a package step runs over, else None.
        selection: The test files selected for that package, relative
            to it, else empty.
        changes: What changed since the tree the run measures from,
            which selects what each workspace step with declared
            inputs judges (`livery.workshop._influence.select`); None
            when the run knows nothing of it, and then each judges
            everything.
        arguments: The words after ``--``, the same for every step of
            the run: on a step's own verb, which a step that takes
            them hands its tool (``StepRecord.arguments``, a
            template's ``{arguments}``), and on ``fm run``, which the
            step starting the executable passes it; empty in every
            other run.
        step: The running step's name, ``<phase>.<step>``, which the
            walk sets as it hands the context to the step; empty
            outside a step's run.
        phase: The phase the engine runs, ``build``, whose given keys
            [livery.workshop.PhaseContext.result][] reads back; on a
            step's view, the step's own phase, whose given keys the
            step reads. Empty for a walk over several phases, the
            gate's.
        test_only_packages: Package paths included in ``subset`` solely
            because of ``[[ci.test-routes]]`` on this CI leg; only
            ``phase == "test"`` steps apply to these packages.
        offline: Whether the run must not touch the network (for
            example ``fm sync --offline``).
        include_workspace_tests: Whether steps that call
            `livery.workshop._steps.scoped_suite` include the workspace's own
            ``tests/`` suite. True by default;
            [livery.workshop.run_phase_over][] sets it to False unless
            ``WORKSPACE_TESTS`` is among the explicitly requested units.
    """

    root: Path
    packages: tuple[Package, ...] = ()
    subset: tuple[Package, ...] | None = None
    interface_subset: tuple[Package, ...] | None = None
    tests: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )
    examples: tuple[str, ...] = ()
    fix: bool = False
    files: tuple[str, ...] = ()
    safe: bool = False
    trigger: str = ""
    shard: Shard = ONE
    catalogue: Mapping[str, tuple[tuple[str, str], ...]] | None = None
    package: Package | None = None
    selection: tuple[str, ...] = ()
    changes: Changes | None = None
    arguments: tuple[str, ...] = ()
    step: str = ""
    phase: str = ""
    test_only_packages: frozenset[str] = frozenset()
    offline: bool = False
    include_workspace_tests: bool = True
    _steps: Mapping[str, StepRecord] = field(
        default_factory=dict[str, "StepRecord"], repr=False
    )
    _given: Mapping[str, Mapping[str, object]] = field(
        default_factory=dict[str, Mapping[str, object]], repr=False
    )
    _shared: _Shared = field(default_factory=_Shared, repr=False)

    @property
    def is_test_routes_only(self) -> bool:
        """Whether every judged unit in this context is a test-route-only package."""
        return (
            bool(self.test_only_packages)
            and bool(self.judged)
            and all(pkg.path in self.test_only_packages for pkg in self.judged)
        )

    @property
    def scoped(self) -> bool:
        """Whether this is a package-scoped gate."""
        return self.subset is not None

    @property
    def judged(self) -> tuple[Package, ...]:
        """The packages under judgment: the subset, or every package."""
        return self.packages if self.subset is None else self.subset

    @property
    def member(self) -> Package:
        """The package the step runs over, for a step that runs once per package.

        Raises:
            Failed: when the run names none: a workspace step, or a
                context built outside a package step's run.
        """
        if self.package is None:
            fail(
                f"{self.step or 'this step'} runs over one package at a time, and"
                " this run names none"
            )
        return self.package

    @property
    def exit_code(self) -> int:
        """The exit code the ``run`` phase's step recorded; 0 until one does."""
        return self._shared.exit_code

    def exit(self, code: int) -> None:
        """Record *code* as the exit code ``fm run`` exits with.

        The ``run`` phase's step that starts the executable calls it
        with the executable's; the walk hands the code to the verb
        through the context it returns.
        """
        self._shared.exit_code = code

    def for_package(self, package: Package) -> PhaseContext:
        """This context narrowed to one package and its selected tests."""
        files = self.tests.get(package.path, ())
        relative = tuple(path[len(package.path) + 1 :] for path in files)
        return replace(self, package=package, selection=relative)

    def provide(self, key: str, value: object) -> None:
        """Write *value* under *key*, a key the running step's table provides.

        Raises:
            PhaseError: when the step's table does not provide *key*,
                or *value* is not of the type it declares.
        """
        record = self._running()
        provided = dict(record.provides)
        if key not in provided:
            raise PhaseError(
                f"{self.step} provides {key}, and its {self._table()} table does"
                " not name it in provides"
            )
        if not _holds(provided[key], value):
            raise PhaseError(
                f"{self.step} provides {key} as {type(value).__name__}, and its"
                f" {self._table()} table declares it {provided[key]}"
            )
        with self._shared.lock:
            self._shared.values.setdefault(self._unit(), {})[key] = value

    def read(self, key: str) -> object:
        """The value under *key*, a key the running step's table reads.

        Its type is the one its provider declares, or the one the
        phase's declaration gives an engine key.

        Raises:
            PhaseError: when the step's table does not read *key*, the
                engine did not give it, or its provider wrote nothing
                under it.
        """
        record = self._running()
        if key not in record.reads:
            raise PhaseError(
                f"{self.step} reads {key}, and its {self._table()} table does not"
                " name it in reads"
            )
        if key in self._engine():
            given = self._given.get(self.phase, {})
            if key not in given:
                raise PhaseError(
                    f"{self.step} reads {key}, which the engine running the"
                    f" {self.phase} phase did not give it"
                )
            return given[key]
        values = self._shared.values.get(self._unit(), {})
        if key not in values:
            provider = next(
                (
                    name
                    for name, held in self._steps.items()
                    if key in dict(held.provides)
                ),
                "its provider",
            )
            raise PhaseError(
                f"{self.step} reads {key}, which {provider} has not provided in"
                f" the {self.phase} phase"
            )
        return values[key]

    def result(self, key: str) -> object | None:
        """The value under *key* once the phase ran, for the engine that ran it.

        A key a step provided for the context's package, else one the
        engine gave the context's phase; None when neither wrote one.
        """
        values = self._shared.values.get(self._unit(), {})
        return values.get(key, self._given.get(self.phase, {}).get(key))

    def provided(self) -> Mapping[str, object]:
        """Every key steps provided for this context's unit, in write order."""
        return dict(self._shared.values.get(self._unit(), {}))

    def declared_step(self) -> StepRecord | None:
        """The running step's record; None outside a walk's step."""
        return self._steps.get(self.step)

    def _running(self) -> StepRecord:
        """The running step's record; refuses outside a walk's step."""
        record = self.declared_step()
        if record is None:
            raise PhaseError(
                f"{self.step or 'this step'} is not a step of the walk that built"
                " this context, so the context has no table to judge its keys by"
            )
        return record

    def _table(self) -> str:
        """The running step's table, as the declaration spells it."""
        phase, _dot, name = self.step.partition(".")
        return f"[phases.{phase}.{name}]"

    def _engine(self) -> Mapping[str, str]:
        """The keys the engine gives the phase, when the context names one."""
        return phase_spec(self.phase).keys if self.phase else {}

    def _unit(self) -> str:
        """Where the keys this view writes and reads live: its package, or the root."""
        return self.package.path if self.package is not None else ""


def resolve_providers(
    steps: Sequence[StepRecord], lookup: RequiresLookup
) -> tuple[tuple[StepRecord, ...], dict[str, tuple[str, str]]]:
    """Resolve competing providers in *steps* by the requiring-extension-wins rule.

    For each phase, when multiple steps declare the same step name or provide
    the same output key, the extensions that no other competing provider
    requires win ([livery.workshop_sdk.nearest_extensions][]). Any
    step whose extension is required by a competing provider is dropped and
    recorded in ``superseded`` as ``step_name -> (winner_step_name, key)``.
    Unrelated competing providers are both kept so `phase_problems` refuses
    them naming both.
    """
    from livery.workshop_sdk import nearest_extensions

    dropped: set[int] = set()
    superseded: dict[str, tuple[str, str]] = {}

    by_step: dict[str, list[int]] = {}
    for idx, record in enumerate(steps):
        by_step.setdefault(record.name, []).append(idx)
    for name, indices in by_step.items():
        if len(indices) < 2:
            continue
        winners = nearest_extensions([steps[i].extension for i in indices], lookup)
        if not winners:
            continue
        winning = [i for i in indices if steps[i].extension in winners]
        if len(winning) == 1:
            winner = steps[winning[0]]
            for i in indices:
                if i not in winning:
                    dropped.add(i)
                    superseded.setdefault(steps[i].name, (winner.name, name))

    by_key: dict[tuple[str, str], list[int]] = {}
    for idx, record in enumerate(steps):
        if idx in dropped:
            continue
        for key, _kind in record.provides:
            by_key.setdefault((record.phase, key), []).append(idx)
    for (_phase, key), indices in by_key.items():
        if len(indices) < 2:
            continue
        winners = nearest_extensions([steps[i].extension for i in indices], lookup)
        if not winners:
            continue
        winning = [i for i in indices if steps[i].extension in winners]
        for i in indices:
            if steps[i].extension not in winners:
                dropped.add(i)
                superseded.setdefault(steps[i].name, (steps[winning[0]].name, key))

    kept = tuple(record for idx, record in enumerate(steps) if idx not in dropped)
    return kept, superseded


def phase_steps(
    phase: str, members: tuple[str, ...], lookup: Lookup
) -> tuple[StepRecord, ...]:
    """The steps the extensions *members* add to *phase*, in their order.

    Each member's steps in declaration order, the members in the order
    given, which for a package's set is its composition order. When two
    extensions provide the same output (or declare the same step name),
    the step of the extension that requires the other wins
    (`resolve_providers`); unrelated competing providers are both kept
    so `phase_problems` refuses naming both.
    """
    found: list[StepRecord] = []
    for name in members:
        declared = lookup(name)
        if declared is not None:
            found += list(declared.phases.get(phase, ()))
    kept, _superseded = resolve_providers(found, lookup)
    return kept


def superseded_steps(package: Package, phase: str) -> dict[str, tuple[str, str]]:
    """The steps superseded for *package* in *phase*, to ``(winner_step, key)``."""
    if not package.extensions:
        return {}
    from livery.workshop._composition import extension_set
    from livery.workshop._extensions import installed_declaration

    found: list[StepRecord] = []
    for name in extension_set(package):
        declared = installed_declaration(name)
        if declared is not None:
            found += list(declared.phases.get(phase, ()))
    _kept, superseded = resolve_providers(found, installed_declaration)
    return superseded


def missing_inputs(
    steps: Sequence[StepRecord], engine_keys: Iterable[str]
) -> tuple[tuple[StepRecord, ...], dict[str, tuple[str, ...]]]:
    """Filter *steps* to those whose declared ``reads`` are all provided.

    A step runs only when every key in its ``reads`` is either an engine key
    of the phase (*engine_keys*) or provided by an active step of *steps*
    (computed to a fixed point so transitive consumers skip too). Returns
    ``(active, skipped)`` where ``skipped`` maps each skipped step's name to
    the missing keys it reads, in declaration order.
    """
    engine = set(engine_keys)
    active = list(steps)
    while True:
        provided = set(engine)
        for record in active:
            provided.update(key for key, _kind in record.provides)
        next_active = [
            record for record in active if all(key in provided for key in record.reads)
        ]
        if len(next_active) == len(active):
            break
        active = next_active
    provided = set(engine)
    for record in active:
        provided.update(key for key, _kind in record.provides)
    active_names = {record.name for record in active}
    skipped = {
        record.name: tuple(key for key in record.reads if key not in provided)
        for record in steps
        if record.name not in active_names
    }
    return tuple(active), skipped


#: The engine key that names a phase's side: true for the isolated one.
ISOLATED = "isolated"


def serves(record: StepRecord, given: Mapping[str, object]) -> bool:
    """Whether *record* runs on the side of its phase the engine's *given* keys name.

    *given* are the keys the engine gives the step's phase. A step
    declaring ``isolated = true`` runs when the engine gives
    ``isolated`` true; one declaring false runs when the engine gives
    false or nothing; one declaring neither runs on both sides.
    """
    if record.isolated is None:
        return True
    return record.isolated == (given.get(ISOLATED) is True)


def _providers(steps: Iterable[StepRecord]) -> dict[str, list[str]]:
    """Each key the steps provide, to the steps that provide it."""
    found: dict[str, list[str]] = {}
    for record in steps:
        for key, _kind in record.provides:
            found.setdefault(key, []).append(record.name)
    return found


def _earlier(
    record: StepRecord,
    by_name: Mapping[str, StepRecord],
    providers: Mapping[str, list[str]],
    *,
    after: bool,
) -> set[str]:
    """The steps among *by_name* that *record* runs after.

    The providers of the keys it reads, in its own phase, and, with
    *after*, the steps it names in ``after``; a name outside
    *by_name* orders nothing.
    """
    found = {
        provider
        for key in record.reads
        for provider in providers.get(key, ())
        if by_name[provider].phase == record.phase
    }
    if after:
        found.update(other for other in record.after if other in by_name)
        found.update(
            other_name
            for other_name, other_rec in by_name.items()
            if record.name in other_rec.before
        )
    found.discard(record.name)
    return found


def phase_order(
    steps: Iterable[StepRecord], *, after: bool = True
) -> tuple[StepRecord, ...]:
    """*steps* in the order the walk starts them.

    Each step after the providers of the keys it reads, in its own
    phase, and, with *after*, after the steps it names in ``after``;
    otherwise in the given order. An ``after`` naming a step outside
    *steps* orders nothing.

    Raises:
        OrderCycle: when the order has no start, naming the members
            of one cycle.
    """
    from livery.workshop._composition import OrderCycle, cycle_of

    by_name = {record.name: record for record in steps}
    providers = _providers(by_name.values())
    waiting = {
        name: _earlier(record, by_name, providers, after=after)
        for name, record in by_name.items()
    }
    done: list[str] = []
    while len(done) < len(by_name):
        ready = next(
            (
                name
                for name in by_name
                if name not in done and not waiting[name].difference(done)
            ),
            None,
        )
        if ready is None:
            left = {name: waiting[name] for name in by_name if name not in done}
            raise OrderCycle(cycle_of(left))
        done.append(ready)
    return tuple(by_name[name] for name in done)


def phase_problems(
    phase: str,
    steps: Iterable[StepRecord],
    *,
    lookup: Lookup | None = None,
    known_provides: Iterable[str] | None = None,
    within: frozenset[str] | None = None,
    provides_by_phase: Mapping[str, frozenset[str]] | None = None,
    unscoped_provides: Callable[[], Mapping[str, frozenset[str]]] | None = None,
) -> list[str]:
    """Why *steps* cannot run as *phase*; empty when they can.

    Two unrelated extensions declaring one step, two unrelated steps
    providing one key, a step providing a key the phase's engine gives,
    a step declaring a side of a phase whose declaration gives no
    ``isolated``, a key a step reads that no installed extension of any
    set could provide, and an order with no start.

    Raises:
        PhaseError: when no extension declares *phase*.
    """
    from livery.workshop._composition import OrderCycle
    from livery.workshop._declaration import installed_provides
    from livery.workshop._extensions import installed_declaration

    resolver = installed_declaration if lookup is None else lookup
    records, _superseded = resolve_providers(tuple(steps), resolver)
    problems: list[str] = []
    engine = phase_spec(phase, within=within).keys
    owners: dict[str, list[str]] = {}
    for record in records:
        owners.setdefault(record.name, []).append(record.extension)
    for name, extensions in owners.items():
        if len(extensions) > 1:
            problems.append(
                f"the {phase} phase: {' and '.join(sorted(extensions))} both declare"
                f" {name}; one extension of a package declares a step"
            )
    providers = _providers(records)
    for key, names in sorted(providers.items()):
        if key in engine:
            verb = "provides" if len(names) == 1 else "provide"
            problems.append(
                f"the {phase} phase: {' and '.join(sorted(names))} {verb} {key},"
                " which the engine running the phase provides; a step reads it"
            )
        elif len(names) > 1:
            problems.append(
                f"the {phase} phase: {' and '.join(sorted(names))} both provide"
                f" {key}; one step of a package provides a key"
            )
    if ISOLATED not in engine:
        problems += [
            f"the {phase} phase: {record.name} declares isolated, and the phase"
            " has one side: its declaration gives no isolated key"
            for record in records
            if record.isolated is not None
        ]
    has_reads = any(record.reads for record in records)
    if known_provides is not None:
        providable = set(known_provides)
    elif has_reads:
        resolved_provides = (
            provides_by_phase
            if provides_by_phase is not None
            else installed_provides(within=within)
        )
        providable = set(resolved_provides.get(phase, ()))
    else:
        providable = set()
    providable.update(providers)
    unscoped_checked = known_provides is not None or within is None
    for record in records:
        for key in record.reads:
            if key not in providable and key not in engine:
                if not unscoped_checked:
                    fallback = (
                        unscoped_provides()
                        if unscoped_provides is not None
                        else installed_provides()
                    )
                    providable.update(fallback.get(phase, ()))
                    unscoped_checked = True
                if key not in providable:
                    problems.append(
                        f"the {phase} phase: {record.name} reads {key}, which no"
                        " extension provides"
                    )
    try:
        phase_order(records)
    except OrderCycle as error:
        cycle = " before ".join((*error.members, error.members[0]))
        problems.append(
            f"the {phase} phase: its steps' order has no start: {cycle}; remove a"
            " key read or an after among them"
        )
    return problems


@dataclass(frozen=True)
class StepOutcome:
    """Outcome of one step unit during a walk, for the proved record.

    Attributes:
        record: The step that ran or was skipped.
        target: Package path (``packages/workshop``) or ``"."`` for workspace.
        verdict: One of ``green``, ``red``, ``skipped``, ``unfinished``.
        footprint: Optional dynamic `Footprint` captured by the SDK host.
    """

    record: StepRecord
    target: str
    verdict: str
    footprint: Any = None


class _Unit:
    """One footman step of a walk: a step record over one package, or over the whole.

    Attributes:
        record: The step.
        package: The package it runs over; None for a workspace step.
        title: What footman shows for it: the step's name, then the
            package's path.
        done: Set once the unit ran, whatever happened.
        failed: Whether it failed; a unit that waits on it refuses.
        verdict: Recorded outcome (``green``, ``red``, ``skipped``, ``unfinished``).
        needs: The units that run before it.
    """

    __slots__ = (
        "done",
        "failed",
        "footprint",
        "needs",
        "package",
        "record",
        "subset",
        "target_verdicts",
        "title",
        "verdict",
    )

    def __init__(
        self,
        record: StepRecord,
        package: Package | None,
        *,
        subset: tuple[Package, ...] | None = None,
    ) -> None:
        self.record = record
        self.package = package
        self.subset = subset
        self.title = record.name if package is None else f"{record.name} {package.path}"
        self.done = threading.Event()
        self.failed = False
        self.verdict = "unfinished"
        self.footprint: Any = None
        self.target_verdicts: dict[str, str] = {}
        self.needs: list[_Unit] = []


#: How long a waiting step looks at the unit it waits on before it
#: yields to footman again.
_POLL_SECONDS = 0.05


def walk_steps(
    ctx: PhaseContext,
    steps: Iterable[StepRecord],
    *,
    inputs: Mapping[str, Mapping[str, object]] | None = None,
    fixing: bool = False,
    outcomes: list[StepOutcome] | None = None,
    skip_units: frozenset[str] = frozenset(),
) -> PhaseContext:
    """Run *steps* as footman steps inside one ``parallel()`` block.

    A step runs on the side of its phase the engine gives
    ([livery.workshop._phases.serves][]), and a step serving the other
    side is not run. A workspace step runs once. A package step runs
    once per package in scope (the context's ``judged``) it judges:
    one whose set holds an extension the step names and no requiring
    extension supersedes the step, that has not turned the step off,
    that has a file the step's claims reach, whose declared inputs all
    have an active provider, and whose change is not confined to
    its tests unless the step is tests-only; each other package is
    said and not run. Independent
    steps run concurrently, and a step starts once the steps it names
    in ``after`` and the providers of the keys it reads have run, for
    the same package. A step whose earlier step failed is not run and
    says so; the earlier failure is the verdict, and the steps that
    depend on nothing failed still run, as footman runs a block.
    *inputs* are the keys the engine gives each phase, by phase, each
    phase's judged against its declaration before any step runs.
    *fixing* runs each step's fix body instead of its main, a step
    without one running nothing, in the given order: a fix rewrites
    what its own tool reads, and the gate runs its fixers one at a
    time, so ``after`` orders nothing there.

    Returns:
        The context the steps shared, which the engine reads a provided
        key or the exit code back from.

    Raises:
        PhaseError: before any step runs, when the context or *inputs*
            names a phase nobody declares, when *inputs* gives a phase
            a key it does not take or a value of another type, or when
            the steps cannot run as declared
            ([livery.workshop._phases.phase_problems][]).
        Exception: the first failing step's, raised again once every
            step ran.
    """
    from livery.workshop._extensions import (
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        installed_set,
    )
    from livery.workshop._packages import workspace_suite
    from livery.workshop._steps import (
        PACKAGE,
        judges_package,
        judges_unit,
        members,
        option_value,
        reads_files,
    )

    records = tuple(steps)
    if ctx.package is not None:
        records, _superseded = resolve_providers(records, _requires_lookup())
    where = f"{ctx.package.path}: " if ctx.package is not None else ""
    given = {phase: dict(keys) for phase, keys in (inputs or {}).items()}
    walk_scope = frozenset(installed_set(ctx.root)) | {
        record.extension for record in records if record.extension
    }
    if ctx.phase:
        # A context naming a phase nobody declares refuses here, before
        # any step runs, as an input to such a phase does.
        phase_spec(ctx.phase, within=walk_scope)
    _judge_inputs(given, where, within=walk_scope)
    problems: list[str] = []
    for phase in dict.fromkeys(record.phase for record in records):
        problems += phase_problems(
            phase,
            (record for record in records if record.phase == phase),
            within=walk_scope,
        )
    if problems:
        raise PhaseError(where + "; ".join(problems))
    ordered = phase_order(records, after=not fixing)
    held = replace(
        ctx, _steps={record.name: record for record in records}, _given=given
    )
    effective_skip = (
        _unskip_needed_prerequisites(held, ordered, skip_units, given=given)
        if skip_units and not fixing
        else skip_units
    )
    units: list[_Unit] = []
    superseded_cache: dict[tuple[str, str], dict[str, tuple[str, str]]] = {}
    for record in ordered:
        if (record.fix if fixing else record.run) is None:
            continue
        if not serves(record, given.get(record.phase, {})):
            continue
        if record.scope != PACKAGE:
            if held.is_test_routes_only and record.phase != "test":
                continue
            if effective_skip:
                if record.extensions:
                    judged_pkgs = tuple(
                        p
                        for p in held.judged
                        if judges_unit(record, p)
                        and (
                            record.phase == "test"
                            or p.path not in held.test_only_packages
                        )
                    )
                    from livery.workshop._ci_context import run_context
                    from livery.workshop._runners import suite_runs_on_leg

                    suite = (
                        workspace_suite(held.root)
                        if held.subset is None
                        and suite_runs_on_leg(held.root, run=run_context())
                        else None
                    )
                    suite_judged = suite is not None and judges_unit(record, suite)
                    if judged_pkgs or suite_judged:
                        unproved_pkgs = tuple(
                            p
                            for p in judged_pkgs
                            if f"{record.name}@{p.path}" not in effective_skip
                        )
                        suite_needs_run = (
                            suite_judged
                            and suite is not None
                            and f"{record.name}@{suite.path}" not in effective_skip
                        )
                        if not unproved_pkgs and not suite_needs_run:
                            continue
                        if len(unproved_pkgs) < len(judged_pkgs) or (
                            suite_judged and not suite_needs_run
                        ):
                            unit_subset = (
                                (*unproved_pkgs, suite)
                                if suite is not None and suite_needs_run
                                else unproved_pkgs
                            )
                            units.append(_Unit(record, None, subset=unit_subset))
                            continue
                    elif f"{record.name}@." in effective_skip:
                        continue
                elif f"{record.name}@." in effective_skip:
                    continue
            units.append(_Unit(record, None))
            continue
        for package in members(held):
            if not judges_package(record, held, package):
                continue
            if effective_skip and f"{record.name}@{package.path}" in effective_skip:
                continue
            cache_key = (package.path, record.phase)
            if cache_key not in superseded_cache:
                superseded_cache[cache_key] = superseded_steps(package, record.phase)
            beaten = superseded_cache[cache_key].get(record.name)
            if beaten is not None:
                winner, key = beaten
                print(
                    f"  {record.name}: {package.path} skips ({winner} provides {key})"
                )
                if outcomes is not None:
                    outcomes.append(StepOutcome(record, package.path, "skipped"))
                continue
            if not reads_files(record, held, (package.path,)):
                print(f"  {record.name}: {package.path} has no file it reads; not run")
                if outcomes is not None:
                    outcomes.append(StepOutcome(record, package.path, "skipped"))
                continue
            if not option_value(record, package, "enabled"):
                from livery.workshop._steps import disabled_in

                source = disabled_in(record, package)
                print(f"  {record.name}: {package.path} skips (turned off in {source})")
                if outcomes is not None:
                    outcomes.append(StepOutcome(record, package.path, "skipped"))
                continue
            units.append(_Unit(record, package))
    units = _filter_missing_inputs(units, outcomes=outcomes)
    _link(units, ordered, after=not fixing)
    if dry_run():
        verb = "fix" if fixing else "run"
        for unit in units:
            print(f"  [dry-run] would {verb}: {unit.title}")
        return held
    if not fixing:
        _run_deferred_sync(held, units)
    bodies = [_resolved(unit, fixing) for unit in units]
    try:
        with parallel() as block:
            for unit, body in zip(units, bodies, strict=True):
                built = step(_body(held, unit, body, fixing=fixing), title=unit.title)
                block(built.opts(capture=False)())
    finally:
        if outcomes is not None:
            _collect_unit_outcomes(held, units, outcomes)
    return held


def _collect_unit_outcomes(
    ctx: PhaseContext, units: Sequence[_Unit], outcomes: list[StepOutcome]
) -> None:
    """Append package-grain or workspace-grain `StepOutcome` rows for *units*."""
    from livery.workshop._packages import workspace_suite
    from livery.workshop._steps import (
        judges_unit,
        option_value,
        reads_files,
    )

    def _verdict_for(unit: _Unit, target: str) -> str:
        if not unit.target_verdicts:
            return unit.verdict
        if target in unit.target_verdicts:
            return unit.target_verdicts[target]
        if unit.verdict == "red":
            return "unfinished"
        return unit.verdict

    for unit in units:
        if unit.package is not None:
            outcomes.append(
                StepOutcome(
                    unit.record,
                    unit.package.path,
                    _verdict_for(unit, unit.package.path),
                    footprint=unit.footprint,
                )
            )
            continue
        record = unit.record
        if record.extensions:
            target_pkgs = unit.subset if unit.subset is not None else ctx.judged
            seen_targets: set[str] = set()
            matched_any = False
            for package in target_pkgs:
                if not judges_unit(record, package):
                    continue
                if record.phase != "test" and package.path in ctx.test_only_packages:
                    continue
                matched_any = True
                seen_targets.add(package.path)
                if not option_value(record, package, "enabled") or not reads_files(
                    record, ctx, (package.path,)
                ):
                    outcomes.append(StepOutcome(record, package.path, "skipped"))
                else:
                    outcomes.append(
                        StepOutcome(
                            record, package.path, _verdict_for(unit, package.path)
                        )
                    )
            from livery.workshop._ci_context import run_context
            from livery.workshop._runners import suite_runs_on_leg

            suite = (
                workspace_suite(ctx.root)
                if suite_runs_on_leg(ctx.root, run=run_context())
                else None
            )
            if (
                suite is not None
                and suite.path not in seen_targets
                and judges_unit(record, suite)
                and (unit.subset is None or record.phase == "test")
            ):
                matched_any = True
                if not option_value(record, suite, "enabled") or not reads_files(
                    record, ctx, (suite.path,)
                ):
                    outcomes.append(StepOutcome(record, suite.path, "skipped"))
                else:
                    outcomes.append(
                        StepOutcome(record, suite.path, _verdict_for(unit, suite.path))
                    )
            if not matched_any:
                outcomes.append(StepOutcome(record, ".", unit.verdict))
        else:
            outcomes.append(StepOutcome(record, ".", unit.verdict))


#: Deferred ``sync`` steps already executed in this process:
#: ``(resolved_root, step_name, package_path_or_empty)``.
_DEFERRED_SYNC_DONE: set[tuple[Path, str, str]] = set()


def reset_deferred_sync() -> None:
    """Clear the per-process record of completed deferred sync steps."""
    _DEFERRED_SYNC_DONE.clear()


def _extension_closure(name: str) -> frozenset[str]:
    """*name* and every extension it transitively requires."""
    from livery.workshop._extensions import installed_declaration

    seen: set[str] = set()
    stack = [name]
    while stack:
        current = stack.pop()
        if not current or current in seen:
            continue
        seen.add(current)
        decl = installed_declaration(current)
        if decl is not None:
            stack.extend(decl.requires)
    return frozenset(seen)


def _sync_step_tools(record: StepRecord) -> tuple[str, ...]:
    """Return toolroom tools required by a sync step or its owning extension."""
    from livery.workshop._extensions import installed_declaration
    from livery.workshop._steps import BASE_EXTENSION

    if record.tools:
        return record.tools
    if record.extension and record.extension != BASE_EXTENSION:
        decl = installed_declaration(record.extension)
        if decl is not None and decl.tools:
            return decl.tools
    return ()


def _sync_tools_omitted(step_tools: tuple[str, ...]) -> bool:
    """Whether the active CI tool filter omits any tool in *step_tools*."""
    if not step_tools:
        return False
    from livery.workshop._entry import skip_tools, sync_tools_subset

    if skip_tools():
        return True
    subset = sync_tools_subset()
    return bool(subset) and any(tool not in subset for tool in step_tools)


def _run_deferred_sync(ctx: PhaseContext, units: Sequence[_Unit]) -> None:
    """Run deferred ``[phases.sync.*]`` steps on demand for active *units*.

    On CI, ``setup.sh`` runs only ``before-venv = true`` sync steps before
    the virtual environment finishes installing. Any remaining sync steps
    (those with ``before_venv = False``) run here right before the units
    that actually need them, scoped strictly to the packages and extensions
    present in *units*.
    """
    if ctx.phase == "sync" or not units:
        return
    from livery.workshop._entry import deferred_sync
    from livery.workshop._steps import BASE_EXTENSION, judges_unit, steps_by_name

    if not deferred_sync():
        return
    deferred = tuple(
        record
        for record in steps_by_name().values()
        if record.phase == "sync" and not record.before_venv
    )
    if not deferred:
        return

    root_key = ctx.root.resolve()
    closures: dict[str, frozenset[str]] = {}

    def _exts_of(record: StepRecord) -> set[str]:
        found = set(record.extensions)
        if record.extension and record.extension != BASE_EXTENSION:
            closure = closures.get(record.extension)
            if closure is None:
                closure = _extension_closure(record.extension)
                closures[record.extension] = closure
            found.update(closure)
        return found

    for sync_record in deferred:
        if _sync_tools_omitted(_sync_step_tools(sync_record)):
            continue
        if sync_record.extensions:
            sync_exts = set(sync_record.extensions)
            if sync_record.extension and sync_record.extension != BASE_EXTENSION:
                sync_exts.add(sync_record.extension)
            active: dict[str, Package] = {}
            for unit in units:
                if not (_exts_of(unit.record) & sync_exts):
                    continue
                if unit.package is not None:
                    if judges_unit(sync_record, unit.package):
                        active[unit.package.path] = unit.package
                else:
                    target_pkgs = unit.subset if unit.subset is not None else ctx.judged
                    for pkg in target_pkgs:
                        if judges_unit(sync_record, pkg):
                            active[pkg.path] = pkg
            if active:
                from livery.workshop._graph import dependencies_closure
                from livery.workshop._packages import discover_packages

                universe = ctx.packages
                known = {pkg.path for pkg in universe}
                if any(
                    edge.kind in ("runtime", "build", "tool") and edge.path not in known
                    for pkg in active.values()
                    for edge in pkg.depends
                ):
                    by_path = {pkg.path: pkg for pkg in discover_packages(ctx.root)}
                    by_path.update({pkg.path: pkg for pkg in universe})
                    universe = tuple(by_path.values())
                for dep in dependencies_closure(universe, set(active)):
                    if judges_unit(sync_record, dep):
                        active.setdefault(dep.path, dep)
            pending = tuple(
                pkg
                for path, pkg in active.items()
                if (root_key, sync_record.name, path) not in _DEFERRED_SYNC_DONE
            )
            if not pending:
                continue
            sync_ctx = PhaseContext(
                root=ctx.root,
                packages=pending,
                phase="sync",
                offline=ctx.offline,
            )
            walk_steps(sync_ctx, (sync_record,))
            for pkg in pending:
                _DEFERRED_SYNC_DONE.add((root_key, sync_record.name, pkg.path))
        else:
            if (root_key, sync_record.name, "") in _DEFERRED_SYNC_DONE:
                continue
            if (
                sync_record.extension
                and sync_record.extension != BASE_EXTENSION
                and not any(
                    sync_record.extension in _exts_of(unit.record) for unit in units
                )
            ):
                continue
            sync_ctx = PhaseContext(
                root=ctx.root,
                packages=ctx.packages,
                phase="sync",
                offline=ctx.offline,
            )
            walk_steps(sync_ctx, (sync_record,))
            _DEFERRED_SYNC_DONE.add((root_key, sync_record.name, ""))


def run_registered(ctx: PhaseContext) -> PhaseContext:
    """Run the steps registered for the phase *ctx* names, through the walk.

    The steps the mount registered for ``ctx.phase``, in registration
    order: each listed extension's own, and those of the
    ``[for.<target>]`` tables that apply. They run as `walk_steps` runs
    any steps, so a phase the gate never runs, one declared with
    ``gated = false``, runs this way over the workspace its context
    names. A workspace step that names extensions runs once while a
    package the context judges holds one of them; while none does, a
    line says so and the step does not run. A phase with no registered
    step runs nothing.

    Returns:
        The context the steps shared.

    Raises:
        PhaseError: when *ctx* names no phase, or one nobody declares.
        Exception: the first failing step's, raised again once every
            step ran.
    """
    running, _idle = _registered(ctx)
    return walk_steps(ctx, running)


def run_registered_filtered(
    ctx: PhaseContext, *, before_venv: bool | None = None
) -> PhaseContext:
    """Run registered steps for ``ctx.phase``, filtered by ``before_venv``."""
    running, _idle = _registered(ctx, before_venv=before_venv)
    return walk_steps(ctx, running)


def _registered(
    ctx: PhaseContext, *, before_venv: bool | None = None
) -> tuple[tuple[StepRecord, ...], tuple[StepRecord, ...]]:
    """The steps registered for ``ctx.phase``: those that run, and those that do not.

    A workspace step that names extensions runs while a package the
    context judges holds one of them, and a line says so for each one
    that does not.

    Raises:
        PhaseError: when *ctx* names no phase.
    """
    from livery.workshop._steps import PACKAGE, judges_unit, steps_by_name

    if not ctx.phase:
        raise PhaseError(
            "a run of the registered steps names its phase, and this context names none"
        )
    running: list[StepRecord] = []
    idle: list[StepRecord] = []
    for record in steps_by_name().values():
        if record.phase != ctx.phase:
            continue
        if before_venv is not None and record.before_venv is not before_venv:
            continue
        if ctx.phase == "sync" and _sync_tools_omitted(_sync_step_tools(record)):
            idle.append(record)
            continue
        named = record.scope != PACKAGE and bool(record.extensions)
        if named and not any(judges_unit(record, unit) for unit in ctx.judged):
            wanted = " or ".join(record.extensions)
            print(f"  {record.name}: no package holds {wanted}; not run")
            idle.append(record)
            continue
        running.append(record)
    return tuple(running), tuple(idle)


#: The record of what each phase's last run through `run_phase` declared
#: it writes: the checkout's own state, never committed.
OUTPUTS_RECORD = ".workshop/state/outputs.json"

#: The prefix of an output that names a path in each package.
IN_EACH_PACKAGE = "package/"


def output_refusal(output: str) -> str:
    """Why *output* cannot name what a step writes, or ``""`` when it can.

    An output is a path relative to the workspace root, or
    ``package/<path>`` for that path in each package; a directory ends
    in ``/``. It lies below the root, or below the package, and it is
    never ``docs/`` itself, the root's or a package's, which holds the
    authored pages. The text completes a sentence about the output.
    """
    import re

    inner = output.removeprefix(IN_EACH_PACKAGE)
    where = "each package" if inner != output else "the root"
    parts = tuple(part for part in inner.split("/") if part not in ("", "."))
    if (
        "\\" in output
        or inner.startswith("/")
        or re.match(r"[A-Za-z]:", inner)
        or ".." in parts
    ):
        return (
            f"names {output!r}, which leaves the root; an output is a path below"
            " the root, or package/<path> for the path in each package"
        )
    if not parts:
        return f"names {output!r}, {where} itself; an output is a path below it"
    if parts == ("docs",):
        tree = "each package's" if inner != output else "the root's"
        return (
            f"names {output!r}, {tree} docs/ itself, which holds the authored"
            " pages; an output is a path below it"
        )
    return ""


def _outputs_held(root: Path) -> dict[str, tuple[str, ...]]:
    """Each phase's outputs, as its last run through `run_phase` recorded them.

    A record that cannot be read, or holds another shape, records
    nothing: the next run writes it again.
    """
    import json

    try:
        held = json.loads((root / OUTPUTS_RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(held, dict) or held.get("schema") != 1:
        return {}
    phases = held.get("phases")
    if not isinstance(phases, dict):
        return {}
    return {
        phase: tuple(output for output in listed if isinstance(output, str))
        for phase, listed in cast("dict[str, object]", phases).items()
        if isinstance(listed, list)
    }


def _remove_outputs(
    root: Path,
    phase: str,
    running: tuple[str, ...],
    idle: tuple[str, ...],
    packages: tuple[Package, ...],
) -> None:
    """Remove what no running step of *phase* writes, and record what they do.

    Each output the phase's last run recorded, or a registered step
    that does not run declares, goes unless a running step declares
    it; one line names each path removed. The record then holds the
    running steps' outputs.
    """
    import json
    import shutil

    held = _outputs_held(root)
    kept = set(running)
    stale = [
        output
        for output in dict.fromkeys((*held.get(phase, ()), *idle))
        if output not in kept and not output_refusal(output)
    ]
    for output in stale:
        inner = output.removeprefix(IN_EACH_PACKAGE)
        homes = [p.directory for p in packages] if inner != output else [root]
        for home in homes:
            path = home / inner
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)
            else:
                continue
            shown = path.relative_to(root).as_posix() + (
                "/" if output.endswith("/") else ""
            )
            print(f"  removed {shown}: no running step of the {phase} phase writes it")
    recorded = tuple(sorted(kept))
    if held.get(phase, ()) == recorded:
        return
    held[phase] = recorded
    path = root / OUTPUTS_RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema": 1,
        "phases": {name: list(held[name]) for name in sorted(held) if held[name]},
    }
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def run_phase(root: Path, phase: str, *, outputs: Iterable[str] = ()) -> PhaseContext:
    """Run a phase the gate never runs over the workspace at *root*; the shared context.

    The steps the listed extensions register for *phase*, their own and
    those of the ``[for.<target>]`` tables that apply, run side by side
    through the walk every phase runs through, each workspace step once
    and each package step once per package whose set holds an
    extension it names. A workspace step that names extensions runs
    while a package holds one of them; while none does, a line says so
    and the step does not run. A phase with no registered step runs
    nothing.

    Before the steps run, the paths a step declares under ``outputs``
    are settled: each one the phase's last run recorded, or a step that
    does not run now declares, is removed unless a step that runs now
    declares it, and a line names each path removed. So a step that
    stops running, its extension unlisted or no longer installed or the
    step turned off, leaves nothing behind wherever it wrote, and a
    running step finds its own output as it left it. The record lives
    in the checkout's ``.workshop/state/``.

    Args:
        root: The workspace root.
        phase: The phase, one declared with ``gated = false``.
        outputs: Paths this run writes that no step declares, such as
            those of the verbs a step runs: each in the shape a step
            declares one, and removed and recorded as a running step's
            are.

    Returns:
        The context the steps shared.

    Raises:
        PhaseError: when nobody declares *phase*, naming the declared
            phases; when the gate runs it; or when an output in
            *outputs* is not a path below the root, or names ``docs/``
            itself.
        Exception: the first failing step's, raised again once every
            step ran.
    """
    from livery.workshop._extensions import installed_set
    from livery.workshop._packages import discover_packages

    spec = phase_spec(phase, within=frozenset(installed_set(root)))
    if spec.gated:
        raise PhaseError(
            f"the gate runs the {phase} phase; run_phase runs a phase declared"
            " with gated = false, and run_phase_over runs a gated phase's steps"
            " over named packages"
        )
    given = tuple(outputs)
    for output in given:
        refusal = output_refusal(output)
        if refusal:
            raise PhaseError(f"an output of the {phase} phase {refusal}")
    ctx = PhaseContext(root=root, packages=discover_packages(root), phase=phase)
    running, idle = _registered(ctx)
    _remove_outputs(
        root,
        phase,
        (*(o for record in running for o in record.outputs), *given),
        tuple(o for record in idle for o in record.outputs),
        ctx.packages,
    )
    return walk_steps(ctx, running)


def _judge_inputs(
    given: Mapping[str, Mapping[str, object]],
    where: str,
    *,
    within: frozenset[str] | None = None,
) -> None:
    """Refuse an undeclared phase, a key it does not take, or a mistyped value."""
    for phase, keys in given.items():
        engine = phase_spec(phase, within=within).keys
        for key, value in keys.items():
            if key not in engine:
                known = ", ".join(sorted(engine)) or "nothing"
                raise PhaseError(
                    f"{where}the engine gives {key} to the {phase} phase, which takes"
                    f" {known} from it"
                )
            if not _holds(engine[key], value):
                raise PhaseError(
                    f"{where}the engine gives {key} to the {phase} phase as"
                    f" {type(value).__name__}, which the phase takes as {engine[key]}"
                )


def _filter_missing_inputs(
    units: list[_Unit], *, outcomes: list[StepOutcome] | None = None
) -> list[_Unit]:
    """Drop units whose declared ``reads`` lack an active provider in their phase."""
    grouped: dict[tuple[str, str], list[_Unit]] = {}
    for unit in units:
        unit_key = unit.package.path if unit.package is not None else ""
        grouped.setdefault((unit.record.phase, unit_key), []).append(unit)
    dropped: set[int] = set()
    for (phase, _unit_key), group in grouped.items():
        if not any(unit.record.reads for unit in group):
            continue
        engine_keys = phase_spec(phase).keys
        _active, skipped = missing_inputs([unit.record for unit in group], engine_keys)
        for unit in group:
            missing = skipped.get(unit.record.name)
            if missing is None:
                continue
            dropped.add(id(unit))
            if unit.package is not None:
                print(
                    f"  {unit.record.name}: {unit.package.path} skips"
                    f" (no provider for {', '.join(missing)})"
                )
                target = unit.package.path
            else:
                print(
                    f"  {unit.record.name}: skips"
                    f" (no provider for {', '.join(missing)})"
                )
                target = "."
            if outcomes is not None:
                outcomes.append(StepOutcome(unit.record, target, "skipped"))
    return [unit for unit in units if id(unit) not in dropped]


def _prerequisite_needs_rerun(
    ctx: PhaseContext,
    prereq: StepRecord,
    consumer: StepRecord,
    package: Package | None,
) -> bool:
    """Whether proved prerequisite *prereq* must re-run before *consumer*."""
    from livery.workshop._queries import COMPILE_COMMANDS, answer

    if prereq.phase == consumer.phase and any(
        key in consumer.reads for key, _kind in prereq.provides
    ):
        return True
    if prereq.provides:
        return True
    if prereq.outputs:
        for output in prereq.outputs:
            inner = output.removeprefix(IN_EACH_PACKAGE)
            if inner != output:
                if package is not None and not (package.directory / inner).exists():
                    return True
            elif not (ctx.root / inner).exists():
                return True
        return False
    if prereq.phase == "build" and package is not None:
        if consumer.phase in ("build", "test"):
            return True
        database = answer(package, COMPILE_COMMANDS)
        return database is None or not database.is_file()
    return False


def _unskip_needed_prerequisites(
    ctx: PhaseContext,
    ordered: tuple[StepRecord, ...],
    skip_units: frozenset[str],
    *,
    given: Mapping[str, Mapping[str, object]],
) -> frozenset[str]:
    """Remove proved prerequisites from *skip_units* when a running step needs them."""
    from livery.workshop._steps import (
        PACKAGE,
        judges_package,
        judges_unit,
        members,
        option_value,
        reads_files,
    )

    by_name = {
        rec.name: rec
        for rec in ordered
        if rec.run is not None and serves(rec, given.get(rec.phase, {}))
    }
    providers = _providers(by_name.values())
    pkg_by_path = {pkg.path: pkg for pkg in ctx.judged}
    pkg_members = members(ctx)

    active: set[tuple[str, str]] = set()
    for rec in by_name.values():
        if rec.scope != PACKAGE:
            if ctx.is_test_routes_only and rec.phase != "test":
                continue
            if rec.extensions:
                for pkg in ctx.judged:
                    if not judges_unit(rec, pkg):
                        continue
                    if rec.phase != "test" and pkg.path in ctx.test_only_packages:
                        continue
                    if f"{rec.name}@{pkg.path}" not in skip_units:
                        active.add((rec.name, pkg.path))
            elif f"{rec.name}@." not in skip_units:
                active.add((rec.name, "."))
        else:
            for pkg in pkg_members:
                if not judges_package(rec, ctx, pkg):
                    continue
                if f"{rec.name}@{pkg.path}" in skip_units:
                    continue
                if not reads_files(rec, ctx, (pkg.path,)):
                    continue
                if not option_value(rec, pkg, "enabled"):
                    continue
                active.add((rec.name, pkg.path))

    kept_skip = set(skip_units)
    frontier = list(active)
    while frontier:
        name, target = frontier.pop()
        consumer = by_name.get(name)
        if consumer is None:
            continue
        target_pkg = pkg_by_path.get(target)
        earlier_names = _earlier(consumer, by_name, providers, after=True)
        for prereq_name in earlier_names:
            prereq = by_name.get(prereq_name)
            if prereq is None:
                continue
            prereq_target = target if prereq.scope == PACKAGE else "."
            uid = f"{prereq_name}@{prereq_target}"
            if uid not in kept_skip:
                continue
            if _prerequisite_needs_rerun(ctx, prereq, consumer, target_pkg):
                kept_skip.discard(uid)
                pair = (prereq_name, prereq_target)
                if pair not in active:
                    active.add(pair)
                    frontier.append(pair)
    return frozenset(kept_skip)


def _link(units: list[_Unit], ordered: tuple[StepRecord, ...], *, after: bool) -> None:
    """Give each of *units* the units it waits on: its earlier steps, same package.

    A package unit waits on an earlier step's unit of its own package,
    and on a workspace unit; a workspace unit waits on every unit of
    an earlier step.
    """
    by_name = {record.name: record for record in ordered}
    providers = _providers(ordered)
    by_record: dict[str, list[_Unit]] = {}
    for unit in units:
        by_record.setdefault(unit.record.name, []).append(unit)
    for unit in units:
        for name in sorted(_earlier(unit.record, by_name, providers, after=after)):
            for other in by_record.get(name, ()):
                same = (
                    unit.package is None
                    or other.package is None
                    or unit.package.path == other.package.path
                )
                if same:
                    unit.needs.append(other)


#: Per-unit skip flag set when a step body explicitly decides it judged nothing.
_UNIT_SKIPPED: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "_UNIT_SKIPPED", default=None
)

#: Per-target verdict map populated by multi-package workspace steps (e.g. test steps).
_UNIT_TARGET_VERDICTS: contextvars.ContextVar[dict[str, str] | None] = (
    contextvars.ContextVar("_UNIT_TARGET_VERDICTS", default=None)
)

#: Verdict severity order when merging multiple batches for the same target.
_VERDICT_RANK: Mapping[str, int] = {
    "skipped": 0,
    "green": 1,
    "unfinished": 2,
    "red": 3,
}


def mark_unit_skipped() -> None:
    """Mark the currently executing unit ``skipped`` instead of ``green``."""
    flag = _UNIT_SKIPPED.get()
    if flag is not None:
        flag[0] = True


def record_target_verdicts(verdicts: Mapping[str, str]) -> None:
    """Record per-target verdicts for the currently executing multi-package step.

    Merges into the active unit's map using severity order
    ``red > unfinished > green > skipped`` so one failing package in a
    multi-package step marks only that package ``red`` while passing siblings
    keep ``green``.
    """
    held = _UNIT_TARGET_VERDICTS.get()
    if held is None:
        return
    for target, verdict in verdicts.items():
        prev = held.get(target)
        if prev is None or _VERDICT_RANK.get(verdict, 0) >= _VERDICT_RANK.get(prev, 0):
            held[target] = verdict


def _resolved(unit: _Unit, fixing: bool) -> Callable[[PhaseContext], None]:
    """The body *unit* runs, its module imported now, on the calling thread.

    A declared step names its function, imported when it is first
    called; the walk imports every step's module before the block
    starts, so no two steps import at once, and a module that fails to
    import names its step before any step runs.
    """
    from livery.workshop._declaration import Reference

    body = unit.record.fix if fixing else unit.record.run
    assert body is not None  # a unit is built for a step with a body alone
    if isinstance(body, Reference):
        return cast("Callable[[PhaseContext], None]", body.resolve())
    return body


def _body(
    ctx: PhaseContext,
    unit: _Unit,
    body: Callable[..., Any],
    *,
    fixing: bool = False,
) -> Callable[[], Generator[None, Any, None]]:
    """The footman step's body for *unit*: wait for what it needs, then run *body*.

    A generator, so each wait is a checkpoint where footman cancels
    the step; the unit is marked done however the body ends, so a unit
    waiting on it never waits past its end.
    """
    from livery.workshop import _sdk_host
    from livery.workshop._composition import extension_set
    from livery.workshop._tools import VERDICT_PHASES

    record = unit.record

    def run() -> Generator[None, Any, None]:
        try:
            for need in unit.needs:
                while not need.done.wait(_POLL_SECONDS):
                    yield
            failed = [need for need in unit.needs if need.failed]
            if failed:
                # Said here as well as refused: the block raises the
                # earlier failure, and this reason rides the record.
                unit.verdict = "skipped"
                reason = f"{unit.title}: not run, since {failed[0].title} failed"
                print(f"  {reason}")
                fail(reason)
            if unit.package is not None:
                view = ctx.for_package(unit.package)
            elif unit.subset is not None:
                view = replace(ctx, subset=unit.subset)
            else:
                view = ctx
            view = replace(view, step=record.name, phase=record.phase)
            if unit.package is not None:
                held = extension_set(unit.package)
                matched = " and ".join(n for n in record.extensions if n in held)
                print(
                    f"  {record.name}: {unit.package.path} runs (a {matched} package)"
                )
            skipped_flag = [False]
            target_verdicts: dict[str, str] = {}
            token = _UNIT_SKIPPED.set(skipped_flag)
            verdicts_token = _UNIT_TARGET_VERDICTS.set(target_verdicts)
            try:
                if record.phase in VERDICT_PHASES:
                    with _verdict_step_env(ctx.root, record):
                        unit.footprint = _sdk_host.invoke_step_body(
                            view, record, body, fixing=fixing
                        )
                else:
                    unit.footprint = _sdk_host.invoke_step_body(
                        view, record, body, fixing=fixing
                    )
            finally:
                _UNIT_SKIPPED.reset(token)
                _UNIT_TARGET_VERDICTS.reset(verdicts_token)
                if target_verdicts:
                    unit.target_verdicts.update(target_verdicts)
            unit.verdict = "skipped" if skipped_flag[0] else "green"
        except (KeyboardInterrupt, GeneratorExit):
            unit.failed = True
            unit.verdict = "unfinished"
            raise
        except BaseException:
            unit.failed = True
            if unit.verdict != "skipped":
                unit.verdict = "red"
            raise
        finally:
            unit.done.set()

    return run


_ACTIVE_STEP_ENV: contextvars.ContextVar[dict[str, str] | None] = (
    contextvars.ContextVar("_ACTIVE_STEP_ENV", default=None)
)


def active_step_env() -> Mapping[str, str] | None:
    """Return the active isolated step environment in a verdict step, or ``None``."""
    return _ACTIVE_STEP_ENV.get()


@contextlib.contextmanager
def _verdict_step_env(root: Path, record: StepRecord) -> Generator[dict[str, str]]:
    """Activate `hermetic_step_env` for *record* on the current step worker thread."""
    import livery.footman as footman
    from livery.workshop._env_tasks import hermetic_step_env

    found_host = footman.host()
    in_run = found_host is not None and (found_host.active or found_host.in_task)
    held = _ACTIVE_STEP_ENV.get()
    if held is not None:
        base: Mapping[str, str] = held
    elif in_run:
        base = footman.current().env
    else:
        base = os.environ
    isolated = hermetic_step_env(root, base, record=record)
    token = _ACTIVE_STEP_ENV.set(isolated)
    try:
        if in_run:
            ctx = footman.current()
            saved_env = ctx.env
            ctx.env = isolated
            try:
                yield isolated
            finally:
                ctx.env = saved_env
        else:
            yield isolated
    finally:
        _ACTIVE_STEP_ENV.reset(token)
