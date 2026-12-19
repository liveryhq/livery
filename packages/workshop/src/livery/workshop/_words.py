"""Steps in words: a tool and its arguments in a declaration, and their engine.

A step whose verdict is its tool's exit code needs no code. Its
declaration names the tool and the words it is called with: ``main``
in its ``[phases.<phase>.<step>]`` table, and ``fix`` and ``safe-fix``
for one that rewrites. The engine does the rest. It selects what the
run reaches, as the step's scope and narrowing say; puts the paths and
the words after ``--`` on the step's verb where the template stands
them; splits a long path list into the fewest calls under the
command-line limit; and runs the tool through its toolroom handle,
which prints the tool's output. A non-zero exit refuses, and the
refusals of every call merge into one.

The template places both itself: ``{paths}`` stands where each batch
of the paths goes, and a template without it runs whole, once with no
path; ``{arguments}`` stands where the words after ``--`` go, and a
template without it takes none. Each stands alone as one word, which
the engine expands into many.

A word may name a placeholder, ``{name}``, answered per call:
``{cache}``, the step's own directory under ``.workshop/.cache/``;
``{python}``, the workspace virtual environment's interpreter;
``{package}``, the directory of the package a call judges;
``{compile-commands}``, the directory of that package's compilation
database, without which the call does not run; and each key of
``matrix``, which runs one call per value in parallel, each its own
verdict. ``env`` gives every call variables over the run's own.

A step the words cannot say, one whose verdict is not its tool's exit
code or whose paths need reshaping first, declares a reference to its
code instead: ``main`` as a string, ``module:function``.
"""

from __future__ import annotations

import itertools
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from livery.footman import fail

if TYPE_CHECKING:
    from livery.workshop._packages import Package
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import StepRecord

#: The placeholder naming the workspace venv's interpreter.
_PYTHON_PLACEHOLDER = "python"

#: The placeholders the engine answers, beside a step's matrix keys.
PLACEHOLDERS = (
    "cache",
    "package",
    "compile-commands",
    "paths",
    "arguments",
    _PYTHON_PLACEHOLDER,
)

#: The placeholders only a call that judges one package can answer.
PACKAGE_PLACEHOLDERS = ("package", "compile-commands")

#: The words a step's template places itself, each one word of its own:
#: the engine puts each batch of the run's paths where the first stands
#: and the words after ``--`` where the second stands.
PATHS_WORD = "{paths}"
ARGUMENTS_WORD = "{arguments}"
PLACED = (PATHS_WORD, ARGUMENTS_WORD)

#: A placeholder in a word: ``{name}``, lower-case words joined by dashes.
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9-]*)\}")


@dataclass(frozen=True)
class Words:
    """A step's words, as its declaration spells them.

    Attributes:
        judge: The tool's name, as the step's ``tools`` name it, and
            the arguments that judge.
        fix: The tool and the arguments that rewrite under ``--fix``;
            empty for a step that only judges.
        safe_fix: The tool and the arguments that rewrite under
            ``--safe-fix``, removing no code; empty to rewrite with
            ``fix``.
        env: The variables every call gets, over the run's own, by
            name.
        matrix: Each placeholder the calls vary, with its values: one
            call per combination.
    """

    judge: tuple[str, ...]
    fix: tuple[str, ...] = ()
    safe_fix: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    matrix: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def tool(self) -> str:
        """The tool every call runs, the first word of ``judge``."""
        return self.judge[0]

    def placeholders(self) -> frozenset[str]:
        """Every placeholder the words name, in any mode or variable."""
        texts = [*self.judge, *self.fix, *self.safe_fix]
        texts += [value for _name, value in self.env]
        return frozenset(name for text in texts for name in _PLACEHOLDER.findall(text))

    def unanswered(self) -> tuple[str, ...]:
        """The placeholders neither the engine nor the matrix answers, sorted."""
        known = {*PLACEHOLDERS, *(key for key, _values in self.matrix)}
        return tuple(sorted(self.placeholders() - known))

    def unvaried(self) -> tuple[str, ...]:
        """The matrix keys no word names, in the matrix's order."""
        named = self.placeholders()
        return tuple(key for key, _values in self.matrix if key not in named)


@dataclass(frozen=True)
class Command:
    """One mode of a step in words, called as the step's ``run`` or ``fix``.

    Attributes:
        words: The step's words.
        step: The step's name, ``lint.ruff``, which a run that names
            no step judges by.
        fixing: Whether this is the fix mode, which runs ``safe-fix``
            under ``--safe-fix`` where the words declare it.
    """

    words: Words
    step: str
    fixing: bool = False

    def argv(self, *, safe: bool = False) -> tuple[str, ...]:
        """The words this mode runs: the tool's name, then its arguments."""
        if not self.fixing:
            return self.words.judge
        return self.words.safe_fix if safe and self.words.safe_fix else self.words.fix

    def __call__(self, ctx: PhaseContext) -> None:
        """Run this mode over what *ctx* reaches; a non-zero exit refuses."""
        run_words(self, ctx)

    def __str__(self) -> str:
        """The words this mode runs, as the declaration spells them."""
        return " ".join(self.argv())


