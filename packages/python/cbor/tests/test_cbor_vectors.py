"""Golden-vector parity suite against ``packages/rust/cbor/spec/vectors/cbor.json``."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

import livery.cbor as cbor

VECTORS = (
    Path(__file__).resolve().parents[4]
    / "packages"
    / "rust"
    / "cbor"
    / "spec"
    / "vectors"
    / "cbor.json"
)


def _load() -> dict[str, list[dict[str, Any]]]:
    loaded: dict[str, list[dict[str, Any]]] = json.loads(VECTORS.read_text("utf-8"))
    return loaded


def _params(key: str) -> list[Any]:
    return [pytest.param(case, id=case["id"]) for case in _load()[key]]


def _hex(text: str) -> bytes:
    assert " " not in text
    return bytes.fromhex(text)


def _assert_same_shape(left: Any, right: Any) -> None:
    assert type(left) is type(right)
    if isinstance(left, float):
        if math.isnan(left):
            assert math.isnan(right)
        else:
            assert math.copysign(1.0, left) == math.copysign(1.0, right)
    elif isinstance(left, list):
        assert len(left) == len(right)
        for a, b in zip(left, right, strict=True):
            _assert_same_shape(a, b)
    elif isinstance(left, dict):
        assert list(left) == list(right) or set(left) == set(right)
        for key in left:
            _assert_same_shape(left[key], right[key])


def _value_depth(value: Any) -> int:
    depth = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        cur, d = stack.pop()
        if isinstance(cur, list):
            nd = d + 1
            depth = max(depth, nd)
            stack.extend((item, nd) for item in cur)
        elif isinstance(cur, dict):
            nd = d + 1
            depth = max(depth, nd)
            stack.extend((item, nd) for item in cur.values())
    return depth


@pytest.mark.parametrize("case", _params("refusals"))
def test_refuses_every_golden_refusal_vector(case: dict[str, Any]) -> None:
    if "hex" in case:
        raw_bytes = _hex(case["hex"])
        for fn in (cbor.decode, cbor.validate, cbor.Raw):
            with pytest.raises(cbor.CodecError) as exc_info:
                fn(raw_bytes)
            assert exc_info.value.code == case["code"], (fn, case)
            assert str(exc_info.value)
        with (
            pytest.raises(cbor.CodecError) as exc_info,
            cbor.Reader(raw_bytes) as reader,
        ):
            reader.skip_item()
        assert exc_info.value.code == case["code"]
    else:
        with pytest.raises(cbor.CodecError) as exc_info:
            cbor.encode(case["value"])
        assert exc_info.value.code == case["code"]
        with pytest.raises(cbor.CodecError) as len_exc:
            cbor.encoded_len(case["value"])
        assert len_exc.value.code == case["code"]


@pytest.mark.parametrize("case", _params("cases"))
def test_round_trips_and_validates_every_positive_vector(case: dict[str, Any]) -> None:
    data = _hex(case["hex"])
    cbor.validate(data)
    raw = cbor.Raw(data)
    assert raw.data == data
    assert bytes(raw) == data
    assert len(raw) == len(data)
    decoded = cbor.decode(data)
    assert cbor.encode(raw) == data
    assert cbor.encoded_len(raw) == len(data)
    if _value_depth(decoded) <= cbor.MAX_DEPTH:
        reencoded = cbor.encode(decoded)
        assert reencoded == data
        assert cbor.encoded_len(decoded) == len(data)
        buf = bytearray(len(data))
        assert cbor.encode_into(decoded, buf) == len(data)
        assert bytes(buf) == data
        assert cbor.decode(raw.data) == decoded or (
            isinstance(decoded, float) and math.isnan(decoded)
        )
        with cbor.Reader(data) as reader:
            assert reader.peek_kind() == raw.kind
            r_raw = reader.read_raw()
            assert r_raw == raw
        with cbor.Writer() as writer:
            writer.write_value(decoded)
            assert writer.finish() == data


@pytest.mark.parametrize(
    "case", [c for c in _params("cases") if "value" in c.values[0]]
)
def test_value_cases_match_pinned_bytes_and_shape(case: dict[str, Any]) -> None:
    data = _hex(case["hex"])
    assert cbor.encode(case["value"]).hex() == case["hex"]
    decoded = cbor.decode(data)
    assert decoded == case["value"]
    _assert_same_shape(decoded, case["value"])


def test_non_finite_and_vector_schema_invariants() -> None:
    loaded = _load()
    by_id = {case["id"]: case for case in loaded["cases"]}
    assert cbor.decode(_hex(by_id["float-infinity"]["hex"])) == math.inf
    assert cbor.decode(_hex(by_id["float-negative-infinity"]["hex"])) == -math.inf
    nan = cbor.decode(_hex(by_id["float-nan"]["hex"]))
    assert isinstance(nan, float) and math.isnan(nan)
    assert cbor.encode(float("nan")) == cbor.CANONICAL_NAN
    assert cbor.decode(_hex(by_id["bytes-4"]["hex"])) == b"\x01\x02\x03\x04"

    ids = [case["id"] for key in ("cases", "refusals") for case in loaded[key]]
    assert len(ids) == len(set(ids))
