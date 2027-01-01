"""The CDDL schema of `packages/rust/strongroom/spec`, against the crate's vectors.

The Rust crate proves its encoders and decoders against `spec/vectors/*.json`.
This proves the schema against the same files: it refuses every refusal that a
shape can refuse, and matches every case. Each case is then changed one place at
a time, with what the Rust decoders do written down here by hand.

The suite is the workspace's own because it reads a Rust crate's files and
decodes them with `livery.cbor`, a package that must not depend on that crate.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from cddl_reader import SchemaError, read_schema
from livery.cbor import CodecError, Value, decode, encode

SPEC = Path(__file__).resolve().parents[1] / "packages" / "rust" / "strongroom" / "spec"
SCHEMA = read_schema((SPEC / "strongroom.cddl").read_text(encoding="utf-8"))

# The rule that a vector file's cases and its refusals are read by. Each vector
# in `records.json` names its kind instead, and `refs.json` has two objects in a
# case and only a raw head in its refusal.
FILES = {
    "annotation": ("annotation", "annotation"),
    "manifest": ("manifest", "manifest"),
    "policy": ("storage-policy", "namespace-config"),
    "prolly": ("prolly-node", "prolly-node"),
    "recipe": ("recipe", "recipe"),
    "tree": ("tree", "tree"),
    "version": ("version", "version"),
}
KINDS = {
    "lease": "writer-lease",
    "listing": "tier-listing",
    "pruned": "pruned-cut",
    "tombstone": "tombstone",
    "view_marker": "view-marker",
    "view_record": "view-record",
}
REFS = {"version_hex": "version", "refs_map_leaf_hex": "prolly-node"}
# Vectors of binary formats, of names and of algorithms.
NOT_CBOR = {"chunkers", "escape", "merge", "midx", "pack"}

# The refusals whose shape is right. The spec pages state the rule each breaks.
BEYOND_SHAPE = {
    "annotation-leading-slash",
    "annotation-unsorted-rules",
    "policy-unsorted-required-annotations",
    "prolly-bad-ref-key",
    "prolly-unsorted-leaf-keys",
    "prolly-unsorted-ref-candidates",
    "recipe-total-size-mismatch",
    "records-listing-unknown-pack-size-key",
    "records-listing-unsorted-packs",
    "records-view-marker-conflict-overlap",
    "records-view-marker-unsorted-paths",
    "tree-absolute-symlink",
    "tree-byte-total-mismatch",
    "tree-conflict-overlapping-terms",
    "tree-conflict-unsorted-terms",
    "tree-count-mismatch",
    "tree-unsorted-entries",
    "version-duplicate-parents",
}

# The parts of the schema that no case of the vectors reaches. The values in
# `EDGES`, which are written here by hand, reach each of them.
UNREACHED = {
    "conflict-value",
    "conflict-value/#1",
    "conflict-value/#2",
    "device-term",
    "directory-leaf.entries.0.value/conflict-value",
    'durability/"none"',
    "manifest.opt-key",
    "marker-term",
    'merge/"map-union"',
    'mutation/"write-once"',
    "recipe.chunker/null",
    "sized-kind/7",
    "sized-kind/8",
    "sized-term.aliases",
    "stat-cache",
    "stat-cache.entries.tstr",
    "stat-cache.tstr",
    "stat-entry",
    "storage-policy.chunk_threshold",
    "term/device-term",
    "term/marker-term",
    'tombstone.by_kind/"call"',
    'tombstone.by_kind/"code"',
    'tombstone.by_kind/"receipt"',
    'unbounded-config.history/"none"',
    "unbounded-config.required_annotations",
    "view-conflict/#2",
}

Place = tuple[str | int, ...]


@dataclass(frozen=True)
class Sample:
    """A value of a case, or a record inside one, and the rule it matches."""

    name: str
    rule: str
    value: Value


def _load(name: str) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads(
        (SPEC / "vectors" / f"{name}.json").read_bytes()
    )
    return parsed


def _fits(rule: str, value: Value) -> bool:
    return SCHEMA.rules[rule](value) is not None


def _refusals() -> Iterator[tuple[str, str, dict[str, Any]]]:
    for name, (_cases, rule) in FILES.items():
        for case in _load(name)["refusals"]:
            yield f"{name}-{case['name']}", rule, case
    for case in _load("records")["refusals"]:
        yield f"records-{case['name']}", KINDS[case["kind"]], case


def _cases() -> Iterator[Sample]:
    for name, (rule, _refusals) in FILES.items():
        for case in _load(name)["cases"]:
            value = decode(bytes.fromhex(case["hex"]))
            yield Sample(f"{name}-{case['name']}", rule, value)
    for case in _load("records")["cases"]:
        for key in ("hex", "reencoded"):
            if key in case:
                value = decode(bytes.fromhex(case[key]))
                yield Sample(
                    f"records-{case['name']}-{key}", KINDS[case["kind"]], value
                )
    for case in _load("refs")["cases"]:
        for key, rule in REFS.items():
            value = decode(bytes.fromhex(case[key]))
            yield Sample(f"refs-{case['name']}-{key}", rule, value)


def _inner(sample: Sample) -> Iterator[Sample]:
    """The records inside *sample*, each read by its own rule."""
    if not isinstance(sample.value, dict):
        return
    if "default_namespace" in sample.value:
        value = sample.value["default_namespace"]
        yield Sample(f"{sample.name}-namespace", "namespace-config", value)
    for path, value in sample.value.get("conflicts", {}).items():
        yield Sample(f"{sample.name}-{path}", "view-conflict", value)


CASES = tuple(_cases())
SAMPLES = (*CASES, *(inner for sample in CASES for inner in _inner(sample)))


def _each(samples: tuple[Sample, ...]) -> list[Any]:
    return [pytest.param(sample, id=sample.name) for sample in samples]


# 1. The reader refuses what it does not cover.


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("a = b", "no rule is named b"),
        ("a = uint a = tstr", "defined twice"),
        ("text = tstr", "a name CDDL defines"),
        ("a = text", "no rule is named text"),
        ('a = bstr .regexp "x"', "not covered"),
        ("a = tstr .regexp 'x'", "not covered"),
        ('a = tstr .default "x"', "not covered"),
        ("a = uint .size 4", "not covered"),
        ("a = #6.1(uint)", "cannot read"),
        ('a = "\\n"', "cannot read"),
        ("a = { b: uint // c: uint }", "expected a type"),
        ("a = { uint }", "has no key"),
        ("a = { b: uint, b: tstr }", "share one"),
        ("a = { * tstr => uint, * bstr => uint }", "two key patterns"),
        ("a = [uint tstr]", "expected ,"),
        ("a = 1..b", "ends in a number"),
        ("a =", "expected a type"),
        ("= uint", "expected a rule name"),
        ("a uint", "expected ="),
    ],
)
def test_reader_refuses(text: str, why: str) -> None:
    with pytest.raises(SchemaError, match=why):
        read_schema(text)


@pytest.mark.parametrize(
    ("text", "bad", "good"),
    [
        ("r = uint", [-1, True, 1.0, "0", b"0", None], [0, 2**64 - 1]),
        ("r = int", [False, 1.0], [-(2**64), 5]),
        ("r = 1..3", [0, 4, True, 2.0], [1, 3]),
        ("r = bool", [0, 1, None], [True, False]),
        ("r = null", [False, 0, ""], [None]),
        ("r = 'ab'", ["ab", b"abc"], [b"ab"]),
        ('r = "ab"', [b"ab", "abc"], ["ab"]),
        ("r = bstr .size 2", [b"a", b"abc", "ab"], [b"ab"]),
        ("r = tstr .size (1..2)", ["", "abc", "\u00e9a", b"a"], ["a", "\u00e9"]),
        ('r = tstr .regexp "a[bc]"', ["ab ", " ab", "ad", b"ab"], ["ab", "ac"]),
        ('r = ("a" / 1) / null', ["b", 2], ["a", 1, None]),
        ("r = [uint, ? tstr]", [[], [1, 2], [1, "a", "b"], 1], [[1], [1, "a"]]),
        ("r = [* uint, uint]", [[], [1, "a"]], [[1], [1, 2, 3]]),
        ("r = [+ x] x = [uint]", [[], [1]], [[[1]], [[1], [2]]]),
        ("r = [2* uint]", [[1]], [[1, 2], [1, 2, 3]]),
        ("r = [1*2 uint]", [[], [1, 2, 3]], [[1], [1, 2]]),
        ("r = [*2 uint]", [[1, 2, 3]], [[], [1, 2]]),
        ("r = {a: uint}", [{}, {"a": ""}, {"a": 1, "c": 1}, []], [{"a": 1}]),
        ("r = {? b: uint}", [{"b": ""}], [{}, {"b": 1}]),
        ("r = {+ tstr => uint}", [{}, {"a": "b"}], [{"a": 1}]),
        ("r = {a: uint, *1 tstr => tstr}", [{"a": 1, "b": 1}], [{"a": 1, "b": ""}]),
        ("r = {*1 tstr => tstr}", [{"b": "", "c": ""}], [{}, {"b": ""}]),
        ("r = [* any] ; a comment", [{}], [[], [1, None, {}]]),
    ],
)
def test_reader_checks(text: str, bad: list[Any], good: list[Any]) -> None:
    rule = read_schema(text).rules["r"]
    assert [value for value in bad if rule(value) is not None] == []
    assert [value for value in good if rule(value) is None] == []


def test_reader_names_the_points_a_value_used() -> None:
    schema = read_schema("r = [* x] x = 1 / {? a: uint, * tstr => null} / [uint]")
    rule = schema.rules["r"]
    used = frozenset({"r", "r.x", "x"})
    assert schema.points == used | {"x/1", "x/#2", "x/#3", "x.a", "x.tstr"}
    assert rule([]) == frozenset({"r"})
    assert rule([1]) == used | {"x/1"}
    assert rule([1, {"a": 1}]) == used | {"x/1", "x/#2", "x.a"}
    # A branch that fails adds nothing.
    assert rule([{"b": None}]) == used | {"x/#2", "x.tstr"}


# 2. The vectors.


def test_every_vector_file_has_a_place() -> None:
    found = {path.stem for path in (SPEC / "vectors").glob("*.json")}
    assert found == {*FILES, "records", "refs"} | NOT_CBOR


@pytest.mark.parametrize(
    ("name", "rule", "case"),
    [pytest.param(*refusal, id=refusal[0]) for refusal in _refusals()],
)
def test_refusal_vectors(name: str, rule: str, case: dict[str, Any]) -> None:
    raw = bytes.fromhex(case["hex"])
    if case["code"] == "invalid_cbor":
        with pytest.raises(CodecError):
            decode(raw)
        return
    assert _fits(rule, decode(raw)) == (name in BEYOND_SHAPE)


def test_every_listed_refusal_exists() -> None:
    assert {name for name, _rule, _case in _refusals()} >= BEYOND_SHAPE


@pytest.mark.parametrize("sample", _each(SAMPLES))
def test_case_vectors(sample: Sample) -> None:
    assert _fits(sample.rule, sample.value)


def _reached(pairs: Iterable[tuple[str, Value]]) -> set[str]:
    return {point for rule, value in pairs for point in SCHEMA.rules[rule](value) or ()}


def test_every_part_of_the_schema_is_reached_or_listed() -> None:
    by_cases = _reached((case.rule, case.value) for case in CASES)
    assert SCHEMA.points - by_cases == UNREACHED
    by_hand = _reached((rule, value) for rule, _bad, good in EDGES for value in good)
    assert UNREACHED - by_hand == set()


# 3. A case with one part changed.

# A place where any value is allowed, in a value of the rule: `*` is any index
# or key, and everything below the place is free too.
FREE: dict[str, Place] = {
    "annotation": (2, "*", 1, "*"),
    "generic-leaf": (3, "*", 1),
    "refs-leaf": (3, "*", 1, "*", 1, "*"),
    "version": (5, "*", 1),
}


def _is_free(sample: Sample, place: Place) -> bool:
    if any(str(part).startswith("opt_") for part in place):
        return True
    return any(
        len(place) >= len(free)
        and all(want in ("*", part) for want, part in zip(free, place, strict=False))
        for rule, free in FREE.items()
        if _fits(rule, sample.value)
    )


def _places(value: Value, at: Place = ()) -> Iterator[Place]:
    """Every place in *value*, and one new place in each of its lists and maps."""
    yield at
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _places(item, (*at, index))
        yield (*at, len(value))
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _places(item, (*at, key))
        yield (*at, "zz")


def _put(value: Value, at: Place, new: Value) -> Value:
    """*value* with *new* at the place *at*, which may be a new one."""
    if not at:
        return new
    part, rest = at[0], at[1:]
    if isinstance(value, list):
        assert isinstance(part, int)
        inner = _put(value[part], rest, new) if part < len(value) else new
        return [*value[:part], inner, *value[part + 1 :]]
    assert isinstance(value, dict)
    assert isinstance(part, str)
    return {**value, part: _put(value.get(part), rest, new)}


@pytest.mark.parametrize("sample", _each(SAMPLES))
def test_a_value_of_the_wrong_type_is_refused_everywhere(sample: Sample) -> None:
    # No format has a float, so 1.5 is wrong wherever a type is stated.
    places = list(_places(sample.value))
    accepted = [at for at in places if _fits(sample.rule, _put(sample.value, at, 1.5))]
    assert accepted == [at for at in places if _is_free(sample, at)]


# The keys each record may leave out. It needs every other key it has.
OPTIONAL: dict[str, set[str]] = {
    "manifest": {"profile"},
    "namespace-config": {"required_annotations"},
    "pruned-cut": set(),
    "storage-policy": {"chunk_threshold"},
    "tier-listing": {"pack_sizes"},
    "tombstone": {"superseded_by"},
    "view-conflict": {"marker_digest"},
    "view-marker": {"paths", "conflicts"},
    "view-record": {"paths", "conflicts"},
    "writer-lease": {"proc_start"},
}


@pytest.mark.parametrize("sample", _each(SAMPLES))
def test_a_missing_part_is_refused(sample: Sample) -> None:
    value = sample.value
    if isinstance(value, list):
        # Every object is an array with a fixed number of elements.
        for index in range(len(value)):
            assert not _fits(sample.rule, [*value[:index], *value[index + 1 :]])
        return
    assert isinstance(value, dict)
    for gone in value:
        rest = {key: item for key, item in value.items() if key != gone}
        may_go = gone in OPTIONAL[sample.rule] or gone.startswith("opt_")
        assert _fits(sample.rule, rest) == may_go, gone


_DIGEST = b"\x01" * 32
_BLOB: Value = [0, 1, _DIGEST]
_LINK: Value = [3, "x"]
_BIG = 2**64 - 1


def _entry(entry: Value) -> Value:
    return [b"SRT1", 1, 0, [entry]]


def _directory(key: bytes, value: Value) -> Value:
    return [b"SRP1", 1, 0, [[key, value]]]


def _refs(key: bytes, *candidates: Value) -> Value:
    return [b"SRP1", 2, 0, [[key, list(candidates)]]]


def _recipe(*segment: Value) -> Value:
    return [b"SRR1", 1, None, [list(segment)]]


def _config(**changes: Value) -> Value:
    config: dict[str, Any] = {
        "mutation": "volatile",
        "merge": "lww",
        "history": "full",
        "durability": "os",
        "profile": "portable",
    }
    return {**config, **changes}


def _policy(**changes: Value) -> Value:
    policy: dict[str, Any] = {
        "pack_threshold": 0,
        "pack_target": 4096,
        "min_savings_pct": 0,
        "zstd_level": 1,
        "default_namespace": _config(),
    }
    return {**policy, **changes}


def _marker(**changes: Value) -> Value:
    marker: dict[str, Any] = {
        "view_id": "v",
        "root": _DIGEST,
        "store_id": b"\x02" * 16,
        "writable": False,
        "profile": "portable",
        "materialize_sides": False,
    }
    return {**marker, **changes}


def _tombstone(**changes: Value) -> Value:
    stone: dict[str, Any] = {
        "digest": _DIGEST,
        "at_ns": 0,
        "by_kind": "person",
        "by_value": "a",
        "reason": "r",
    }
    return {**stone, **changes}


def _stat(*row: Value, **changes: Value) -> Value:
    cache: dict[str, Any] = {"synced_at_ns": 1, "entries": {"a": list(row)}}
    return {**cache, **changes}


# What the Rust decoders refuse and accept at the edge of each bound.
EDGES: list[tuple[str, list[Value], list[Value]]] = [
    (
        "tree",
        [
            [b"SRT1", 257, 0, []],
            *(_entry([kind, "a"]) for kind in (0, 3, 6, 9, 15, 16, 21)),
            *(_entry([kind, "a", 1, _DIGEST]) for kind in (3, 6, 9, 16, 18)),
            _entry([0, "a", 1, _DIGEST, {"": b""}]),
            _entry([0, "a", 1, _DIGEST, {"k": "text"}]),
            _entry([3, "a", ""]),
            _entry([20, ""]),
            _entry([20, "\u00e9" * 128]),
            _entry([6, "a", [[6, [], [_BLOB, _LINK]]], [_BLOB]]),
            _entry([6, "a", [[0, "named", 1, _DIGEST]], [_BLOB]]),
        ],
        [
            [b"SRT1", 256, _BIG, []],
            *(_entry([kind, "a", _BIG, _DIGEST]) for kind in (0, 1, 2, 4, 5, 7, 8)),
            *(_entry([kind, "a", 0, _BIG]) for kind in (16, 17)),
            *(_entry([kind, "a"]) for kind in (18, 19, 20)),
            _entry([20, "\u00e9" * 127]),
            _entry([6, "a", [_LINK], [[16, 1, 2]]]),
            _entry([6, "a", [[18]], [[7, 1, _DIGEST, {"k": b""}], [20]]]),
        ],
    ),
    (
        "prolly-node",
        [
            [b"SRP1", 4, 0, []],
            [b"SRP1", 4, 1, [[b"", _DIGEST, 1, 0]]],
            [b"SRP1", 0, 256, [[b"", _DIGEST, 1, 0]]],
            _directory(b"", [20]),
            _directory(b"a" * 256, [20]),
            _directory(b"a", [20, "a"]),
            _directory(b"a", [6, [], [_BLOB]]),
            _directory(b"a", [6, [_BLOB], []]),
            _refs(b"", [_DIGEST]),
            _refs(b"a", [_DIGEST, {"": 1}]),
            [b"SRP1", 2, 0, [[b"a", _DIGEST]]],
        ],
        [
            *([b"SRP1", kind, 0, []] for kind in range(4)),
            *([b"SRP1", kind, 255, [[b"", _DIGEST, 1, 0]]] for kind in range(4)),
            [b"SRP1", 0, 0, [[b"", None]]],
            _directory(b"a" * 255, [20]),
            _directory(b"a", [6, [], [_BLOB, _LINK]]),
            _directory(b"a", [6, [_BLOB], [_LINK]]),
            [b"SRP1", 3, 0, [[b"", _DIGEST]]],
        ],
    ),
    (
        "version",
        [
            [b"SRV1", _DIGEST, [], {"": _DIGEST}, None, []],
            [b"SRV1", _DIGEST, [], {"a" * 256: _DIGEST}, None, []],
            [b"SRV1", _DIGEST, [], {}, None, [["", 1]]],
        ],
        [[b"SRV1", _DIGEST, [], {"a" * 255: _DIGEST}, None, [["a", 1.5]]]],
    ),
    (
        "recipe",
        [
            [b"SRR1", 1, "", [[3, 1]]],
            _recipe(0, _DIGEST, 0),
            _recipe(1, _DIGEST, 1),
            _recipe(1, _DIGEST, 0, 0),
            _recipe(4, _DIGEST, 0),
            _recipe(4, _DIGEST, 1, 1),
            _recipe(5, _DIGEST, 1),
        ],
        [_recipe(1, _DIGEST, 0, 1)],
    ),
    ("annotation", [[b"SRA1", _DIGEST, [["", {"": 1}]]]], [[b"SRA1", _DIGEST, []]]),
    (
        "manifest",
        [
            {"algorithm": "sha256", "layout": 0, "store_id": b"\x02" * 16},
            {"algorithm": "sha256", "layout": 1, "store_id": b"\x02" * 17},
            {"algorithm": "sha256", "layout": 1, "store_id": b"\x02" * 16, "opt": 1},
        ],
        [
            {"algorithm": "sha256", "layout": 1, "store_id": b"\x02" * 16, key: 1}
            for key in ("opt_", "opt_a", "opt_a\nb")
        ],
    ),
    (
        "namespace-config",
        [
            _config(history="window", history_window=0),
            _config(history_window=1),
            _config(durability="fsync"),
            _config(merge="union"),
            _config(required_annotations=[""]),
            _config(opt_note=1),
        ],
        [
            _config(history="window", history_window=1),
            _config(history="none", required_annotations=["a"]),
            *(_config(mutation=name) for name in ("write-once", "monotone")),
            *(_config(merge=name) for name in ("conflict", "map-union")),
            *(_config(durability=name) for name in ("full", "none")),
        ],
    ),
    (
        "storage-policy",
        [
            _policy(pack_target=4095),
            _policy(min_savings_pct=101),
            _policy(zstd_level=0),
            _policy(zstd_level=23),
            _policy(chunk_threshold=0),
            _policy(opt_note=1),
        ],
        [
            _policy(pack_threshold=_BIG, pack_target=_BIG, min_savings_pct=100),
            _policy(zstd_level=22, chunk_threshold=1),
        ],
    ),
    (
        "tombstone",
        [_tombstone(by_value=""), _tombstone(reason=""), _tombstone(at_ns=-1)],
        [_tombstone(by_kind=kind) for kind in ("call", "receipt", "code")],
    ),
    (
        "view-marker",
        [
            *(_marker(view_id=name) for name in ("", "a" * 65, "a/b", "a.b", "\u00e9")),
            _marker(paths=[""]),
            _marker(conflicts={"a": {"removes": [], "adds": [_BLOB]}}),
            _marker(conflicts={"a": {"removes": [_BLOB], "adds": []}}),
        ],
        [
            _marker(view_id="aZ09_-" + "a" * 58),
            _marker(conflicts={"a": {"removes": [], "adds": [_BLOB, _LINK]}}),
        ],
    ),
    # No vector has a stat cache, so its rows are checked here alone.
    (
        "stat-cache",
        [
            {"synced_at_ns": 1},
            {"entries": {}},
            _stat(1, 2, 3, 4, _DIGEST),
            _stat(-1, 2, 3, 4, _DIGEST, 0),
            _stat(1, 2, 3, -4, _DIGEST, 0),
            _stat(1, 2, 3, 4, b"short", 0),
            _stat(1, 2, 3, 4, _DIGEST, 4),
        ],
        [
            {"synced_at_ns": 0, "entries": {}},
            *(_stat(1, -2, -3, 0, _DIGEST, flags) for flags in range(4)),
            _stat(1, 2, 3, 4, _DIGEST, 0, note="ignored"),
        ],
    ),
]


@pytest.mark.parametrize(
    ("rule", "bad", "good"), [pytest.param(*edge, id=edge[0]) for edge in EDGES]
)
def test_edges(rule: str, bad: list[Value], good: list[Value]) -> None:
    assert [value for value in bad if _fits(rule, value)] == []
    assert [value for value in good if not _fits(rule, value)] == []
    for value in (*bad, *good):
        # A value the codec cannot write proves nothing about the schema.
        assert decode(encode(value)) == value
