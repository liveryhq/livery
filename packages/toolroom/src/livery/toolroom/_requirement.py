"""The one requirement grammar: ``name?<constraints>@scope``, parsed once.

Every site that names a tool or an extension spells it the same way,
and [livery.toolroom.Requirement][] is the one parser:

- ``?`` marks the requirement optional;
- ``<constraints>`` is one or more comma-separated version constraints
  using ``>=``, ``>``, ``<=``, ``<``, ``==``, ``!=`` (plus ``==X.*``
  and ``!=X.*`` prefix wildcards);
- ``@scope`` limits it to some hosts: comma-separated scope families
  (``linux``, ``linux-glibc``, ``linux-musl``, ``macos``, ``windows``)
  or host keys (``windows-x64``, ``linux-x64-musl``), each excluded
  with a leading ``!``.

The parser enforces the grammar alone. What a site allows of it
(constraints, ``?``, scope) is the site's own rule, so a refusal there
names the site. [livery.toolroom.Scope][] resolves a scope against the
hosts a workspace supports.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import ClassVar

from livery.toolroom._errors import ToolroomError
from livery.toolroom._record import HOSTS, version_key

CONSTRAINT_OPS: tuple[str, ...] = (">=", ">", "<=", "<", "==", "!=")
"""Supported version constraint operators."""

SCOPE_FAMILIES: dict[str, tuple[str, ...]] = {
    "linux": ("linux-arm64", "linux-arm64-musl", "linux-x64", "linux-x64-musl"),
    "linux-glibc": ("linux-arm64", "linux-x64"),
    "linux-musl": ("linux-arm64-musl", "linux-x64-musl"),
    "macos": ("macos-arm64", "macos-x64"),
    "windows": ("windows-arm64", "windows-x64"),
}
"""Named host families accepted inside ``@scope`` and ``[toolroom] hosts``."""

_OPS_BY_LEN: tuple[str, ...] = (">=", "<=", "==", "!=", ">", "<")
_SUPPORTED_MSG = "supported operators are >=, >, <=, <, ==, != (plus ==X.* and !=X.*)"
_TARGET_RE = re.compile(r"^[0-9][A-Za-z0-9._+\-]*$")

_HEAD = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9_.\-]+)\s*"
    r"(?P<optional>\?)?\s*"
    r"(?P<tail>.*?)\s*$"
)


class RequirementError(ToolroomError, ValueError):
    """A spelling the requirement grammar rejects, tagged with a closed code."""

    CODES: ClassVar[tuple[str, ...]] = (
        "contradictory_scope",
        "empty_constraint",
        "empty_scope",
        "invalid_requirement",
        "invalid_target",
        "invalid_wildcard",
        "missing_operator",
        "missing_target",
        "unknown_scope_token",
        "unsupported_operator",
    )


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
        raise RequirementError(
            f"{where}: operator {op!r}{context} is not supported; {_SUPPORTED_MSG}",
            code="unsupported_operator",
        )
    if prefix_wildcard:
        if op not in ("==", "!="):
            raise RequirementError(
                f"{where}: {op}{target}.*{context}: trailing wildcard '.*' is only"
                " supported with '==' or '!='",
                code="invalid_wildcard",
            )
        if not _is_digit_dotted(target):
            raise RequirementError(
                f"{where}: {op}{target}.*{context}: wildcard '.*' requires"
                f" dot-separated ASCII digits before '.*', got {target!r}",
                code="invalid_wildcard",
            )
        return
    if "*" in target:
        raise RequirementError(
            f"{where}: {op}{target}{context}: wildcard '*' is only supported as"
            " trailing '.*' with '==' or '!='",
            code="invalid_wildcard",
        )
    if not _TARGET_RE.match(target) or version_key(target)[0] == ():
        raise RequirementError(
            f"{where}: {op}{target}{context}: {target!r} is not a numeric version"
            " target (expected digits such as '22' or '2.40.1')",
            code="invalid_target",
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
            RequirementError: for unsupported operators, malformed wildcards, or
                empty/non-numeric targets.
        """
        whole = spelled or clause
        raw = clause.strip()
        if not raw:
            raise RequirementError(
                f"{where}: {whole!r} has an empty constraint clause; {_SUPPORTED_MSG}",
                code="empty_constraint",
            )
        if raw.startswith(("~=", "^", "~")) or (
            raw.startswith("=") and not raw.startswith("==")
        ):
            raise RequirementError(
                f"{where}: {raw!r} in {whole!r} uses an unsupported operator;"
                f" {_SUPPORTED_MSG}",
                code="unsupported_operator",
            )
        op = ""
        rest = ""
        for candidate in _OPS_BY_LEN:
            if raw.startswith(candidate):
                op = candidate
                rest = raw[len(candidate) :].strip()
                break
        if not op:
            raise RequirementError(
                f"{where}: {raw!r} in {whole!r} has no supported operator;"
                f" {_SUPPORTED_MSG}",
                code="missing_operator",
            )
        if not rest:
            raise RequirementError(
                f"{where}: {raw!r} in {whole!r} names no version target after {op!r};"
                f" {_SUPPORTED_MSG}",
                code="missing_target",
            )
        if rest.endswith(".*"):
            if op not in ("==", "!="):
                raise RequirementError(
                    f"{where}: {raw!r} in {whole!r}: trailing wildcard '.*' is only"
                    " supported with '==' or '!='",
                    code="invalid_wildcard",
                )
            base = rest[:-2]
            if not _is_digit_dotted(base):
                raise RequirementError(
                    f"{where}: {raw!r} in {whole!r}: wildcard '.*' requires"
                    f" dot-separated ASCII digits before '.*', got {base!r}",
                    code="invalid_wildcard",
                )
            return cls(op, base, prefix_wildcard=True)
        if "*" in rest:
            raise RequirementError(
                f"{where}: {raw!r} in {whole!r}: wildcard '*' is only supported as"
                " trailing '.*' with '==' or '!='",
                code="invalid_wildcard",
            )
        if not _TARGET_RE.match(rest) or version_key(rest)[0] == ():
            raise RequirementError(
                f"{where}: {raw!r} in {whole!r}: {rest!r} is not a numeric version"
                " target (expected digits such as '22' or '2.40.1')",
                code="invalid_target",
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
    """Whether *host* is matched by any host key or scope family in *tokens*."""
    for token in tokens:
        if host == token:
            return True
        family = SCOPE_FAMILIES.get(token)
        if family is not None and host in family:
            return True
    return False


@dataclass(frozen=True)
class Scope:
    """The hosts a requirement is limited to, as written after ``@``.

    Attributes:
        include: The scope families and host keys named without ``!``; empty
            for every supported host.
        exclude: The scope families and host keys named with ``!``.
    """

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @classmethod
    def parse(
        cls, text: str, *, where: str = "a requirement", spelled: str = ""
    ) -> Scope:
        """The scope comma-separated *text* spells, every token checked.

        Args:
            text: The tokens after ``@``, such as ``linux,!linux-arm64``.
            where: The site a refusal names.
            spelled: The whole spelling the scope came from, for a
                refusal; *text* itself when empty.

        Raises:
            RequirementError: for a scope naming no token, or a token that is
                neither a scope family nor a host key.
        """
        scope = _parse_scope(text, where=where, spelled=spelled, allow_empty=False)
        return scope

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


def _parse_scope(
    text: str,
    *,
    where: str = "a requirement",
    spelled: str = "",
    allow_empty: bool = False,
) -> Scope:
    """Parse a comma-separated scope, optionally deferring empty-host refusal."""
    whole = spelled or text
    tokens = tuple(token.strip() for token in text.split(",") if token.strip())
    if not tokens:
        raise RequirementError(
            f"{where}: {whole!r} names no host after '@'; a scope names a family"
            f" ({', '.join(SCOPE_FAMILIES)}) or a host key ({', '.join(HOSTS)})",
            code="empty_scope",
        )
    include: list[str] = []
    exclude: list[str] = []
    for token in tokens:
        name = token.removeprefix("!")
        if name not in SCOPE_FAMILIES and name not in HOSTS:
            raise RequirementError(
                f"{where}: token {name!r} in {whole!r} is neither a scope family"
                f" ({', '.join(SCOPE_FAMILIES)}) nor a host key ({', '.join(HOSTS)})",
                code="unknown_scope_token",
            )
        (exclude if token.startswith("!") else include).append(name)
    scope = Scope(tuple(include), tuple(exclude))
    if not allow_empty and not scope.hosts(HOSTS):
        raise RequirementError(
            f"{where}: scope {whole!r} matches no supported host ({', '.join(HOSTS)})",
            code="contradictory_scope",
        )
    return scope


@dataclass(frozen=True)
class Requirement:
    """One site's requirement: ``name?<constraints>@scope``.

    Attributes:
        name: The tool's or extension's name.
        optional: Whether ``?`` marks it optional.
        constraints: Parsed version constraints in declaration order.
        scope: The hosts it is limited to; empty for every supported host.
        site: Where the requirement was declared, for refusals.
    """

    name: str
    optional: bool = False
    constraints: tuple[Constraint, ...] = ()
    scope: Scope = field(default_factory=Scope)
    site: str = ""

    @property
    def floor(self) -> str:
        """The highest ``>=`` target in ``constraints``, or empty string."""
        return _highest_floor(self.constraints)

    @classmethod
    def parse(cls, text: str, *, site: str = "", where: str = "") -> Requirement:
        """Parse ``name?<constraints>@scope``.

        Args:
            text: ``ruff``, ``node>=22,<23@linux-glibc``, ``docker?@!windows``.
            site: Logical declaration site stored on the returned `Requirement`.
            where: Override label for refusal messages (defaults to *site*).

        Raises:
            RequirementError: for malformed syntax, bracketed options, invalid
                constraints, or unknown scope tokens.
        """
        label = where or site or "a requirement"
        if "@" in text:
            head, scope_text = text.split("@", 1)
            scope = Scope.parse(scope_text, where=label, spelled=text)
        else:
            head = text
            scope = Scope()
        found = _HEAD.match(head)
        if found is None:
            raise RequirementError(
                f"{label}: {text!r} is not a valid requirement; spell it"
                " `name?<constraints>@scope` with every part after the name optional",
                code="invalid_requirement",
            )
        tail = found["tail"]
        if "[" in text or "]" in text or "[" in tail or "]" in tail:
            raise RequirementError(
                f"{label}: {text!r} contains brackets; requirement options are not"
                " supported, spell it `name?<constraints>@scope`",
                code="invalid_requirement",
            )
        constraints: tuple[Constraint, ...] = ()
        if tail:
            clauses = tail.split(",")
            parsed: list[Constraint] = []
            for raw_clause in clauses:
                if not raw_clause.strip():
                    raise RequirementError(
                        f"{label}: {text!r} has an empty constraint clause;"
                        f" {_SUPPORTED_MSG}",
                        code="empty_constraint",
                    )
                parsed.append(Constraint.parse(raw_clause, where=label, spelled=text))
            constraints = tuple(parsed)
        return cls(
            name=found["name"],
            optional=found["optional"] is not None,
            constraints=constraints,
            scope=scope,
            site=site,
        )

    def satisfied_by(self, version: str) -> bool:
        """Whether *version* satisfies every declared constraint."""
        return all(constraint.satisfied_by(version) for constraint in self.constraints)

    def on(self, locked: Iterable[str]) -> tuple[str, ...]:
        """The hosts of *locked* this requirement applies to, in their order."""
        return self.scope.hosts(locked)

    def __str__(self) -> str:
        """The canonical requirement spelling."""
        spelled = self.name
        if self.optional:
            spelled += "?"
        if self.constraints:
            spelled += ",".join(str(c) for c in self.constraints)
        if self.scope:
            spelled += f"@{self.scope}"
        return spelled
