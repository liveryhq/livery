"""Digests, records and the functions that need no store."""

from __future__ import annotations

import hashlib
import io
import pickle
from collections.abc import Callable
from typing import get_args

import pytest

import livery.strongroom_rust as sr

HELLO = hashlib.sha256(b"hello")
RAW = HELLO.digest()
ID = bytes(range(16))


def test_a_digest_has_every_form() -> None:
    digest = sr.digest_of(b"hello")
    assert str(digest) == f"sha256:{HELLO.hexdigest()}"
    assert bytes(digest) == RAW
    assert digest.hex() == HELLO.hexdigest()
    assert digest.algorithm == "sha256"
    assert digest.path_parts() == ("sha256", digest.hex()[:2], digest.hex()[2:])
    same = [
        sr.Digest(RAW),
        sr.Digest.parse(str(digest)),
        sr.Digest.from_hex(digest.hex()),
        sr.digest_of(bytearray(b"hello")),
        sr.digest_of(memoryview(b"hello")),
        sr.digest_stream(io.BytesIO(b"hello")),
        eval(repr(digest), {"Digest": sr.Digest}),
        pickle.loads(pickle.dumps(digest)),
    ]
    assert {digest, *same} == {digest}
    assert digest != sr.Digest(RAW, "blake3")
    assert digest != RAW


def test_digests_sort_by_their_bytes() -> None:
    digests = [sr.digest_of(bytes([n])) for n in range(20)]
    assert sorted(digests) == sorted(digests, key=bytes)


@pytest.mark.parametrize("bad", [b"", b"x" * 31, b"x" * 33])
def test_a_digest_of_another_size_is_refused(bad: bytes) -> None:
    with pytest.raises(sr.FormatError) as caught:
        sr.Digest(bad)
    assert caught.value.code == "invalid_digest"
    with pytest.raises(ValueError, match="32 bytes"):
        sr.TreeEntry.blob("a", 1, bad)


def test_digest_stream_reads_any_reader_and_keeps_its_exception() -> None:
    class Slow:
        def __init__(self) -> None:
            self.left = [b"he", b"l", b"lo"]

        def read(self, size: int, /) -> bytes:
            return self.left.pop(0) if self.left else b""

    class Broken:
        def read(self, size: int, /) -> bytes:
            raise ZeroDivisionError("from the reader")

    class TooMuch:
        def read(self, size: int, /) -> bytes:
            return b"x" * (size + 1)

    assert bytes(sr.digest_stream(Slow())) == RAW
    with pytest.raises(ZeroDivisionError, match="from the reader"):
        sr.digest_stream(Broken())
    with pytest.raises(ValueError, match="more bytes"):
        sr.digest_stream(TooMuch())
    with pytest.raises(TypeError, match="read method"):
        sr.digest_stream(b"hello")  # type: ignore[arg-type]


def round_trips() -> list[object]:
    return [
        sr.NamespaceConfig(
            mutation="volatile", history="window", history_window=3, merge="lww"
        ),
        sr.StoragePolicy(chunk_threshold=sr.DEFAULT_CHUNK_THRESHOLD, zstd_level=9),
        sr.Tree([sr.TreeEntry.blob("a", 5, RAW), sr.TreeEntry.symlink("b", "a")]),
        sr.Annotation(RAW, [sr.AnnotationRule("src", {"licence": "MIT"})]),
        sr.Version(
            RAW,
            parents=[RAW],
            attachments={"log": RAW},
            receipt=RAW,
            headers=[("who", "me"), ("n", [1, 2.5, None, True, b"x", {"k": "v"}])],
        ),
        sr.TierListing(ID, [], [RAW]),
    ]


@pytest.mark.parametrize("record", round_trips(), ids=lambda r: type(r).__name__)
def test_a_record_survives_encoding(record: sr.Tree) -> None:
    copy = type(record).decode(record.encode())
    assert copy == record
    assert copy.encode() == record.encode()
    assert repr(copy) == repr(record)
    assert type(record).__name__ in repr(record)
    with pytest.raises(sr.StoreError):
        type(record).decode(record.encode() + b"\x00")
    with pytest.raises(sr.StoreError):
        type(record).decode(b"")


def test_a_version_gives_back_what_it_was_given() -> None:
    headers: list[tuple[str, sr.CborValue]] = [("z", 1), ("a", {"k": [b"x"]})]
    version = sr.Version(RAW, parents=[sr.Digest(RAW)], headers=headers)
    assert version.tree == RAW
    assert version.parents == [RAW]
    assert version.headers == headers
    assert version.attachments == {}
    assert version.receipt is None


@pytest.mark.parametrize("value", [object(), {1: 2}, {"a": {3}}, 2**64, (1, 2)])
def test_a_value_without_a_cbor_form_is_refused(value: object) -> None:
    with pytest.raises((TypeError, ValueError, OverflowError)):
        sr.Version(RAW, headers=[("x", value)])


def test_a_value_that_contains_itself_is_refused() -> None:
    loop: list[object] = []
    loop.append(loop)
    with pytest.raises(ValueError, match="levels deep"):
        sr.Version(RAW, headers=[("x", loop)])


