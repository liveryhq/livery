"""The step registry: what the quality gate runs, one record per step.

A step is one tool's judgment over the workspace or over one
package: a formatter's pass, the render drift comparison, ctest
over a native member. Each is a [livery.workshop._steps.StepRecord][]
registered through [livery.workshop._steps.register_step][], and
the gate is the walk over the registry: every applicable step
green, the exit code the verdict. The workshop registers the
builtin records at import; an extension's records register at
mount, after them and in composition order, each extension after
the ones it requires, ties alphabetical, and re-registering a name
replaces the record.

A step names the extensions whose packages it judges, and a package
holding none of them skips it by name: a C++ member is formatted over
its recipe by a python formatter and over its sources by clang-format
because each step names an extension it holds. The phases the
registry knows are the ones its steps name, so they are what the
listed extensions register.

A step is named by its phase and its name in the phase,
``test.pytest``. The phase is a declared one
([livery.workshop._phases.declared_phases][]), and a step of a phase
nobody declares refuses naming the declared ones. A phase that
declares a verb is a verb and every step a sub-task of it, made by
[livery.workshop._steps.generate_verbs][] from the registry: ``fm
test`` runs the test phase's steps and ``fm test.pytest`` the one;
the gate runs the steps of the phases that declare themselves gated.

The gate runs the registered steps through the one walk
([livery.workshop._phases.walk_steps][]), each a footman step: the
rewriters one at a time before any judge reads the tree
([livery.workshop._steps.rewriters][]), then every judge in one
block ([livery.workshop._steps.judges][]), each with its own record.
A step that must follow another on the same package, a build after
its configure, names it in ``after``: the walk starts it once the
earlier one ran, and the gate brings the earlier one in
([livery.workshop._steps.with_earlier][]).
"""

from __future__ import annotations

import inspect
import os
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from livery import git
from livery.footman import Group, doc, fail, prog, root_group
from livery.workshop._fragment_engine import (
    Fragment,
    normalize_step_fragments,
    verify_step_fragments,
)
from livery.workshop._variants import DEFAULT as DEFAULT_VARIANTS

if TYPE_CHECKING:
    from livery.workshop._categories import CategoryRule
    from livery.workshop._influence import Changes, InputEntry, Inputs, Selection
    from livery.workshop._packages import Package
    from livery.workshop._phases import PhaseContext
    from livery.workshop._words import Words

#: A step's scope: the whole workspace in one run, one package at a time,
#: or engine-discovered and sharded units.
WORKSPACE = "workspace"
PACKAGE = "package"
UNIT = "unit"

#: How a workspace step narrows under a package-scoped gate.
PATHS = "paths"
PACKAGES = "packages"
NONE = "none"

#: The extension the builtin records belong to.
BASE_EXTENSION = "livery.workshop"


@dataclass(frozen=True)
class Option:
    """One option a package may set on a step, in the step's own table.

    The table is ``[phases.<phase>.<step>]``, the step's address; a
    ``[phases.<phase>]`` table sets an option on every step of the
    phase.

    Attributes:
        name: The option's key, kebab-case.
        kind: ``bool``, ``str``, ``int`` or ``strs``, a list of
            strings; a value of another type refuses naming the option.
        default: What the step reads when the package says nothing.
        doc: One line saying what the option changes.
    """

    name: str
    kind: str
    default: object
    doc: str = ""


#: Every step carries this option: a package that turns a step off
#: is skipped by name in the gate's output.
ENABLED = Option("enabled", "bool", True, "whether the step judges this package")

#: Every step carries this option in the root contract: with ``ci = false``
#: the gate runs the step at a desk, and no CI run runs it or installs its tools.
CI = Option("ci", "bool", True, "whether the gate runs the step in CI")


@dataclass(frozen=True)
class UnitsQuery:
    """Declarative unit discovery query specification on a `StepRecord`."""

    query: str
    batch: bool = False


@dataclass(frozen=True)
class StepRecord:
    """One step, completely.

    A step's name is its phase and its name in the phase,
    ``test.pytest``: the verb ``fm test.pytest``, the
    ``[phases.test.pytest]`` table of its options, the gate's lines,
    and every lookup use it. An extension declares the step in its
    ``[phases.<phase>.<step>]`` table.

    Attributes:
        step: The step's name in its phase, as its sub-task names it
            under the phase's verb: ``pytest`` in ``fm test.pytest``.
        phase: The phase the step belongs to: ``format``, ``lint``,
            ``typecheck``, ``typecomplete``, ``test``, ``build``,
            ``drift``, ``provenance`` or ``layering``, a declared
            phase a verb is generated from.
        run: The judging callable, called with the run's
            [livery.workshop.PhaseContext][]: the engine running the
            step's words or a reference to its code; a refusal is its
            verdict.
        scope: ``workspace`` for a step that judges the whole in one
            run, ``package`` for one that judges one package at a
            time.
        narrowing: How a workspace step narrows under a scoped gate:
            ``paths`` (the subset's directories), ``packages`` (the
            subset's members) or ``none`` (the whole is always
            judged). A package step narrows by its packages. No
            declaration names it: the reader derives it, ``paths``
            for a template with ``{paths}``, ``packages`` for a
            workspace step in code with no ``inputs``, ``none``
            otherwise ([livery.workshop._declaration.read][]).
        fix: The rewriting callable when the tool can rewrite, run
            serially before any judge under ``--fix``; None for a
            step that only judges.
        extensions: The extensions whose packages the step judges: a
            package whose set holds one of them
            ([livery.workshop._composition.extension_set][]). A package step
            runs per such member; a workspace step names them so its
            tools and claims reach those packages, or leaves them empty.
        tests_only: Whether a package step still runs when the
            package's change is confined to its tests. A build and
            the tests do; a formatter does not.
        reads_dependencies: Whether a package unit of the step depends
            on its package's upstream workspace dependencies. True by
            default; single-package formatters and AST linters that
            never inspect upstream packages declare False.
        variants: The dimensions the step's verdict varies over
            (livery.workshop._variants): ``os`` and ``python`` by
            default, and none for a step that says the same everywhere.
            CI runs the step once per combination its legs have, and a
            proof counts wherever those dimensions agree.
        inputs: The files a workspace step reads, so a run judges it
            only when one of them, or what widens it, changed, and then
            only the changed ones when it judges per file
            ([livery.workshop._influence.Inputs][]). None for a step
            that narrows by its packages alone.
        after: The steps this one runs after, by name: a build
            after its configure, a ctest after its build. The walk
            starts this one once each of them ran for the same
            package, and the gate's walk brings them in
            ([livery.workshop._steps.with_earlier][]).
        before: The steps this one runs before, by name: an editable
            extension build before the test runner that imports it.
            Symmetric with ``after`` without coupling the later step's
            extension to this one.
        extension: The extension that registered the step, named when a
            narrowing is printed.
        tools: The tools the step runs, as the tool profile names
            them, ``("clang_format",)``; each reaches the profile while a
            package the step judges exists, naming ``step <name>`` as its
            site, and leaves it when the step is unregistered.
        options: The options a package may set under
            ``[phases.<phase>.<step>]``; ``enabled`` is every step's.
        fragments: The configuration the render manages for the
            step, one per rendered file it has something to say in;
            composed in step-name order, judged by the drift gate,
            gone from the next render with the record.
        claims: The categories the step judges, each with the rules
            it withholds there and the suffixes it reads; a step
            judges every file its claims reach and no other, and a
            tool with per-file ignores renders its ignores from them.
        flags: The command-line flags the step reads, from `FLAGS`:
            ``trigger`` for a step that selects tests by CI trigger,
            ``shard`` for a step that runs its share of a sharded
            check leg, and so runs on every shard; a step without it
            runs on the first shard alone
            ([livery.workshop._steps.on_this_shard][]). A generated
            verb offers the flags its steps declare, and ``--fix``
            with ``--safe-fix`` where a step has a fix mode.
        arguments: Whether the step hands the tool it wraps the words
            after ``--`` on its own verb (``fm test.pytest -- -k name``),
            which it reads from [livery.workshop.PhaseContext][]'s
            ``arguments``. A step that wraps no tool leaves it off, and
            its verb refuses them. No declaration names it: the reader
            derives it, on for a template with ``{arguments}`` and for
            a step in code that names ``tools``.
        words: The step's words when it is declared in words, which
            ``fm explain`` prints and the conformance kit judges; None
            for a step whose ``main`` is code.
        provides: The context keys the step writes inside its phase,
            each to its type name; a step of one phase reads what
            another provides.
        reads: The context keys the step reads inside its phase.
        isolated: Whether the step serves the phase's isolated side
            (True), from a copy of the sources in a fresh environment,
            or its tree side (False); None serves both. The walk runs
            the step on the side the engine gives the phase
            ([livery.workshop._phases.serves][]), and the gate gives
            the tree side.
        enabled: Whether the step registers while its extension is
            listed. An extension declares False for a step a workspace
            turns on at the step's address in the root contract,
            ``[phases.<phase>.<step>] enabled = true``.
        outputs: The paths the step writes, each relative to the root
            or ``package/<path>`` for the path in each package. When
            [livery.workshop._phases.run_phase][] runs the step's phase, an
            output no running step declares is removed first, so a step
            that stops running leaves nothing behind wherever it wrote.
        before_venv: Whether a ``sync``-phase step must run before the
            workspace virtual environment finishes installing (for
            example native dependency providers). False by default, so
            CI defers it until a job runs packages holding its extension.

    """

    step: str
    phase: str
    run: Callable[[PhaseContext], None]
    scope: str = WORKSPACE
    narrowing: str = NONE
    fix: Callable[[PhaseContext], None] | None = None
    extensions: tuple[str, ...] = ()
    tests_only: bool = False
    inputs: Inputs | None = None
    after: tuple[str, ...] = ()
    before: tuple[str, ...] = ()
    extension: str = BASE_EXTENSION
    tools: tuple[str, ...] = ()
    options: tuple[Option, ...] = ()
    fragments: tuple[Fragment, ...] = ()
    flags: tuple[str, ...] = ()
    arguments: bool = False
    words: Words | None = None
    provides: tuple[tuple[str, str], ...] = ()
    reads: tuple[str, ...] = ()
    isolated: bool | None = None
    enabled: bool = True
    outputs: tuple[str, ...] = ()
    reads_dependencies: bool = True
    dependency_surface: str = "source"
    variants: tuple[str, ...] = DEFAULT_VARIANTS
    before_venv: bool = False
    units: Any = None

    @property
    def name(self) -> str:
        """The step's name: its phase and its name in the phase, ``test.pytest``."""
        return f"{self.phase}.{self.step}"

    @property
    def category_reads(self) -> tuple[InputEntry, ...]:
        """The category entries of ``inputs.reads``, for package-scoped steps."""
        if self.inputs is None:
            return ()
        return tuple(entry for entry in self.inputs.reads if entry.category)


_STEPS: dict[str, StepRecord] = {}


#: The command-line flags a step may read, beyond the fix modes:
#: ``trigger``, the CI trigger whose tests the step selects.
FLAGS = ("trigger",)


