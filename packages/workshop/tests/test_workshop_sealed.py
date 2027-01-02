"""A leg's bundle keeps each unit as one byte string, and the fold opens none."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import cbor
from livery.workshop import _sealed
from livery.workshop._fold import PROVED_PARTS_SPOOL_FILE, union_cbor_part_bundles
from livery.workshop._metrics import LEG_SPOOL, leave_leg_cbor, read_leg_cbor
from livery.workshop._sdk_host import (
    _handle_workshop_parts_query,
    spool_leg_unit_parts_cbor,
)


def _unit(name: str, lines: list[int]) -> dict[str, Any]:
    return {"closure": "k" * 64, "parts": [{"files": {name: {"executed": lines}}}]}


def _bundle(units: dict[str, Any]) -> dict[str, Any]:
    return {
        "leg": "test-ubuntu-latest-3.14",
        "scope": "full",
        "packages": [],
        "run": "7",
        "forge": "github",
        "namespaces": {"coverage": {"units": units, "facts": {"f1": {"lines": 3}}}},
    }


def test_a_sealed_value_opens_to_what_it_was() -> None:
    """A unit is its own CBOR, one with raw bytes or a tuple in it included."""
    plain = _unit("a.py", [1, 2])
    assert _sealed.sealed(plain) == cbor.encode(plain)
    assert _sealed.opened(_sealed.sealed(plain)) == plain
    raw = {"payload": b"\x00\xff", "n": 1}
    assert _sealed.opened(_sealed.sealed(raw)) == raw
    assert _sealed.opened(_sealed.sealed({"at": (1, 2)})) == {"at": [1, 2]}
    # A value that is no map is left as it is, and sealing twice changes nothing.
    assert _sealed.sealed([1]) == [1]
    assert _sealed.sealed(_sealed.sealed(plain)) == _sealed.sealed(plain)
    assert _sealed.opened("text") == "text"


def test_a_bundle_is_sealed_when_left_and_opened_when_read(tmp_path: Path) -> None:
    """A reader of one leg's file sees the units as the writer gave them."""
    bundle = _bundle({"packages/a": _unit("a.py", [1])})
    path = leave_leg_cbor(tmp_path, "parts.cbor", bundle)
    stored = cbor.decode(path.read_bytes())
    assert isinstance(stored, dict)
    inner = stored["namespaces"]["coverage"]
    assert isinstance(inner["units"]["packages/a"], bytes)
    assert isinstance(inner["facts"]["f1"], bytes)
    assert read_leg_cbor(path.parent, "parts.cbor") == (bundle, "")
    path.write_bytes(cbor.encode({"units": {"packages/a": b"{broken"}}))
    found, why = read_leg_cbor(path.parent, "parts.cbor")
    assert found is None
    assert "parts.cbor does not parse" in why


def test_the_fold_opens_only_a_unit_two_shards_measured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fold's work does not grow with what the units hold."""
    shards = [
        _sealed.seal_bundle(
            _bundle(
                {"packages/a": _unit("a.py", [1]), "packages/b": _unit("b.py", [1])}
            )
        ),
        _sealed.seal_bundle(
            _bundle(
                {"packages/b": _unit("b.py", [2]), "packages/c": _unit("c.py", [1])}
            )
        ),
    ]
    opened: list[Any] = []

    def _counted(value: Any) -> Any:
        opened.append(value)
        return original(value)

    original = _sealed.opened
    monkeypatch.setattr(_sealed, "opened", _counted)
    raw = union_cbor_part_bundles(
        "test-ubuntu-latest-3.14", [cbor.encode(shard) for shard in shards]
    )
    assert len(opened) == 2
    monkeypatch.undo()
    folded = cbor.decode(raw)
    assert isinstance(folded, dict)
    coverage = _sealed.open_bundle(folded)["namespaces"]["coverage"]
    assert sorted(coverage["units"]) == ["packages/a", "packages/b", "packages/c"]
    assert coverage["units"]["packages/b"]["parts"] == [
        {"files": {"b.py": {"executed": [1]}}},
        {"files": {"b.py": {"executed": [2]}}},
    ]


def test_an_extensions_own_file_takes_its_parts_out_of_the_spool(
    tmp_path: Path,
) -> None:
    """The gate job reads the extension's file, so the spool keeps no second copy."""
    spool = tmp_path / LEG_SPOOL / PROVED_PARTS_SPOOL_FILE
    document = {"units": {"packages/a": _unit("a.py", [1])}, "facts": {}}

    def _leave() -> None:
        _handle_workshop_parts_query(
            tmp_path,
            "workshop.parts:leave-leg-cbor-doc",
            {"file": "coverage.cbor", "document": document},
        )

    _leave()  # No spool at all: nothing to take out.
    assert not spool.exists()
    for namespace in ("coverage", "sizes"):
        spool_leg_unit_parts_cbor(
            tmp_path, namespace, {"packages/a": _unit("a.py", [1])}, facts={"f": {}}
        )
    _leave()
    held, why = read_leg_cbor(spool.parent, spool.name)
    assert why == ""
    assert held is not None
    assert list(held["namespaces"]) == ["sizes"]
    _leave()  # The namespace is gone already.
    assert spool.exists()

    spool.unlink()
    spool_leg_unit_parts_cbor(tmp_path, "coverage", {"packages/a": _unit("a.py", [1])})
    _leave()
    assert not spool.exists()
    spool.write_bytes(cbor.encode(["no", "map"]))
    _leave()
    assert spool.exists()
