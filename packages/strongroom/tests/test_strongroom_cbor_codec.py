"""The refusals a vector file cannot spell, then the behaviour around them.

JSON cannot carry a tuple, a set, a non-text key, a lone surrogate or a
nesting of five hundred levels, so those refusals are pinned here, in
the order the codec's rules list them, before any success path.
"""

from __future__ import annotations

import inspect
import math
import sys
from collections import OrderedDict
from enum import IntEnum, StrEnum

import pytest

from livery.strongroom.cbor import MAX_DEPTH, CodecError, Value, decode, encode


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


def test_refuses_a_type_outside_the_subset() -> None:
    with pytest.raises(CodecError) as exc_info:
        encode((1, 2))  # type: ignore[arg-type]
    assert exc_info.value.code == "unsupported_type"
    assert "tuple" in str(exc_info.value)
    with pytest.raises(CodecError) as exc_info:
        encode({1})  # type: ignore[arg-type]
    assert exc_info.value.code == "unsupported_type"
    assert "set" in str(exc_info.value)


def test_refuses_subclasses_and_mutable_buffers_on_encode() -> None:
    for bad, name in (
        (_IntSub.ONE, "_IntSub"),
        (_StrSub.A, "_StrSub"),
        (_FloatSub(1.0), "_FloatSub"),
        (_BytesSub(b"x"), "_BytesSub"),
        (_ListSub([1]), "_ListSub"),
        (OrderedDict([("a", 1)]), "OrderedDict"),
        (bytearray(b"x"), "bytearray"),
        (memoryview(b"x"), "memoryview"),
    ):
        with pytest.raises(CodecError) as exc_info:
            encode(bad)  # type: ignore[arg-type]
        assert exc_info.value.code == "unsupported_type"
        assert name in str(exc_info.value)


def test_refuses_a_map_key_that_is_not_text() -> None:
    with pytest.raises(CodecError) as exc_info:
        encode({1: "a"})  # type: ignore[dict-item]
    assert exc_info.value.code == "map_key_not_text"
    assert str(exc_info.value)
    with pytest.raises(CodecError) as exc_info:
        encode({_StrSub.A: 1})
    assert exc_info.value.code == "map_key_not_text"
    assert str(exc_info.value)


def test_refuses_non_bytes_input_on_decode() -> None:
    with pytest.raises(CodecError) as exc_info:
        decode("80")  # type: ignore[arg-type]
    assert exc_info.value.code == "unsupported_type"
    assert "str" in str(exc_info.value)
    with pytest.raises(CodecError) as exc_info:
        decode(_BytesSub(b"\x01"))
    assert exc_info.value.code == "unsupported_type"
    assert "_BytesSub" in str(exc_info.value)


def test_refuses_cyclic_containers_without_recursion_error() -> None:
    cycle_list: list[object] = []
    cycle_list.append(cycle_list)
    with pytest.raises(CodecError) as exc_info:
        encode(cycle_list)
    assert exc_info.value.code == "max_depth_exceeded"
    assert str(exc_info.value)
    cycle_dict: dict[str, object] = {}
    cycle_dict["a"] = cycle_dict
    with pytest.raises(CodecError) as exc_info:
        encode(cycle_dict)
    assert exc_info.value.code == "max_depth_exceeded"
    assert str(exc_info.value)


def test_refuses_a_lone_surrogate_in_text() -> None:
    with pytest.raises(CodecError) as exc_info:
        encode("\ud800")
    assert exc_info.value.code == "invalid_utf8"
    assert str(exc_info.value)
    with pytest.raises(CodecError) as exc_info:
        encode({"\udfff": 1})
    assert exc_info.value.code == "invalid_utf8"
    assert str(exc_info.value)


def test_refuses_nesting_past_the_bound_on_encode() -> None:
    nested: list[object] = []
    for _ in range(MAX_DEPTH):
        nested = [nested]
    with pytest.raises(CodecError) as exc_info:
        encode(nested)
    assert exc_info.value.code == "max_depth_exceeded"
    assert str(exc_info.value)
    mapped: dict[str, object] = {}
    for _ in range(MAX_DEPTH):
        mapped = {"a": mapped}
    with pytest.raises(CodecError) as exc_info:
        encode(mapped)
    assert exc_info.value.code == "max_depth_exceeded"
    assert str(exc_info.value)


def test_refuses_nesting_past_the_bound_on_decode() -> None:
    with pytest.raises(CodecError) as exc_info:
        decode(b"\x81" * (MAX_DEPTH + 1) + b"\x80")
    assert exc_info.value.code == "max_depth_exceeded"
    assert str(exc_info.value)
    with pytest.raises(CodecError) as exc_info:
        decode(b"\xa1\x61\x61" * (MAX_DEPTH + 1) + b"\xa0")
    assert exc_info.value.code == "max_depth_exceeded"
    assert str(exc_info.value)


