"""Streaming Raw, Reader, Writer, offset-shifting, and concurrency tests."""

from __future__ import annotations

import concurrent.futures
import math
from typing import Any

import pytest

import livery.cbor as cbor


def test_raw_properties_equality_hash_repr_and_splicing() -> None:
    raw_a = cbor.Raw(cbor.encode({"z": 1, "aa": [True, None]}))
    raw_b = cbor.Raw(bytearray(bytes(raw_a)))
    assert not hasattr(raw_a, "data")
    raw_c = cbor.Raw(cbor.encode(42))
    raw_empty_arr = cbor.Raw(b"\x80")
    raw_empty_map = cbor.Raw(b"\xa0")

    assert raw_a.kind == "map"
    assert raw_c.kind == "int"
    assert raw_empty_arr.kind == "array"
    assert raw_empty_map.kind == "map"
    assert cbor.Raw(b"\xf6").kind == "null"
    assert cbor.Raw(b"\xf5").kind == "bool"
    assert cbor.Raw(b"\xf9\x3c\x00").kind == "float"
    assert cbor.Raw(b"\x41\x01").kind == "bytes"
    assert cbor.Raw(b"\x61a").kind == "text"

    assert raw_a.decode() == {"z": 1, "aa": [True, None]}
    assert raw_a == raw_b
    assert raw_a.__ne__(raw_b) is False
    assert raw_a != raw_c
    assert hash(raw_a) == hash(raw_b)
    assert (raw_a == b"\xa2") is False
    assert (raw_a != b"\xa2") is True
    assert repr(raw_c) == "Raw(b'\\x18*')"
    assert eval(repr(raw_c), {"Raw": cbor.Raw}) == raw_c
    with pytest.raises(TypeError):
        _ = raw_a < raw_c  # type: ignore[operator]

    # Splicing Raw inside encode/encoded_len
    doc = {"frag": raw_a, "list": [raw_c]}
    encoded = cbor.encode(doc)
    assert cbor.encoded_len(doc) == len(encoded)
    assert cbor.decode(encoded) == {
        "frag": {"z": 1, "aa": [True, None]},
        "list": [42],
    }

    # Depth overflow when splicing a depth-512 Raw inside a list/map/Writer
    deep_raw = cbor.Raw(b"\x81" * (cbor.MAX_DEPTH - 1) + b"\x80")
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.encode([deep_raw])
    assert exc_info.value.code == "max_depth_exceeded"
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.encoded_len([deep_raw])
    assert exc_info.value.code == "max_depth_exceeded"
    with cbor.Writer() as w:
        with w.write_array(1) as a:
            with pytest.raises(cbor.CodecError) as exc_info:
                a.write_raw(deep_raw)
            assert exc_info.value.code == "max_depth_exceeded"
            a.write_null()
        assert w.finish() == b"\x81\xf6"


