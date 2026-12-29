"""Data-driven conformance runner for `spec/conformance/*.json`."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from livery.strongroom._errors import (
    NotFastForward,
    RefConflict,
    RefProtected,
    StoreError,
    WriteOnceRefused,
)
from livery.strongroom._formats._policy import NamespaceConfig, StoragePolicy
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._refs import RefEngine
from livery.strongroom._sweep import sweep

CONFORMANCE_DIR = Path(__file__).resolve().parent / "conformance"

_ERRORS: dict[str, type[StoreError]] = {
    "WriteOnceRefused": WriteOnceRefused,
    "NotFastForward": NotFastForward,
    "RefProtected": RefProtected,
    "RefConflict": RefConflict,
}


@dataclass(frozen=True)
class Scenario:
    """One named conformance scenario loaded from JSON."""

    suite: str
    name: str
    data: dict[str, Any]


def load_scenarios(directory: Path = CONFORMANCE_DIR) -> list[Scenario]:
    """Load all conformance scenarios from *directory*."""
    items: list[Scenario] = []
    for path in sorted(directory.glob("*.json")):
        doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        for scenario in doc["scenarios"]:
            items.append(
                Scenario(
                    suite=path.stem,
                    name=str(scenario["name"]),
                    data=scenario,
                )
            )
    return items


def run_scenario(scenario: Scenario, tmp_path: Path) -> None:
    """Execute one conformance *scenario* inside *tmp_path*."""
    data = scenario.data
    cfg = NamespaceConfig(**data["policy"])
    policy = StoragePolicy(pack_threshold=data.get("pack_threshold", 65536))
    eng = ObjectEngine.create(tmp_path / "store", policy=policy)
    refs = RefEngine(eng, {"ns": cfg})
    blobs: dict[str, bytes] = {}
    saved_base: bytes | None = None

    def _blob(label: str) -> bytes:
        if label not in blobs:
            blobs[label] = eng.put(label.encode("utf-8"))
        return blobs[label]

    try:
        for step in data["steps"]:
            op = step["op"]
            err_name = step.get("expect_error")
            if op == "set":
                target = _blob(step["blob"])
                if err_name:
                    exc_type = _ERRORS[err_name]
                    try:
                        refs.set_ref("ns", step["key"], target)
                    except exc_type as exc:
                        assert str(exc)
                        assert exc.code == step["expect_code"]
                        continue
                    raise AssertionError(
                        f"{scenario.suite}:{scenario.name}: expected {err_name}"
                    )
                ver = refs.set_ref("ns", step["key"], target)
                if step.get("save_base"):
                    saved_base = ver
            elif op == "set_from_base":
                refs.set_ref(
                    "ns", step["key"], _blob(step["blob"]), base_version=saved_base
                )
            elif op == "set_version":
                tree_d = _blob(step["tree_blob"])
                parents: tuple[bytes, ...] = ()
                if "parent_of" in step:
                    cur = refs.get_ref("ns", step["parent_of"])
                    assert cur is not None
                    parents = (cur,)
                ver_d = eng.put(Version(tree=tree_d, parents=parents).encode())
                if err_name:
                    exc_type = _ERRORS[err_name]
                    try:
                        refs.set_ref("ns", step["key"], ver_d)
                    except exc_type as exc:
                        assert str(exc)
                        assert exc.code == step["expect_code"]
                        continue
                    raise AssertionError(
                        f"{scenario.suite}:{scenario.name}: expected {err_name}"
                    )
                refs.set_ref("ns", step["key"], ver_d)
            elif op == "set_refs":
                refs.set_refs("ns", {k: _blob(v) for k, v in step["updates"].items()})
            elif op == "delete":
                if err_name:
                    exc_type = _ERRORS[err_name]
                    try:
                        refs.set_ref("ns", step["key"], None)
                    except exc_type as exc:
                        assert str(exc)
                        assert exc.code == step["expect_code"]
                        continue
                    raise AssertionError(
                        f"{scenario.suite}:{scenario.name}: expected {err_name}"
                    )
                refs.set_ref("ns", step["key"], None)
            elif op == "resolve":
                refs.resolve_ref("ns", step["key"], _blob(step["blob"]))
            elif op == "get":
                if err_name:
                    exc_type = _ERRORS[err_name]
                    try:
                        refs.get_ref("ns", step["key"])
                    except exc_type as exc:
                        assert str(exc)
                        assert exc.code == step["expect_code"]
                        continue
                    raise AssertionError(
                        f"{scenario.suite}:{scenario.name}: expected {err_name}"
                    )
                elif step.get("expect_none"):
                    assert refs.get_ref("ns", step["key"]) is None
                else:
                    assert refs.get_ref("ns", step["key"]) == _blob(step["expect_blob"])
            elif op == "sweep":
                result = sweep(eng, refs, grace_ns=-(10**12))
                assert result.deleted_loose >= step["expect_deleted_loose_min"]
            elif op == "expect_pruned_cuts_min":
                cuts = list((tmp_path / "store" / "index" / "pruned").glob("*.cbor"))
                assert len(cuts) >= step["count"]
            else:
                raise AssertionError(f"unknown conformance op {op!r}")
    finally:
        eng.close()
