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

import contextlib
import contextvars
import itertools
import os
import re
import shutil
from collections.abc import Generator, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from livery.footman import fail

if TYPE_CHECKING:
    from collections.abc import Mapping

    from livery.workshop._packages import Package
    from livery.workshop._phases import PhaseContext
    from livery.workshop._steps import StepRecord

#: Active accumulator recording ``(tool_name, receipt_digest_or_version)`` for
#: every toolroom tool invoked through `run_tool`.
_INVOKED_TOOL_RECEIPTS: contextvars.ContextVar[dict[str, str] | None] = (
    contextvars.ContextVar("workshop_invoked_tool_receipts", default=None)
)


@contextlib.contextmanager
def recorded_tool_receipts() -> Generator[dict[str, str], None, None]:
    """Capture ``{tool_name: digest}`` for toolroom tools invoked in this block."""
    captured: dict[str, str] = {}
    token = _INVOKED_TOOL_RECEIPTS.set(captured)
    try:
        yield captured
    finally:
        _INVOKED_TOOL_RECEIPTS.reset(token)


def record_invoked_tool_receipt(tool_name: str, digest: str) -> None:
    """Record *tool_name* and *digest* into the active `recorded_tool_receipts` map."""
    active = _INVOKED_TOOL_RECEIPTS.get()
    if active is not None:
        active[tool_name] = digest


#: The placeholder naming the workspace venv's interpreter.
_PYTHON_PLACEHOLDER = "python"

#: The placeholders the engine answers, beside a step's matrix keys and queries.
PLACEHOLDERS = (
    "cache",
    "package",
    "compile-commands",
    "package-name",
    "unit",
    "paths",
    "arguments",
    _PYTHON_PLACEHOLDER,
)

#: The placeholders only a call that judges one package can answer.
PACKAGE_PLACEHOLDERS = ("package", "compile-commands", "package-name")

#: The words a step's template places itself, each one word of its own:
#: the engine puts each batch of the run's paths where the first stands
#: and the words after ``--`` where the second stands.
PATHS_WORD = "{paths}"
ARGUMENTS_WORD = "{arguments}"
UNIT_WORD = "{unit}"
PLACED = (PATHS_WORD, ARGUMENTS_WORD)

#: A placeholder in a word: ``{name}``, lower-case words joined by dashes or dots.
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9.-]*)\}")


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
    units_query: str = ""
    units_batch: bool = False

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
        """The placeholders neither the engine, matrix, nor declared queries answer."""
        from livery.workshop._queries import declared_queries

        known = {*PLACEHOLDERS, *(key for key, _values in self.matrix)}
        if not self.units_query:
            known.discard("unit")
        named = self.placeholders()
        missing: set[str] = set(named) - known
        if any("." in item for item in missing):
            queries = declared_queries()
            missing = {
                item for item in missing if not ("." in item and item in queries)
            }
        return tuple(sorted(missing))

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
        scoped = scoped_packages(ctx, record.name)
        if command.words.units_query:
            if not _run_unit_calls(record, command.words, argv, ctx, scoped):
                mark_unit_skipped()
            return
        ran_any = False
        for package in scoped:
            if _calls(record, command.words, argv, ctx, package, ()):
                ran_any = True
        if not ran_any:
            mark_unit_skipped()
        return
    if not _calls(record, command.words, argv, ctx, None, ()):
        mark_unit_skipped()


def _expand_batch_units(
    words: tuple[str, ...], units: tuple[str, ...]
) -> tuple[str, ...]:
    """Expand ``{unit}`` across *units* in one call, repeating any preceding `-flag`."""
    out: list[str] = []
    idx = 0
    while idx < len(words):
        word = words[idx]
        if (
            word.startswith("-")
            and "=" not in word
            and idx + 1 < len(words)
            and words[idx + 1] == UNIT_WORD
        ):
            for unit in units:
                out.extend((word, unit))
            idx += 2
            continue
        if UNIT_WORD in word:
            for unit in units:
                out.append(word.replace(UNIT_WORD, unit))
            idx += 1
            continue
        out.append(word)
        idx += 1
    return tuple(out)