def test_reader_scalars_containers_iteration_and_skip_remaining() -> None:
    digest = b"\xab" * 32
    payload = cbor.encode(
        {
            "a": None,
            "b": True,
            "c": 123,
            "d": 1.5,
            "e": b"xy",
            "f": digest,
            "g": "hi",
            "h": {"k": 1},
            "i": [None, False, 7, 2.5, b"z", b"\x01\x02", "s", {"x": 2}, [3, 4], 99],
            "j": 999,
        }
    )
    with cbor.Reader(payload) as r:
        assert r.offset == 0
        assert r.remaining_bytes == payload
        assert not hasattr(r, "remaining")
        assert not r.is_eof
        assert r.peek_kind() == "map"
        with r.read_map() as m:
            assert len(m) == 10
            assert not hasattr(m, "len")
            assert not hasattr(m, "is_empty")
            assert m.remaining == 10

            assert m.next_key() == "a"
            assert m.peek_kind() == "null"
            m.read_null()
            assert m.next_key() == "b"
            assert m.read_bool() is True
            assert m.next_key() == "c"
            assert m.read_int() == 123
            assert m.next_key() == "d"
            assert m.read_float() == 1.5
            assert m.next_key() == "e"
            assert m.read_bytes() == b"xy"
            assert m.next_key() == "f"
            assert m.read_bytes_exact(32) == digest
            assert m.next_key() == "g"
            assert m.read_str() == "hi"
            assert m.next_key() == "h"
            assert m.read_raw().decode() == {"k": 1}

            assert m.next_key() == "i"
            with m.read_array() as a:
                assert len(a) == 10
                assert not hasattr(a, "len")
                assert not hasattr(a, "is_empty")
                assert a.peek_kind() == "null"
                a.read_null()
                assert a.read_bool() is False
                assert a.read_int() == 7
                assert a.read_float() == 2.5
                assert a.read_bytes() == b"z"
                assert a.read_bytes_exact(2) == b"\x01\x02"
                assert a.read_str() == "s"
                with a.read_map() as inner_m:
                    assert list(inner_m) == [("x", 2)]
                with a.read_array() as inner_a:
                    assert list(inner_a) == [3, 4]
                assert a.remaining == 1
                a.skip_remaining()
                assert a.remaining == 0

            assert m.next_key() == "j"
            assert m.remaining == 1
            m.skip_remaining()
            assert m.remaining == 0
            assert m.next_key() is None
        assert r.is_eof

    # Reader accepts bytearray and memoryview backing buffers.
    with cbor.Reader(bytearray(b"\x01")) as r_ba:
        assert r_ba.read_int() == 1
    with cbor.Reader(memoryview(b"\x02")) as r_mv:
        assert r_mv.read_int() == 2

    # ArrayReader.read_value/read_raw/skip and MapReader.skip/read_value
    arr_bytes = cbor.encode([1, 2, 3, [4], {"a": 5}])
    with cbor.Reader(arr_bytes) as r, r.read_array() as a:
        assert a.read_value() == 1
        assert a.read_raw() == cbor.Raw(b"\x02")
        a.skip()
        assert a.read_value() == [4]
        with a.read_map() as m:
            assert m.next_key() == "a"
            assert m.read_value() == 5

    # MapReader.skip_remaining while a value is awaiting consumption
    map_bytes = cbor.encode({"a": 1, "b": 2})
    with cbor.Reader(map_bytes) as r, r.read_map() as m:
        assert m.next_key() == "a"
        m.skip_remaining()

    # Root Reader scalar methods, MapReader.read_map/finish, and closed .remaining
    for payload_bytes, method, expected in (
        (b"\xf6", "read_null", None),
        (b"\xf5", "read_bool", True),
        (b"\xf9\x3e\x00", "read_float", 1.5),
        (b"\x42ab", "read_bytes", b"ab"),
        (b"\x62hi", "read_str", "hi"),
        (b"\x07", "read_value", 7),
    ):
        with cbor.Reader(payload_bytes) as r_root:
            assert getattr(r_root, method)() == expected

    with cbor.Reader(cbor.encode({"nested": {"k": 1}})) as r_nm:
        m_outer = r_nm.read_map()
        assert m_outer.next_key() == "nested"
        with m_outer.read_map() as m_inner:
            assert list(m_inner) == [("k", 1)]
        assert m_inner.remaining == 0
        m_outer.finish()
        assert m_outer.remaining == 0

    with cbor.Reader(cbor.encode([1])) as r_cl:
        with r_cl.read_array() as a_cl:
            assert a_cl.read_int() == 1
        assert a_cl.remaining == 0

    # Wrong-kind / invalid errors across all Reader methods
    for method in (
        "read_null",
        "read_bool",
        "read_float",
        "read_bytes",
        "read_str",
        "read_array",
        "read_map",
    ):
        with pytest.raises(cbor.CodecError) as exc_info:
            getattr(cbor.Reader(b"\x01"), method)()
        assert exc_info.value.code == "unexpected_kind"
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.Reader(b"\x01").read_bytes_exact(1)
    assert exc_info.value.code == "unexpected_kind"
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.Reader(b"\x1c").read_raw()
    assert exc_info.value.code == "reserved_additional_info"

    # Invalid UTF-8 map key via MapReader.next_key
    with (
        pytest.raises(cbor.CodecError) as exc_info,
        cbor.Reader(b"\xa1\x61\xff\x00") as r_uk,
        r_uk.read_map() as m_uk,
    ):
        _ = m_uk.next_key()
    assert exc_info.value.code == "invalid_utf8"

    # Depth-512 nested array and map read via ArrayReader.read_value (base_depth = 1)
    for leaf in (b"\x80", b"\xa0"):
        deep_child = b"\x81" + (b"\x81" * (cbor.MAX_DEPTH - 1)) + leaf
        with (
            pytest.raises(cbor.CodecError) as exc_info,
            cbor.Reader(deep_child) as r_dc,
            r_dc.read_array() as a_dc,
        ):
            _ = a_dc.read_value()
        assert exc_info.value.code == "max_depth_exceeded"

    # MapReader.skip + empty containers
    with cbor.Reader(cbor.encode({"a": 1})) as r, r.read_map() as m:
        assert m.next_key() == "a"
        m.skip()
    with cbor.Reader(b"\x80") as r, r.read_array() as a:
        assert len(a) == 0
        assert list(a) == []
    with cbor.Reader(b"\xa0") as r, r.read_map() as m:
        assert len(m) == 0
        assert list(m) == []


