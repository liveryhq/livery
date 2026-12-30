"""What a command-line tool accepts, as data: the closed Layer 1 Surface IR.

An [livery.toolroom.Option][] is one option of one verb as the tool
describes it, a [livery.toolroom.Verb][] a subcommand with its options and
positional shape, and a [livery.toolroom.ToolSpec][] the tool whole. A
consumer rebuilds them from a record or from the index with
[livery.toolroom.spec_from][] and hands them to a target renderer such as
[livery.toolroom.render_python_stub][]. Nothing here runs a tool.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

OPTION_TYPES: tuple[str, ...] = ("bool", "str", "int", "float", "list[str]")
"""The closed set of canonical Layer 1 option types."""

OPTION_NAME_RE: re.Pattern[str] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
"""Valid canonical option identifier pattern."""


class SurfaceObservation(Protocol):
    """Structural contract for one observed CLI surface version."""

    @property
    def version(self) -> str: ...

    @property
    def platforms(self) -> tuple[str, ...]: ...

    @property
    def help(self) -> str: ...

    @property
    def verbs(self) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class Option:
    """One option of one tool verb, as the tool describes it."""

    name: str
    """The canonical keyword identifier: `use_directory_urls`."""
    flags: tuple[str, ...] = ()
    """What the tool accepts, longest first: `("--use-directory-urls",)`."""
    negation: str = ""
    """How this tool spells "off": `--dirty`, not always `--no-<name>`.
    Empty when the option is not a negatable flag."""
    help: str = ""
    """The tool's own one-line description, for the rendered docstring."""
    type_name: str = "str"
    """The canonical Layer 1 type: `bool`, `str`, `int`, `float`, or `list[str]`."""
    default: Any = None
    """The tool's default, when it states one."""
    choices: tuple[str, ...] = ()
    """The closed set of values the tool accepts, when it names one."""
    since: str = ""
    """The release this option first appears in, when the history knows.

    Empty when it was already there at the oldest release read: the file
    must not claim a `since` it never looked back far enough to see. Derived
    from the history at render time, never stored per release."""
    until: str = ""
    """The release this option stopped appearing in, when it has gone. A
    removed option stays in the surface, since completion should work against
    any version the reader might be running, and this is what says so."""
    not_on: tuple[str, ...] = ()
    """The platforms observed to lack this, when any have been. Empty means
    nothing contradicts it: either every platform that looked found it, or
    only one ever looked."""
    optional_value: bool = False
    """Whether the option accepts either a bare flag or an explicit value
    (for example `--gpg-sign[=<key-id>]`)."""

    def __post_init__(self) -> None:
        if not OPTION_NAME_RE.match(self.name):
            raise ValueError(
                f"invalid option name {self.name!r};"
                f" expected pattern {OPTION_NAME_RE.pattern!r}"
            )
        if self.type_name not in OPTION_TYPES:
            expected = ", ".join(OPTION_TYPES)
            raise ValueError(
                f"unsupported option type {self.type_name!r};"
                f" expected one of {expected}"
            )


@dataclass(frozen=True)
class Verb:
    """A subcommand: `mkdocs build`, `ruff check`."""

    name: str
    help: str = ""
    options: tuple[Option, ...] = ()
    not_on: tuple[str, ...] = ()
    """The platforms observed to lack this whole subcommand. Said once here
    rather than on each of its options, which is both smaller and what a
    reader wants: the command is missing, not forty flags."""
    wraps: bool = False
    """Whether the verb runs *another* command: `uv run`, `docker exec`,
    `coverage run`. Its usage trails a `[COMMAND] [ARG...]` (or "program
    options"), and everything after the verb's own arguments belongs to the
    wrapped program. The bridge must place this call's flags *before* those
    arguments, or they leak past the tool into the child."""
    positional: str = "any"
    """What positionals the verb takes, read from its usage line:

    * `"any"`: zero or more (`ruff check [FILES]...`), or unknown.
    * `"none"`: the tool declares only options (`mkdocs build [OPTIONS]`).
    * `"required"`: a required leading positional (`docker run IMAGE ...`),
      named by `lead`.
    """
    lead: str = ""
    """The name of the required leading positional, when `positional` is
    `"required"`: `image` for `docker run`, `repo` for `git clone`."""


