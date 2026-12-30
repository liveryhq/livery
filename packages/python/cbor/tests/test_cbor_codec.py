"""Edge-case codec, type, buffer, error, and canonical-key tests for ``livery.cbor``."""

from __future__ import annotations

import array
import inspect
import math
import pickle
import sys
from collections import OrderedDict
from enum import IntEnum, StrEnum
from typing import Any

import pytest

import livery.cbor as cbor


class _IntSub(IntEnum):
    ONE = 1


class _StrSub(StrEnum):
    A = "a"


class _FloatSub(float):
    pass


class _BytesSub(bytes):
    pass


class _ListSub(list[object]):
    pass


def test_codec_error_attributes_repr_and_pickle() -> None:
    assert issubclass(cbor.CodecError, ValueError)
    err_no_off = cbor.CodecError("bad", code="invalid_cbor")
    assert err_no_off.code == "invalid_cbor"
    assert err_no_off.offset is None
    assert repr(err_no_off) == "CodecError('bad', code='invalid_cbor')"
    rt1 = pickle.loads(pickle.dumps(err_no_off))
    assert isinstance(rt1, cbor.CodecError)
    assert str(rt1) == "bad"
    assert rt1.code == "invalid_cbor"
    assert rt1.offset is None

    err_off = cbor.CodecError("bad", code="trailing_bytes", offset=3)
    assert err_off.code == "trailing_bytes"
    assert err_off.offset == 3
    assert repr(err_off) == "CodecError('bad', code='trailing_bytes', offset=3)"
    rt2 = pickle.loads(pickle.dumps(err_off))
    assert isinstance(rt2, cbor.CodecError)
    assert rt2.code == "trailing_bytes"
    assert rt2.offset == 3


def test_refuses_subclasses_tuples_sets_and_mutable_buffers_on_encode() -> None:
    for bad in (
        (1, 2),
        {1},
        _IntSub.ONE,
        _StrSub.A,
        _FloatSub(1.0),
        _BytesSub(b"x"),
        _ListSub([1]),
        OrderedDict([("a", 1)]),
        bytearray(b"x"),
        memoryview(b"x"),
    ):
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.encode(bad)
        assert exc_info.value.code == "unsupported_type"
        assert str(exc_info.value)


def test_refuses_non_text_keys_and_lone_surrogates() -> None:
    for bad in ({1: "a"}, {_StrSub.A: 1}):
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.encode(bad)
        assert exc_info.value.code == "map_key_not_text"
    for bad_text in ("\ud800", {"\udfff": 1}):
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.encode(bad_text)
        assert exc_info.value.code == "invalid_utf8"


def test_integer_boundaries_and_overflow_including_over_128_bit() -> None:
    for val in (
        cbor.INT_MIN,
        -(2**63) - 1,
        -(2**63),
        -1,
        0,
        2**63 - 1,
        2**63,
        cbor.INT_MAX,
    ):
        encoded = cbor.encode(val)
        assert cbor.encoded_len(val) == len(encoded)
        decoded = cbor.decode(encoded)
        assert type(decoded) is int
        assert decoded == val

    for bad in (cbor.INT_MIN - 1, cbor.INT_MAX + 1, 2**200, -(2**200)):
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.encode(bad)
        assert exc_info.value.code == "integer_out_of_range"
        with pytest.raises(cbor.CodecError) as len_exc:
            cbor.encoded_len(bad)
        assert len_exc.value.code == "integer_out_of_range"


def test_bool_int_float_and_signed_zero_distinction() -> None:
    assert cbor.encode(True) == b"\xf5"
    assert cbor.encode(False) == b"\xf4"
    assert cbor.encode(None) == b"\xf6"
    assert cbor.encode(1) == b"\x01"
    assert cbor.decode(b"\xf5") is True
    assert cbor.decode(b"\x01") == 1 and type(cbor.decode(b"\x01")) is int
    pos_zero = cbor.decode(cbor.encode(0.0))
    neg_zero = cbor.decode(cbor.encode(-0.0))
    assert math.copysign(1.0, pos_zero) == 1.0
    assert math.copysign(1.0, neg_zero) == -1.0
    assert math.isnan(cbor.decode(cbor.CANONICAL_NAN))
    assert cbor.encoded_len(1.5) == 3
    assert cbor.encoded_len(None) == 1
    assert cbor.encoded_len(b"abc") == 4
    assert cbor.encoded_len("abc") == 4
    assert cbor.encoded_len({}) == 1
    assert cbor.encoded_len([]) == 1