def test_reader_errors_and_offset_shifting() -> None:
    # Empty input finish
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.Reader(b"").finish()
    assert exc_info.value.code == "truncated"

    # Unconsumed root item finish
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.Reader(b"\x01").finish()
    assert exc_info.value.code == "container_length_mismatch"

    # Trailing bytes finish
    r = cbor.Reader(b"\x01\x02")
    assert r.read_int() == 1
    with pytest.raises(cbor.CodecError) as exc_info:
        r.finish()
    assert exc_info.value.code == "trailing_bytes"
    assert exc_info.value.offset == 1

    # Re-reading after root consumed
    with pytest.raises(cbor.CodecError) as exc_info:
        r.read_int()
    assert exc_info.value.code == "container_length_mismatch"

    # read_bytes_exact mismatch rewinds cursor
    r2 = cbor.Reader(cbor.encode(b"\x01\x02\x03"))
    with pytest.raises(cbor.CodecError) as exc_info:
        r2.read_bytes_exact(4)
    assert exc_info.value.code == "unexpected_byte_length"
    assert exc_info.value.offset == 0
    assert r2.read_bytes_exact(3) == b"\x01\x02\x03"
    r2.finish()

    # Array over-read, unfinished exit, body exception passthrough, nested scope guard
    with (
        pytest.raises(RuntimeError, match="boom"),
        cbor.Reader(cbor.encode([1, 2])) as r3,
        r3.read_array() as a,
    ):
        _ = a.read_int()
        raise RuntimeError("boom")

    with (
        pytest.raises(cbor.CodecError) as exc_info,
        cbor.Reader(cbor.encode([1, 2])) as r4,
        r4.read_array() as a,
    ):
        _ = a.read_int()
    assert exc_info.value.code == "container_length_mismatch"

    with cbor.Reader(cbor.encode([1])) as r5, r5.read_array() as a:
        assert a.read_int() == 1
        with pytest.raises(cbor.CodecError) as exc_info:
            a.read_int()
        assert exc_info.value.code == "container_length_mismatch"
        with pytest.raises(cbor.CodecError) as exc_info:
            r5.read_int()
        assert exc_info.value.code == "container_length_mismatch"

    # Map errors: non-text key, unsorted key, duplicate key, missing value, unfinished
    bad_maps = [
        (b"\xa1\x01\x02", "map_key_not_text"),
        (b"\xa2\x62aa\x01\x61z\x02", "map_keys_not_sorted"),
        (b"\xa2\x61a\x01\x61a\x02", "duplicate_map_key"),
    ]
    for raw, code in bad_maps:
        with (
            pytest.raises(cbor.CodecError) as exc_info,
            cbor.Reader(raw) as rm,
            rm.read_map() as m,
        ):
            _ = list(m)
        assert exc_info.value.code == code

    with (
        pytest.raises(cbor.CodecError) as exc_info,
        cbor.Reader(cbor.encode({"a": 1})) as rm,
        rm.read_map() as m,
    ):
        assert m.next_key() == "a"
        with pytest.raises(cbor.CodecError) as k_exc:
            m.next_key()
        assert k_exc.value.code == "container_length_mismatch"
    assert exc_info.value.code == "container_length_mismatch"

    with (
        pytest.raises(cbor.CodecError) as exc_info,
        cbor.Reader(cbor.encode({"a": 1, "b": 2})) as rm,
        rm.read_map() as m,
    ):
        assert m.next_key() == "a"
        m.skip()
    assert exc_info.value.code == "container_length_mismatch"

    with cbor.Reader(cbor.encode({"a": 1})) as rm, rm.read_map() as m:
        with pytest.raises(cbor.CodecError) as v_exc:
            m.read_int()
        assert v_exc.value.code == "container_length_mismatch"
        assert m.next_key() == "a"
        assert m.read_int() == 1

    # Offset-shifted errors for positional variants (wrapped in 1-byte array head 0x81)
    shifted_cases = [
        (b"\x81\x18\x01", "not_shortest_form"),
        (b"\x81\x9f\xff", "indefinite_length"),
        (b"\x81\x1c", "reserved_additional_info"),
        (b"\x81\xc0\x61a", "tag_refused"),
        (b"\x81\xe0", "simple_value_refused"),
        (b"\x81\xfa\x3f\x80\x00\x00", "float_not_shortest"),
        (b"\x81\xf9\x7e\x01", "non_canonical_nan"),
        (b"\x81\xa1\x01\x02", "map_key_not_text"),
        (b"\x81\xa2\x62aa\x01\x61z\x02", "map_keys_not_sorted"),
        (b"\x81\xa2\x61a\x01\x61a\x02", "duplicate_map_key"),
        (b"\x81\x61\xff", "invalid_utf8"),
        (b"\x81\x42\x01", "truncated"),
        (b"\x81\x01\x02", "trailing_bytes"),
    ]
    for raw, expected_code in shifted_cases:
        with (
            pytest.raises(cbor.CodecError) as exc_info,
            cbor.Reader(raw) as rs,
            rs.read_array() as a,
        ):
            if expected_code == "trailing_bytes":
                _ = a.read_int()
                a.finish()
                rs.finish()
            else:
                a.read_value()
        assert exc_info.value.code == expected_code
        assert exc_info.value.offset is not None and exc_info.value.offset >= 1

    # Shifted non-positional error (max_depth_exceeded) via skip inside array
    too_deep = b"\x81" * (cbor.MAX_DEPTH + 2) + b"\x00"
    with (
        pytest.raises(cbor.CodecError) as exc_info,
        cbor.Reader(too_deep) as rs,
        rs.read_array() as a,
    ):
        a.skip()
    assert exc_info.value.code == "max_depth_exceeded"

    # Shifted unexpected_kind and unexpected_byte_length inside array
    with cbor.Reader(b"\x81\x61a") as rs, rs.read_array() as a:
        with pytest.raises(cbor.CodecError) as exc_info:
            a.read_int()
        assert exc_info.value.code == "unexpected_kind"
        assert exc_info.value.offset == 1
        assert a.peek_kind() == "text"
        assert a.read_str() == "a"

    with cbor.Reader(b"\x81\x42\x01\x02") as rs, rs.read_array() as a:
        with pytest.raises(cbor.CodecError) as exc_info:
            a.read_bytes_exact(3)
        assert exc_info.value.code == "unexpected_byte_length"
        assert exc_info.value.offset == 1
        assert a.read_bytes_exact(2) == b"\x01\x02"

    # Bad peek_kind inside array rolls back awaiting_item
    with (
        pytest.raises(cbor.CodecError) as exc_info,
        cbor.Reader(b"\x81\x1c") as rs,
        rs.read_array() as a,
    ):
        a.peek_kind()
    assert exc_info.value.code == "reserved_additional_info"
    assert exc_info.value.offset == 1

    # ArrayReader/MapReader body exception in MapReader
    with (
        pytest.raises(RuntimeError, match="map boom"),
        cbor.Reader(cbor.encode({"a": 1})) as rs,
        rs.read_map() as m,
    ):
        assert m.next_key() == "a"
        raise RuntimeError("map boom")

    # MAX_DEPTH check on Reader.read_array / read_map
    depth_512 = b"\x81" * cbor.MAX_DEPTH + b"\x80"
    rs = cbor.Reader(depth_512)
    cur: Any = rs
    opened: list[Any] = []
    for _ in range(cbor.MAX_DEPTH):
        cur = cur.read_array()
        opened.append(cur)
    with pytest.raises(cbor.CodecError) as exc_info:
        cur.read_array()
    assert exc_info.value.code == "max_depth_exceeded"
    with pytest.raises(cbor.CodecError) as exc_info:
        cur.read_map()
    assert exc_info.value.code == "max_depth_exceeded"


