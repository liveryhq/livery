"""The one requirement grammar: refusals first, then the parse and the scope."""

from __future__ import annotations

import pytest

from livery.toolroom import (
    CONSTRAINT_OPS,
    HOSTS,
    Constraint,
    LockError,
    Requirement,
    Scope,
    Spec,
    SpecError,
)

# The refusals first.


def test_an_unknown_scope_token_refuses_naming_the_tokens() -> None:
    with pytest.raises(SpecError) as caught:
        Spec.parse("tea@!windwos", where="here")
    text = str(caught.value)
    assert text.startswith("here: 'windwos' in 'tea@!windwos' is neither a platform")
    assert "(windows, macos, linux)" in text and "windows-arm" in text
    with pytest.raises(SpecError, match=r"here: 'tea@' names no host after @"):
        Spec.parse("tea@", where="here")


def test_a_spelling_outside_the_grammar_refuses() -> None:
    for text in ("ruff>=", "[slim]", "ruff[slim"):
        with pytest.raises(SpecError):
            Spec.parse(text, where="here")
    for text in ("ruff^1", "ruff~1", "ruff~=1", "ruff=1"):
        with pytest.raises(SpecError, match=r"supported operators are >=, >, <=, <"):
            Spec.parse(text, where="here")
    for text in ("ruff>=0.5,", "ruff,>=0.5", "ruff>=0.5,,<0.6"):
        with pytest.raises(SpecError, match="empty constraint clause"):
            Spec.parse(text, where="here")
    with pytest.raises(SpecError, match="no supported operator"):
        Spec.parse("ruff 0.5", where="here")
    with pytest.raises(SpecError, match="not a numeric version target"):
        Spec.parse("ruff>=nightly", where="here")
    with pytest.raises(SpecError, match=r"wildcard '\.\*' is only supported"):
        Spec.parse("node>=22.*", where="here")
    with pytest.raises(SpecError, match=r"wildcard '\*' is only supported"):
        Spec.parse("node==22.*.1", where="here")
    with pytest.raises(SpecError, match="dot-separated ASCII digits"):
        Spec.parse("openssh==10.4p1.*", where="here")
    with pytest.raises(SpecError, match=r"names an option that is not a name: ''"):
        Spec.parse("llvm[]", where="here")
    with pytest.raises(SpecError, match=r"names an option that is not a name: 'a b'"):
        Spec.parse("llvm[a b]", where="here")


def test_constraint_direct_construction_and_sync() -> None:
    assert CONSTRAINT_OPS == (">=", ">", "<=", "<", "==", "!=")
    with pytest.raises(SpecError, match="not a supported operator"):
        Constraint("~=", "1.0")
    with pytest.raises(SpecError, match=r"wildcard '\.\*' is only supported"):
        Constraint(">=", "22", prefix_wildcard=True)
    with pytest.raises(SpecError, match="dot-separated ASCII digits"):
        Constraint("==", "22..1", prefix_wildcard=True)
    with pytest.raises(SpecError, match=r"wildcard '\*' is only supported"):
        Constraint("==", "22*")
    with pytest.raises(SpecError, match="not a numeric version target"):
        Constraint(">=", "nightly")
    with pytest.raises(SpecError, match="empty constraint clause"):
        Constraint.parse("")
    # Floor and constraints stay synchronized on Spec and Requirement.
    s_floor = Spec("node", floor="22")
    assert s_floor.constraints == (Constraint(">=", "22"),)
    s_multi = Spec(
        "node",
        constraints=(
            Constraint(">=", "22.0"),
            Constraint(">=", "22.10"),
            Constraint(">=", "22.5"),
            Constraint("<", "23"),
        ),
    )
    assert s_multi.floor == "22.10"
    assert str(s_multi) == "node>=22.0,>=22.10,>=22.5,<23"
    s_upper = Spec("node", constraints=(Constraint("<", "23"),))
    assert s_upper.floor == ""
    assert str(s_upper) == "node<23"
    assert Constraint(">=", "2.40.0").satisfied_by("2.40")
    assert Constraint("==", "10.4p1").satisfied_by("10.4p1")
    assert Constraint(">", "10.4p1").satisfied_by("10.4p2")
    assert not Constraint(">=", "1.0").satisfied_by("nightly")
    assert Constraint("!=", "1.0").satisfied_by("nightly")
    assert Constraint("==", "22", prefix_wildcard=True).satisfied_by("22.14.0")
    assert Constraint("!=", "22", prefix_wildcard=True).satisfied_by("23.0.0")
    assert Constraint.parse("==22.*").satisfied_by("22.14.0")
    assert Constraint.parse("!=22.*").satisfied_by("23.0.0")


def test_a_tool_requirement_refuses_options_and_takes_the_rest() -> None:
    with pytest.raises(LockError, match="names options; a tool requirement takes none"):
        Requirement.parse("llvm[slim]", site="here")
    requirement = Requirement.parse("docker?>=27@!windows-arm", site="here")
    assert requirement == Requirement(
        "docker", "27", "here", (), True, ("windows-arm",)
    )
    assert str(requirement) == "docker?>=27@!windows-arm"


# Then the parse.


def test_every_part_of_the_grammar_parses_and_spells_back() -> None:
    spec = Spec.parse(" llvm[slim, debug]?>=20.1 @ linux, !linux-arm ")
    assert spec == Spec(
        "llvm", ("slim", "debug"), True, "20.1", Scope(("linux",), ("linux-arm",))
    )
    assert str(spec) == "llvm[slim,debug]?>=20.1@linux,!linux-arm"
    assert Spec.parse("ruff") == Spec("ruff")
    assert str(Spec.parse("ruff")) == "ruff"


def test_a_scope_of_exclusions_starts_from_every_supported_host() -> None:
    supported = ("linux-x64", "linux-arm", "macos-arm", "windows-x64")
    assert Scope().hosts(supported) == supported
    assert not Scope()
    assert Scope.parse("!windows").hosts(supported) == (
        "linux-x64",
        "linux-arm",
        "macos-arm",
    )
    # A platform and a host key, included then excluded.
    assert Scope.parse("linux,!linux-arm").hosts(supported) == ("linux-x64",)
    # A scope reaching no supported host is empty, never an error here:
    # whether that refuses is the site's rule.
    assert Scope.parse("macos-x64").hosts(supported) == ()
    assert set(Scope.parse("!linux").hosts(HOSTS)) == {
        host for host in HOSTS if not host.startswith("linux")
    }


def test_a_requirement_resolves_its_hosts_through_the_scope() -> None:
    requirement = Requirement.parse("tea>=1.1@linux,macos-arm", site="here")
    assert requirement == Requirement("tea", "1.1", "here", ("linux", "macos-arm"))
    assert requirement.on(("linux-x64", "macos-arm", "windows-x64")) == (
        "linux-x64",
        "macos-arm",
    )
