"""The renderer's own rules, at the seams a stub's text depends on."""

from __future__ import annotations

import pytest

from livery.toolroom import (
    Option,
    Verb,
    normalize_option_type,
    platforms_phrase,
    python_class_name,
    render_python_handles,
)
from livery.toolroom._stubs_python import (
    _annotation,
    _arg_lines,
    _argv_property,
    _esc,
    _md_safe,
    _quoted,
    _verbs,
)


def test_an_option_that_takes_a_value_or_stands_alone_is_a_valued_flag():
    assert _annotation(Option("gpg_sign", type_name="optvalue")) == "ValuedFlag"
    assert _annotation(Option("m", type_name="str")) == "Value"
    assert _annotation(Option("f", ("--f",), type_name="bool")) == "Flag"


def test_value_options_accept_a_sequence():
    """`select=["E", "F"]` works at run time, so it must type-check.

    The bridge repeats a flag once per item; whether the tool accepts the
    repetition is the tool's business, not the stub's.
    """
    assert _annotation(Option("select", ("--select",), type_name="str")) == "Value"


def test_the_stub_escapes_backslashes_in_help_text():
    # mypy's `--exclude '/setup\.py$'` must land as a literal in the docstring,
    # not an invalid `\.` escape a compiler warns on.
    assert _esc(r"a \.py$ b") == r"a \\.py$ b"


def test_bracket_groups_a_space_apart_render_as_code_spans():
    """Markdown reads `[a] [b]` as a reference link; a usage line is code."""
    assert _esc("git lfs fetch [options] [<remote> [<ref>...]]") == (
        "git lfs fetch `[options]` `[<remote>` `[<ref>...]]`"
    )
    # A lone bracket group is plain text, as before.
    assert _esc("git lfs track [pattern]") == "git lfs track [pattern]"


def test_a_choice_is_spelled_double_quoted_and_escaped():
    assert _quoted("auto") == '"auto"'
    assert _quoted('say "hi"') == '"say \\"hi\\""'


def test_an_args_entry_keeps_the_tools_words_verbatim():
    option = Option(
        "ours",
        ("--ours",),
        type_name="bool",
        help=(
            "When restoring files in the working tree from the index, use stage "
            "#2 (ours) or #3 (theirs) for unmerged paths"
        ),
    )
    (line,) = _arg_lines(option)
    assert line.lstrip().startswith("ours: ")
    assert "#2 (ours)" in line  # verbatim: mid-line needs no escape


def test_md_safe_touches_only_a_leading_header_and_quote():
    safe = _md_safe(
        ["            #2 heading", "            > quote", "            mid # hash"]
    )
    assert safe[0].endswith("\\\\#2 heading")
    assert safe[1].endswith("\\\\> quote")
    assert safe[2].endswith("mid # hash")  # a mid-line hash is not a block


def test_a_choice_set_without_an_alias_is_spelled_inline():
    option = Option("color", ("--color",), choices=("auto", "never"))
    inline = 'Literal["auto", "never"]'
    assert _annotation(option) == f"{inline} | Sequence[{inline}] | None"
    hoisted: dict[tuple[str, tuple[str, ...]], str] = {
        ("color", ("auto", "never")): "Color"
    }
    assert _annotation(option, hoisted) == "Color | Sequence[Color] | None"


def test_the_verb_walk_skips_a_node_that_is_neither_group_nor_verb():
    verb = Verb("check")
    tree: dict[str, object] = {"check": verb, "compose": {"up": verb}, "": "root"}
    assert list(_verbs(tree)) == [verb, verb]


def test_a_long_argv_return_type_wraps_the_signature():
    short = _argv_property(("Ruff",), 0)
    assert short == "    @property\n    def argv(self) -> Ruff[Argv]: ..."
    path = ("Docker", *(f"VeryLongSubcommandName{i}" for i in range(3)))
    long = _argv_property(path, 3)
    assert long.startswith("    @property\n    def argv(\n        self,\n    ) -> ")
    assert long.endswith("[Argv]: ...")


def test_the_platforms_phrase_names_none_one_and_many():
    assert platforms_phrase([]) == "this machine"
    assert platforms_phrase(["Linux"]) == "Linux"
    assert platforms_phrase(["Linux", "Windows", "macOS"]) == "Linux, Windows and macOS"


def test_class_name_normalises_punctuation_and_casing():
    assert python_class_name("ruff") == "Ruff"
    assert python_class_name("gh") == "Gh"
    assert python_class_name("git-lfs") == "GitLfs"
    assert python_class_name("pre_commit") == "PreCommit"


def test_normalize_option_type_and_option_validation():
    assert normalize_option_type("choice") == ("str", False)
    assert normalize_option_type("choice[]") == ("list[str]", False)
    assert normalize_option_type("str[]") == ("list[str]", False)
    assert normalize_option_type("list[str]") == ("list[str]", False)
    assert normalize_option_type("optvalue") == ("str", True)
    assert normalize_option_type("bool") == ("bool", False)
    assert normalize_option_type("str") == ("str", False)
    assert normalize_option_type("int") == ("int", False)
    assert normalize_option_type("float") == ("float", False)
    assert normalize_option_type("str", optional_value=True) == ("str", True)
    with pytest.raises(ValueError, match="unsupported option type"):
        normalize_option_type("bytes")

    opt = Option("gpg_sign", type_name="optvalue")
    assert opt.type_name == "str"
    assert opt.optional_value is True

    for bad in ("bad-name", "1abc", ""):
        with pytest.raises(ValueError, match="invalid option name"):
            Option(bad)


def test_render_python_handles():
    rendered = render_python_handles(["ruff", "git-lfs"])
    assert rendered == (
        "# Rendered by toolroom: the handles this workspace locks. Do not edit by hand.\n"
        "from livery.tools import Result\n"
        "from livery.tools_stubs.stubs.ruff import Ruff as Ruff\n"
        "from livery.tools_stubs.stubs.git-lfs import GitLfs as GitLfs\n"
        "\n"
        "ruff: Ruff[Result]\n"
        "git-lfs: GitLfs[Result]\n"
    )
    empty = render_python_handles([])
    assert empty == (
        "# Rendered by toolroom: the handles this workspace locks. Do not edit by hand.\n"
        "from livery.tools import Result\n"
        "\n"
    )
    assert render_python_handles(["ruff"], banner="") == (
        "from livery.tools import Result\n"
        "from livery.tools_stubs.stubs.ruff import Ruff as Ruff\n"
        "\n"
        "ruff: Ruff[Result]\n"
    )
    assert render_python_handles(["ruff"], banner="# Line 1\n\nLine 2") == (
        "# Line 1\n"
        "#\n"
        "# Line 2\n"
        "from livery.tools import Result\n"
        "from livery.tools_stubs.stubs.ruff import Ruff as Ruff\n"
        "\n"
        "ruff: Ruff[Result]\n"
    )