def test_writer_full_api_transactional_rollback_and_errors() -> None:
    raw_frag = cbor.Raw(cbor.encode({"nested": [1, 2]}))
    out = b""
    with cbor.Writer() as w:
        assert w.bytes_written == 0
        with w.write_map(2) as m:
            assert len(m) == 2
            assert not hasattr(m, "length")
            assert m.remaining == 2
            m.write_entry("z", raw_frag)
            assert m.remaining == 1
            m.write_key("aa")
            with m.write_array(8) as a:
                assert len(a) == 8
                assert not hasattr(a, "length")
                assert a.remaining == 8
                a.write_null()
                a.write_bool(True)
                a.write_int(-1)
                a.write_float(1.5)
                a.write_bytes(b"\x01\x02")
                a.write_str("ok")
                a.write_value({"k": 1})
                a.write_raw(cbor.Raw(b"\x07"))
                assert a.remaining == 0
        assert w.bytes_written > 0
        out = w.finish()
    assert cbor.decode(out) == {
        "z": {"nested": [1, 2]},
        "aa": [None, True, -1, 1.5, b"\x01\x02", "ok", {"k": 1}, 7],
    }

    # finish_raw and finish_into
    with cbor.Writer() as w:
        w.write_bool(False)
        assert w.finish_raw() == cbor.Raw(b"\xf4")
    buf = bytearray(8)
    with cbor.Writer() as w:
        w.write_null()
        assert w.finish_into(buf, offset=3) == 1
    assert buf[3] == 0xF6

    # Scalars on root Writer and MapWriter
    for val, fn_name in (
        (None, "write_null"),
        (True, "write_bool"),
        (42, "write_int"),
        (2.5, "write_float"),
        (b"ab", "write_bytes"),
        ("hi", "write_str"),
        (cbor.Raw(b"\x01"), "write_raw"),
    ):
        w = cbor.Writer()
        if fn_name == "write_null":
            w.write_null()
        else:
            getattr(w, fn_name)(val)
        got = w.finish()
        assert cbor.decode(got) == (val.decode() if isinstance(val, cbor.Raw) else val)

    with cbor.Writer() as w, w.write_map(8) as m:
        m.write_key("a")
        m.write_null()
        m.write_key("b")
        m.write_bool(False)
        m.write_key("c")
        m.write_int(1)
        m.write_key("d")
        m.write_float(math.inf)
        m.write_key("e")
        m.write_bytes(b"z")
        m.write_key("f")
        m.write_str("s")
        m.write_key("g")
        m.write_raw(cbor.Raw(b"\x02"))
        m.write_key("h")
        with m.write_map(0):
            pass
    assert cbor.decode(w.finish()) == {
        "a": None,
        "b": False,
        "c": 1,
        "d": math.inf,
        "e": b"z",
        "f": "s",
        "g": 2,
        "h": {},
    }

    # Nested array inside array
    with cbor.Writer() as w:
        with w.write_array(2) as a:
            with a.write_array(0):
                pass
            with a.write_map(0):
                pass
        assert w.finish() == b"\x82\x80\xa0"

    # Writer error & rollback cases
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.Writer().finish()
    assert exc_info.value.code == "container_length_mismatch"
    with pytest.raises(cbor.CodecError) as exc_info:
        cbor.Writer().finish_into(bytearray(8))
    assert exc_info.value.code == "container_length_mismatch"

    # Root overwrite / wrong types
    w = cbor.Writer()
    for method, bad in (
        ("write_bool", 1),
        ("write_int", True),
        ("write_float", 1),
        ("write_str", b"x"),
        ("write_raw", b"\x01"),
    ):
        with pytest.raises(cbor.CodecError) as exc_info:
            getattr(w, method)(bad)
        assert exc_info.value.code == "unsupported_type"
    w.write_null()
    with pytest.raises(cbor.CodecError) as exc_info:
        w.write_null()
    assert exc_info.value.code == "container_length_mismatch"

    # Transactional rollback on exception in ArrayWriter / MapWriter / Writer
    with (
        pytest.raises(RuntimeError, match="abort arr"),
        cbor.Writer() as w,
        w.write_array(2) as a,
    ):
        a.write_int(1)
        raise RuntimeError("abort arr")
    with pytest.raises(RuntimeError, match="abort root"), cbor.Writer() as w:
        w.write_int(1)
        raise RuntimeError("abort root")
    with cbor.Writer() as w:
        with w.write_array(2) as a:
            with (
                pytest.raises(RuntimeError, match="inner"),
                a.write_array(1) as inner,
            ):
                inner.write_int(1)
                raise RuntimeError("inner")
            # Slot rolled back cleanly!
            a.write_int(2)
            a.write_int(3)
        assert cbor.decode(w.finish()) == [2, 3]

    # MapWriter rollback on bad write_entry value restores prev_key cleanly
    with cbor.Writer() as w:
        with w.write_map(2) as m:
            m.write_entry("a", 1)
            with pytest.raises(cbor.CodecError) as exc_info:
                m.write_entry("b", (1, 2))
            assert exc_info.value.code == "unsupported_type"
            m.write_entry("b", 2)
        assert cbor.decode(w.finish()) == {"a": 1, "b": 2}

    # MapWriter key errors & rollback on unfinished / missing value
    with cbor.Writer() as w:
        with w.write_map(2) as m:
            with pytest.raises(cbor.CodecError) as exc_info:
                m.write_key(1)  # type: ignore[arg-type]
            assert exc_info.value.code == "map_key_not_text"
            with pytest.raises(cbor.CodecError) as exc_info:
                m.write_int(1)
            assert exc_info.value.code == "container_length_mismatch"
            m.write_key("z")
            with pytest.raises(cbor.CodecError) as exc_info:
                m.write_key("aa")
            assert exc_info.value.code == "container_length_mismatch"
            m.write_int(1)
            with pytest.raises(cbor.CodecError) as exc_info:
                m.write_key("z")
            assert exc_info.value.code == "duplicate_map_key"
            with pytest.raises(cbor.CodecError) as exc_info:
                m.write_key("a")
            assert exc_info.value.code == "map_keys_not_sorted"
            m.write_key("aa")
            m.write_int(2)
            with pytest.raises(cbor.CodecError) as exc_info:
                m.write_key("bb")
            assert exc_info.value.code == "container_length_mismatch"
        assert cbor.decode(w.finish()) == {"z": 1, "aa": 2}

    # Unfinished ArrayWriter / MapWriter roll back cleanly
    with cbor.Writer() as w:
        with pytest.raises(cbor.CodecError) as exc_info, w.write_array(2) as a:
            a.write_int(1)
        assert exc_info.value.code == "container_length_mismatch"
        with pytest.raises(cbor.CodecError) as exc_info, w.write_map(1) as m:
            m.write_key("a")
        assert exc_info.value.code == "container_length_mismatch"
        with pytest.raises(cbor.CodecError) as exc_info, w.write_map(2) as m:
            m.write_entry("a", 1)
        assert exc_info.value.code == "container_length_mismatch"
        w.write_int(9)
        assert cbor.decode(w.finish()) == 9

    # MapWriter.write_value, closed .remaining, and Writer post-finish scope error
    with cbor.Writer() as w_mv:
        with w_mv.write_map(1) as m_mv:
            m_mv.write_key("v")
            m_mv.write_value(42)
        assert m_mv.remaining == 0
        assert cbor.decode(w_mv.finish()) == {"v": 42}
        with pytest.raises(cbor.CodecError) as exc_info:
            w_mv.write_int(1)
        assert exc_info.value.code == "container_length_mismatch"

    with cbor.Writer() as w_ar:
        with w_ar.write_array(0) as a_ar:
            pass
        assert a_ar.remaining == 0
        assert w_ar.finish() == b"\x80"

    # MapWriter rollback on nested container exception and MapWriter body exception
    with cbor.Writer() as w_mr:
        with w_mr.write_map(1) as m_mr:
            m_mr.write_key("x")
            with (
                pytest.raises(RuntimeError, match="nested arr"),
                m_mr.write_array(1) as a_mr,
            ):
                a_mr.write_int(1)
                raise RuntimeError("nested arr")
            m_mr.write_int(7)
        assert cbor.decode(w_mr.finish()) == {"x": 7}

    with (
        pytest.raises(RuntimeError, match="abort map"),
        cbor.Writer() as w_mb,
        w_mb.write_map(1) as m_mb,
    ):
        m_mb.write_key("a")
        raise RuntimeError("abort map")

    # Array over-write & MAX_DEPTH on Writer
    with cbor.Writer() as w, w.write_array(1) as a:
        a.write_int(1)
        with pytest.raises(cbor.CodecError) as exc_info:
            a.write_int(2)
        assert exc_info.value.code == "container_length_mismatch"

    with cbor.Writer() as w:
        cur: Any = w
        for _ in range(cbor.MAX_DEPTH):
            cur = cur.write_array(1)
        with pytest.raises(cbor.CodecError) as exc_info:
            cur.write_array(0)
        assert exc_info.value.code == "max_depth_exceeded"
        with pytest.raises(cbor.CodecError) as exc_info:
            cur.write_map(0)
        assert exc_info.value.code == "max_depth_exceeded"