def register_step(record: StepRecord, *, within: frozenset[str] | None = None) -> None:
    """Register *record*; a name already registered is replaced.

    The mount registers each step a listed extension declares.
    Replacing is how an extension swaps the step at an address, and
    how a test injects a fake; a package step names at least one
    extension, since a step that judges packages and applies to none
    never runs. The step's address, ``<phase>.<step>``, is a task's
    address, so a dot inside the phase or the step's name refuses, and
    a step named ``default`` refuses (that address is the phase verb's
    own).
    """
    from livery.workshop import _phases

    for part in (record.phase, record.step):
        if not part or "." in part:
            fail(
                f"step {record.name!r}: a phase and a step's name are one word"
                f" each, not {part!r}; the step answers to <phase>.<step>"
            )
    base = _phases.base_phases()
    if record.phase in base:
        declared = base
    else:
        hint = (
            within
            if within is not None
            else frozenset(
                name
                for name in (record.extension, *record.extensions, record.phase)
                if name and name != BASE_EXTENSION
            )
        )
        declared = (
            _phases._declared_phases_in(hint)  # pyright: ignore[reportPrivateUsage]
            if hint
            else base
        )
        if record.phase not in declared:
            declared = _phases.declared_phases()
    if record.phase not in declared:
        fail(
            f"step {record.name!r}: {record.phase} is not a declared phase; the"
            f" phases are {', '.join(declared)}"
        )
    if record.step == "default":
        fail(
            f"step {record.name!r}: {record.name} is the address of the"
            f" {record.phase} verb itself; name the step by its tool"
        )
    held = _STEPS.get(record.name)
    if held is not None and held.extension != record.extension:
        # Two extensions declaring one step: the requiring extension wins,
        # and unrelated extensions refuse naming both.
        from livery.workshop._extensions import (
            _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        )
        from livery.workshop_sdk import nearest_extensions

        winners = nearest_extensions(
            (held.extension, record.extension), _requires_lookup()
        )
        if winners == (held.extension,):
            return
        if winners != (record.extension,):
            fail(
                f"step {record.name} is declared by both {held.extension} and"
                f" {record.extension}; neither requires the other"
            )
    if record.scope not in (WORKSPACE, PACKAGE, UNIT):
        fail(
            f"step {record.name!r}: scope is {WORKSPACE!r}, {PACKAGE!r} or {UNIT!r},"
            f" not {record.scope!r}"
        )
    if record.scope == UNIT and record.units is None:
        fail(
            f"step {record.name!r}: scope = {UNIT!r} requires units"
            " (module:function or {{ query = '<name>' }})"
        )
    unknown = [flag for flag in record.flags if flag not in FLAGS]
    if unknown:
        fail(
            f"step {record.name!r} reads {', '.join(unknown)}, which no verb"
            f" offers; the flags are {', '.join(FLAGS)}"
        )
    if record.narrowing not in (PATHS, PACKAGES, NONE):
        fail(
            f"step {record.name!r}: narrowing is {PATHS!r}, {PACKAGES!r} or"
            f" {NONE!r}, not {record.narrowing!r}"
        )
    if record.scope == PACKAGE and not record.extensions:
        fail(
            f"step {record.name!r} judges packages and names no extension: a"
            " package step judges the packages whose set holds one it names"
        )
    try:
        verify_step_fragments(record.fragments, record.name)
    except ValueError as error:
        fail(str(error))
    if record.fragments:
        record = replace(
            record,
            fragments=normalize_step_fragments(
                record.fragments, owner=record.extension, step=record.name
            ),
        )
    from livery.workshop._categories import known_categories, known_channels
    from livery.workshop._influence import NAMED_SETS

    if record.inputs is not None:
        known = known_categories()
        channels = known_channels()
        for entry in (*record.inputs.reads, *record.inputs.widens):
            if entry.category and entry.category not in known:
                fail(
                    f"step {record.name!r} names category {entry.category!r}, which"
                    " no category table knows; the categories are"
                    f" {', '.join(sorted(known))}"
                )
            if entry.channel and entry.channel not in channels:
                fail(
                    f"step {record.name!r} names channel {entry.channel!r}, which"
                    " no channel rule defines; the channels are"
                    f" {', '.join(sorted(channels))}"
                )
            if entry.set and entry.set not in NAMED_SETS:
                fail(
                    f"step {record.name!r} names set {entry.set!r}, which is not a"
                    f" named set; the sets are {', '.join(sorted(NAMED_SETS))}"
                )
    _STEPS[record.name] = record


def _typed(option: Option, value: object) -> bool:
    if option.kind == "strs":
        return isinstance(value, list) and all(
            isinstance(item, str) for item in cast("list[object]", value)
        )
    expected = {"bool": bool, "str": str, "int": int}[option.kind]
    if option.kind == "int" and isinstance(value, bool):
        return False
    return isinstance(value, expected)


def option_addresses(record: StepRecord) -> tuple[str, ...]:
    """The tables that reach *record*'s options, shallowest first.

    ``phases.<phase>``, the phase's table, which reaches every step of
    the phase, then ``phases.<phase>.<step>``, the step's own: the
    later table wins key by key, since it names fewer steps.
    """
    return (f"phases.{record.phase}", f"phases.{record.phase}.{record.step}")


def root_step_options(
    root: Path,
) -> tuple[tuple[str, tuple[tuple[str, object], ...]], ...]:
    """Options set under ``[phases]`` in *root*'s ``workshop.toml``.

    Returns ``(address, ((key, value), ...))`` pairs matching the shape of
    ``Package.step_options``: ``phases.<phase>`` for phase-wide defaults
    and ``phases.<phase>.<step>`` for per-step defaults. Empty when no
    root contract exists.
    """
    from livery.workshop._contract import CONTRACT, load_contract_unjudged

    contract_file = root / CONTRACT
    if not contract_file.is_file():
        return ()
    contract = load_contract_unjudged(contract_file)
    phases_table = contract.get("phases") or {}
    if not isinstance(phases_table, Mapping):
        return ()
    options: list[tuple[str, tuple[tuple[str, object], ...]]] = []
    for phase, table in phases_table.items():
        if not isinstance(table, Mapping):
            continue
        own = tuple(
            (str(key), value)
            for key, value in table.items()
            if not isinstance(value, Mapping)
        )
        if own or not table:
            options.append((f"phases.{phase}", own))
        options.extend(
            (
                f"phases.{phase}.{step}",
                tuple((str(key), value) for key, value in nested.items()),
            )
            for step, nested in table.items()
            if isinstance(nested, Mapping)
        )
    return tuple(options)


def root_option_value(
    record: StepRecord,
    root: Path | None,
    name: str,
    *,
    root_tables: Mapping[str, tuple[tuple[str, object], ...]] | None = None,
) -> object:
    """What *root*'s contract sets for *record*'s option *name*, or its default.

    Cascades root ``[phases.<phase>]`` then root ``[phases.<phase>.<step>]``;
    the deeper table wins key by key. Refuses an undeclared option or a value
    of the wrong type.
    """
    declared = {option.name: option for option in (*record.options, ENABLED)}
    if name not in declared:
        fail(
            f"step {record.name!r} declares no option {name!r}; its options are"
            f" {', '.join(declared)}"
        )
    option = declared[name]
    found: object = option.default
    if root_tables is not None:
        tables = root_tables
    elif root is not None:
        tables = dict(root_step_options(root))
    else:
        return found
    for address in option_addresses(record):
        for key, value in tables.get(address, ()):
            if key != name:
                continue
            if not _typed(option, value):
                fail(
                    f"workshop.toml: [{address}] {name} is {option.kind}, not {value!r}"
                )
            found = value
    return found


def off_in_ci(record: StepRecord, root: Path) -> bool:
    """Whether *root*'s contract keeps *record* out of CI with ``ci = false``.

    Reads root ``[phases.<phase>]`` then root ``[phases.<phase>.<step>]``,
    the deeper table winning. The answer is the same at a desk and in CI, so
    a plan computed anywhere matches the run it plans.
    """
    tables = dict(root_step_options(root))
    runs: object = CI.default
    for address in option_addresses(record):
        runs = dict(tables.get(address, ())).get(CI.name, runs)
    return runs is False


def option_value(
    record: StepRecord,
    package: Package,
    name: str,
    *,
    root_tables: Mapping[str, tuple[tuple[str, object], ...]] | None = None,
) -> object:
    """What *package* sets for *record*'s option *name*, or the root/step default.

    Cascades root ``[phases.<phase>]`` -> root ``[phases.<phase>.<step>]``
    -> package ``[phases.<phase>]`` -> package ``[phases.<phase>.<step>]``
    ([livery.workshop._steps.option_addresses][]). Refuses an option
    the record does not declare and a value of the wrong type, naming
    the record's options.
    """
    declared = {option.name: option for option in (*record.options, ENABLED)}
    if name not in declared:
        fail(
            f"step {record.name!r} declares no option {name!r}; its options are"
            f" {', '.join(declared)}"
        )
    option = declared[name]
    if root_tables is not None:
        root: Path | None = None
    else:
        try:
            root = package.root
        except ValueError:
            root = None
    found: object = root_option_value(record, root, name, root_tables=root_tables)
    tables = dict(package.step_options)
    for address in option_addresses(record):
        for key, value in tables.get(address, ()):
            if key != name:
                continue
            if not _typed(option, value):
                fail(
                    f"{package.path}/workshop.toml: [{address}] {name} is"
                    f" {option.kind}, not {value!r}"
                )
            found = value
    return found


def render_step_options(
    root: Path,
    *,
    packages: tuple[Package, ...] | None = None,
) -> tuple[
    dict[str, dict[str, object]],
    dict[str, dict[str, dict[str, list[str]]]],
]:
    """Workspace-level step option defaults and per-package boolean overrides.

    Returns ``(defaults, overrides)`` for templates rendered from *root*:

    - *defaults* maps ``"<phase>.<step>"`` to ``{option_name: root_value}``
      for every step declaring options in the workspace's installed set or
      registered steps.
    - *overrides* maps ``"<phase>.<step>"`` to
      ``{option_name: {"true": [...], "false": [...]}}`` naming each judged
      member's ``package.path`` whose effective boolean option differs from
      the workspace default.
    """
    from livery.workshop._contract import CONTRACT
    from livery.workshop._extensions import (
        _declared_steps,  # pyright: ignore[reportPrivateUsage]
        _readable,  # pyright: ignore[reportPrivateUsage]
        installed_set,
    )
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )

    records: dict[str, StepRecord] = dict(_STEPS)
    if (root / CONTRACT).is_file():
        installed = installed_set(root)
        scope = frozenset(installed)
        for ext in installed:
            found = _readable(ext, within=scope)
            if found is None:
                continue
            for record in _declared_steps(found):
                records.setdefault(record.name, record)

    root_tables = dict(root_step_options(root))
    if packages is not None:
        active_packages = packages
    else:
        has_pkg_dirs = any(
            (root / pkg_root).is_dir() for pkg_root in package_roots(root)
        )
        active_packages = (
            discover_packages(root)
            if (has_pkg_dirs or is_sparse_checkout(root))
            else ()
        )
    pkg_tables_by_path = {pkg.path: dict(pkg.step_options) for pkg in active_packages}
    defaults: dict[str, dict[str, object]] = {}
    overrides: dict[str, dict[str, dict[str, list[str]]]] = {}
    for name, record in sorted(records.items()):
        if not record.options:
            continue
        step_defaults: dict[str, object] = {}
        step_overrides: dict[str, dict[str, list[str]]] = {}
        addresses = option_addresses(record)
        for option in record.options:
            ws_val: object = option.default
            for address in addresses:
                for key, value in root_tables.get(address, ()):
                    if key != option.name:
                        continue
                    if not _typed(option, value):
                        fail(
                            f"workshop.toml: [{address}] {option.name} is"
                            f" {option.kind}, not {value!r}"
                        )
                    ws_val = value
            step_defaults[option.name] = ws_val
            if option.kind == "bool":
                true_pkgs: list[str] = []
                false_pkgs: list[str] = []
                for package in active_packages:
                    if not judges_unit(record, package):
                        continue
                    pkg_val: object = ws_val
                    pkg_tables = pkg_tables_by_path[package.path]
                    for address in addresses:
                        for key, value in pkg_tables.get(address, ()):
                            if key != option.name:
                                continue
                            if not _typed(option, value):
                                fail(
                                    f"{package.path}/workshop.toml: [{address}]"
                                    f" {option.name} is {option.kind}, not {value!r}"
                                )
                            pkg_val = value
                    if pkg_val != ws_val:
                        (true_pkgs if pkg_val else false_pkgs).append(package.path)
                if true_pkgs or false_pkgs:
                    step_overrides[option.name] = {
                        "true": true_pkgs,
                        "false": false_pkgs,
                    }
        defaults[name] = step_defaults
        if step_overrides:
            overrides[name] = step_overrides
    return defaults, overrides


