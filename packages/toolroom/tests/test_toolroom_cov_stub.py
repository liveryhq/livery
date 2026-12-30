"""Coverage tests for toolroom stub specification and rendering."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from livery.toolroom import (
    NameCollision,
    Option,
    ToolSpec,
    Verb,
    spec_from,
)
from livery.toolroom import (
    render_python_observation as render_observation,
)
from livery.toolroom import (
    render_python_stub as render,
)
from livery.toolroom._stubs_python import (
    _arg_lines,
    _esc,
    _listed,
    _summary,
    _tree,
)


def test_tool_spec_negations_wrappers_and_color_flags() -> None:
    spec = ToolSpec(
        name="demo",
        verbs=(
            Verb(
                name="build",
                wraps=False,
                options=(
                    Option("verbose", ("--verbose",), type_name="bool"),
                    Option("strict", ("--strict",), negation="--no-strict"),
                    Option("clean", ("--clean",), negation="--dirty"),
                    Option("color", ("--color",), choices=()),
                    Option("colour", ("--colour", "-c"), choices=("auto", "off")),
                    Option(
                        "color",
                        ("--color",),
                        choices=("auto", "always", "never"),
                    ),
                    Option("colors", ("--colors",), choices=("always",)),
                ),
            ),
            Verb(
                name="run",
                wraps=True,
                options=(Option("color", (), choices=("always",)),),
            ),
            Verb(
                name="quiet",
                wraps=False,
                options=(Option("colour", ("--colour",), choices=("never",)),),
            ),
            Verb(name="plain", options=()),
        ),
    )

    assert spec.negations() == {"clean": "--dirty"}
    assert spec.wrappers() == frozenset({"run"})
    assert spec.color_flags() == {
        "build": ("--color", "always", "never"),
        "run": ("--color", "always", ""),
        "quiet": ("--colour", "", "never"),
    }


def test_render_full_tree_hoisted_aliases_positionals_and_docstrings() -> None:
    spec = ToolSpec(
        name="demo_tool",
        version="1.2.3",
        in_process=True,
        verbs=(
            # Root verb with global options (used for .flags() and root __call__).
            Verb(
                name="",
                help="Root demo tool.",
                positional="any",
                options=(
                    Option(
                        "host",
                        ("--host",),
                        help="Remote host URL.",
                        type_name="str",
                    ),
                    Option(
                        "from",
                        ("--from",),
                        help="Keyword-escaped source.",
                        type_name="str",
                    ),
                    Option(
                        "args",
                        ("--args",),
                        help="Reserved parameter name dropped to **flags.",
                        type_name="str",
                    ),
                    Option(
                        "host",
                        ("--host",),
                        help="Duplicate option ignored.",
                        type_name="str",
                    ),
                ),
            ),
            # Leaf verb with positional="none" and no options (drops bare `*,`).
            Verb(
                name="status",
                help="",
                positional="none",
                options=(),
            ),
            # Leaf verb with positional="none" and typed options (keeps `*,`).
            Verb(
                name="lint",
                help="Lint files with many flags.",
                positional="none",
                options=(
                    Option("fix", ("--fix",), type_name="bool", help="Apply fixes."),
                    Option(
                        "sign",
                        ("--sign",),
                        type_name="str",
                        optional_value=True,
                        help="Optional signing key.",
                    ),
                    Option(
                        "color",
                        ("--color",),
                        type_name="str",
                        choices=("auto", "always", "never"),
                        help="Colour mode.",
                    ),
                    Option(
                        "value",
                        ("--value",),
                        type_name="str",
                        choices=("x", "y"),
                        help="Collides with reserved import name Value.",
                    ),
                ),
            ),
            # Nested group with two subcommands sharing and differing choice sets.
            Verb(
                name="compose.up",
                help="Bring services up.",
                positional="required",
                lead="service",
                options=(
                    # Exact same (name, choices) as lint -> shares Color alias.
                    Option(
                        "color",
                        ("--color",),
                        type_name="str",
                        choices=("auto", "always", "never"),
                        help="Colour mode.",
                    ),
                ),
            ),
            Verb(
                name="compose.down",
                help="",
                positional="required",
                lead="",  # empty lead defaults to `arg`
                options=(
                    # Same name, different choices -> hoisted as Color2.
                    Option(
                        "color",
                        ("--color",),
                        type_name="str",
                        choices=("yes", "no"),
                        help="Different choices.",
                    ),
                ),
            ),
            # Required positional whose lead collides with an option name
            # falls back to *args.
            Verb(
                name="deploy",
                help="Deploy a target.",
                positional="required",
                lead="target",
                options=(
                    Option(
                        "target", ("--target",), type_name="str", help="Target env."
                    ),
                ),
            ),
        ),
    )

    text = render(spec, platform="Linux and macOS")
    assert (
        "Read from demo_tool 1.2.3 on Linux and macOS. In-process: available." in text
    )
    assert "from collections.abc import Sequence" in text
    assert "from os import PathLike" in text
    assert "from typing import Any, Literal, Self, TypeAlias, TypeVar" in text
    assert "from livery.tools import Argv, Flag, Value, ValuedFlag" in text
    assert 'Color: TypeAlias = Literal["auto", "always", "never"]' in text
    assert 'Color2: TypeAlias = Literal["yes", "no"]' in text
    assert 'Value2: TypeAlias = Literal["x", "y"]' in text
    assert '_R = TypeVar("_R")' in text
    assert '_R2 = TypeVar("_R2")' in text
    assert '_R3 = TypeVar("_R3")' in text
    assert "class DemoTool(ToolBase[_R]):" in text
    assert "class Compose(ToolBase[_R2]):" in text
    assert "class Up(ToolBase[_R3]):" in text
    assert "service: str | PathLike[str]," in text
    assert "arg: str | PathLike[str]," in text
    assert "from_: Value = ...," in text
    assert "def flags(" in text
    assert "Run this verb." in text


def test_render_minimal_no_subcommands_no_pathlike_no_aliases() -> None:
    spec = ToolSpec(
        name="tiny",
        verbs=(
            Verb(
                name="",
                help="A short standalone summary.",
                positional="none",
                options=(),
            ),
        ),
    )
    text = render(spec)
    assert "Read from tiny an unpinned version on this machine. In-process: no." in text
    assert "PathLike" not in text
    assert "Sequence" not in text
    assert "Literal" not in text
    assert "TypeAlias" not in text
    assert "Self" not in text
    assert "def flags(" not in text


def test_render_group_with_no_root_verb_emits_empty_flags_and_bare_call() -> None:
    spec = ToolSpec(
        name="grouped",
        verbs=(
            Verb(
                name="sub.leaf",
                help=" ".join(["word"] * 25),  # multi-line alone summary
                positional="none",
                options=(),
            ),
        ),
    )
    text = render(spec, in_process="no")
    # Both Grouped and Sub have no root verb -> bare __call__ and empty flags().
    assert (
        "    def flags(\n        self,\n        **flags: Any,\n    ) -> Self:" in text
    )
    assert "        *args: Any,\n        **flags: Any," in text


def test_render_refuses_reserved_import_name_collisions() -> None:
    single = ToolSpec(name="bad", verbs=(Verb(name="flag"),))
    with pytest.raises(NameCollision, match=r"verb class Flag would shadow"):
        render(single)

    plural = ToolSpec(name="bad", verbs=(Verb(name="flag"), Verb(name="value")))
    with pytest.raises(NameCollision, match=r"verb classes Flag, Value would shadow"):
        render(plural)


def test_esc_summary_listed_tree_and_arg_lines_edge_cases() -> None:
    # _esc with `][` tokens (including already backticked and plain tokens).
    assert _esc("fmt filename=path[,reset=true|false][,...] `a][b` ok") == (
        "fmt `filename=path[,reset=true|false][,...]` `a][b` ok"
    )
    assert _esc("plain text") == "plain text"

    # _listed for 1, 2, and 3 items.
    assert _listed(("Windows",)) == "Windows"
    assert _listed(("macOS", "Windows")) == "macOS and Windows"
    assert _listed(("Linux", "macOS", "Windows")) == "Linux, macOS and Windows"

    # _summary empty fallback and alone re-wrap vs multi-line.
    assert _summary("", depth=0, alone=True) == ["        Run this verb."]
    long_help = " ".join(["alpha"] * 25)
    assert len(_summary(long_help, depth=0, alone=True)) > 1

    # _tree when a verb name collides with a later nested verb prefix.
    tree = _tree((Verb("compose"), Verb("compose.up")))
    assert isinstance(tree["compose"], Verb)

    # _arg_lines covering list, optvalue, default-on negation, non-default negation,
    # explicit default, until, since, and not_on.
    (list_line,) = _arg_lines(
        Option("select", type_name="list[str]", help="Rules to select.")
    )
    assert "May be repeated" in list_line

    (arr_line,) = _arg_lines(Option("tag", type_name="list[str]", help="Tags."))
    assert "May be repeated" in arr_line

    (opt_line,) = _arg_lines(
        Option("gpg_sign", type_name="str", optional_value=True, help="Sign commit.")
    )
    assert "Value optional" in opt_line

    (neg_on_line,) = _arg_lines(
        Option(
            "clean",
            type_name="bool",
            negation="--dirty",
            default=True,
            until="2.0.0",
            not_on=("Windows",),
            help="Clean output.",
        )
    )
    assert "Defaults on. `clean=off` emits `--dirty`" in neg_on_line
    assert "Gone since 2.0.0" in neg_on_line
    assert "Not available on Windows" in neg_on_line

    (neg_off_line,) = _arg_lines(
        Option(
            "fix",
            type_name="bool",
            negation="--no-fix",
            default=False,
            since="0.4.0",
            not_on=("macOS", "Windows"),
            help="Fix problems.",
        )
    )
    assert "Defaults on." not in neg_off_line
    assert "`fix=off` emits `--no-fix`" in neg_off_line
    assert "Added in 0.4.0" in neg_off_line
    assert "Not available on macOS and Windows" in neg_off_line

    (default_line,) = _arg_lines(
        Option("jobs", type_name="int", default=4, help="Worker count.")
    )
    assert "Defaults to `4`" in default_line


def test_spec_from_and_render_observation() -> None:
    surface: dict[str, Any] = {
        "help": "Observed tool.",
        "verbs": {
            "check": {
                "help": "Check sources.",
                "wraps": False,
                "positional": "any",
                "lead": "",
                "options": {
                    "fix": {
                        "flags": ["--fix"],
                        "negation": "--no-fix",
                        "help": "Apply fixes.",
                        "type": "bool",
                        "default": False,
                        "choices": [],
                    }
                },
            }
        },
    }

    spec = spec_from(surface, name="my-tool", version="0.5.0", in_process=True)
    assert spec.name == "my-tool"
    assert spec.version == "0.5.0"
    assert spec.in_process is True
    assert spec.verbs[0].options[0].flags == ("--fix",)

    @dataclass(frozen=True)
    class _Obs:
        version: str
        platforms: tuple[str, ...]
        help: str
        verbs: dict[str, Any]

    obs = _Obs(
        version="0.5.0",
        platforms=("Linux", "macOS"),
        help=surface["help"],
        verbs=surface["verbs"],
    )
    rendered = render_observation("my-tool", obs)
    assert "Read from my-tool 0.5.0 on Linux and macOS." in rendered
    assert "class MyTool(ToolBase[_R]):" in rendered
    rendered_in_proc = render_observation("my-tool", obs, in_process=True)
    assert "In-process: available." in rendered_in_proc


def test_flag_overrides_argv_and_safe_identifier_edges() -> None:
    from livery.toolroom._stubs_python import _safe

    assert _safe("") == "_"
    assert _safe("3way") == "_3way"
    assert _safe("class") == "class_"
    assert _safe("dry-run") == "dry_run"

    spec = spec_from(
        {
            "help": "Demo.",
            "verbs": {
                "build": {
                    "help": "Build.",
                    "wraps": False,
                    "positional": "required",
                    "lead": "args",
                    "options": {
                        "empty": {"flags": [], "type": "bool", "help": ""},
                        "_3way": {"flags": ["-3"], "type": "bool", "help": ""},
                        "dry_run": {
                            "flags": ["--dry-run"],
                            "type": "bool",
                            "help": "",
                        },
                        "mode": {"flags": ["-m"], "type": "str", "help": ""},
                        "o": {"flags": ["-o"], "type": "str", "help": ""},
                    },
                },
                "class": {
                    "help": "Keyword verb.",
                    "wraps": False,
                    "positional": "none",
                    "lead": "",
                    "options": {},
                },
                "from.leaf": {
                    "help": "Keyword group.",
                    "wraps": False,
                    "positional": "none",
                    "lead": "",
                    "options": {},
                },
            },
        },
        name="demo",
        version="1.0.0",
        argv=("dotnet", "demo"),
    )
    assert spec.argv == ("dotnet", "demo")
    assert spec.flag_overrides() == {"_3way": "-3", "mode": "-m"}
    assert spec.flag_overrides(single_dash=True) == {
        "_3way": "-3",
        "dry_run": "--dry-run",
        "mode": "-m",
    }

    rendered = render(spec)
    assert "    class_: Class[_R]" in rendered
    assert "    from_: From[_R]" in rendered
    assert "        *args: str | PathLike[str]," in rendered
