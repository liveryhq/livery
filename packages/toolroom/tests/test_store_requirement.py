"""The one requirement grammar: refusals first, then the parse and the scope."""

from __future__ import annotations

import pytest

from livery.toolroom import (
    CONSTRAINT_OPS,
    HOSTS,
    SCOPE_FAMILIES,
    Constraint,
    Requirement,
    RequirementError,
    Scope,
)

# The refusals first.


def test_an_unknown_scope_token_refuses_naming_the_tokens() -> None:
    with pytest.raises(RequirementError) as caught:
        Requirement.parse("tea@!windwos", where="here")
    assert caught.value.code == "unknown_scope_token"
    text = str(caught.value)
    assert "windwos" in text
    assert "linux-glibc" in text and "linux-musl" in text and "windows-arm64" in text
    with pytest.raises(RequirementError) as empty_caught:
        Requirement.parse("tea@", where="here")
    assert empty_caught.value.code == "empty_scope"
    assert "tea@" in str(empty_caught.value)


def test_contradictory_scope_refuses_when_no_supported_host_matches() -> None:
    for text in ("linux,!linux", "windows,!windows-x64,!windows-arm64"):
        with pytest.raises(RequirementError) as caught:
            Scope.parse(text, where="here")
        assert caught.value.code == "contradictory_scope"
        assert text in str(caught.value)
    with pytest.raises(RequirementError) as req_caught:
        Requirement.parse("tea@linux,!linux", where="here")
    assert req_caught.value.code == "contradictory_scope"


def test_a_spelling_outside_the_grammar_refuses() -> None:
    for text, expected_code in (
        ("ruff>=", "missing_target"),
        ("[slim]", "invalid_requirement"),
        ("ruff[slim", "invalid_requirement"),
        ("python[typed,strict]>=0.5@!windows", "invalid_requirement"),
        ("llvm[]", "invalid_requirement"),
        ("llvm[a b]", "invalid_requirement"),
        ("ruff^1", "unsupported_operator"),
        ("ruff~1", "unsupported_operator"),
        ("ruff~=1", "unsupported_operator"),
        ("ruff=1", "unsupported_operator"),
        ("ruff>=0.5,", "empty_constraint"),
        ("ruff,>=0.5", "empty_constraint"),
        ("ruff>=0.5,,<0.6", "empty_constraint"),
        ("ruff 0.5", "missing_operator"),
        ("ruff>=nightly", "invalid_target"),
        ("node>=22.*", "invalid_wildcard"),
        ("node==22.*.1", "invalid_wildcard"),
        ("openssh==10.4p1.*", "invalid_wildcard"),
    ):
        with pytest.raises(RequirementError) as caught:
            Requirement.parse(text, where="here")
        assert caught.value.code == expected_code, (text, caught.value.code)