def test_accepts_nesting_at_the_bound() -> None:
    nested: list[object] = []
    for _ in range(MAX_DEPTH - 1):
        nested = [nested]
    assert decode(encode(nested)) == nested


def test_encodes_and_decodes_at_max_depth_iteratively() -> None:
    nested_list: Value = 1
    nested_dict: Value = 1
    for _ in range(MAX_DEPTH):
        nested_list = [nested_list]
        nested_dict = {"a": nested_dict}
    frame_depth = len(inspect.stack())
    old_limit = sys.getrecursionlimit()
    assert frame_depth + 40 < MAX_DEPTH
    sys.setrecursionlimit(frame_depth + 40)
    try:
        raw_list = encode(nested_list)
        decoded_list = decode(raw_list)
        raw_dict = encode(nested_dict)
        decoded_dict = decode(raw_dict)
    finally:
        sys.setrecursionlimit(old_limit)
    assert decoded_list == nested_list
    assert decoded_dict == nested_dict


def test_decodes_bytearray_and_sliced_memoryview() -> None:
    raw = encode({"a": [1, b"\x00", "x", None, False, 1.5]})
    assert decode(bytearray(raw)) == {"a": [1, b"\x00", "x", None, False, 1.5]}
    padded = b"XX" + raw + b"YY"
    view = memoryview(padded)[2:-2]
    decoded = decode(view)
    assert isinstance(decoded, dict)
    assert type(decoded["a"][1]) is bytes
    assert decoded == {"a": [1, b"\x00", "x", None, False, 1.5]}


def test_the_error_names_the_offset_of_a_bad_argument() -> None:
    with pytest.raises(CodecError) as exc_info:
        decode(b"\x81\x18\x01")
    assert exc_info.value.code == "not_shortest_form"
    assert "offset 1" in str(exc_info.value)
    with pytest.raises(CodecError) as exc_info:
        decode(b"\x82\x01\x1f")
    assert exc_info.value.code == "reserved_additional_info"
    assert "offset 2" in str(exc_info.value)


def test_a_bool_is_never_an_integer() -> None:
    assert encode(True) == b"\xf5"
    assert encode(1) == b"\x01"
    assert decode(b"\xf5") is True
    assert decode(b"\x01") == 1
    assert type(decode(b"\x01")) is int


def test_the_negative_boundary_is_exact() -> None:
    assert encode(-(2**64)) == b"\x3b" + b"\xff" * 8
    with pytest.raises(CodecError) as exc_info:
        encode(-(2**64) - 1)
    assert exc_info.value.code == "integer_out_of_range"
    assert str(exc_info.value)
    assert encode(2**64 - 1) == b"\x1b" + b"\xff" * 8
    with pytest.raises(CodecError) as exc_info:
        encode(2**64)
    assert exc_info.value.code == "integer_out_of_range"
    assert str(exc_info.value)


def test_floats_take_the_shortest_exact_width() -> None:
    assert encode(0.5) == b"\xf9\x38\x00"
    assert encode(0.1) == b"\xfb\x3f\xb9\x99\x99\x99\x99\x99\x9a"
    assert encode(2.0**-24) == b"\xf9\x00\x01"  # the smallest half subnormal
    assert encode(2.0**-30) == b"\xfa\x30\x80\x00\x00"  # below half, exact in single
    assert encode(-0.0) == b"\xf9\x80\x00"
    assert encode(math.inf) == b"\xf9\x7c\x00"
    assert encode(float("-inf")) == b"\xf9\xfc\x00"
    assert encode(float("nan")) == b"\xf9\x7e\x00"
    assert encode(-float("nan")) == b"\xf9\x7e\x00"


def test_a_signed_zero_decodes_with_its_sign() -> None:
    zero = decode(b"\xf9\x80\x00")
    assert isinstance(zero, float)
    assert math.copysign(1.0, zero) == -1.0


def test_map_keys_sort_by_their_encoded_bytes_whatever_the_input_order() -> None:
    one = encode({"b": 1, "aa": 2, "z": 3, "": 4})
    two = encode({"": 4, "z": 3, "aa": 2, "b": 1})
    assert one == two == b"\xa4\x60\x04\x61\x62\x01\x61\x7a\x03\x62\x61\x61\x02"


def test_decode_returns_plain_python_types() -> None:
    value = decode(encode({"a": [1, b"\x00", "x", None, False, 1.5]}))
    assert value == {"a": [1, b"\x00", "x", None, False, 1.5]}
    assert isinstance(value, dict)
    assert type(value["a"][1]) is bytes


def test_a_second_encoding_of_one_value_is_refused_where_it_matters() -> None:
    # The hazard the strict decoder exists for: `1` in two bytes is the
    # same integer and would be a second name for the same tree.
    assert decode(b"\x01") == 1
    with pytest.raises(CodecError) as exc_info:
        decode(b"\x18\x01")
    assert exc_info.value.code == "not_shortest_form"
    assert str(exc_info.value)