def test_cyclic_and_max_depth_iterative_encode_decode() -> None:
    cycle_list: list[Any] = []
    cycle_list.append(cycle_list)
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.encode(cycle_list)
    assert exc_info.value.code == "max_depth_exceeded"
    with pytest.raises(cbor.CodecError) as len_exc:
        cbor.encoded_len(cycle_list)
    assert len_exc.value.code == "max_depth_exceeded"

    cycle_dict: dict[str, Any] = {}
    cycle_dict["a"] = cycle_dict
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.encode(cycle_dict)
    assert exc_info.value.code == "max_depth_exceeded"
    with pytest.raises(cbor.CodecError) as len_exc:
        cbor.encoded_len(cycle_dict)
    assert len_exc.value.code == "max_depth_exceeded"

    nested_list: Any = 1
    nested_dict: Any = 1
    for _ in range(cbor.MAX_DEPTH):
        nested_list = [nested_list]
        nested_dict = {"a": nested_dict}
    frame_depth = len(inspect.stack())
    old_limit = sys.getrecursionlimit()
    assert frame_depth + 40 < cbor.MAX_DEPTH
    sys.setrecursionlimit(frame_depth + 40)
    try:
        raw_l = cbor.encode(nested_list)
        raw_d = cbor.encode(nested_dict)
        assert cbor.encoded_len(nested_list) == len(raw_l)
        assert cbor.encoded_len(nested_dict) == len(raw_d)
        cur_l = cbor.decode(raw_l)
        cur_d = cbor.decode(raw_d)
    finally:
        sys.setrecursionlimit(old_limit)
    for _ in range(cbor.MAX_DEPTH):
        assert isinstance(cur_l, list) and len(cur_l) == 1
        cur_l = cur_l[0]
        assert isinstance(cur_d, dict) and list(cur_d) == ["a"]
        cur_d = cur_d["a"]
    assert cur_l == 1
    assert cur_d == 1

    too_deep_list: Any = 1
    too_deep_dict: Any = 1
    for _ in range(cbor.MAX_DEPTH + 1):
        too_deep_list = [too_deep_list]
        too_deep_dict = {"a": too_deep_dict}
    with pytest.raises(cbor.CodecError) as e1:
        cbor.encode(too_deep_list)
    assert e1.value.code == "max_depth_exceeded"
    with pytest.raises(cbor.CodecError) as e2:
        cbor.encode(too_deep_dict)
    assert e2.value.code == "max_depth_exceeded"


def test_input_buffers_and_typed_memoryview_and_validate() -> None:
    payload = {"z": 1, "aa": [b"\x01\x02", "hello", "z", "aa", True, False, None]}
    raw = cbor.encode(payload)
    # bytearray
    assert cbor.decode(bytearray(raw)) == payload
    cbor.validate(bytearray(raw))
    # contiguous u8 memoryview
    padded = b"XX" + raw + b"YY"
    mv = memoryview(padded)[2:-2]
    assert cbor.decode(mv) == payload
    cbor.validate(mv)
    # non-u8 item format memoryview fallback (array of uint16 padded to even length)
    even = raw + (b"\x00" if len(raw) % 2 else b"")
    arr = array.array("H")
    arr.frombytes(even)
    typed_mv = memoryview(arr)
    if len(raw) % 2 == 0:
        assert cbor.decode(typed_mv) == payload
    else:
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.decode(typed_mv)
        assert exc_info.value.code == "trailing_bytes"

    # Non-bytes refusals
    for bad in ("80", 123, _BytesSub(b"\x01")):
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.decode(bad)  # type: ignore[arg-type]
        assert exc_info.value.code == "unsupported_type"
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.validate(bad)  # type: ignore[arg-type]
        assert exc_info.value.code == "unsupported_type"