def _run_unit_calls(
    record: StepRecord,
    words: Words,
    argv: tuple[str, ...],
    ctx: PhaseContext,
    scoped: tuple[Package, ...],
) -> bool:
    """Enumerate units via ``words.units_query`` across *scoped* and run them."""
    from livery.footman import parallel, step
    from livery.workshop._queries import Query, answer

    if not scoped:
        return False
    query_handle: Query[tuple[str, ...]] = Query(words.units_query)
    discovered: list[str] = []
    for package in scoped:
        for item in answer(package, query_handle):
            text = item.strip()
            if text and text not in discovered:
                discovered.append(text)
    if not discovered:
        return False
    units = tuple(discovered)
    if words.units_batch:
        batched_argv = (argv[0], *_expand_batch_units(argv[1:], units))
        return _calls(
            record,
            words,
            batched_argv,
            ctx,
            None,
            (),
            scoped_pkgs=scoped,
        )

    def _one_unit(unit_value: str) -> None:
        _calls(
            record,
            words,
            argv,
            ctx,
            None,
            (),
            extra_answers={"unit": unit_value},
            scoped_pkgs=scoped,
        )

    if len(units) == 1:
        _one_unit(units[0])
        return True
    parallel(
        *(
            step(_one_unit, title=f"{record.step}.{unit_value}")(unit_value)
            for unit_value in units
        )
    )
    return True