def test_constraint_direct_construction_and_sync() -> None:
    assert CONSTRAINT_OPS == (">=", ">", "<=", "<", "==", "!=")
    for bad_op in ("~=",):
        with pytest.raises(RequirementError) as caught:
            Constraint(bad_op, "1.0")
        assert caught.value.code == "unsupported_operator"
    with pytest.raises(RequirementError) as caught_pw:
        Constraint(">=", "22", prefix_wildcard=True)
    assert caught_pw.value.code == "invalid_wildcard"
    with pytest.raises(RequirementError) as caught_dd:
        Constraint("==", "22..1", prefix_wildcard=True)
    assert caught_dd.value.code == "invalid_wildcard"
    with pytest.raises(RequirementError) as caught_sw:
        Constraint("==", "22*")
    assert caught_sw.value.code == "invalid_wildcard"
    with pytest.raises(RequirementError) as caught_nt:
        Constraint(">=", "nightly")
    assert caught_nt.value.code == "invalid_target"
    with pytest.raises(RequirementError) as empty_caught:
        Constraint.parse("")
    assert empty_caught.value.code == "empty_constraint"
    r_floor = Requirement("node", constraints=(Constraint(">=", "22"),))
    assert r_floor.floor == "22"
    r_multi = Requirement(
        "node",
        constraints=(
            Constraint(">=", "22.0"),
            Constraint(">=", "22.10"),
            Constraint(">=", "22.5"),
            Constraint("<", "23"),
        ),
    )
    assert r_multi.floor == "22.10"
    assert str(r_multi) == "node>=22.0,>=22.10,>=22.5,<23"
    r_upper = Requirement("node", constraints=(Constraint("<", "23"),))
    assert r_upper.floor == ""
    assert str(r_upper) == "node<23"
    assert Constraint(">=", "2.40.0").satisfied_by("2.40")
    assert Constraint("==", "10.4p1").satisfied_by("10.4p1")
    assert Constraint(">", "10.4p1").satisfied_by("10.4p2")
    assert not Constraint(">=", "1.0").satisfied_by("nightly")
    assert Constraint("!=", "1.0").satisfied_by("nightly")
    assert Constraint("==", "22", prefix_wildcard=True).satisfied_by("22.14.0")
    assert Constraint("!=", "22", prefix_wildcard=True).satisfied_by("23.0.0")
    assert Constraint.parse("==22.*").satisfied_by("22.14.0")
    assert Constraint.parse("!=22.*").satisfied_by("23.0.0")


# Then the parse.


def test_every_part_of_the_grammar_parses_and_spells_back() -> None:
    req = Requirement.parse(" llvm ?>=20.1 @ linux, !linux-arm64 ", site="here")
    assert req == Requirement(
        "llvm",
        optional=True,
        constraints=(Constraint(">=", "20.1"),),
        scope=Scope(("linux",), ("linux-arm64",)),
        site="here",
    )
    assert str(req) == "llvm?>=20.1@linux,!linux-arm64"
    assert Requirement.parse("ruff") == Requirement("ruff")
    assert str(Requirement.parse("ruff")) == "ruff"
    docker = Requirement.parse("docker?>=27@!windows-arm64", site="here")
    assert docker == Requirement(
        "docker",
        optional=True,
        constraints=(Constraint(">=", "27"),),
        scope=Scope((), ("windows-arm64",)),
        site="here",
    )
    assert str(docker) == "docker?>=27@!windows-arm64"


def test_a_scope_of_exclusions_starts_from_every_supported_host() -> None:
    supported = ("linux-x64", "linux-arm64", "macos-arm64", "windows-x64")
    assert Scope().hosts(supported) == supported
    assert not Scope()
    assert Scope.parse("!windows").hosts(supported) == (
        "linux-x64",
        "linux-arm64",
        "macos-arm64",
    )
    assert Scope.parse("linux,!linux-arm64").hosts(supported) == ("linux-x64",)
    assert Scope.parse("macos-x64").hosts(supported) == ()
    assert set(Scope.parse("!linux").hosts(HOSTS)) == {
        host for host in HOSTS if not host.startswith("linux")
    }
    assert Scope.parse("linux").hosts(HOSTS) == SCOPE_FAMILIES["linux"]
    assert Scope.parse("linux-glibc").hosts(HOSTS) == SCOPE_FAMILIES["linux-glibc"]
    assert Scope.parse("linux-musl").hosts(HOSTS) == SCOPE_FAMILIES["linux-musl"]


def test_a_requirement_resolves_its_hosts_through_the_scope() -> None:
    requirement = Requirement.parse("tea>=1.1@linux,macos-arm64", site="here")
    assert requirement == Requirement(
        "tea",
        constraints=(Constraint(">=", "1.1"),),
        scope=Scope(("linux", "macos-arm64")),
        site="here",
    )
    assert requirement.on(("linux-x64", "macos-arm64", "windows-x64")) == (
        "linux-x64",
        "macos-arm64",
    )
