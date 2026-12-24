"""Conformance runner for `packages/strongroom/spec/v2/conformance/*.json`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom._errors import (
    NotFastForward,
    RefConflict,
    RefProtected,
    WriteOnceRefused,
)
from livery.strongroom._formats._policy import NamespaceConfig, StoragePolicy
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._refs import RefEngine
from livery.strongroom._sweep import sweep

CONFORMANCE = Path(__file__).resolve().parents[1] / "spec" / "v2" / "conformance"
ERRORS: dict[str, type[Exception]] = {
    "WriteOnceRefused": WriteOnceRefused,
    "NotFastForward": NotFastForward,
    "RefProtected": RefProtected,
    "RefConflict": RefConflict,
}


def _collect_scenarios() -> list[tuple[str, dict[str, Any]]]:
    items: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(CONFORMANCE.glob("*.json")):
        doc: dict[str, Any] = json.loads(path.read_text("utf-8"))
        for scenario in doc["scenarios"]:
            items.append((f"{path.stem}:{scenario['name']}", scenario))
    return items


@pytest.mark.parametrize(
    "name,scenario", _collect_scenarios(), ids=lambda x: x if isinstance(x, str) else ""
)
def test_v2_conformance_scenario(
    name: str, scenario: dict[str, Any], tmp_path: Path
) -> None:
    del name
    cfg = NamespaceConfig(**scenario["policy"])
    policy = StoragePolicy(pack_threshold=scenario.get("pack_threshold", 65536))
    eng = ObjectEngine.create(tmp_path / "store", policy=policy)
    refs = RefEngine(eng, {"ns": cfg})
    blobs: dict[str, bytes] = {}
    saved_base: bytes | None = None

    def _blob(label: str) -> bytes:
        if label not in blobs:
            blobs[label] = eng.put(label.encode("utf-8"))
        return blobs[label]

    for step in scenario["steps"]:
        op = step["op"]
        err_name = step.get("expect_error")
        if op == "set":
            target = _blob(step["blob"])
            if err_name:
                with pytest.raises(ERRORS[err_name]):
                    refs.set_ref("ns", step["key"], target)
            else:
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
                with pytest.raises(ERRORS[err_name]):
                    refs.set_ref("ns", step["key"], ver_d)
            else:
                refs.set_ref("ns", step["key"], ver_d)
        elif op == "set_refs":
            refs.set_refs("ns", {k: _blob(v) for k, v in step["updates"].items()})
        elif op == "delete":
            if err_name:
                with pytest.raises(ERRORS[err_name]):
                    refs.set_ref("ns", step["key"], None)
            else:
                refs.set_ref("ns", step["key"], None)
        elif op == "resolve":
            refs.resolve_ref("ns", step["key"], _blob(step["blob"]))
        elif op == "get":
            if err_name:
                with pytest.raises(ERRORS[err_name]):
                    refs.get_ref("ns", step["key"])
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
    eng.close()