def _calls(
    record: StepRecord,
    words: Words,
    argv: tuple[str, ...],
    ctx: PhaseContext,
    package: Package | None,
    paths: tuple[str, ...],
    *,
    extra_answers: Mapping[str, str] | None = None,
    scoped_pkgs: tuple[Package, ...] = (),
) -> bool:
    """Run *argv* once per matrix combination, returning whether any call ran."""
    from livery.footman import parallel, step

    cwd = package.directory if package is not None else ctx.root
    found = _answers(record, words, ctx.root, cwd, package)
    if found is None:
        return False
    query_res = _query_extra_args(record, words, ctx.root, package)
    if query_res is None:
        return False
    query_scalars, extra_arg_lists = query_res
    found = {**found, **query_scalars}
    if extra_answers:
        found = {**found, **extra_answers}
    combinations = _combinations(words.matrix)
    active_pkgs = scoped_pkgs or ((package,) if package is not None else ctx.judged)

    def one(varied: dict[str, str]) -> None:
        answers = {**found, **varied}
        # A placed word stays as it is: the batching expands it.
        expanded: list[str] = []
        for word in argv[1:]:
            if word in PLACED:
                expanded.append(word)
            elif (
                word.startswith("{")
                and word.endswith("}")
                and word[1:-1] in extra_arg_lists
            ):
                expanded.extend(extra_arg_lists[word[1:-1]])
            else:
                expanded.append(_expand(record, word, answers))
        arguments = tuple(expanded)
        variables = {name: _expand(record, value, answers) for name, value in words.env}
        _batched(
            argv[0],
            arguments,
            ctx.arguments,
            paths,
            cwd=cwd,
            ctx=ctx,
            env=variables,
            record=record,
            packages=active_pkgs,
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
    """The engine's scalar answers to each placeholder; None when the call skips.

    A package with no compilation database answers nothing for
    ``{compile-commands}``, and the call skips.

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
        answers["package-name"] = package.name
    if "compile-commands" in named and package is not None:
        database = answer(package, COMPILE_COMMANDS)
        if database is None or not database.is_file():
            print(
                f"  {record.name}: {package.path} has no compilation database; not run"
            )
            return None
        answers["compile-commands"] = str(database.parent)
    return answers


def _query_extra_args(
    record: StepRecord,
    words: Words,
    root: Path,
    package: Package | None,
) -> tuple[dict[str, str], dict[str, tuple[str, ...]]] | None:
    """Resolve dotted query placeholders; None when a query returns None to skip."""
    from livery.workshop._queries import (
        PACKAGE_LEVEL,
        Query,
        answer,
        declared_queries,
    )

    dotted = [item for item in sorted(words.placeholders()) if "." in item]
    if not dotted:
        return {}, {}
    scalars: dict[str, str] = {}
    extra_args: dict[str, tuple[str, ...]] = {}
    known_queries = declared_queries()
    for qname in dotted:
        spec = known_queries.get(qname)
        if spec is None:
            continue
        if spec.level == PACKAGE_LEVEL:
            if package is None:
                fail(
                    f"{record.name} names {{{qname}}}, which is a package-level"
                    ' query; declare the step with scope = "package"'
                )
            qval = answer(package, Query[object](qname))
        else:
            qval = answer(root, Query[object](qname))
        if qval is None:
            return None
        if isinstance(qval, str):
            scalars[qname] = qval
            extra_args[qname] = (qval,) if qval else ()
        elif isinstance(qval, Iterable) and not isinstance(qval, (bytes, Mapping)):
            extra_args[qname] = tuple(str(item) for item in qval)
        else:
            text = str(qval)
            scalars[qname] = text
            extra_args[qname] = (text,)
    return scalars, extra_args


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
    record: StepRecord | None = None,
    packages: tuple[Package, ...] = (),
) -> None:
    """Call *tool* with *words*, *arguments* and *paths*, batched under the limit.

    The template takes each batch where ``{paths}`` stands and
    *arguments* where ``{arguments}`` stands, and without ``{paths}``
    runs whole, once with no path.
    """
    from livery.workshop._invoke import run_batched

    def call(batch: tuple[str, ...]) -> None:
        run_tool(
            tool,
            _placed(words, arguments, batch),
            cwd=cwd,
            ctx=ctx,
            env=env,
            record=record,
            packages=packages,
        )

    if paths and PATHS_WORD in words:
        run_batched(paths, call)
    else:
        call(())


def _placed(
    words: tuple[str, ...], arguments: tuple[str, ...], batch: tuple[str, ...]
) -> tuple[str, ...]:
    """*words* with *batch* at ``{paths}`` and *arguments* at ``{arguments}``."""
    trimmed = (
        words[:-2]
        if len(words) >= 2 and words[-2:] == ("--", ARGUMENTS_WORD) and not arguments
        else words
    )
    found: list[str] = []
    for word in trimmed:
        if word == PATHS_WORD:
            found.extend(batch)
        elif word == ARGUMENTS_WORD:
            found.extend(arguments)
        else:
            found.append(word)
    return tuple(found)


def _step_toolroom_environment(
    root: Path,
    tool: str,
    record: StepRecord | None,
    packages: tuple[Package, ...],
    *,
    base_env: Mapping[str, str] | None = None,
) -> tuple[Path | None, dict[str, str], str]:
    """Resolve *tool* on the step's hermetic toolroom `PATH` and record its receipt."""
    from livery.toolroom import EnvError, Requirement
    from livery.workshop._queries import TOOL_ENV, answer
    from livery.workshop._tools import bin_dir, tool_receipts, try_deployed_tool

    declared_tools: list[str] = []
    if record is not None:
        for spec in record.tools:
            declared_tools.append(Requirement.parse(spec, site=record.name).name)
    if tool not in declared_tools:
        declared_tools.insert(0, tool)

    try:
        receipts = tool_receipts(root)
    except (EnvError, ValueError, OSError):
        receipts = {}

    extra_env: dict[str, str] = {}
    if (root / "workshop.toml").is_file() and record is not None and record.tools:
        providers = answer(root, TOOL_ENV)
        for req_name in declared_tools:
            provider = providers.get(req_name)
            if provider is not None:
                extra_env.update(provider(root, packages))

    path_dirs: list[str] = []
    resolved_exe: Path | None = None
    matched_tool = ""
    for req_name in declared_tools:
        rec = receipts.get(req_name)
        if rec is None:
            continue
        binary_arg = "" if req_name == tool else tool
        candidate = try_deployed_tool(root, req_name, binary_arg)
        if candidate is None:
            continue
        if resolved_exe is None:
            resolved_exe = candidate
            matched_tool = req_name
        record_invoked_tool_receipt(rec.tool, rec.digest or rec.version)
        for k, v in rec.env.items():
            extra_env.setdefault(k, v)
        for entry in (str(candidate.parent), *rec.paths):
            if entry and entry not in path_dirs:
                path_dirs.append(entry)
        if rec.mode == "link":
            bdir = str(bin_dir(root))
            if bdir not in path_dirs:
                path_dirs.append(bdir)

    if path_dirs:
        fallback_path = (
            base_env.get("PATH", "")
            if base_env is not None
            else os.environ.get("PATH", "")
        )
        base_path = extra_env.get("PATH") or fallback_path
        existing = [part for part in base_path.split(os.pathsep) if part]
        merged_parts = [
            *path_dirs,
            *(part for part in existing if part not in path_dirs),
        ]
        extra_env["PATH"] = os.pathsep.join(merged_parts)

    return resolved_exe, extra_env, matched_tool


def run_tool(
    tool: str,
    argv: tuple[str, ...],
    *,
    cwd: Path,
    ctx: PhaseContext,
    env: dict[str, str],
    record: StepRecord | None = None,
    packages: tuple[Package, ...] = (),
) -> None:
    """Resolve and run *tool* with *argv* on the step's hermetic toolroom `PATH`.

    Records invoked `ToolReceipt` digests. When *tool* is a `livery.tools`
    bridge handle, runs through it so output formatting and test doubles
    (`livery.tools.testing.answers`) apply unchanged; otherwise executes the
    resolved toolroom binary via `footman.run`.

    Raises:
        Failed: when the tool cannot be deployed or exits non-zero.
    """
    import livery.footman as footman
    import livery.tools as tools
    from livery.footman import RunFailed
    from livery.workshop._phases import active_step_env
    from livery.workshop._tools import deployed_tool

    found_host = footman.host()
    in_task = found_host is not None and found_host.in_task
    step_env = active_step_env()
    base_env: Mapping[str, str] = (
        step_env
        if step_env is not None
        else (footman.current().env if in_task else os.environ)
    )

    resolved_exe, toolroom_env, matched_tool = _step_toolroom_environment(
        ctx.root, tool, record, packages, base_env=base_env
    )
    merged_custom_env: dict[str, str] = {}
    if toolroom_env or env:
        merged_custom_env = {**base_env, **toolroom_env, **env}
    elif step_env is not None and not in_task:
        merged_custom_env = dict(step_env)

    handle = getattr(tools, tool)
    if not isinstance(handle, tools.Tool):
        standin_opts: dict[str, object] = {}
        if cwd != ctx.root:
            standin_opts["cwd"] = cwd
        if merged_custom_env:
            standin_opts["env"] = merged_custom_env
        try:
            standin_target = (
                handle.opts(**standin_opts)
                if standin_opts and hasattr(handle, "opts")
                else handle
            )
            standin_target(*argv)
        except (tools.ToolError, RunFailed) as error:
            fail(str(error))
        return

    exe_name = handle.argv()[0]
    if exe_name != tool and resolved_exe is None:
        resolved_exe, extra_exe_env, matched_exe = _step_toolroom_environment(
            ctx.root, exe_name, record, packages, base_env=base_env
        )
        if matched_exe:
            matched_tool = matched_exe
        if extra_exe_env:
            merged_custom_env = {**base_env, **extra_exe_env, **env}

    if resolved_exe is None:
        search_path = merged_custom_env.get("PATH") or base_env.get("PATH")
        if shutil.which(exe_name, path=search_path) is not None:
            opt_cwd: Path | None = cwd if cwd != Path.cwd() else None
            opt_env: dict[str, str] | None = merged_custom_env or None
            try:
                target_real = (
                    handle.opts(cwd=opt_cwd, env=opt_env)
                    if (opt_cwd is not None or opt_env is not None)
                    else handle
                )
                target_real(*argv)
            except tools.ToolError as error:
                out_s = error.result.stdout.strip()
                err_s = error.result.stderr.strip()
                fail(f"{error}\n{out_s}" if (out_s and err_s) else str(error))
            except RunFailed as error:
                fail(str(error))
            return
        owner_tool = matched_tool
        if not owner_tool and record is not None and record.tools:
            from livery.toolroom import Requirement

            owner_tool = Requirement.parse(record.tools[0], site=record.name).name
        binary_arg = "" if not owner_tool or owner_tool == exe_name else exe_name
        resolved_exe = deployed_tool(
            ctx.root,
            owner_tool or exe_name,
            binary_arg,
            undeployed_name=owner_tool or exe_name,
        )
    res = footman.run(
        [str(resolved_exe), *argv],
        cwd=cwd,
        env=merged_custom_env or None,
        nofail=True,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        label = f"{tool} {' '.join(argv)}".strip()
        fail(
            f"{label} exited {res.code}:\n{detail}"
            if detail
            else f"{label} exited {res.code}"
        )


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
    import livery.tools as tools

    handle = getattr(tools, argv[0], None)
    if handle is None:
        return list(argv)
    return [str(word) for word in handle.argv(*argv[1:])]
