"""The one requirement grammar: ``name[options]?<constraints>@scope``, parsed once.

Every site that names a tool or an extension spells it the same way,
and [livery.toolroom.Spec][] is the one parser:

- ``[...]`` names options: a tool's profile, or an extension's
  switches;
- ``?`` marks the requirement optional;
- ``<constraints>`` is one or more comma-separated version constraints
  using ``>=``, ``>``, ``<=``, ``<``, ``==``, ``!=`` (plus ``==X.*``
  and ``!=X.*`` prefix wildcards);
- ``@scope`` limits it to some hosts: comma-separated platforms
  (``windows``) or host keys (``windows-x64``), each excluded with a
  leading ``!``.

The parser enforces the grammar alone. What a site allows of it
(constraints, options, ``?``) is the site's own rule, so a refusal
there names the site. [livery.toolroom.Scope][] resolves a scope
against the hosts a workspace supports.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from livery.toolroom._record import HOSTS, PLATFORMS, version_key

CONSTRAINT_OPS: tuple[str, ...] = (">=", ">", "<=", "<", "==", "!=")
"""Supported version constraint operators."""

_OPS_BY_LEN: tuple[str, ...] = (">=", "<=", "==", "!=", ">", "<")
_SUPPORTED_MSG = "supported operators are >=, >, <=, <, ==, != (plus ==X.* and !=X.*)"
_TARGET_RE = re.compile(r"^[0-9][A-Za-z0-9._+\-]*$")

_HEAD = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9_.\-]+)\s*"
    r"(?:\[(?P<options>[^\]]*)\])?\s*"
    r"(?P<optional>\?)?\s*"
    r"(?P<tail>.*?)\s*$"
)

_OPTION = re.compile(r"^[A-Za-z0-9_.\-]+$")


class SpecError(ValueError):
    """A spelling the requirement grammar does not read; the message names why."""


def _padded_pair(
    left: tuple[tuple[int, ...], int], right: tuple[tuple[int, ...], int]
) -> tuple[tuple[tuple[int, ...], int], tuple[tuple[int, ...], int]]:
    l_nums, l_patch = left
    r_nums, r_patch = right
    width = max(len(l_nums), len(r_nums))
    lhs = ((*l_nums, *(0,) * (width - len(l_nums))), l_patch)
    rhs = ((*r_nums, *(0,) * (width - len(r_nums))), r_patch)
    return lhs, rhs


def _compare_versions(left: str, right: str) -> int:
    """Compare two numeric versions using right-zero-padded ``(nums, patch)``."""
    l_nums, l_patch, _ = version_key(left)
    r_nums, r_patch, _ = version_key(right)
    lhs, rhs = _padded_pair((l_nums, l_patch), (r_nums, r_patch))
    return (lhs > rhs) - (lhs < rhs)


def _highest_floor(constraints: tuple[Constraint, ...]) -> str:
    """Return the highest ``>=`` target in *constraints*, or empty string."""
    best = ""
    for constraint in constraints:
        if constraint.op != ">=":
            continue
        if not best or _compare_versions(constraint.target, best) > 0:
            best = constraint.target
    return best


def _is_digit_dotted(text: str) -> bool:
    return bool(text) and all(
        segment.isascii() and segment.isdigit() for segment in text.split(".")
    )


def _validate_constraint(
    op: str,
    target: str,
    prefix_wildcard: bool,
    *,
    where: str = "a requirement",
    spelled: str = "",
) -> None:
    context = f" in {spelled!r}" if spelled else ""
    if op not in CONSTRAINT_OPS:
        raise SpecError(
            f"{where}: {op!r}{context} is not a supported operator; {_SUPPORTED_MSG}"
        )
    if prefix_wildcard:
        if op not in ("==", "!="):
            raise SpecError(
                f"{where}: {op}{target}.*{context}: wildcard '.*' is only supported"
                " with '==' or '!='"
            )
        if not _is_digit_dotted(target):
            raise SpecError(
                f"{where}: {op}{target}.*{context}: wildcard '.*' requires"
                " dot-separated ASCII digits before '.*'"
            )
        return
    if "*" in target:
        raise SpecError(
            f"{where}: {op}{target}{context}: wildcard '*' is only supported as"
            " trailing '.*' with '==' or '!='"
        )
    if not _TARGET_RE.match(target) or version_key(target)[0] == ():
        raise SpecError(
            f"{where}: {op}{target}{context}: {target!r} is not a numeric version"
            " target"
        )


@dataclass(frozen=True)
class Constraint:
    """One version constraint clause, such as ``>=22``, ``<23``, or ``==22.*``.

    Attributes:
        op: One of ``CONSTRAINT_OPS`` (``>=``, ``>``, ``<=``, ``<``, ``==``, ``!=``).
        target: The numeric version target (without trailing ``.*`` when
            ``prefix_wildcard`` is true).
        prefix_wildcard: Whether the clause matches by numeric prefix (``==X.*``
            or ``!=X.*``).
    """

    op: str
    target: str
    prefix_wildcard: bool = False

    def __post_init__(self) -> None:
        _validate_constraint(self.op, self.target, self.prefix_wildcard)

    @classmethod
    def parse(
        cls, clause: str, *, where: str = "a requirement", spelled: str = ""
    ) -> Constraint:
        """Parse one constraint clause.

        Args:
            clause: One clause such as ``>=22``, ``<23``, ``==22.*``, ``!=10.4p1``.
            where: The site a refusal names.
            spelled: The whole spelling the clause came from, for refusals.

        Raises:
            SpecError: for unsupported operators, malformed wildcards, or
                empty/non-numeric targets.
        """
        whole = spelled or clause
        raw = clause.strip()
        if not raw:
            raise SpecError(
                f"{where}: {whole!r} has an empty constraint clause; {_SUPPORTED_MSG}"
            )
        if raw.startswith(("~=", "^", "~")) or (
            raw.startswith("=") and not raw.startswith("==")
        ):
            raise SpecError(
                f"{where}: {raw!r} in {whole!r} uses an unsupported operator;"
                f" {_SUPPORTED_MSG}"
            )
        op = ""
        rest = ""
        for candidate in _OPS_BY_LEN:
            if raw.startswith(candidate):
                op = candidate
                rest = raw[len(candidate) :].strip()
                break
        if not op:
            raise SpecError(
                f"{where}: {raw!r} in {whole!r} has no supported operator;"
                f" {_SUPPORTED_MSG}"
            )
        if not rest:
            raise SpecError(
                f"{where}: {raw!r} in {whole!r} names no version after {op!r};"
                f" {_SUPPORTED_MSG}"
            )
        if rest.endswith(".*"):
            if op not in ("==", "!="):
                raise SpecError(
                    f"{where}: {raw!r} in {whole!r}: wildcard '.*' is only supported"
                    " with '==' or '!='"
                )
            base = rest[:-2]
            if not _is_digit_dotted(base):
                raise SpecError(
                    f"{where}: {raw!r} in {whole!r}: wildcard '.*' requires"
                    " dot-separated ASCII digits before '.*'"
                )
            return cls(op, base, prefix_wildcard=True)
        if "*" in rest:
            raise SpecError(
                f"{where}: {raw!r} in {whole!r}: wildcard '*' is only supported as"
                " trailing '.*' with '==' or '!='"
            )
        if not _TARGET_RE.match(rest) or version_key(rest)[0] == ():
            raise SpecError(
                f"{where}: {raw!r} in {whole!r}: {rest!r} is not a numeric version"
                " target"
            )
        return cls(op, rest, prefix_wildcard=False)

    def satisfied_by(self, version: str) -> bool:
        """Whether *version* satisfies this constraint."""
        v_nums, v_patch, _ = version_key(version)
        t_nums, t_patch, _ = version_key(self.target)
        if v_nums == ():
            return self.op == "!="
        if self.prefix_wildcard:
            k = len(t_nums)
            padded = (*v_nums, *(0,) * max(0, k - len(v_nums)))
            matched = padded[:k] == t_nums
            return matched if self.op == "==" else not matched
        lhs, rhs = _padded_pair((v_nums, v_patch), (t_nums, t_patch))
        if self.op == ">=":
            return lhs >= rhs
        if self.op == ">":
            return lhs > rhs
        if self.op == "<=":
            return lhs <= rhs
        if self.op == "<":
            return lhs < rhs
        if self.op == "==":
            return lhs == rhs
        return lhs != rhs

    def __str__(self) -> str:
        """Canonical constraint spelling with no interior spaces."""
        return f"{self.op}{self.target}{'.*' if self.prefix_wildcard else ''}"


def _matches(host: str, tokens: tuple[str, ...]) -> bool:
    """Whether *host* is one of *tokens*, by its key or by its platform."""
    return host in tokens or host.partition("-")[0] in tokens


@dataclass(frozen=True)
class Scope:
    """The hosts a requirement is limited to, as written after ``@``.

    Attributes:
        include: The platforms and host keys named without ``!``; empty
            for every supported host.
        exclude: The platforms and host keys named with ``!``.
    """

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @classmethod
    def parse(
        cls, text: str, *, where: str = "a requirement", spelled: str = ""
    ) -> Scope:
        """The scope comma-separated *text* spells, every token checked.

        Args:
            text: The tokens after ``@``, ``linux,!linux-arm`` say.
            where: The site a refusal names.
            spelled: The whole spelling the scope came from, for a
                refusal; *text* itself when empty.

        Raises:
            SpecError: for a scope naming no token, or a token that is
                neither a platform nor a host key.
        """
        whole = spelled or text
        tokens = tuple(token.strip() for token in text.split(",") if token.strip())
        if not tokens:
            raise SpecError(
                f"{where}: {whole!r} names no host after @; a scope names a"
                f" platform ({', '.join(PLATFORMS)}) or a host key"
                f" ({', '.join(HOSTS)})"
            )
        include: list[str] = []
        exclude: list[str] = []
        for token in tokens:
            name = token.removeprefix("!")
            if name not in PLATFORMS and name not in HOSTS:
                raise SpecError(
                    f"{where}: {name!r} in {whole!r} is neither a platform"
                    f" ({', '.join(PLATFORMS)}) nor a host key ({', '.join(HOSTS)})"
                )
            (exclude if token.startswith("!") else include).append(name)
        return cls(tuple(include), tuple(exclude))

    def hosts(self, supported: Iterable[str]) -> tuple[str, ...]:
        """The hosts of *supported* this scope reaches, in their order.

        No inclusion reaches every supported host; an exclusion then
        removes its hosts, so a scope of exclusions alone starts from
        every supported host.
        """
        return tuple(
            host
            for host in supported
            if (not self.include or _matches(host, self.include))
            and not _matches(host, self.exclude)
        )

    def __bool__(self) -> bool:
        """Whether the scope limits anything: false for every host."""
        return bool(self.include or self.exclude)

    def __str__(self) -> str:
        """The scope as written after ``@``."""
        return ",".join([*self.include, *(f"!{name}" for name in self.exclude)])


@dataclass(frozen=True)
class Spec:
    """One requirement as the grammar spells it: ``name[options]?<constraints>@scope``.

    Attributes:
        name: The tool's or the extension's name.
        options: The names inside ``[...]``, in their order.
        optional: Whether ``?`` marks it optional.
        floor: The highest ``>=`` floor target; empty when no ``>=``
            comparator is declared.
        scope: The hosts it is limited to; empty for every host.
        constraints: Parsed version constraints in declaration order.
    """

    name: str
    options: tuple[str, ...] = ()
    optional: bool = False
    floor: str = ""
    scope: Scope = field(default_factory=Scope)
    constraints: tuple[Constraint, ...] = ()

    def __post_init__(self) -> None:
        if self.floor and not self.constraints:
            object.__setattr__(
                self, "constraints", (Constraint.parse(f">={self.floor}"),)
            )
        elif self.constraints and not self.floor:
            object.__setattr__(self, "floor", _highest_floor(self.constraints))

    @classmethod
    def parse(cls, text: str, *, where: str = "a requirement") -> Spec:
        """The requirement *text* spells.

        Args:
            text: ``ruff``, ``llvm[slim]>=20,<21``, ``docker?@!windows``.
            where: The site a refusal names: the one that declared it.

        Raises:
            SpecError: for a spelling the grammar does not read, an
                empty or malformed option, an invalid constraint, or a
                scope [livery.toolroom.Scope.parse][] refuses.
        """
        if "@" in text:
            head, scope_text = text.split("@", 1)
            scope = Scope.parse(scope_text, where=where, spelled=text)
        else:
            head = text
            scope = Scope()
        found = _HEAD.match(head)
        if found is None:
            raise SpecError(
                f"{where}: {text!r} is not a requirement; spell it"
                " `name[options]?<constraints>@scope`, every part after the name"
                " optional"
            )
        tail = found["tail"]
        if "[" in tail or "]" in tail:
            raise SpecError(
                f"{where}: {text!r} is not a requirement; spell it"
                " `name[options]?<constraints>@scope`, every part after the name"
                " optional"
            )
        options: tuple[str, ...] = ()
        if found["options"] is not None:
            options = tuple(part.strip() for part in found["options"].split(","))
            bad = [option for option in options if not _OPTION.match(option)]
            if bad:
                raise SpecError(
                    f"{where}: {text!r} names an option that is not a name:"
                    f" {', '.join(repr(option) for option in bad)}"
                )
        constraints: tuple[Constraint, ...] = ()
        if tail:
            clauses = tail.split(",")
            parsed: list[Constraint] = []
            for raw_clause in clauses:
                if not raw_clause.strip():
                    raise SpecError(
                        f"{where}: {text!r} has an empty constraint clause;"
                        f" {_SUPPORTED_MSG}"
                    )
                parsed.append(Constraint.parse(raw_clause, where=where, spelled=text))
            constraints = tuple(parsed)
        return cls(
            found["name"],
            options,
            found["optional"] is not None,
            _highest_floor(constraints),
            scope,
            constraints,
        )

    def __str__(self) -> str:
        """The requirement as the grammar spells it."""
        spelled = self.name
        if self.options:
            spelled += f"[{','.join(self.options)}]"
        if self.optional:
            spelled += "?"
        if self.constraints:
            spelled += ",".join(str(c) for c in self.constraints)
        if self.scope:
            spelled += f"@{self.scope}"
        return spelled