def run_words(command: Command, ctx: PhaseContext) -> None:
    """Run *command* over what the run reaches, as its step's scope and narrowing say.

    A package step calls the tool on the package's files the run
    reaches, from the package's directory, and calls nothing when there
    are none. A workspace step that narrows by paths calls it on the
    paths the run reaches, with none when the run is whole, and not at
    all when the run reaches nothing it reads; one that narrows by
    packages calls it once per package; any other calls it once, with no
    path.

    Raises:
        Failed: when a call exits non-zero, every call's reason merged.
    """
    from livery.workshop._phases import mark_unit_skipped
    from livery.workshop._steps import (
        PACKAGE,
        PACKAGES,
        PATHS,
        WHOLE,
        scoped_files,
        scoped_packages,
        scoped_paths,
        step_for,
    )

    record = step_for(ctx.step or command.step)
    ctx = replace(ctx, step=record.name)
    argv = command.argv(safe=ctx.safe)
    if record.scope == PACKAGE:
        if ctx.package is None:
            fail(f"{record.name} judges one package at a time, and this run names none")
        files = tuple(str(path) for path in scoped_files(ctx, record.name))
        if not files or not _calls(
            record, command.words, argv, ctx, ctx.package, files
        ):
            mark_unit_skipped()
        return
    if record.narrowing == PATHS:
        chosen = scoped_paths(ctx, record.name)
        if not chosen:
            mark_unit_skipped()
            return  # the run reaches nothing the step reads
        if chosen == WHOLE and any(not p.directory.is_dir() for p in ctx.packages):
            materialized = tuple(p for p in ctx.judged if p.directory.is_dir())
            chosen = scoped_paths(replace(ctx, subset=materialized), record.name)
            if not chosen:
                mark_unit_skipped()
                return
        if not _calls(
            record, command.words, argv, ctx, None, () if chosen == WHOLE else chosen
        ):
            mark_unit_skipped()
        return
    if record.narrowing == PACKAGES:
        ran_any = False
        for package in scoped_packages(ctx, record.name):
            if _calls(record, command.words, argv, ctx, package, ()):
                ran_any = True
        if not ran_any:
            mark_unit_skipped()
        return
    if not _calls(record, command.words, argv, ctx, None, ()):
        mark_unit_skipped()


def _calls(
    record: StepRecord,
    words: Words,
    argv: tuple[str, ...],
    ctx: PhaseContext,
    package: Package | None,
    paths: tuple[str, ...],
) -> bool:
    """Run *argv* once per matrix combination, returning whether any call ran."""
    from livery.footman import parallel, step

    cwd = package.directory if package is not None else ctx.root
    found = _answers(record, words, ctx.root, cwd, package)
    if found is None:
        return False
    combinations = _combinations(words.matrix)

    def one(varied: dict[str, str]) -> None:
        answers = {**found, **varied}
        # A placed word stays as it is: the batching expands it.
        arguments = tuple(
            word if word in PLACED else _expand(record, word, answers)
            for word in argv[1:]
        )
        variables = {name: _expand(record, value, answers) for name, value in words.env}
        _batched(
            argv[0], arguments, ctx.arguments, paths, cwd=cwd, ctx=ctx, env=variables
        )

    if len(combinations) == 1:
        one(combinations[0])
        return True
    parallel(
        *(
            step(one, title="_".join((record.step, *varied.values())))(varied)
            for varied in combinations
        )
    )
    return True


def _answers(
    record: StepRecord,
    words: Words,
    root: Path,
    cwd: Path,
    package: Package | None,
) -> dict[str, str] | None:
    """The engine's answer to each placeholder the words name; None to run nothing.

    A package with no compilation database answers nothing for
    ``{compile-commands}``, and the call is skipped, saying so.

    Raises:
        Failed: when the words name a package's placeholder in a call
            that judges no package.
    """
    from livery.workshop._pythons import venv_python
    from livery.workshop._queries import COMPILE_COMMANDS, answer

    named = words.placeholders()
    answers = {
        "cache": _relative(root / ".workshop" / ".cache" / record.step, cwd),
        _PYTHON_PLACEHOLDER: _relative(venv_python(root / ".venv"), cwd),
    }
    for name in PACKAGE_PLACEHOLDERS:
        if name in named and package is None:
            fail(
                f"{record.name} names {{{name}}}, which only a call that judges"
                ' one package answers; declare the step with scope = "package"'
            )
    if package is not None:
        answers["package"] = str(package.directory)
    if "compile-commands" in named and package is not None:
        database = answer(package, COMPILE_COMMANDS)
        if database is None or not database.is_file():
            print(
                f"  {record.name}: {package.path} has no compilation database; not run"
            )
            return None
        answers["compile-commands"] = str(database.parent)
    return answers