def _reached(address: str) -> tuple[StepRecord, ...]:
    """The registered steps a table *address* reaches.

    ``phases.<phase>`` reaches every step of the phase, and
    ``phases.<phase>.<step>`` the one step.
    """
    _kind, _, rest = address.partition(".")
    phase, _, step = rest.partition(".")
    return tuple(
        r for r in _STEPS.values() if r.phase == phase and (not step or r.step == step)
    )


def _declared_off_records(root: Path) -> dict[str, StepRecord]:
    """Steps declared ``enabled = false`` by listed extensions at *root*."""
    from livery.workshop._extensions import (
        _declared_steps,  # pyright: ignore[reportPrivateUsage]
        _readable,  # pyright: ignore[reportPrivateUsage]
        extension_names,
    )

    listed = extension_names(root)
    scope = frozenset(listed)
    found: dict[str, StepRecord] = {}
    for ext in listed:
        decl = _readable(ext, within=scope)
        if decl is None:
            continue
        for record in _declared_steps(decl):
            if not record.enabled:
                found[record.name] = record
    return found


def _validate_option_tables(
    where: str,
    step_options: tuple[tuple[str, tuple[tuple[str, object], ...]], ...],
    known: tuple[str, ...],
    *,
    declared_off: Mapping[str, StepRecord] | None = None,
    universal: tuple[Option, ...] = (ENABLED,),
) -> list[str]:
    """Validate ``[phases.*]`` option tables for *where* (root or package contract).

    *universal* holds the options every step carries there.
    """
    problems: list[str] = []
    for address, options in step_options:
        reached = _reached(address)
        if not reached:
            _kind, _, rest = address.partition(".")
            if "." in rest:
                off_record = declared_off.get(rest) if declared_off else None
                if off_record is not None:
                    reached = (off_record,)
                else:
                    problems.append(
                        f"{where}: [{address}] reaches no registered step; the"
                        f" steps are {', '.join(sorted(_STEPS))}"
                    )
                    continue
            else:
                problems.append(
                    f"{where}: [{address}] names no phase a registered step"
                    f" has; the phases are {', '.join(known)}"
                )
                continue
        declared: dict[str, Option] = {option.name: option for option in universal}
        for record in reached:
            declared.update({option.name: option for option in record.options})
        for key, value in options:
            option = declared.get(key)
            if option is None:
                problems.append(
                    f"{where}: [{address}] sets {key!r}, which no step it"
                    f" reaches declares; their options are"
                    f" {', '.join(sorted(declared))}"
                )
            elif not _typed(option, value):
                problems.append(
                    f"{where}: [{address}] {key} is {option.kind}, not {value!r}"
                )
    return problems


def _contract_phase_options(
    contract: Mapping[str, Any],
) -> tuple[tuple[str, tuple[tuple[str, object], ...]], ...]:
    """Extract ``phases.*`` option tables from a parsed contract mapping."""
    phases_tbl = contract.get("phases")
    if not isinstance(phases_tbl, Mapping):
        return ()
    options: list[tuple[str, tuple[tuple[str, object], ...]]] = []
    for phase, table in phases_tbl.items():
        if not isinstance(table, Mapping):
            continue
        own = tuple(
            (str(key), value)
            for key, value in table.items()
            if not isinstance(value, dict)
        )
        if own or not table:
            options.append((f"phases.{phase}", own))
        options.extend(
            (
                f"phases.{phase}.{step}",
                tuple((str(key), value) for key, value in nested.items()),
            )
            for step, nested in table.items()
            if isinstance(nested, dict)
        )
    return tuple(options)


def option_problems(
    packages: tuple[Package, ...], *, root: Path | None = None
) -> list[str]:
    """Every option table or key no registered step takes, one line each.

    Read by ``layering.graph``, so a root or package contract that addresses
    a phase or a step that does not exist, or sets an option none of the
    steps it reaches declares, is refused with the vocabulary named.
    """
    from livery.workshop._contract import CONTRACT, load_contract, read_package_contract

    problems: list[str] = []
    known = phases()
    if root is None and packages:
        try:
            root = packages[0].root
        except ValueError:
            root = None
    declared_off: dict[str, StepRecord] | None = None
    has_subtrees = False
    if root is not None:
        declared_off = _declared_off_records(root)
        root_options = root_step_options(root)
        if root_options:
            problems.extend(
                _validate_option_tables(
                    "workshop.toml",
                    root_options,
                    known,
                    declared_off=declared_off,
                    universal=(ENABLED, CI),
                )
            )
        root_file = root / CONTRACT
        if root_file.is_file():
            raw_subtrees = load_contract(root_file).get("subtrees")
            if isinstance(raw_subtrees, Mapping) and raw_subtrees:
                has_subtrees = True
                for prefix, sub_tbl in raw_subtrees.items():
                    if not isinstance(sub_tbl, Mapping):
                        continue
                    sub_opts = _contract_phase_options(sub_tbl)
                    if sub_opts:
                        problems.extend(
                            _validate_option_tables(
                                f'workshop.toml [subtrees."{prefix}"]',
                                sub_opts,
                                known,
                                declared_off=declared_off,
                            )
                        )
    for package in packages:
        pkg_opts = (
            _contract_phase_options(read_package_contract(package))
            if has_subtrees
            else package.step_options
        )
        problems.extend(
            _validate_option_tables(
                f"{package.path}/workshop.toml",
                pkg_opts,
                known,
            )
        )
    return problems


def disabled_in(record: StepRecord, package: Package) -> str:
    """Which contract file disabled *record* for *package*."""
    from livery.workshop._contract import (
        CONTRACT,
        effective_package_contract,
        read_package_contract,
    )

    source = f"{package.path}/workshop.toml"
    try:
        root: Path | None = package.root
    except ValueError:
        root = None
    addresses = option_addresses(record)
    if root is not None:
        root_tables = dict(root_step_options(root))
        for address in addresses:
            for key, value in root_tables.get(address, ()):
                if key == "enabled" and isinstance(value, bool):
                    source = "workshop.toml"
        if (root / CONTRACT).is_file():
            pre_pkg_tables = dict(
                _contract_phase_options(
                    effective_package_contract(root, package, include_package=False)
                )
            )
            for address in addresses:
                for key, value in pre_pkg_tables.get(address, ()):
                    if key == "enabled" and isinstance(value, bool):
                        source = "workshop.toml"
            own_tables = dict(_contract_phase_options(read_package_contract(package)))
            for address in addresses:
                for key, value in own_tables.get(address, ()):
                    if key == "enabled" and isinstance(value, bool):
                        source = f"{package.path}/workshop.toml"
            return source
    pkg_tables = dict(package.step_options)
    for address in addresses:
        for key, value in pkg_tables.get(address, ()):
            if key == "enabled" and isinstance(value, bool):
                source = f"{package.path}/workshop.toml"
    return source


def enabled(name: str, packages: tuple[Package, ...]) -> tuple[Package, ...]:
    """*packages* minus those that turned the step *name* off, each skip printed."""
    record = step_for(name)
    root_tables_by_root: dict[Path, dict[str, tuple[tuple[str, object], ...]]] = {}
    kept: list[Package] = []
    for package in packages:
        try:
            ws_root: Path | None = package.root
        except ValueError:
            ws_root = None
        if ws_root is not None:
            rt = root_tables_by_root.get(ws_root)
            if rt is None:
                rt = dict(root_step_options(ws_root))
                root_tables_by_root[ws_root] = rt
        else:
            rt = None
        if option_value(record, package, "enabled", root_tables=rt):
            kept.append(package)
        else:
            source = disabled_in(record, package)
            print(f"  {name}: {package.path} skips (turned off in {source})")
    return tuple(kept)