def test_multithreaded_encode_decode_validate() -> None:
    payload = {"z": 1, "aa": list(range(50)), "bytes": b"\x00" * 64}
    encoded = cbor.encode(payload)
    shared_raw = cbor.Raw(encoded)

    def _work(idx: int) -> bool:
        data = cbor.encode({"i": idx, "p": shared_raw})
        cbor.validate(data)
        return bool(
            cbor.decode(data) == {"i": idx, "p": payload}
            and cbor.decode(encoded) == payload
            and shared_raw.decode() == payload
            and bytes(shared_raw) == encoded
            and shared_raw.kind == "map"
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        assert all(pool.map(_work, range(64)))


def test_stale_container_handles_are_rejected_by_frame_id() -> None:
    with cbor.Reader(cbor.encode([[1], [2]])) as r, r.read_array() as outer:
        with outer.read_array() as first:
            assert first.read_int() == 1
        with pytest.raises(RuntimeError, match="stale r"), first:
            raise RuntimeError("stale r")
        with outer.read_array() as second:
            assert first.remaining == 0
            with pytest.raises(cbor.CodecError) as exc_info:
                first.read_int()
            assert exc_info.value.code == "container_length_mismatch"
            assert second.read_int() == 2

    with cbor.Writer() as w, w.write_array(2) as outer_w:
        with outer_w.write_array(1) as first_w:
            first_w.write_int(1)
        with pytest.raises(RuntimeError, match="stale w"), first_w:
            raise RuntimeError("stale w")
        with outer_w.write_array(1) as second_w:
            assert first_w.remaining == 0
            with pytest.raises(cbor.CodecError) as exc_info:
                first_w.write_int(9)
            assert exc_info.value.code == "container_length_mismatch"
            second_w.write_int(2)
    assert cbor.decode(w.finish()) == [[1], [2]]