def _relative(path: Path, cwd: Path) -> str:
    """*path* as a call from *cwd* names it: relative where it can be."""
    try:
        return Path(os.path.relpath(path, cwd)).as_posix()
    except ValueError:  # another drive on Windows: no relative path exists
        return str(path)


def _combinations(
    matrix: tuple[tuple[str, tuple[str, ...]], ...],
) -> list[dict[str, str]]:
    """Every combination of the matrix's values, by key; one empty one for no matrix."""
    keys = [key for key, _values in matrix]
    return [
        dict(zip(keys, values, strict=True))
        for values in itertools.product(*(values for _key, values in matrix))
    ]


def _expand(record: StepRecord, word: str, answers: dict[str, str]) -> str:
    """*word* with each placeholder answered.

    Raises:
        Failed: when it names a placeholder nothing answers.
    """

    def answer(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in ("paths", "arguments"):
            fail(
                f"{record.name} names {{{name}}} in {word!r}, which stands alone as"
                " one word of a step's main under [phases.<phase>.<step>], where the"
                " run's paths, or the words after --, go"
            )
        if name not in answers:
            fail(
                f"{record.name} names {{{name}}}, which neither the engine nor its"
                f" matrix answers; the engine answers {', '.join(PLACEHOLDERS)}"
            )
        return answers[name]

    return _PLACEHOLDER.sub(answer, word)


def _batched(
    tool: str,
    words: tuple[str, ...],
    arguments: tuple[str, ...],
    paths: tuple[str, ...],
    *,
    cwd: Path,
    ctx: PhaseContext,
    env: dict[str, str],
) -> None:
    """Call *tool* with *words*, *arguments* and *paths*, batched under the limit.

    The template takes each batch where ``{paths}`` stands and
    *arguments* where ``{arguments}`` stands, and without ``{paths}``
    runs whole, once with no path.
    """
    from livery.workshop._invoke import run_batched

    def call(batch: tuple[str, ...]) -> None:
        run_tool(tool, _placed(words, arguments, batch), cwd=cwd, ctx=ctx, env=env)

    if paths and PATHS_WORD in words:
        run_batched(paths, call)
    else:
        call(())


def _placed(
    words: tuple[str, ...], arguments: tuple[str, ...], batch: tuple[str, ...]
) -> tuple[str, ...]:
    """*words* with *batch* at ``{paths}`` and *arguments* at ``{arguments}``."""
    found: list[str] = []
    for word in words:
        if word == PATHS_WORD:
            found.extend(batch)
        elif word == ARGUMENTS_WORD:
            found.extend(arguments)
        else:
            found.append(word)
    return tuple(found)


def run_tool(
    tool: str,
    argv: tuple[str, ...],
    *,
    cwd: Path,
    ctx: PhaseContext,
    env: dict[str, str],
) -> None:
    """Call *tool*'s toolroom handle with *argv*, from *cwd*; a non-zero exit refuses.

    The handle prints the tool's output. A call from the workspace root
    runs in the run's own directory, and one with no variables in the
    run's own environment, so neither is passed.

    Raises:
        Failed: when the tool exits non-zero, with the handle's reason.
    """
    import livery.toolroom.tools as tools
    from livery.footman import RunFailed

    handle = getattr(tools, tool)
    chosen: dict[str, object] = {}
    if cwd != ctx.root:
        chosen["cwd"] = cwd
    if env:
        chosen["env"] = {**os.environ, **env}
    try:
        (handle.opts(**chosen) if chosen else handle)(*argv)
    except (tools.ToolError, RunFailed) as error:
        # A failed call refuses as a step's call does, so a batched
        # run collects every batch's reason, the tool's output in each,
        # before it refuses.
        fail(str(error))


def explained(record: StepRecord, *, root: Path | None = None) -> list[str]:
    """The lines ``fm explain <step>`` prints: what the step runs, and over what.

    A step in words shows each mode's command as the tool's handle
    spells it, the placeholders left for the engine to answer, then
    what the engine puts where ``{paths}`` and ``{arguments}`` stand;
    a step that runs code names its references. When the step declares
    ``provides`` or ``reads``, they are shown, and with *root* any
    workspace or package where the step is skipped for a missing input
    provider or superseded by a requiring extension is named.
    """
    from livery.workshop._steps import PACKAGE, PACKAGES, PATHS

    lines = [f"  {record.name}", f"    extension: {record.extension}"]
    if record.scope == PACKAGE:
        lines.append("    scope: one package at a time, from its directory")
    elif record.narrowing in (PATHS, PACKAGES):
        lines.append(f"    scope: the workspace, narrowed by {record.narrowing}")
    else:
        lines.append("    scope: the workspace, whole every run")
    words = record.words
    if words is None:
        lines.append(f"    main: {record.run} (code)")
        if record.fix is not None:
            lines.append(f"    fix: {record.fix} (code)")
    else:
        for mode, argv in (
            ("main", words.judge),
            ("fix", words.fix),
            ("safe-fix", words.safe_fix),
        ):
            if argv:
                lines.append(f"    {mode}: {' '.join(_shown(argv))}")
        for key, values in words.matrix:
            lines.append(f"    matrix: {key} = {', '.join(values)}, one call each")
        for name, value in words.env:
            lines.append(f"    env: {name}={value}")
        if "cache" in words.placeholders():
            lines.append(f"    {{cache}}: .workshop/.cache/{record.step}")
        if _PYTHON_PLACEHOLDER in words.placeholders():
            lines.append(
                f"    {{{_PYTHON_PLACEHOLDER}}}: the workspace venv interpreter"
            )
        if "paths" in words.placeholders():
            reached = "files" if record.scope == PACKAGE else "paths"
            lines.append(
                f"    {{paths}}: the {reached} the run reaches, a batch per call"
            )
        if "arguments" in words.placeholders():
            lines.append("    {arguments}: the words after --")
    if record.provides:
        listed = ", ".join(f"{key} ({kind})" for key, kind in record.provides)
        lines.append(f"    provides: {listed}")
    if record.reads:
        lines.append(f"    reads: {', '.join(record.reads)}")
    if root is not None and (record.reads or record.provides):
        lines += _explain_availability(record, root)
    return lines


def _explain_availability(record: StepRecord, root: Path) -> list[str]:
    """Skip lines for *record* in *root* when superseded or missing an input."""
    from livery.workshop._composition import extension_set
    from livery.workshop._extensions import installed_declaration
    from livery.workshop._packages import discover_packages
    from livery.workshop._phases import (
        base_phases,
        declared_phases,
        missing_inputs,
        phase_steps,
        superseded_steps,
    )
    from livery.workshop._steps import PACKAGE, judges_unit, steps_by_name

    spec = base_phases().get(record.phase)
    if spec is None:
        spec = declared_phases().get(record.phase)
    engine = spec.keys if spec is not None else {}
    lines: list[str] = []
    if record.scope == PACKAGE:
        from livery.workshop._packages import is_sparse_checkout, package_roots

        has_packages = any(
            (root / pkg_root).is_dir() for pkg_root in package_roots(root)
        ) or is_sparse_checkout(root)
        packages = (
            tuple(
                package
                for package in discover_packages(root)
                if judges_unit(record, package)
            )
            if has_packages
            else ()
        )
        if packages:
            for package in packages:
                beaten = superseded_steps(package, record.phase).get(record.name)
                if beaten is not None:
                    winner, key = beaten
                    lines.append(
                        f"    {package.path}: skipped ({winner} provides {key})"
                    )
                    continue
                if not record.reads:
                    continue
                pkg_steps = tuple(
                    step
                    for step in phase_steps(
                        record.phase, extension_set(package), installed_declaration
                    )
                    if record.isolated is None
                    or step.isolated is None
                    or step.isolated == record.isolated
                )
                _active, skipped = missing_inputs(pkg_steps, engine)
                if record.name in skipped:
                    missing = ", ".join(skipped[record.name])
                    lines.append(
                        f"    {package.path}: skipped (no provider for {missing})"
                    )
            return lines
    if not record.reads:
        return lines
    registered = [
        step for step in steps_by_name().values() if step.phase == record.phase
    ]
    if record.name not in {step.name for step in registered}:
        registered.append(record)
    _active, skipped = missing_inputs(registered, engine)
    if record.name in skipped:
        missing = ", ".join(skipped[record.name])
        lines.append(f"    status: skipped (no provider for {missing})")
    return lines


def _shown(argv: tuple[str, ...]) -> list[str]:
    """*argv* as the tool's handle spells its command, else as written."""
    import livery.toolroom.tools as tools

    handle = getattr(tools, argv[0], None)
    if handle is None:
        return list(argv)
    return [str(word) for word in handle.argv(*argv[1:])]