def tools_for(extensions: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """The tools the steps judging packages that hold *extensions* run.

    Each as a ``(tool, step)`` pair. A step judges such a package
    when it names one of *extensions* or names none (judging the
    workspace whole).
    """
    held = set(extensions)
    found: list[tuple[str, str]] = []
    for record in _STEPS.values():
        if not record.extensions or held & set(record.extensions):
            found.extend((tool, record.name) for tool in record.tools)
    return tuple(found)


def unregister_step(name: str) -> None:
    """Drop the step *name*; unknown names refuse naming the registry."""
    if name not in _STEPS:
        fail(f"{name!r} is not a registered step; steps: {', '.join(_STEPS)}")
    del _STEPS[name]


def narrowings() -> tuple[str, ...]:
    """The gate's lines naming each step an extension registered.

    A step the base did not register names its extension. Empty for the
    base alone.
    """
    return tuple(
        f"  {record.name}: registered by {record.extension}"
        for record in _STEPS.values()
        if record.extension != BASE_EXTENSION
    )


def step_names() -> tuple[str, ...]:
    """Every registered step, in registration order."""
    return tuple(_STEPS)


def snapshot(*, initial: bool = False) -> dict[str, StepRecord]:
    """The registry's state, for [livery.workshop._steps.restore][] to put back.

    With *initial*, the state importing this module leaves instead: the
    builtin steps alone, as a process starts with them.
    """
    return dict(_BUILTIN_STATE if initial else _STEPS)


def restore(state: dict[str, StepRecord]) -> None:
    """Put the registry back to *state*."""
    _STEPS.clear()
    _STEPS.update(state)


def _uses_change_selection(record: StepRecord) -> bool:
    """Whether *record* selects by changed files rather than by packages."""
    return (
        record.inputs is not None
        and record.scope in (WORKSPACE, UNIT)
        and record.words is None
        and not record.extensions
    )


def _reaches(entry: InputEntry, relative: str) -> bool:
    """Whether the entry admits the file's suffix; no suffixes admits every file."""
    return not entry.suffixes or PurePosixPath(relative).suffix in entry.suffixes


def _admits(entry: InputEntry, pattern: str) -> bool:
    """Whether a category pattern can name a file the entry reads.

    A pattern ending in a literal suffix outside the entry's, cpp's
    ``tests/**/*.cpp`` against a python entry, renders no ignore; a
    directory pattern renders as it is, since the tool reads only its
    own files under it.
    """
    return not PurePosixPath(pattern).suffix or _reaches(entry, pattern)


def _package_files(package: Package) -> tuple[str, ...]:
    """The files git holds under the package: tracked, or untracked and not ignored.

    Sorted, relative to the package. A build tree or a cache under the
    package is ignored, so no entry reaches it; a tracked file deleted
    from the tree is left out.
    """
    names = git.ls_files(package.directory, others=True)
    return tuple(name for name in names if (package.directory / name).is_file())


def judged_files(record: StepRecord, package: Package) -> tuple[str, ...]:
    """The files of *package* the step's category reads reach, relative to it, sorted.

    Every file git holds under the package directory is categorised
    and kept when a category read names its category and admits its suffix; a
    record without category reads judges nothing by this measure, which is
    what a step that runs a tool over directories looks like from
    here.
    """
    from livery.workshop._categories import category_of

    entries = record.category_reads
    if not entries or not package.directory.is_dir():
        return ()
    found: list[str] = []
    for relative in _package_files(package):
        category = category_of(package, relative).name
        if any(e.category == category and _reaches(e, relative) for e in entries):
            found.append(relative)
    return tuple(found)


def claimants(package: Package, path: str) -> tuple[str, ...]:
    """The package-scoped steps whose inputs reach *path* in *package*, sorted."""
    from livery.workshop._categories import category_of

    category = category_of(package, path).name
    names = []
    for record in _STEPS.values():
        if _uses_change_selection(record):
            continue
        entries = record.category_reads
        if not any(e.category == category and _reaches(e, path) for e in entries):
            continue
        if record.extensions and not _applies(record, package):
            continue
        names.append(record.name)
    return tuple(sorted(names))


def readers_of(root: Path, path: str) -> tuple[str, ...]:
    """The workspace change-selected steps whose ``inputs.reads`` reach *path*."""
    from livery.workshop._influence import reads as inputs_read

    names = [
        record.name
        for record in _STEPS.values()
        if _uses_change_selection(record)
        and record.inputs is not None
        and inputs_read(record.inputs, root, path)
    ]
    return tuple(sorted(names))


def per_file_ignores(
    held: Iterable[Iterable[str]],
    *,
    roots: Iterable[str] = (PACKAGES,),
) -> list[tuple[str, tuple[str, ...]]]:
    """The per-file ignores the inputs render, pattern to rule codes, sorted.

    *held* is each set of extensions a present package holds. For
    each set, every category read of a step that judges a package
    holding it and withholds rules on a category maps to that
    category's patterns in the tables that answer for such a package,
    each under ``<root>/**/`` for every configured package root. For the
    workspace's own unit, every step's category reads map to its table's
    patterns as they are. Two steps reading one category under different
    rules land in one entry with both sets.
    """
    from livery.workshop._categories import category_rules, workspace_rules

    pkg_roots = tuple(roots) or (PACKAGES,)
    table: dict[str, set[str]] = {}
    units: list[tuple[frozenset[str] | None, tuple[CategoryRule, ...], str]] = []
    for listed in held:
        names = tuple(listed)
        rules = category_rules(names)
        for pkg_root in pkg_roots:
            units.append((frozenset(names), rules, f"{pkg_root}/**/"))
    units.append((None, workspace_rules(), ""))
    for holding, rules, prefix in units:
        for record in _STEPS.values():
            if holding is not None and not judges_extensions(record, holding):
                continue
            for entry in record.category_reads:
                if not entry.ignore:
                    continue
                for rule in rules:
                    if rule.category != entry.category or rule.pattern == "**":
                        continue
                    if not _admits(entry, rule.pattern):
                        continue
                    table.setdefault(prefix + rule.pattern, set()).update(entry.ignore)
    return [(pattern, tuple(sorted(codes))) for pattern, codes in sorted(table.items())]


def steps_by_name() -> dict[str, StepRecord]:
    """Every registered record by name, in registration order."""
    return dict(_STEPS)


def answering(address: str) -> str | None:
    """The step answering to *address*, its name; None when none is registered."""
    return address if address in _STEPS else None


def step_for(name: str) -> StepRecord:
    """The step named *name*, ``test.pytest``.

    Refusal names the registry.
    """
    if name not in _STEPS:
        fail(f"{name!r} is not a registered step; steps: {', '.join(_STEPS)}")
    return _STEPS[name]


def phases() -> tuple[str, ...]:
    """The phases the registered steps belong to, sorted."""
    return tuple(sorted({r.phase for r in _STEPS.values()}))


def judges_extensions(record: StepRecord, extensions: Iterable[str]) -> bool:
    """Whether *record* judges a package holding *extensions*.

    A step that names no extensions judges every package; one that
    names some judges a package holding one of them.
    """
    return not record.extensions or bool(set(record.extensions) & set(extensions))


def judges_unit(record: StepRecord, unit: Package) -> bool:
    """Whether *record* judges *unit*, by the extensions the unit holds.

    A member holds its set, and the workspace's own tests hold the
    root's set (`extension_set`). A step that names no extension judges
    every unit; one that names some judges a unit holding one of them.
    """
    from livery.workshop._composition import extension_set

    return judges_extensions(record, extension_set(unit))


def judged_by(
    record: StepRecord, packages: tuple[Package, ...], *, quiet: bool = False
) -> tuple[Package, ...]:
    """The *packages* *record* judges, by the extensions they hold; each other skips.

    A package holding none of the step's extensions prints a skip
    naming the step, the package and the extensions, so a narrowed gate
    is visible in the output and never passes silently. *quiet* counts
    without printing.
    """
    kept: list[Package] = []
    for package in packages:
        if judges_unit(record, package):
            kept.append(package)
        elif not quiet:
            wanted = " or ".join(record.extensions)
            print(f"  {record.name}: {package.path} skips (not a {wanted} package)")
    return tuple(kept)


def _applies(record: StepRecord, package: Package) -> bool:
    """Whether a package step judges *package*, by the extensions it holds."""
    from livery.workshop._composition import extension_set

    return bool(set(record.extensions) & set(extension_set(package)))


def judges_package(record: StepRecord, ctx: PhaseContext, package: Package) -> bool:
    """Whether the package step *record* runs over *package* in this run.

    The package holds an extension the step names; a change confined
    to the package's tests leaves the step out unless it is tests-only
    ([livery.workshop._steps.StepRecord][]). A package included solely
    via ``[[ci.test-routes]]`` on this leg runs only ``test``-phase steps.
    """
    if record.phase != "test" and package.path in ctx.test_only_packages:
        return False
    tests_only = ctx.scoped and package.path in ctx.tests
    return (
        record.scope == PACKAGE
        and _applies(record, package)
        and (record.tests_only or not tests_only)
    )


def members(ctx: PhaseContext) -> tuple[Package, ...]:
    """The packages under judgment that are members: every one but the tests unit."""
    from livery.workshop._packages import WORKSPACE_TESTS

    return tuple(package for package in ctx.judged if package.path != WORKSPACE_TESTS)


def members_for_step(ctx: PhaseContext, record: StepRecord) -> tuple[Package, ...]:
    """Judged members eligible for *record* (surface and test-route scoped)."""
    from livery.workshop._packages import WORKSPACE_TESTS

    base_subset = (
        ctx.interface_subset
        if record.dependency_surface == "interface" and ctx.interface_subset is not None
        else ctx.subset
    )
    judged = ctx.packages if base_subset is None else base_subset
    all_members = tuple(
        package for package in judged if package.path != WORKSPACE_TESTS
    )
    if record.phase == "test" or not ctx.test_only_packages:
        return all_members
    return tuple(p for p in all_members if p.path not in ctx.test_only_packages)


def _makes_verb(phase: str, *, within: frozenset[str] | None = None) -> bool:
    """Whether *phase* gets a verb: it declares one."""
    from livery.workshop import _phases

    spec = _phases.base_phases().get(phase)
    if spec is None and within is not None:
        spec = _phases.declared_phases(within).get(phase)
    if spec is None:
        spec = _phases.declared_phases().get(phase)
    return spec is None or spec.verb


def verb_tree(
    *, within: frozenset[str] | None = None
) -> dict[str, dict[str, StepRecord]]:
    """Each phase's steps by name, sorted: the verbs the registry generates.

    A phase that declares no verb is left out.
    """
    tree: dict[str, dict[str, StepRecord]] = {}
    for record in _STEPS.values():
        if _makes_verb(record.phase, within=within):
            tree.setdefault(record.phase, {})[record.step] = record
    return {phase: dict(sorted(steps.items())) for phase, steps in sorted(tree.items())}


#: The verb functions the generator made. Footman shares a task's
#: function when it copies a tree into a project, so the function is
#: how a later generation knows a verb as its own: its own it remakes
#: or removes, and any other task at an address serves that address.
_MADE: weakref.WeakSet[Callable[..., None]] = weakref.WeakSet()


def split_arguments(paths: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """A verb's positional words as its paths, then the words after ``--``.

    footman hands a task's variadic parameter the words after ``--``
    too, last, and names them through ``passthrough()``.
    """
    from livery.footman import passthrough

    after = tuple(passthrough())
    if after and paths[-len(after) :] == after:
        return paths[: -len(after)], after
    return paths, after


def _run_named(
    names: tuple[str, ...],
    words: tuple[str, ...],
    *,
    refusal: str,
    fix: bool = False,
    safe_fix: bool = False,
    trigger: str = "",
    shard: str = "",
) -> None:
    from livery.workshop import _quality

    paths, arguments = split_arguments(words)
    if arguments and refusal:
        fail(refusal)
    _quality.run_steps(
        names,
        paths,
        fix=fix,
        safe_fix=safe_fix,
        trigger=trigger,
        shard=shard,
        arguments=arguments,
    )


#: A generated verb's paths and flags, each with its help text. They live at
#: module level because footman reads a task's annotations in its
#: module's namespace: a name local to the function making the verb
#: does not resolve there, and the flag's value would arrive as text.
_Paths = Annotated[
    str, doc("the files or directories to check; the workspace when none")
]
_Fix = Annotated[bool, doc("rewrite what the steps can, then judge the rest")]
_SafeFix = Annotated[bool, doc("fix, removing no code: safe for an edit in flight")]
_Trigger = Annotated[
    str, doc("select this CI trigger's tests: pull-request, merge, scheduled, release")
]
_Shard = Annotated[
    str, doc("run this shard's share of a sharded check leg: <i>of<n>, such as 2of4")
]


def _verb(
    select: Callable[[], tuple[str, ...]],
    *,
    fixes: bool,
    flags: frozenset[str],
    what: str,
    refusal: str = "",
    sharded: bool = False,
) -> Callable[..., None]:
    """A verb over the steps *select* names, offering exactly the flags they read.

    ``--fix`` and ``--safe-fix`` where a step can fix, ``--trigger`` where one
    reads it (*flags*, from `FLAGS`), and ``--shard`` where a step decomposes
    into units (*sharded*); the
    paths narrow the run to those files. The words after ``--`` reach
    the step's tool, unless *refusal* says why this verb takes none.
    One body per set of flags, because footman reads a verb's flags
    from its signature, and a signature is written, not computed.
    """

    def run(
        paths: tuple[str, ...],
        *,
        fix: bool = False,
        safe_fix: bool = False,
        trigger: str = "",
        shard: str = "",
    ) -> None:
        _run_named(
            select(),
            paths,
            refusal=refusal,
            fix=fix,
            safe_fix=safe_fix,
            trigger=trigger,
            shard=shard,
        )

    def bare(*paths: _Paths) -> None:
        run(paths)

    def with_trigger(*paths: _Paths, trigger: _Trigger = "") -> None:
        run(paths, trigger=trigger)

    def with_shard(*paths: _Paths, shard: _Shard = "") -> None:
        run(paths, shard=shard)

    def with_trigger_and_shard(
        *paths: _Paths, trigger: _Trigger = "", shard: _Shard = ""
    ) -> None:
        run(paths, trigger=trigger, shard=shard)

    def with_fix(*paths: _Paths, fix: _Fix = False, safe_fix: _SafeFix = False) -> None:
        run(paths, fix=fix, safe_fix=safe_fix)

    def with_fix_and_trigger(
        *paths: _Paths,
        fix: _Fix = False,
        safe_fix: _SafeFix = False,
        trigger: _Trigger = "",
    ) -> None:
        run(paths, fix=fix, safe_fix=safe_fix, trigger=trigger)

    def with_fix_and_shard(
        *paths: _Paths,
        fix: _Fix = False,
        safe_fix: _SafeFix = False,
        shard: _Shard = "",
    ) -> None:
        run(paths, fix=fix, safe_fix=safe_fix, shard=shard)

    def with_fix_trigger_and_shard(
        *paths: _Paths,
        fix: _Fix = False,
        safe_fix: _SafeFix = False,
        trigger: _Trigger = "",
        shard: _Shard = "",
    ) -> None:
        run(paths, fix=fix, safe_fix=safe_fix, trigger=trigger, shard=shard)

    bodies: dict[tuple[bool, bool, bool], Callable[..., None]] = {
        (False, False, False): bare,
        (False, True, False): with_trigger,
        (False, False, True): with_shard,
        (False, True, True): with_trigger_and_shard,
        (True, False, False): with_fix,
        (True, True, False): with_fix_and_trigger,
        (True, False, True): with_fix_and_shard,
        (True, True, True): with_fix_trigger_and_shard,
    }
    chosen = bodies[(fixes, "trigger" in flags, sharded)]
    chosen.__doc__ = what
    _MADE.add(chosen)
    return chosen


def _steps_of(phase: str) -> Callable[[], tuple[str, ...]]:
    """Every registered step of *phase*, read when the verb runs."""

    def select() -> tuple[str, ...]:
        return tuple(record.name for record in _STEPS.values() if record.phase == phase)

    return select


def _one_step(name: str) -> Callable[[], tuple[str, ...]]:
    def select() -> tuple[str, ...]:
        return (name,)

    return select


def _is_made(task: Callable[..., object]) -> bool:
    """Whether the generator made *task*, through the function footman wraps."""
    return inspect.unwrap(task) in _MADE


def _flags_of(task: Callable[..., object]) -> frozenset[str]:
    """The flags a verb offers: its keyword parameters."""
    return frozenset(
        name
        for name, parameter in inspect.signature(task).parameters.items()
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY
    )


def _place(
    parent: Group,
    key: str,
    verb: Callable[..., None],
    *,
    effect: Literal["action", "query", "derivation"] | None = None,
) -> None:
    """Put *verb* at *key* in *parent*, unless a verb that serves it is there.

    A verb the generator made is remade when its flags changed, so a
    step registered later that fixes or reads the point reaches its
    phase's verb; any other task at the address is left alone.
    """
    existing = parent.tasks.get(key)
    if existing is not None:
        if not _is_made(existing) or _flags_of(existing) == _flags_of(verb):
            return
        del parent.tasks[key]
    if key == "default":
        parent.default(effect=effect)(verb)
    else:
        parent.task(name=key, effect=effect)(verb)


def _prune(target: Group, tree: Mapping[str, Mapping[str, StepRecord]]) -> None:
    """Remove the verbs the generator made whose steps are gone.

    A phase with no step left loses its verb, and its group when that
    leaves the group empty; a task another extension put there stays.
    """
    for phase, parent in list(target.groups.items()):
        steps = tree.get(phase, {})
        removed = False
        for key, task in list(parent.tasks.items()):
            kept = bool(steps) if key == "default" else key in steps
            if _is_made(task) and not kept:
                del parent.tasks[key]
                removed = True
        if removed and not parent.tasks and not parent.groups:
            del target.groups[phase]


def generate_verbs(
    into: Group | None = None, *, within: frozenset[str] | None = None
) -> None:
    """Make a verb per phase and a sub-task per step, from the registry.

    ``fm test`` runs every step of the test phase and ``fm test.pytest``
    the one, each offering exactly the flags its steps read. A phase
    or a sub-task whose address a verb already holds is served by that
    verb, ``fm provenance``, and nothing is
    made there. Run again after extensions registered or withdrew steps,
    it makes what is new, remakes a verb whose flags changed, and
    removes a verb whose step is gone.
    """
    if into is None:
        # Ensure built-in hand-written phase tasks (`provenance`) claim their
        # root address before generated phase groups are created, regardless
        # of module import order (e.g. a fresh pytest-xdist worker).
        from livery.workshop import _provenance as _provenance_mod

        del _provenance_mod
    target = into if into is not None else root_group
    tree = verb_tree(within=within)
    _prune(target, tree)
    for phase, steps in tree.items():
        if phase in target.tasks:
            continue
        parent = target.groups.get(phase)
        default = None if parent is None else parent.default_task
        # The generator owns the phase's verb in a group it made; a
        # group of another verb's gets no default.
        owned = parent is None or (default is not None and _is_made(default))
        if parent is None:
            parent = target.group(phase, help=f"The {phase} steps, one task each")
        phase_is_query = phase in ("drift", "layering", "security")
        if owned:
            phase_fixes = any(r.fix is not None for r in steps.values())
            _place(
                parent,
                "default",
                _verb(
                    _steps_of(phase),
                    fixes=phase_fixes,
                    flags=frozenset(f for r in steps.values() for f in r.flags),
                    sharded=any(r.scope == UNIT for r in steps.values()),
                    what=f"Run every {phase} step, over the named paths or the"
                    " workspace.",
                    refusal=arguments_refusal(f"{prog()} {phase}", steps.values()),
                ),
                effect="query" if (phase_is_query and not phase_fixes) else None,
            )
        for step, record in steps.items():
            if step in parent.groups:
                continue
            step_fixes = record.fix is not None
            _place(
                parent,
                step,
                _verb(
                    _one_step(record.name),
                    fixes=step_fixes,
                    flags=frozenset(record.flags),
                    sharded=record.scope == UNIT,
                    what=f"Run the {record.name} step alone, over the named paths"
                    " or the workspace"
                    + (
                        "; the words after -- go to its tool."
                        if record.arguments
                        else "."
                    ),
                    refusal=""
                    if record.arguments
                    else f"{record.name} wraps no tool, so it takes no arguments"
                    " after --",
                ),
                effect="query" if (phase_is_query and not step_fixes) else None,
            )


def arguments_refusal(verb: str, records: Iterable[StepRecord]) -> str:
    """Why *verb*, which runs several steps, takes no arguments after ``--``.

    The words after ``--`` are one tool's, so they go to a step's own
    verb; the refusal names those of *records* that take them.
    """
    takers = [f"{prog()} {r.phase}.{r.step}" for r in records if r.arguments]
    named = f": {', '.join(takers)}" if takers else ""
    return (
        f"`{verb}` runs several steps, and the words after -- are one tool's;"
        f" give them to the step's own verb{named}"
    )


def run_step(name: str, ctx: PhaseContext, *, fix: bool = False) -> None:
    """Run the step *name* over *ctx* through the walk: its judge, or its fix mode.

    One step alone ([livery.workshop._phases.walk_steps][]): a workspace
    step runs once, a package step once per package it judges, and
    a step without a fix mode runs nothing in fix mode. The steps
    named in ``after`` are not run first: a caller running several
    steps by hand orders them itself, and the gate's walk brings them
    in ([livery.workshop._steps.with_earlier][]).
    """
    from livery.workshop._phases import walk_steps

    walk_steps(ctx, (step_for(name),), fixing=fix)


def with_earlier(names: tuple[str, ...]) -> tuple[StepRecord, ...]:
    """The records of *names*, and of every step one of them runs after.

    Followed through ``after`` transitively, in registration order,
    so a build's configure joins the walk that judges the build. An
    ``after`` naming a step an installed extension declares and the
    mount did not register orders nothing: clang-tidy's lint runs after
    cmake's configure in a workspace whose packages hold cmake, and
    alone in one whose packages do not.

    Raises:
        Failed: when an ``after`` names a step that neither the base nor
            an installed extension declares, naming the registry.
    """
    wanted = set(names)
    queue = list(names)
    while queue:
        current = queue.pop()
        for earlier in step_for(current).after:
            if earlier in wanted:
                continue
            if earlier not in _STEPS and installed_step(earlier):
                continue
            # A name nothing declares joins the queue, and its lookup
            # refuses naming the registry.
            wanted.add(earlier)
            queue.append(earlier)
        for rec in _STEPS.values():
            if current in rec.before and rec.name not in wanted:
                wanted.add(rec.name)
                queue.append(rec.name)
    return tuple(record for record in _STEPS.values() if record.name in wanted)


def installed_step(name: str) -> bool:
    """Whether an installed extension or the base declares the step *name*.

    *name* is ``<phase>.<step>``. Read from the declarations, so a step
    the mount did not register, one of an extension the workspace does
    not mount, is declared all the same.
    """
    from livery.workshop._declaration import installed_steps

    return any(address.partition(":")[2] == name for address in installed_steps())


def _applies_now(record: StepRecord, ctx: PhaseContext) -> bool:
    if ctx.is_test_routes_only and record.phase != "test":
        return False
    if record.scope in (WORKSPACE, UNIT):
        if record.inputs is not None:
            # Listed, so the walk says when no file it reads changed.
            return True
        # A step without declared inputs narrows by its packages, so a
        # scope that holds none leaves it nothing to judge. Running it
        # would read the empty scope as the whole: the test step would
        # start the whole suite. Named files are a scope of their own,
        # which the step's claims judge.
        if (
            record.phase != "test"
            and ctx.test_only_packages
            and record.extensions
            and not members_for_step(ctx, record)
            and not _workspace_unit(ctx)
        ):
            return False
        return bool(ctx.files) or not (ctx.scoped and not ctx.subset)
    return any(judges_package(record, ctx, p) for p in members(ctx))


def workspace_selected(ctx: PhaseContext) -> tuple[str, ...]:
    """The workspace steps with declared inputs that this run's changes select."""
    return tuple(
        record.name
        for record in _STEPS.values()
        if record.scope in (WORKSPACE, UNIT)
        and record.inputs is not None
        and selected(record, ctx).runs
    )


def selected_files(ctx: PhaseContext) -> frozenset[str] | None:
    """The files the running step judges in this run; None for every file it reads.

    A workspace step that declares ``inputs`` judges, in a run that
    knows what changed, the changed files among its inputs, and what
    its ``widen`` reference adds; in a run that knows nothing of the
    changes, it judges every file it reads, and this is None. The
    context names the running step, so a step asks with the context
    its run was handed.

    Raises:
        Failed: when *ctx* names no step: one built by hand, outside
            a step's run.
    """
    if not ctx.step:
        fail(
            "selected_files() answers for the running step, and this"
            " PhaseContext names none: call it with the context a step's"
            " run is handed, which sets PhaseContext.step"
        )
    return _selected_files(step_for(ctx.step), ctx)


def _selected_files(record: StepRecord, ctx: PhaseContext) -> frozenset[str] | None:
    """The files *record* judges in this run; None for every file it reads."""
    selection = selected(record, ctx)
    return None if selection.whole else frozenset(selection.files)


#: What never counts as a manifest or a composed file's input, though it
#: sits beside them: prose, and the licence.
NOT_INPUTS = (
    "**/*.md",
    "LICENSE",
    "**/LICENSE",
    "LICENSE-MIT",
    "**/LICENSE-MIT",
    "LICENSE-APACHE",
    "**/LICENSE-APACHE",
)


def package_files(root: Path) -> tuple[str, ...]:
    """The files directly in each package's directory, as patterns.

    The contract and the native manifests are among them, whatever the
    package's kind calls its manifest, so the base names none of them.
    """
    from livery.workshop._packages import package_directories

    return tuple(
        f"{directory.relative_to(root).as_posix()}/*"
        for directory in package_directories(root)
    )


def graph_files(root: Path) -> tuple[str, ...]:
    """What the graph is made of: the contracts, the native manifests, a root src/.

    The layering steps over the sources widen on them: a change there
    moves what the rules read, so every source is judged again.
    """
    return ("workshop.toml", "src/**", *package_files(root))


def graph_changed(changes: Changes) -> bool:
    """Tell whether a contract, a native manifest or a root ``src/`` changed.

    A step over a language's sources widens on it through its
    ``widen`` reference, a function of its own extension that calls
    this one: the members, their module roots and what they declare
    come from these files, so a change to one judges every source
    again, as the base's own layering steps do. Prose and the licence
    beside a manifest never count.

    Args:
        changes: What the run changed, as a step's ``widen`` reference
            receives it.

    Returns:
        True when a changed path is the root contract, a file directly
        in a member's directory, or a file under ``src/`` at the root.
    """
    from livery.workshop._categories import matches

    patterns = graph_files(changes.root)
    return any(
        matches(pattern, path)
        for path in changes.paths
        if not any(matches(ignored, path) for ignored in NOT_INPUTS)
        for pattern in patterns
    )


#: The files the generated outputs land in, for every forge: the CI
#: files, the entry script and the code-owners file.
GENERATED = (
    ".github/workflows/*.yml",
    ".gitea/workflows/*.yml",
    ".gitlab-ci.yml",
    "setup.sh",
    ".github/CODEOWNERS",
    ".gitlab/CODEOWNERS",
    ".gitea/CODEOWNERS",
    "CODEOWNERS",
    "docs/CODEOWNERS",
)


def _drift_reads(root: Path) -> tuple[str, ...]:
    """The tracked outputs drift judges: the receipted composed ones and the generated.

    Read from the render's receipts, never by rendering: listing what
    is composed must cost less than composing it.
    """
    from livery.workshop._fragment_engine import read_rendered
    from livery.workshop._packages import package_directories

    found = list(GENERATED)
    found += list(read_rendered(root))
    for directory in package_directories(root):
        home = directory.relative_to(root).as_posix()
        found += [f"{home}/{name}" for name in read_rendered(directory)]
    return tuple(found)


def _drift_widens(root: Path) -> tuple[str, ...]:
    """What every tracked output is made from: contracts, manifests, locks, extensions.

    A listed extension whose sources live in a member package composes
    from them, so a change under them may move any output.
    """
    from livery.workshop._extensions import extension_names, extension_provider
    from livery.workshop._packages import discover_packages
    from livery.workshop._queries import WORKSPACE_LOCKS, QueryError, answer

    packages = discover_packages(root)
    providers = {extension_provider(name, packages) for name in extension_names(root)}
    extra_locks: tuple[str, ...] = ()
    if (root / "workshop.toml").is_file():
        try:
            extra_locks = tuple(h.lock_file for h in answer(root, WORKSPACE_LOCKS))
        except QueryError:
            extra_locks = ()
    return (
        "workshop.toml",
        *package_files(root),
        "uv.lock",
        *extra_locks,
        "toolroom.lock",
        *(f"{provider}/src/**" for provider in sorted(providers) if provider),
    )


def selected(record: StepRecord, ctx: PhaseContext) -> Selection:
    """What *record* judges in this run, by its declared inputs.

    Everything for a step that declares none. The run's changes
    select, or the named files of `fm check <paths>` when there are no
    changes; a run with neither judges everything.
    """
    from livery.workshop._extensions import extension_provider
    from livery.workshop._influence import WHOLE, Changes, select

    if record.inputs is None:
        return WHOLE
    changes = ctx.changes
    if changes is None and ctx.files:
        changes = Changes(ctx.root, ctx.files)
    return select(
        record.inputs,
        changes,
        provider=extension_provider(record.extension, ctx.packages),
        packages=ctx.packages or None,
    )


#: The unit of every file under no package: the root's own files,
#: ``tasks.py`` and the workspace's tests among them.
ROOT_UNIT = "."


def catalogue(ctx: PhaseContext) -> dict[str, tuple[tuple[str, str], ...]] | None:
    """Every file git holds under the root, by unit, each with its category.

    Listed once per walk: tracked files and untracked ones git does not
    ignore, as the tools see them, or the run's named files alone. A
    package's files are relative to it and categorised by the tables of
    the extensions it holds; a file under no package belongs to
    [livery.workshop._steps.ROOT_UNIT], relative to the root and
    categorised by the workspace's table. None when the root is not a
    git checkout, and then every step that applies runs.
    """
    from livery.workshop._categories import category_of
    from livery.workshop._packages import WORKSPACE_TESTS
    from livery.workshop._provenance import unit_of

    if ctx.files:
        names: set[str] = set(ctx.files)
    else:
        try:
            names = set(git.ls_files(ctx.root, others=True))
        except git.GitError:
            return None
    packages = tuple(p for p in ctx.packages if p.path != WORKSPACE_TESTS)
    found: dict[str, list[tuple[str, str]]] = {}
    for name in sorted(names):
        if not (ctx.root / name).is_file():
            continue
        unit, inside = unit_of(ctx.root, packages, name)
        if unit is None:
            continue
        key = unit.path if unit in packages else ROOT_UNIT
        found.setdefault(key, []).append((inside, category_of(unit, inside).name))
    return {key: tuple(files) for key, files in found.items()}


def _scope_units(record: StepRecord, ctx: PhaseContext) -> tuple[str, ...]:
    """The units *record* reads in this run.

    A package step reads the packages it judges. A workspace step
    reads every unit in a whole gate; in a scoped one, the subset's
    packages and the root's own files, since the workspace's tests
    ride every scoped run.
    """
    if record.scope == PACKAGE:
        return tuple(
            package.path
            for package in members(ctx)
            if judges_package(record, ctx, package)
        )
    if ctx.subset is None or ctx.catalogue is None:
        return tuple(ctx.catalogue or ())
    return (*(package.path for package in members_for_step(ctx, record)), ROOT_UNIT)


def _checks_source(record: StepRecord) -> bool:
    """Whether *record* checks ``src`` directories."""
    entries = record.category_reads
    return not entries or any(entry.category == "source" for entry in entries)


def _checks_tests(
    record: StepRecord, root: Path, package: Package | None = None
) -> bool:
    """Whether *record* checks tests for *package* (or the workspace root).

    A step without ``test`` or ``test-support`` category reads never checks
    tests. A step declaring a ``check-tests`` option honors its resolved
    boolean value (cascading root phase/step -> package phase/step).
    """
    from livery.workshop._packages import is_workspace_unit

    entries = record.category_reads
    if entries and not any(
        entry.category in ("test", "test-support") for entry in entries
    ):
        return False
    if any(option.name == "check-tests" for option in record.options):
        if package is not None and not is_workspace_unit(package):
            return bool(option_value(record, package, "check-tests"))
        return bool(root_option_value(record, root, "check-tests"))
    return True


def reads_files(
    record: StepRecord, ctx: PhaseContext, units: tuple[str, ...] | None = None
) -> bool:
    """Whether *record*'s inputs reach a file of *units*, or of its scope in this run.

    A step without inputs reads what its own body decides, and a run
    without a catalogue has no listing to judge by: both answer yes,
    except over named files, which a step without inputs cannot say
    it reads.
    """
    if _uses_change_selection(record):
        if ctx.changes is not None or ctx.files:
            if ctx.files and ctx.safe and not record.category_reads:
                return False
            return selected(record, ctx).runs
        if record.inputs is not None and not all(
            e.category for e in record.inputs.reads
        ):
            return True
    entries = record.category_reads
    reads_tasks = record.inputs is not None and any(
        e.set == "tasks" for e in record.inputs.reads
    )
    if not entries and not reads_tasks:
        return not ctx.files
    if ctx.catalogue is None:
        return True
    from livery.workshop._packages import WORKSPACE_TESTS

    by_path = {package.path: package for package in ctx.packages}
    for unit in units if units is not None else _scope_units(record, ctx):
        pkg = by_path.get(unit)
        tests_on = _checks_tests(record, ctx.root, pkg)
        unit_files = ctx.catalogue.get(unit, ())
        if not unit_files and unit == WORKSPACE_TESTS:
            prefix = f"{WORKSPACE_TESTS}/"
            for relative, category in ctx.catalogue.get(ROOT_UNIT, ()):
                if relative.startswith(prefix):
                    if category in ("test", "test-support") and not tests_on:
                        continue
                    if any(
                        e.category == category and _reaches(e, relative)
                        for e in entries
                    ):
                        return True
                elif (reads_tasks and relative == "tasks.py") or any(
                    e.category == category and e.suffixes and _reaches(e, relative)
                    for e in entries
                ):
                    return True
            continue
        for relative, category in unit_files:
            if category in ("test", "test-support") and not tests_on:
                continue
            if reads_tasks and unit == ROOT_UNIT and relative == "tasks.py":
                return True
            if any(e.category == category and _reaches(e, relative) for e in entries):
                return True
    return False


def claimed_files(
    record: StepRecord, ctx: PhaseContext, unit: str | None = None
) -> tuple[str, ...]:
    """The files of the run's catalogue *record*'s category reads reach, absolute.

    For a run over named files: the ones a step takes. *unit* keeps
    one package's alone, for a package step.
    """
    entries = record.category_reads
    reads_tasks = record.inputs is not None and any(
        e.set == "tasks" for e in record.inputs.reads
    )
    by_path = {package.path: package for package in ctx.packages}
    found: list[str] = []
    for key, files in (ctx.catalogue or {}).items():
        if unit is not None and key != unit:
            continue
        pkg = by_path.get(key)
        tests_on = _checks_tests(record, ctx.root, pkg)
        base = ctx.root if key == ROOT_UNIT else ctx.root / key
        for relative, category in files:
            if category in ("test", "test-support") and not tests_on:
                continue
            if (reads_tasks and key == ROOT_UNIT and relative == "tasks.py") or any(
                e.category == category and _reaches(e, relative) for e in entries
            ):
                found.append(str(base / relative))
    return tuple(sorted(found))


def with_files(names: tuple[str, ...], ctx: PhaseContext) -> tuple[str, ...]:
    """*names* less the steps with no file to read in this run, each skip said.

    No process starts for a step whose inputs reach nothing in scope.
    """
    kept: list[str] = []
    where = (
        "the named files"
        if ctx.files
        else "the affected packages"
        if ctx.scoped
        else "the workspace"
    )
    for name in names:
        record = _STEPS[name]
        if reads_files(record, ctx):
            kept.append(name)
            continue
        said = (
            "the changed files"
            if _uses_change_selection(record) and ctx.changes is not None
            else where
        )
        print(f"  {name}: no file it reads in {said}; not run")
    return tuple(kept)


def on_this_shard(names: tuple[str, ...], ctx: PhaseContext) -> tuple[str, ...]:
    """*names* less the steps this shard leaves to the first shard, each said.

    A step that declares ``shard`` among its flags runs on every shard
    of a sharded check leg and runs its share, the shard in its
    context's ``shard``. A step that does not runs whole, so it runs
    on the first shard alone: on any other shard it is left out, and a
    line says so. On the first shard, and on a run that is one shard
    of one, every step stays and nothing is said.
    """
    if ctx.shard.first:
        return names
    kept: list[str] = []
    for name in names:
        if _STEPS[name].scope == UNIT:
            kept.append(name)
            continue
        print(f"  {name}: left to the first shard (this leg is {ctx.shard})")
    return tuple(kept)


def on_this_runner(names: tuple[str, ...], ctx: PhaseContext) -> tuple[str, ...]:
    """*names* less the steps another leg of the CI run runs.

    Away from CI every step stays and nothing is said. In CI a step
    runs on the first leg that has its combination of ``variants``
    values, so one that varies over nothing runs on the primary runner
    alone; a step left to another leg is named with that leg's runner.
    """
    from livery.workshop._ci_context import run_context
    from livery.workshop._variants import leg_share

    run = run_context()
    if run is None:
        return names
    share = leg_share(ctx.root, run=run)
    kept: list[str] = []
    for name in names:
        owner = share.owner(_STEPS[name].variants)
        if owner is None or owner == share.leg:
            kept.append(name)
            continue
        print(f"  {name}: left to {owner.runner} {owner.python}")
    return tuple(kept)


def _gated(record: StepRecord) -> bool:
    """Whether the gate runs *record*: its phase declares itself gated."""
    from livery.workshop import _phases

    spec = _phases.base_phases().get(record.phase)
    if spec is None:
        spec = _phases.declared_phases().get(record.phase)
    return spec is None or spec.gated


def rewriters(ctx: PhaseContext) -> tuple[str, ...]:
    """The steps whose fix mode runs, serially and in order, under --fix.

    Those of the gated phases; empty unless the gate runs in its fix
    mode. They run in registration order, the base's first and then
    each extension's in composition order, with each step after the
    ones it names in ``after`` and the providers of the keys it reads.

    Raises:
        OrderCycle: when the rewriters' order has no start, naming the
            members of one cycle.
    """
    if not ctx.fix:
        return ()
    from livery.workshop._phases import phase_order

    records = [
        record
        for record in _STEPS.values()
        if record.fix is not None and _gated(record) and _applies_now(record, ctx)
    ]
    return tuple(record.name for record in phase_order(records))


def kept_out_of_ci(ctx: PhaseContext) -> tuple[str, ...]:
    """The gated steps this CI run leaves out for ``ci = false``; empty at a desk."""
    from livery.workshop._ci_context import run_context

    if run_context() is None:
        return ()
    return tuple(
        record.name
        for record in _STEPS.values()
        if _gated(record) and _applies_now(record, ctx) and off_in_ci(record, ctx.root)
    )


def judges(ctx: PhaseContext) -> tuple[str, ...]:
    """The steps the gate judges together, in registration order.

    Those of the gated phases, without the steps the root contract keeps
    out of CI when this is a CI run. A step that rewrote in this run is
    not judged again: re-judging the style it just wrote would only spend
    time agreeing.
    """
    left_out = kept_out_of_ci(ctx)
    names = []
    for record in _STEPS.values():
        if not _gated(record) or not _applies_now(record, ctx):
            continue
        if record.name in left_out:
            continue
        if record.fix is not None and ctx.fix:
            continue
        names.append(record.name)
    return tuple(names)


#: The whole repository, as a step that walks it from the root reads it.
#: [livery.workshop._steps.scoped_paths][] answers it when a step
#: judges its configured whole; a tool that reads ``.`` as more than
#: its configuration names takes no paths then.
WHOLE = (".",)


def _workspace_unit(ctx: PhaseContext) -> tuple[Package, ...]:
    """The workspace's own tests, when this run judges them as a unit."""
    from livery.workshop._ci_context import run_context
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite
    from livery.workshop._runners import suite_runs_on_leg

    explicit = tuple(p for p in ctx.judged if p.path == WORKSPACE_TESTS)
    if explicit or ctx.subset is not None:
        return explicit
    suite = workspace_suite(ctx.root)
    if suite is None or not suite_runs_on_leg(ctx.root, run=run_context()):
        return ()
    return (suite,)


def _directory_files(directory: Path) -> tuple[str, ...]:
    """Sorted files under *directory*: git-held in a git repo, else walked."""
    if not directory.is_dir():
        return ()
    try:
        names = git.ls_files(directory, others=True)
    except git.GitError:
        skip = frozenset({".git", "__pycache__", ".venv", ".workshop", "node_modules"})
        found: list[str] = []
        for current, dirnames, filenames in os.walk(directory):
            dirnames[:] = sorted(d for d in dirnames if d not in skip)
            cur = Path(current)
            for fname in sorted(filenames):
                if fname.endswith(".pyc"):
                    continue
                found.append((cur / fname).relative_to(directory).as_posix())
        return tuple(sorted(found))
    return tuple(name for name in names if (directory / name).is_file())


def _root_nonpackage_files(ctx: PhaseContext) -> tuple[tuple[str, str], ...]:
    """``(relative, category)`` for files under ``ctx.root`` outside every package."""
    if ctx.catalogue is not None:
        return ctx.catalogue.get(ROOT_UNIT, ())
    from livery.workshop._categories import category_of
    from livery.workshop._packages import WORKSPACE_TESTS, Package, workspace_suite

    pkg_prefixes = tuple(
        f"{p.path}/" for p in ctx.packages if p.path != WORKSPACE_TESTS
    )
    pkg_dirs = frozenset(p.path for p in ctx.packages if p.path != WORKSPACE_TESTS)
    root_unit = workspace_suite(ctx.root) or Package(
        directory=ctx.root, path=".", name="workspace", depends=()
    )
    try:
        names = git.ls_files(ctx.root, others=True)
    except git.GitError:
        skip = frozenset({".git", "__pycache__", ".venv", ".workshop", "node_modules"})
        raw: list[str] = []
        for current, dirnames, filenames in os.walk(ctx.root):
            cur = Path(current)
            rel_dir = "" if cur == ctx.root else cur.relative_to(ctx.root).as_posix()
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in skip:
                    continue
                child_rel = f"{rel_dir}/{d}" if rel_dir else d
                if child_rel in pkg_dirs:
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                if fname.endswith(".pyc"):
                    continue
                raw.append(f"{rel_dir}/{fname}" if rel_dir else fname)
        names = sorted(raw)
    found: list[tuple[str, str]] = []
    for rel in names:
        if rel.startswith(pkg_prefixes):
            continue
        if not (ctx.root / rel).is_file():
            continue
        found.append((rel, category_of(root_unit, rel).name))
    return tuple(found)


def _claimed_package_paths(
    record: StepRecord,
    ctx: PhaseContext,
    package: Package,
    *,
    wants_source: bool,
) -> tuple[str, ...]:
    """Directories and non-``src``/``tests`` claimed files for *package*."""
    from livery.workshop._categories import category_of
    from livery.workshop._packages import holds_runtime_language, package_paths

    if not package.directory.is_dir():
        return ()
    tests_on = _checks_tests(record, ctx.root, package)
    entries = record.category_reads
    result: list[str] = []
    covered_src = False
    covered_tests = False
    if holds_runtime_language(package):
        for path in package_paths(
            (package,),
            include_source=wants_source,
            include_tests=tests_on,
        ):
            if _holds_claimed(record, ctx.root / path):
                result.append(path)
                if path == f"{package.path}/src":
                    covered_src = True
                elif path == f"{package.path}/tests":
                    covered_tests = True
    if not entries:
        return tuple(result)
    if ctx.catalogue is not None and package.path in ctx.catalogue:
        pkg_files = ctx.catalogue[package.path]
    else:
        pkg_files = tuple(
            (rel, category_of(package, rel).name)
            for rel in _directory_files(package.directory)
        )
    for relative, category in pkg_files:
        if covered_src and relative.startswith("src/"):
            continue
        if covered_tests and relative.startswith("tests/"):
            continue
        if category in ("test", "test-support") and not tests_on:
            continue
        if category == "source" and not wants_source:
            continue
        if any(e.category == category and _reaches(e, relative) for e in entries):
            result.append(f"{package.path}/{relative}")
    return tuple(result)


def _claimed_root_paths(record: StepRecord, ctx: PhaseContext) -> tuple[str, ...]:
    """Root ``tests`` directory (when checked) plus root claimed files outside it."""
    from livery.workshop._packages import WORKSPACE_TESTS

    tests_on = _checks_tests(record, ctx.root, None)
    entries = record.category_reads
    reads_tasks = record.inputs is not None and any(
        e.set == "tasks" for e in record.inputs.reads
    )
    result: list[str] = []
    tests_dir = ctx.root / WORKSPACE_TESTS
    covered_tests = False
    if tests_on and tests_dir.is_dir() and _holds_claimed(record, tests_dir):
        result.append(WORKSPACE_TESTS)
        covered_tests = True
    if not entries and not reads_tasks:
        return tuple(result)
    prefix = f"{WORKSPACE_TESTS}/"
    for relative, category in _root_nonpackage_files(ctx):
        if relative.startswith(prefix):
            if covered_tests or not tests_on:
                continue
            if any(e.category == category and _reaches(e, relative) for e in entries):
                result.append(relative)
            continue
        if category in ("test", "test-support") and not tests_on:
            continue
        if (reads_tasks and relative == "tasks.py") or any(
            e.category == category and _reaches(e, relative) for e in entries
        ):
            result.append(relative)
    return tuple(result)


def _every_unit_reached(
    ctx: PhaseContext, record: StepRecord, chosen: int, *, root_reached: bool = False
) -> bool:
    """Whether a scoped run over *chosen* units reaches every unit *record* judges.

    Every member the step judges, the workspace's tests/root unit among
    them while the step judges it, with none turned off anywhere: the
    whole would reach the same, so the step runs over its configured
    whole instead of a list naming every unit.
    """
    from livery.workshop._ci_context import run_context
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite
    from livery.workshop._runners import suite_runs_on_leg

    if not root_option_value(record, ctx.root, "enabled"):
        return False
    everyone = tuple(p for p in ctx.packages if p.path != WORKSPACE_TESTS)
    gated_all = judged_by(record, everyone, quiet=True)
    suites = [p for p in (*ctx.packages, *ctx.judged) if p.path == WORKSPACE_TESTS]
    if not suites and suite_runs_on_leg(ctx.root, run=run_context()):
        ws = workspace_suite(ctx.root)
        if ws is not None:
            suites.append(ws)
    tests_unit = (
        {p.path for p in judged_by(record, tuple(suites), quiet=True)}
        if _checks_tests(record, ctx.root, None)
        or (
            record.inputs is not None
            and any(e.set == "tasks" for e in record.inputs.reads)
            and (ctx.root / "tasks.py").is_file()
        )
        else set()
    )
    if not record.extensions and not root_reached and _claimed_root_paths(record, ctx):
        return False
    units = len(gated_all) + len(tests_unit)
    on = all(option_value(record, p, "enabled") for p in gated_all)
    return on and 0 < units <= chosen


def scoped_paths(ctx: PhaseContext, name: str) -> tuple[str, ...]:
    """The paths the path-narrowing step *name* judges in this run.

    The files the run names, when it names any. Otherwise the whole
    tree, ``.``, when the run reaches every unit the step judges with
    none turned off; else every directory and file the step claims in
    each reached package plus the workspace's ``tests``/root files when
    included. Returns ``()`` when every unit is turned off or claims no
    paths (never falling back to ``WHOLE``).
    """
    from livery.workshop._packages import WORKSPACE_TESTS

    record = step_for(name)
    if ctx.files:
        return claimed_files(record, ctx)
    gated_members = judged_by(record, members_for_step(ctx, record))
    chosen_members = enabled(name, gated_members)
    root_enabled = bool(root_option_value(record, ctx.root, "enabled"))
    wants_source = _checks_source(record)
    ws_units = (
        judged_by(record, _workspace_unit(ctx), quiet=True) if root_enabled else ()
    )

    def collect(
        packages: tuple[Package, ...], *, include_root: bool
    ) -> tuple[str, ...]:
        paths: list[str] = []
        for pkg in packages:
            paths.extend(
                _claimed_package_paths(record, ctx, pkg, wants_source=wants_source)
            )
        if include_root:
            paths.extend(_claimed_root_paths(record, ctx))
        return tuple(dict.fromkeys(paths))

    if ctx.subset is None:
        if root_enabled and len(chosen_members) == len(gated_members):
            return WHOLE
        include_root = root_enabled and (bool(ws_units) or not record.extensions)
        return collect(chosen_members, include_root=include_root)

    judged = tuple(
        p
        for p in ctx.subset
        if p in chosen_members
        and not (p.path in ctx.tests and not _checks_tests(record, ctx.root, p))
    )
    suite_in_subset = any(p.path == WORKSPACE_TESTS for p in ctx.subset)
    include_root = root_enabled and suite_in_subset and bool(ws_units)
    reached_count = len(judged) + (1 if include_root else 0)
    if _every_unit_reached(ctx, record, reached_count, root_reached=include_root):
        return WHOLE
    return collect(judged, include_root=include_root)


def _holds_claimed(record: StepRecord, directory: Path) -> bool:
    """Whether *directory* holds a file with a suffix *record*'s inputs read.

    A step with no category read, or one that names no suffix, reads every
    file, so any directory holds one.
    """
    entries = record.category_reads
    if not entries or any(not entry.suffixes for entry in entries):
        return True
    suffixes = sorted({suffix for entry in entries for suffix in entry.suffixes})
    return any(next(directory.rglob(f"*{suffix}"), None) for suffix in suffixes)


def scoped_files(
    ctx: PhaseContext, name: str, package: Package | None = None
) -> tuple[Path, ...]:
    """The files of *package* the step *name* judges in this run, absolute.

    *package* is the run's own package unless named: a package step
    names none, and a step that narrows by packages names each one
    [livery.workshop._steps.scoped_packages][] answers. The files the run
    names, when it names any; else every file the step's claims reach
    in the package, an untracked new one among them.

    Raises:
        Failed: when neither *package* nor the run names a package.
    """
    record = step_for(name)
    package = package or ctx.package
    if package is None:
        fail(f"{name} judges one package at a time, and this run names none")
    if ctx.files:
        return tuple(Path(path) for path in claimed_files(record, ctx, package.path))
    return tuple(package.directory / path for path in judged_files(record, package))


def scoped_packages(ctx: PhaseContext, name: str) -> tuple[Package, ...]:
    """The members the package-narrowing step *name* judges in this run.

    The members holding an extension it names, in a scoped run those
    of the subset, less each one that turned the step off in its
    contract. Each skip is printed, so a narrowed gate names what it
    left out. A run over named files keeps the members holding a named
    file the step claims. The workspace's own tests are not a member.
    """
    record = step_for(name)
    chosen = enabled(name, judged_by(record, members_for_step(ctx, record)))
    if not ctx.files:
        return chosen
    return tuple(p for p in chosen if claimed_files(record, ctx, p.path))


def scoped_suite(ctx: PhaseContext, name: str) -> Package | None:
    """The workspace's own tests, when the step *name* judges them.

    The unit ([livery.workshop.workspace_suite][]) holds the root's
    set, so the step judges it while that set holds an extension the
    step names. Its tests reach any package, so every whole or
    package-scoped run of the step runs them then; a run over named
    files (``ctx.files``) runs them only when a named file under
    ``tests/`` is claimed by the step. None when the workspace has no
    ``tests`` directory. None as well when the step does not judge the
    unit, and then a line says why.
    """
    from livery.workshop._ci_context import run_context
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite
    from livery.workshop._runners import suite_runs_on_leg

    if not ctx.include_workspace_tests:
        return None
    record = step_for(name)
    unit = workspace_suite(ctx.root)
    if unit is None or not suite_runs_on_leg(ctx.root, run=run_context()):
        return None
    if ctx.files:
        prefix = f"{WORKSPACE_TESTS}/"
        if ctx.catalogue is not None:
            entries = record.category_reads
            root_files = ctx.catalogue.get(ROOT_UNIT, ())
            has_claimed = any(
                relative.startswith(prefix)
                and (
                    not entries
                    or any(
                        e.category == category and _reaches(e, relative)
                        for e in entries
                    )
                )
                for relative, category in root_files
            )
            if not has_claimed:
                return None
        elif not any(path.startswith(prefix) for path in ctx.files):
            return None
    if judges_unit(record, unit):
        return unit
    wanted = " or ".join(record.extensions)
    which = "it" if len(record.extensions) == 1 else "one"
    print(
        f"  {name}: {unit.path} skips (the root's set holds no {wanted};"
        f" list {which} in [workspace] extensions to run them)"
    )
    return None


def declared_step(name: str, *, within: Iterable[str] | None = None) -> StepRecord:
    """The step *name*: its registered record, else the installed declaration's.

    A process that mounted nothing holds the base's own steps alone,
    so an extension's step is read from the installed extension that
    declares it, the first by name (`installed_record` in the
    extensions module).

    Raises:
        Failed: when no installed extension declares the step, naming it.
    """
    record = _STEPS.get(name)
    if record is not None:
        return record
    from livery.workshop._extensions import installed_record

    found = installed_record(name, within=within)
    if found is None:
        fail(
            f"no installed extension declares the step {name!r}; install the"
            f" extension that declares it (`{prog()} sync` installs the ones the"
            " workspace lists), or name a step an installed extension declares"
        )
    return found


def step_option(name: str, package: Package, option: str) -> object:
    """What *package* sets for the step *name*'s *option*, or the option's default.

    The deepest of the package's tables that sets it wins. A step the
    mount registered answers from its registration. A step it did not
    register, as in a process that mounted nothing, answers from the
    installed extension that declares it.

    Raises:
        Failed: when no installed extension declares the step, naming
            it; when the step declares no *option*, naming its options;
            or when the package sets a value of the wrong type, naming
            the table.
    """
    from livery.workshop._composition import extension_set

    scope = frozenset(extension_set(package)) | {name.partition(".")[2]}
    return option_value(declared_step(name, within=scope), package, option)


def step_extensions(name: str) -> tuple[str, ...]:
    """The extensions the step *name* names in its ``extensions`` list.

    The step judges a package whose set holds one of them
    ([livery.workshop._composition.extension_set][]), and every package when it
    names none. The step is read as [livery.workshop._steps.step_option][]
    reads it: registered, else installed.

    Raises:
        Failed: when no installed extension declares the step, naming it.
    """
    return declared_step(name).extensions


def step_enabled(root: Path, name: str) -> bool:
    """Whether the step *name* is on in the workspace at *root*.

    A step its extension declares on is always on. A step it declares
    ``enabled = false`` is on while the root contract turns it on, with
    ``enabled = true`` in the step's ``[phases.<phase>.<step>]`` table,
    and registers only then. A package turns a step off for itself
    with the step's ``enabled`` option, which
    [livery.workshop._steps.step_option][] reads.

    Raises:
        Failed: when no installed extension declares the step, naming it.
    """
    from livery.workshop._extensions import enabled_steps, installed_set

    within = (
        frozenset(installed_set(root)) if (root / "workshop.toml").is_file() else None
    )
    if declared_step(name, within=within).enabled:
        return True
    return name in enabled_steps(root)


def tested(units: tuple[Package, ...]) -> tuple[Package, ...]:
    """Keep the *units* whose suites a registered step of the test phase runs.

    A step runs a unit's suite while the unit's set holds an extension
    the step names, and every unit's when it names none: a member holds
    its own set, and the workspace's own tests
    ([livery.workshop_sdk.WORKSPACE_TESTS][]) hold the root's set. A step
    of package scope runs over one member at a time and never over the
    workspace's own tests.

    Returns:
        The units of *units* some test step runs, in *units* order.
    """
    from livery.workshop._packages import WORKSPACE_TESTS

    tests = [record for record in _STEPS.values() if record.phase == "test"]
    return tuple(
        unit
        for unit in units
        if any(
            judges_unit(record, unit)
            and not (unit.path == WORKSPACE_TESTS and record.scope == PACKAGE)
            for record in tests
        )
    )


def _register_builtin() -> None:
    """Register the workshop's own steps, in the order the rewriters run.

    Each judges the whole tree: the render's drift, the provenance of
    the shipped content, the graph and the base's rules over the
    sources. A step that judges one package at a time is an
    extension's, and registers at mount.
    """
    from livery.workshop._influence import InputEntry, Inputs
    from livery.workshop._packages import RULES

    def render_run(ctx: PhaseContext) -> None:
        from livery.workshop import _quality

        _quality.drift_check(files=_selected_files(step_for("drift.check"), ctx))

    def render_fix(ctx: PhaseContext) -> None:
        # A rewriter is not judged again under --fix, so the fix judges
        # what it leaves, as the provenance fix does.
        from livery.workshop import _quality
        from livery.workshop._shipped_files import deliver, relocate
        from livery.workshop._templates import apply_generated

        for line in relocate(ctx.root) + deliver(ctx.root):
            print(line)
        for path in apply_generated(ctx.root):
            print(f"  generated: {path}")
        _quality.drift_check()

    def provenance_run(ctx: PhaseContext) -> None:
        from livery.workshop import _provenance

        _provenance.check_content(
            files=_selected_files(step_for("provenance.check"), ctx)
        )

    def provenance_fix(ctx: PhaseContext) -> None:
        from livery.workshop import _provenance

        _provenance.check_content(
            fix=True, files=_selected_files(step_for("provenance.check"), ctx)
        )

    def graph_run(ctx: PhaseContext) -> None:
        from livery.workshop._packages import verify_graph

        verify_graph(ctx.root)

    def relocked(root: Path, written: list[str]) -> None:
        """Print each line a fix *written*, and lock again when one moved a manifest."""
        from livery.workshop._uv import run_uv

        for line in written:
            print(line)
        if any("pyproject.toml" in line for line in written):
            # Each line names the files written. A requirement written
            # into a uv member's manifest moves the uv workspace's lock,
            # so the fix locks again and leaves the tree consistent, as
            # a person would after editing by hand.
            run_uv("lock", root=root)

    def graph_fix(ctx: PhaseContext) -> None:
        from livery.workshop._extensions import write_extensions
        from livery.workshop._license import sync_licenses_and_metadata
        from livery.workshop._packages import verify_graph, write_test_requirements

        for line in write_extensions(ctx.root):
            print(line)
        written = sync_licenses_and_metadata(ctx.root) + write_test_requirements(
            ctx.root
        )
        relocked(ctx.root, written)
        verify_graph(ctx.root)

    def rule_run(step: str) -> Callable[[PhaseContext], None]:
        """The judge of the base's layering step *step*, over the files it reaches."""

        def run(ctx: PhaseContext) -> None:
            from livery.workshop._packages import rule_problems

            files = _selected_files(step_for(f"layering.{step}"), ctx)
            problems = rule_problems(step, ctx.root, ctx.packages, files)
            if problems:
                fail("the workspace breaks its layering:\n  " + "\n  ".join(problems))

        return run

    def sibling_fix(ctx: PhaseContext) -> None:
        from dataclasses import replace

        from livery.workshop._packages import discover_packages, write_edges

        written = write_edges(ctx.root)
        relocked(ctx.root, written)
        if written:
            # The run read the packages before the fix wrote their
            # contracts, and the judge reads them as the fix left them.
            ctx = replace(ctx, packages=discover_packages(ctx.root))
        # A rewriter is not judged again under --fix, so the fix judges
        # what it leaves.
        rule_run("sibling-references")(ctx)

    def security_run(ctx: PhaseContext) -> None:
        from livery.workshop._security import gate_security_findings

        problems = [
            finding for finding in gate_security_findings(ctx.root) if finding.found
        ]
        if problems:
            lines = [f"{finding.what}: {finding.found}" for finding in problems]
            fail("security checks failed:\n  " + "\n  ".join(lines))

    def _drift_widen(changes: Changes) -> bool:
        """Widen ``drift.check`` on ``pyproject.toml`` or directory-shape changes."""
        from livery.workshop._shipped_files import PROJECT_FILE

        if PROJECT_FILE in changes.paths:
            return True
        root = changes.root
        baseline = changes.before or ("HEAD" if (root / ".git").exists() else "")
        if not baseline:
            return False
        if any(path.startswith("tests/") for path in changes.paths):
            before_tree = git.call(
                root, "ls-tree", "--name-only", baseline, "--", "tests"
            )
            if before_tree.code == 0:
                had_before = bool(before_tree.stdout.strip())
                now_has = (root / "tests").is_dir() and any(
                    p.is_file() for p in (root / "tests").rglob("*")
                )
                if had_before != now_has:
                    return True
        touched_py_dirs: set[str] = set()
        for path in changes.paths:
            if not path.endswith((".py", ".pyi")):
                continue
            parts = path.split("/")
            for idx in range(1, len(parts) - 1):
                if parts[idx] in ("src", "tests"):
                    touched_py_dirs.add("/".join(parts[: idx + 1]))
                    break
        for rel_dir in sorted(touched_py_dirs):
            before_ls = git.call(
                root, "ls-tree", "-r", "--name-only", baseline, "--", rel_dir
            )
            if before_ls.code != 0:
                continue
            had_before_py = any(
                line.endswith((".py", ".pyi")) for line in before_ls.stdout.splitlines()
            )
            target_dir = root / rel_dir
            now_has_py = target_dir.is_dir() and any(
                p.is_file()
                for suffix in (".py", ".pyi")
                for p in target_dir.rglob(f"*{suffix}")
            )
            if had_before_py != now_has_py:
                return True
        return False

    for record in (
        StepRecord(
            "check",
            "drift",
            render_run,
            fix=render_fix,
            inputs=Inputs(
                reads=(
                    InputEntry(channel="generated"),
                    InputEntry(channel="composed"),
                    InputEntry(channel="computed"),
                ),
                widens=(
                    InputEntry(set="graph"),
                    InputEntry(channel="toolchain"),
                    InputEntry(set="extension-sources"),
                ),
                widen=_drift_widen,
            ),
            variants=(),
        ),
        StepRecord(
            "check",
            "provenance",
            provenance_run,
            fix=provenance_fix,
            inputs=Inputs(reads=(InputEntry(channel="extension-content"),)),
            variants=(),
        ),
        StepRecord(
            "check",
            "security",
            security_run,
            inputs=Inputs(
                reads=(
                    InputEntry(channel="generated"),
                    InputEntry(channel="composed"),
                    InputEntry(set="graph"),
                    InputEntry(set="tasks"),
                ),
                widens=(
                    InputEntry(channel="toolchain"),
                    InputEntry(set="extension-sources"),
                ),
                per_file=False,
            ),
            variants=(),
        ),
        StepRecord(
            "graph",
            "layering",
            graph_run,
            fix=graph_fix,
            inputs=Inputs(reads=(InputEntry(set="graph"),), per_file=False),
            variants=(),
        ),
        # The base's rules over the sources, one step each; the sibling
        # step's fix is the one rewrite among them.
        *(
            StepRecord(
                step,
                "layering",
                rule_run(step),
                fix=sibling_fix if step == "sibling-references" else None,
                inputs=Inputs(
                    reads=(
                        InputEntry(category="source", suffixes=(".py",)),
                        InputEntry(category="test", suffixes=(".py",)),
                        InputEntry(category="test-support", suffixes=(".py",)),
                        InputEntry(set="tasks"),
                    ),
                    widens=(InputEntry(set="graph"),),
                ),
                variants=(),
            )
            for step in RULES
        ),
    ):
        register_step(record)


_register_builtin()

#: The registry as the import leaves it, for `snapshot(initial=True)`.
_BUILTIN_STATE = snapshot()
