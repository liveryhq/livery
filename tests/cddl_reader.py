"""Read a CDDL schema and say whether a decoded CBOR value matches one of its rules.

This covers a part of CDDL (RFC 8610), and refuses the rest by name, so a rule
is never half understood:

- types: literals, `a..b` ranges, `.size`, `.regexp`, choices with `/`,
  parentheses, the prelude names in `PRELUDE`, and the schema's own rules
- arrays and maps, with `?`, `*`, `+` and `n*m` before a member
- map members written `key: type`, or `type => type` for the keys no literal
  member names

A match also names the parts of the schema it used, its points, so a test can
list the parts no value reached. There is a point for each rule (`tree`), each
alternative of a choice (`segment/hole`) and each member that may be absent
(`tombstone.superseded_by`).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from livery.cbor import INT_MAX, INT_MIN, Value

Points = frozenset[str]
#: The points a value used, or `None` when it does not match.
Check = Callable[[Value], Points | None]

_NONE: Points = frozenset()


def _when(test: Callable[[Value], bool]) -> Check:
    return lambda value: _NONE if test(value) else None


def _integer(low: int, high: int) -> Check:
    # `bool` is a subclass of `int` in Python and a different CBOR type.
    return _when(
        lambda value: (
            isinstance(value, int)
            and not isinstance(value, bool)
            and low <= value <= high
        )
    )


PRELUDE: Mapping[str, Check] = {
    "any": _when(lambda value: True),
    "bool": _when(lambda value: isinstance(value, bool)),
    "bstr": _when(lambda value: isinstance(value, bytes)),
    "int": _integer(INT_MIN, INT_MAX),
    "null": _when(lambda value: value is None),
    "tstr": _when(lambda value: isinstance(value, str)),
    "uint": _integer(0, INT_MAX),
}

# Every name RFC 8610 appendix D defines. A schema may not define one again.
RESERVED = frozenset(
    [
        "any",
        "b64legacy",
        "b64url",
        "bigfloat",
        "bigint",
        "bignint",
        "biguint",
        "bool",
        "bstr",
        "bytes",
        "cbor-any",
        "decfrac",
        "eb16",
        "eb64legacy",
        "eb64url",
        "encoded-cbor",
        "false",
        "float",
        "float16",
        "float16-32",
        "float32",
        "float32-64",
        "float64",
        "int",
        "integer",
        "mime-message",
        "nil",
        "nint",
        "null",
        "number",
        "regexp",
        "tdate",
        "text",
        "time",
        "true",
        "tstr",
        "uint",
        "undefined",
        "unsigned",
        "uri",
    ]
)

_TOKEN = re.compile(
    r"""
    (?P<skip>\s+|;[^\n]*)
  | (?P<text>"[^"\\]*")
  | (?P<bytes>'[^'\\]*')
  | (?P<occur>\d+\*\d*|\*\d+|[*+?])
  | (?P<number>\d+)
  | (?P<control>\.[a-z]+)
  | (?P<name>[A-Za-z_][A-Za-z0-9_-]*)
  | (?P<mark>\.\.|=>|[=/:,()\[\]{}])
    """,
    re.VERBOSE,
)


class SchemaError(ValueError):
    """The schema uses CDDL this reader does not cover, or is not CDDL."""


@dataclass(frozen=True)
class Schema:
    """A CDDL schema that has been read.

    Attributes:
        rules: For each rule name, a function that gives the points a value
            used, or `None` when the value does not match.
        points: Every point of the schema.
    """

    rules: Mapping[str, Check]
    points: Points


@dataclass(frozen=True)
class _Member:
    """One member of an array or map, and how many times it may occur."""

    check: Check
    low: int = 1
    high: int | None = 1
    key: str | None = None
    key_check: Check | None = None


@dataclass
class _Reader:
    tokens: list[tuple[str, str]]
    used: set[str] = field(default_factory=set[str])
    rules: dict[str, Check] = field(default_factory=dict[str, Check])
    points: set[str] = field(default_factory=set[str])
    at: int = 0

    def peek(self, ahead: int = 0) -> tuple[str, str]:
        place = self.at + ahead
        return self.tokens[place] if place < len(self.tokens) else ("end", "")

    def take(self, *wanted: str) -> str:
        _kind, text = self.peek()
        if wanted and text not in wanted:
            raise SchemaError(f"expected {' or '.join(wanted)}, got {text or 'end'!r}")
        self.at += 1
        return text

    def point(self, name: str, check: Check) -> Check:
        """*check*, whose match also uses the point *name*."""
        self.points.add(name)
        own = frozenset([name])

        def pointed(value: Value) -> Points | None:
            used = check(value)
            return None if used is None else used | own

        return pointed

    def read_rules(self) -> None:
        while self.peek()[0] != "end":
            kind, name = self.peek()
            if kind != "name":
                raise SchemaError(f"expected a rule name, got {name!r}")
            if name in RESERVED:
                raise SchemaError(f"rule {name!r} has a name CDDL defines")
            if name in self.rules:
                raise SchemaError(f"rule {name!r} is defined twice")
            self.at += 1
            self.take("=")
            self.rules[name] = self.point(name, self.read_type(name))
        missing = sorted(self.used - set(self.rules))
        if missing:
            raise SchemaError(f"no rule is named {', '.join(missing)}")

    def read_type(self, where: str) -> Check:
        choices: list[tuple[str, Check]] = []
        while True:
            start = self.at
            check = self.read_one(where)
            # An alternative of one token is named by it, a longer one by its place.
            one_token = self.at == start + 1
            label = self.tokens[start][1] if one_token else f"#{len(choices) + 1}"
            choices.append((label, check))
            if self.peek()[1] != "/":
                break
            self.at += 1
        if len(choices) == 1:
            return choices[0][1]
        checks = [self.point(f"{where}/{label}", check) for label, check in choices]

        def first(value: Value) -> Points | None:
            for check in checks:
                used = check(value)
                if used is not None:
                    return used
            return None

        return first

    def read_one(self, where: str) -> Check:
        kind, text = self.peek()
        if kind == "number":
            return _integer(*self.read_range())
        self.at += 1
        if kind in ("text", "bytes"):
            literal = text[1:-1] if kind == "text" else text[1:-1].encode()
            return _when(
                lambda value: type(value) is type(literal) and value == literal
            )
        if text == "[":
            return _array(self.read_members("]", where))
        if text == "{":
            return _map(self.read_members("}", where))
        if text == "(":
            inner = self.read_type(where)
            self.take(")")
            return inner
        if kind != "name":
            raise SchemaError(f"expected a type, got {text or 'end'!r}")
        if self.peek()[0] == "control":
            return self.read_control(text)
        if text in PRELUDE:
            return PRELUDE[text]
        self.used.add(text)
        # Looked up when a value is checked: a rule may name a later one.
        return lambda value: self.rules[text](value)

    def read_range(self) -> tuple[int, int]:
        low = high = int(self.take())
        if self.peek()[1] == "..":
            self.at += 1
            if self.peek()[0] != "number":
                raise SchemaError("a range ends in a number")
            high = int(self.take())
        return low, high

    def read_control(self, name: str) -> Check:
        control = self.take()
        if control == ".regexp" and name == "tstr" and self.peek()[0] == "text":
            # The schema's patterns mean the same in XSD and in Python.
            pattern = re.compile(self.take()[1:-1])
            return _when(
                lambda value: isinstance(value, str) and bool(pattern.fullmatch(value))
            )
        if control != ".size" or name not in ("bstr", "tstr"):
            raise SchemaError(f"{name} {control} is not covered")
        if self.peek()[1] == "(":
            self.at += 1
            low, high = self.read_range()
            self.take(")")
        else:
            low = high = int(self.take())
        wanted = str if name == "tstr" else bytes

        def sized(value: Value) -> bool:
            if not isinstance(value, (str, bytes)) or not isinstance(value, wanted):
                return False
            # `.size` counts bytes, of a text string too.
            raw = value.encode() if isinstance(value, str) else value
            return low <= len(raw) <= high

        return _when(sized)

    def read_members(self, close: str, where: str) -> list[_Member]:
        members: list[_Member] = []
        while self.peek()[1] != close:
            members.append(self.read_member(f"{where}.", len(members)))
            if self.peek()[1] != close:
                self.take(",")
        self.at += 1
        return members

    def read_member(self, prefix: str, index: int) -> _Member:
        low = 1
        high: int | None = 1
        if self.peek()[0] == "occur":
            low, high = _occurrence(self.take())
        key: str | None = None
        key_check: Check | None = None
        if self.peek()[0] == "name" and self.peek(1)[1] == ":":
            key = self.take()
            self.take(":")
            where = f"{prefix}{key}"
            check = self.read_type(where)
        else:
            where = f"{prefix}{self.peek()[1] if self.peek()[0] == 'name' else index}"
            check = self.read_type(where)
            if self.peek()[1] == "=>":
                self.at += 1
                key_check = check
                check = self.read_type(where)
        if not low:
            check = self.point(where, check)
        return _Member(check, low, high, key, key_check)


def _occurrence(text: str) -> tuple[int, int | None]:
    if text == "?":
        return 0, 1
    if text == "+":
        return 1, None
    low, _star, high = text.partition("*")
    return int(low or 0), int(high) if high else None


def _array(members: Sequence[_Member]) -> Check:
    def match(items: Sequence[Value], index: int, member: int) -> Points | None:
        if member == len(members):
            return _NONE if index == len(items) else None
        rule = members[member]
        used = _NONE
        count = 0
        # The fewest repeats first, then one more at a time.
        while True:
            if count >= rule.low:
                rest = match(items, index + count, member + 1)
                if rest is not None:
                    return used | rest
            if count == rule.high or index + count == len(items):
                return None
            found = rule.check(items[index + count])
            if found is None:
                return None
            used |= found
            count += 1

    return lambda value: match(value, 0, 0) if isinstance(value, list) else None


def _map(members: Sequence[_Member]) -> Check:
    literal = {member.key: member for member in members if member.key is not None}
    patterns = [member for member in members if member.key_check is not None]
    if len(literal) + len(patterns) != len(members):
        raise SchemaError("a map member has no key, or two members share one")
    if len(patterns) > 1:
        raise SchemaError("a map with two key patterns is not covered")

    def check(value: Value) -> Points | None:
        if not isinstance(value, dict):
            return None
        used = _NONE
        for key, member in literal.items():
            if key in value:
                found = member.check(value[key])
                if found is None:
                    return None
                used |= found
            elif member.low:
                return None
        rest = [key for key in value if key not in literal]
        if not patterns:
            return None if rest else used
        rule = patterns[0]
        assert rule.key_check is not None
        if len(rest) < rule.low or (rule.high is not None and len(rest) > rule.high):
            return None
        for key in rest:
            named, found = rule.key_check(key), rule.check(value[key])
            if named is None or found is None:
                return None
            used |= named | found
        return used

    return check


def read_schema(text: str) -> Schema:
    """Read the CDDL *text*.

    Args:
        text: The CDDL source.

    Returns:
        The schema's rules and points.

    Raises:
        SchemaError: When the text uses CDDL this reader does not cover, or
            names a rule it does not define.
    """
    tokens: list[tuple[str, str]] = []
    at = 0
    while at < len(text):
        found = _TOKEN.match(text, at)
        if found is None or found.lastgroup is None:
            raise SchemaError(f"cannot read {text[at : at + 20]!r}")
        if found.lastgroup != "skip":
            tokens.append((found.lastgroup, found.group()))
        at = found.end()
    reader = _Reader(tokens)
    reader.read_rules()
    return Schema(rules=reader.rules, points=frozenset(reader.points))