def test_encode_into_offsets_and_buffer_errors() -> None:
    value = {"z": 1, "aa": 2}
    expected = cbor.encode(value)
    buf = bytearray(b"\xee" * (len(expected) + 4))
    written = cbor.encode_into(value, buf, offset=2)
    assert written == len(expected)
    assert buf[:2] == b"\xee\xee"
    assert buf[2 : 2 + written] == expected
    assert buf[2 + written :] == b"\xee\xee"

    # Memoryview destination
    mv_buf = bytearray(len(expected))
    assert cbor.encode_into(value, memoryview(mv_buf)) == len(expected)
    assert bytes(mv_buf) == expected

    # Too small buffer leaves destination untouched
    small = bytearray(b"\xaa" * (len(expected) - 1))
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.encode_into(value, small)
    assert exc_info.value.code == "buffer_too_small"
    assert bytes(small) == b"\xaa" * (len(expected) - 1)

    # Negative / out-of-range offsets
    with pytest.raises(ValueError, match="non-negative"):
        cbor.encode_into(value, buf, offset=-1)
    with pytest.raises(ValueError, match="exceeds destination buffer length"):
        cbor.encode_into(value, buf, offset=len(buf) + 1)

    # Read-only buffer
    with pytest.raises(TypeError, match="read-only"):
        cbor.encode_into(value, memoryview(b"\x00" * 16))

    # Non-contiguous buffer
    strided = memoryview(bytearray(32))[::2]
    with pytest.raises(BufferError, match="C-contiguous"):
        cbor.encode_into(value, strided)


def test_canonical_key_helpers_and_repeated_key_cache() -> None:
    assert cbor.canonical_key_cmp("z", "aa") == -1
    assert cbor.canonical_key_cmp("a", "a") == 0
    assert cbor.canonical_key_cmp("aa", "z") == 1
    assert cbor.canonical_key_cmp("a", "b") == -1
    assert cbor.canonical_key_cmp("b", "a") == 1

    for bad_a, bad_b in ((1, "a"), ("a", 1)):
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.canonical_key_cmp(bad_a, bad_b)  # type: ignore[arg-type]
        assert exc_info.value.code == "map_key_not_text"

    assert cbor.is_canonical_key_order([]) is True
    assert cbor.is_canonical_key_order(["z"]) is True
    assert cbor.is_canonical_key_order(["a", "z", "aa"]) is True
    assert cbor.is_canonical_key_order(["aa", "z"]) is False
    assert cbor.is_canonical_key_order(["a", "a"]) is False
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.is_canonical_key_order(["a", 1])  # type: ignore[list-item]
    assert exc_info.value.code == "map_key_not_text"

    assert cbor.canonical_sort_keys(["bb", "aa", "z", "a", "é"]) == [
        "a",
        "z",
        "aa",
        "bb",
        "é",
    ]
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.canonical_sort_keys(["a", "z", "a"])
    assert exc_info.value.code == "duplicate_map_key"
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.canonical_sort_keys(["a", 1])  # type: ignore[list-item]
    assert exc_info.value.code == "map_key_not_text"

    # Unsorted dict, long key (>24 bytes), non-ASCII key, and repeated short keys
    records = [
        {
            "id": i,
            "name": f"n{i}",
            "mode": 0o644,
            "a" * 30: i,
            "café": "yes",
        }
        for i in range(10)
    ]
    encoded = cbor.encode(records)
    assert cbor.decode(encoded) == records

    # Dict with >2048 distinct nested keys or repeated short keys
    big_map = {f"k{i:03d}": i for i in range(64)}
    raw_big = cbor.encode(big_map)
    assert cbor.decode(raw_big) == big_map


def test_hostile_nested_array_bomb_rejected_immediately() -> None:
    bomb = b"\x9a\x00\x0f\x42\x40" * 20_000
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.decode(bomb)
    assert exc_info.value.code == "truncated"
    with pytest.raises(cbor.CodecError) as val_exc:
        cbor.validate(bomb)
    assert val_exc.value.code == "truncated"