@dataclass(frozen=True)
class ToolSpec:
    """Everything known about one tool's CLI surface, from the tool itself."""

    name: str
    help: str = ""
    version: str = ""
    """The version this was extracted from, what an audit compares."""
    verbs: tuple[Verb, ...] = field(default_factory=tuple)
    in_process: bool = False
    """Whether the tool can run inside the host process (it publishes a
    `[console_scripts]` entry point)."""
    argv: tuple[str, ...] = ()
    """Default command prefix for invoking the tool when its executable
    name differs from `name`."""

    def flag_overrides(self, *, single_dash: bool = False) -> dict[str, str]:
        """Map option names whose default synthesis differs from declared flags."""
        overrides: dict[str, str] = {}
        for verb in self.verbs:
            for option in verb.options:
                if not option.flags:
                    continue
                key = option.name
                if len(key) >= 2 and key[0] == "_" and key[1].isdigit():
                    key = key[1:]
                norm = key.rstrip("_").replace("_", "-")
                default = f"-{norm}" if single_dash or len(norm) == 1 else f"--{norm}"
                if default not in option.flags:
                    overrides.setdefault(option.name, option.flags[0])
        return dict(sorted(overrides.items()))

    def negations(self) -> dict[str, str]:
        """Map each option to its negation where it is not `--no-<name>`.

        Only the exceptions: a table of things that already work would be
        noise, and would have to be regenerated far more often.
        """
        exceptions: dict[str, str] = {}
        for verb in self.verbs:
            for option in verb.options:
                if not option.negation:
                    continue
                default = "--no-" + option.name.replace("_", "-")
                if option.negation != default:
                    exceptions[option.name] = option.negation
        return exceptions

    def wrappers(self) -> frozenset[str]:
        """The dotted verb paths that wrap a command.

        The bridge places a wrapper's flags before the child's argv
        instead of passing them into the child.
        """
        return frozenset(verb.name for verb in self.verbs if verb.wraps)

    def color_flags(self) -> dict[str, tuple[str, str, str]]:
        """The colour switch this tool exposes, per verb.

        The value is `{verb: (flag, on, off)}`.

        A verb with a `--color`/`--colour`/`--colors` option taking a closed set
        that includes `always`/`never`: the spelling a host would force to
        make the tool colour past its own non-tty check (or stay quiet past an
        ignored `NO_COLOR`). Both directions fall out of the one `choices` list,
        so detecting the *off* form costs nothing. Empty when the tool has no
        such switch, in which case it is assumed to obey `FORCE_COLOR`/`NO_COLOR`.
        """
        found: dict[str, tuple[str, str, str]] = {}
        for verb in self.verbs:
            for option in verb.options:
                detected = _color_option(option)
                if detected is not None:
                    found[verb.name] = detected
                    break
        return found


_COLOR_KEYWORDS = frozenset({"color", "colour", "colors", "colours"})


def _color_option(option: Option) -> tuple[str, str, str] | None:
    """`(flag, on, off)` if *option* is a `--color`-style switch, else None."""
    if option.name not in _COLOR_KEYWORDS or not option.choices:
        return None
    choices = set(option.choices)
    on = "always" if "always" in choices else ""
    off = "never" if "never" in choices else ""
    if not on and not off:
        return None
    flag = option.flags[0] if option.flags else f"--{option.name}"
    return (flag, on, off)


def spec_from(
    surface: Mapping[str, Any],
    *,
    name: str,
    version: str = "",
    in_process: bool = False,
    argv: Iterable[str] = (),
) -> ToolSpec:
    """The spec a surface describes: the shape the records and the index hold.

    *surface* carries `help` and `verbs`, each verb its options in the
    record's key shape; the inverse of what the extractor writes.
    """
    return ToolSpec(
        name=name,
        help=surface.get("help", ""),
        version=version,
        in_process=in_process,
        argv=tuple(argv),
        verbs=tuple(
            Verb(
                name=verb_name,
                help=verb.get("help", ""),
                wraps=verb.get("wraps", False),
                positional=verb.get("positional", "any"),
                lead=verb.get("lead", ""),
                options=tuple(
                    Option(
                        name=option_name,
                        flags=tuple(option.get("flags", ())),
                        negation=option.get("negation", ""),
                        help=option.get("help", ""),
                        type_name=option.get("type", "str"),
                        default=option.get("default"),
                        choices=tuple(option.get("choices", ())),
                        optional_value=bool(option.get("optional_value", False)),
                    )
                    for option_name, option in verb.get("options", {}).items()
                ),
            )
            for verb_name, verb in surface.get("verbs", {}).items()
        ),
    )


def platforms_phrase(platforms: Iterable[str]) -> str:
    """`Linux, Windows and macOS`: the platforms a stub's header names."""
    listed = list(platforms)
    if not listed:
        return "this machine"
    if len(listed) == 1:
        return listed[0]
    return f"{', '.join(listed[:-1])} and {listed[-1]}"