@pytest.mark.parametrize("kind", get_args(sr.EntryKind))
def test_every_entry_kind_says_what_it_is(kind: sr.EntryKind) -> None:
    makers: dict[str, Callable[[], sr.TreeEntry]] = {
        "symlink": lambda: sr.TreeEntry.symlink("n", "t"),
        "conflict": lambda: sr.TreeEntry.conflict(
            "n",
            [sr.ConflictTerm.symlink("base")],
            [sr.ConflictTerm.symlink("a"), sr.ConflictTerm.symlink("b")],
        ),
        "block_dev": lambda: sr.TreeEntry.device("block_dev", "n", 8, 1),
        "char_dev": lambda: sr.TreeEntry.device("char_dev", "n", 8, 1),
        "fifo": lambda: sr.TreeEntry.marker("fifo", "n"),
        "socket": lambda: sr.TreeEntry.marker("socket", "n"),
        "whiteout": lambda: sr.TreeEntry.marker("whiteout", "n"),
    }
    entry = makers.get(kind, lambda: sr.TreeEntry.sized(kind, "n", 5, RAW))()
    assert entry.kind == kind
    assert entry.name == "n"
    assert entry.is_sized == (entry.digest == RAW) == (entry.size == 5)
    assert entry.is_device == (entry.major == 8)
    assert entry.is_file == ("blob" in kind or "executable" in kind)
    assert entry.is_chunked == kind.startswith("chunked")
    assert entry.is_executable == ("executable" in kind)
    assert entry.is_marker == (kind in {"fifo", "socket", "whiteout"})
    assert bool(entry.adds) == (kind == "conflict")
    value = entry.encode_prolly_value()
    assert sr.TreeEntry.decode_prolly_entry(b"n", value) == entry
    if kind != "conflict":
        term = sr.ConflictTerm.from_tree_entry(entry)
        assert term.to_tree_entry("n") == entry
        assert (
            term.canonical_key()
            == sr.ConflictTerm.from_tree_entry(entry).canonical_key()
        )


def test_the_constructor_makes_the_same_entries() -> None:
    assert sr.TreeEntry("blob", "a", size=5, digest=RAW) == sr.TreeEntry.blob(
        "a", 5, RAW
    )
    assert sr.TreeEntry("symlink", "a", target="t") == sr.TreeEntry.symlink("a", "t")
    with pytest.raises(sr.StoreError):
        sr.TreeEntry("blob", "a")
    with_alias = sr.TreeEntry.blob("a", 5, RAW).with_aliases({"blake3": RAW})
    assert with_alias.aliases == {"blake3": RAW}


def test_a_tree_keeps_its_entries_in_order() -> None:
    a, b = (sr.TreeEntry.blob(name, 5, RAW) for name in "ab")
    tree = sr.Tree.from_unsorted([b, a])
    assert list(tree) == tree.entries == [a, b]
    assert len(tree) == 2
    assert tree.byte_total == 10
    assert tree.get("b") == b
    assert tree.get("c") is None
    with pytest.raises(sr.FormatError) as caught:
        sr.Tree([b, a])
    assert caught.value.code == "unsorted_entries"
    with pytest.raises(sr.FormatError):
        sr.Tree.from_unsorted([a, a])


def test_a_tree_can_be_empty() -> None:
    assert sr.Tree() == sr.Tree([])
    assert sr.Tree().entries == []


def test_names_are_escaped_and_restored() -> None:
    escaped = sr.escape_siblings(["Readme", "README", "a:b"])
    assert escaped["a:b"] == "a%3Ab"
    assert len({name.casefold() for name in escaped.values()}) == 3
    assert {sr.unescape_name(name) for name in escaped.values()} == set(escaped)
    with pytest.raises(sr.FormatError):
        sr.unescape_name("a%zz")


def test_the_key_of_a_tier_is_checked() -> None:
    assert sr.validate_tier_key("a/b") == "a/b"
    with pytest.raises(sr.FormatError):
        sr.validate_tier_key("/a")


def test_claims_come_from_the_longest_prefix() -> None:
    annotation = sr.Annotation(
        RAW,
        [
            sr.AnnotationRule("", {"licence": "MIT", "by": "us"}),
            sr.AnnotationRule("vendor", {"licence": "BSD"}),
        ],
    )
    assert sr.resolve_annotation_claims(annotation, "vendor/a.c") == {
        "licence": "BSD",
        "by": "us",
    }
    assert sr.resolve_annotation_claims(annotation, "a.c")["licence"] == "MIT"


def test_settings_have_their_defaults() -> None:
    rules = sr.NamespaceConfig()
    assert (rules.mutation, rules.merge, rules.history) == (
        "monotone",
        "conflict",
        "full",
    )
    assert (rules.durability, rules.profile) == ("full", "portable")
    assert sr.Namespace("a").config == rules
    policy = sr.StoragePolicy()
    assert policy.default_namespace == rules
    assert policy.pack_threshold == 65_536
    assert policy.chunk_threshold is None
    with pytest.raises(sr.FormatError):
        sr.NamespaceConfig(history="window")
    with pytest.raises(sr.FormatError):
        sr.StoragePolicy(zstd_level=99)


def test_only_bytes_are_taken_as_bytes() -> None:
    class Text:
        def read(self, size: int, /) -> str:
            return "text"

    with pytest.raises(TypeError, match="bytes-like buffer, got str"):
        sr.digest_of("text")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="must return bytes"):
        sr.digest_stream(Text())  # type: ignore[arg-type]
