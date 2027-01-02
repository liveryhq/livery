"""Unit tests for all 10 CBOR/WIT-serializable value records and payload validation."""

from __future__ import annotations

import dataclasses
import math
import pickle
import re
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from livery.workshop_sdk import (
    ActionRequest,
    ActionResult,
    DeployOutcome,
    DeployTarget,
    DirEntry,
    ExecRequest,
    ExecResult,
    PackageInfo,
    SdkError,
    StepInput,
    UnitResult,
    _types,
)


def test_package_info_roundtrip_defensive_copy_and_defaults() -> None:
    source_meta: dict[str, Any] = {"tags": ["core", 1, 2.5, True, None, b"raw"]}
    pkg = PackageInfo(
        path="./packages/ci/",
        name="livery-ci",
        version="0.1.5",
        extensions=("python", "ruff"),
        root_files=("pyproject.toml", "README.md"),
        metadata=source_meta,
    )
    source_meta["tags"].append("mutated")
    assert pkg.path == "packages/ci"
    assert pkg.metadata["tags"] == ["core", 1, 2.5, True, None, b"raw"]

    data = pkg.to_data()
    data["metadata"]["tags"].append("after")
    assert PackageInfo.from_data(pkg.to_data()) == pkg
    assert pickle.loads(pickle.dumps(pkg)) == pkg

    minimal = PackageInfo.from_data({"path": ".", "name": "livery", "version": ""})
    assert minimal == PackageInfo(path=".", name="livery", version="")

    with pytest.raises(dataclasses.FrozenInstanceError):
        pkg.name = "other"  # type: ignore[misc]


def test_dir_entry_roundtrip_hash_and_validation() -> None:
    entry = DirEntry(name="run.sh", kind="file", size=128, executable=True)
    assert hash(entry) == hash(
        DirEntry(name="run.sh", kind="file", size=128, executable=True)
    )
    assert DirEntry.from_data(entry.to_data()) == entry
    assert DirEntry.from_data({"name": "src", "kind": "dir"}) == DirEntry(
        name="src", kind="dir"
    )
    assert pickle.loads(pickle.dumps(entry)) == entry

    for bad_name in ("", ".", "..", "a/b", "a\\b", "a\x00b"):
        with pytest.raises(SdkError) as exc_info:
            DirEntry(name=bad_name, kind="file")
        assert exc_info.value.code == "invalid_payload"

    bad_kind: Any = "fifo"
    with pytest.raises(SdkError) as exc_info:
        DirEntry(name="pipe", kind=bad_kind)
    assert exc_info.value.code == "invalid_payload"

    with pytest.raises(SdkError) as exc_info:
        DirEntry(name="neg", kind="file", size=-1)
    assert exc_info.value.code == "invalid_payload"

    bad_size_bool: Any = True
    with pytest.raises(SdkError) as exc_info:
        DirEntry(name="boolsize", kind="file", size=bad_size_bool)
    assert exc_info.value.code == "invalid_payload"

    bad_exec_flag: Any = 1
    with pytest.raises(SdkError) as exc_info:
        DirEntry(name="intexec", kind="file", executable=bad_exec_flag)
    assert exc_info.value.code == "invalid_payload"


def test_step_input_roundtrip_and_normalization() -> None:
    step = StepInput(
        target="./packages/forge/",
        units=("pkg::u1", "pkg::u2"),
        files=("./packages/forge/src/a.py", "packages/forge/tests/../b.py"),
        config={"line_length": 88, "nested": {"strict": True}},
        fix_mode=True,
        variant={"os": "linux", "python": "3.11"},
    )
    assert step.target == "packages/forge"
    assert step.files == ("packages/forge/src/a.py", "packages/forge/b.py")
    assert StepInput.from_data(step.to_data()) == step
    assert StepInput.from_data({"target": "."}) == StepInput(target=".")
    assert pickle.loads(pickle.dumps(step)) == step


def test_unit_result_roundtrip_and_validation() -> None:
    unit = UnitResult(
        unit="packages/ci::test_ir",
        status="ok",
        duration_ms=42,
        message="",
        reads={"files": ["packages/ci/pyproject.toml"]},
        parts={"coverage": b"\xa1dlines\x81\x01"},
    )
    assert UnitResult.from_data(unit.to_data()) == unit
    assert UnitResult.from_data({"unit": "u", "status": "skipped"}) == UnitResult(
        unit="u", status="skipped"
    )
    assert pickle.loads(pickle.dumps(unit)) == unit

    bad_status: Any = "pending"
    with pytest.raises(SdkError) as exc_info:
        UnitResult(unit="u", status=bad_status)
    assert exc_info.value.code == "invalid_payload"

    bad_parts: Any = {"coverage": "not-bytes"}
    with pytest.raises(SdkError) as exc_info:
        UnitResult(unit="u", status="ok", parts=bad_parts)
    assert exc_info.value.code == "invalid_payload"

    empty_part_key: Any = {"": b"data"}
    with pytest.raises(SdkError) as exc_info:
        UnitResult(unit="u", status="ok", parts=empty_part_key)
    assert exc_info.value.code == "invalid_payload"


def test_exec_request_and_exec_result_roundtrip_and_validation() -> None:
    req = ExecRequest(
        argv=("ruff", "check", ""),
        cwd="./packages/ci/",
        env={"NO_COLOR": "1"},
        stdin=b"input",
        timeout=15,
    )
    assert req.cwd == "packages/ci"
    assert req.timeout == 15.0
    assert isinstance(req.timeout, float)
    assert ExecRequest.from_data(req.to_data()) == req
    assert ExecRequest.from_data({"argv": ["ruff"]}) == ExecRequest(argv=("ruff",))
    assert pickle.loads(pickle.dumps(req)) == req

    for bad_argv in ((), ("", "--version")):
        with pytest.raises(SdkError) as exc_info:
            ExecRequest(argv=bad_argv)
        assert exc_info.value.code == "invalid_payload"

    for bad_timeout in (0, -2.5, math.nan, math.inf, True, "5.0"):
        any_timeout: Any = bad_timeout
        with pytest.raises(SdkError) as exc_info:
            ExecRequest(argv=("ruff",), timeout=any_timeout)
        assert exc_info.value.code == "invalid_payload"

    res_ok = ExecResult(
        exit_code=0,
        stdout=b"clean\n",
        stderr=b"",
        duration_ms=12,
    )
    assert res_ok.ok is True
    assert res_ok.stdout_text == "clean\n"
    assert res_ok.stderr_text == ""
    assert hash(res_ok) == hash(ExecResult.from_data(res_ok.to_data()))
    assert ExecResult.from_data({"exit_code": 0}) == ExecResult(exit_code=0)
    assert pickle.loads(pickle.dumps(res_ok)) == res_ok

    res_bad_utf8 = ExecResult(exit_code=2, stdout=b"\xff\xfe", stderr=b"err:\xff")
    assert res_bad_utf8.ok is False
    assert "\ufffd" in res_bad_utf8.stdout_text
    assert res_bad_utf8.stderr_text == "err:\ufffd"


def test_action_and_deploy_records_roundtrip_and_validation() -> None:
    act_req = ActionRequest(
        action="lock.sync",
        package="./packages/ci",
        payload={"upgrade": False},
    )
    assert act_req.package == "packages/ci"
    assert ActionRequest.from_data(act_req.to_data()) == act_req
    assert ActionRequest.from_data({"action": "check"}) == ActionRequest(action="check")
    assert pickle.loads(pickle.dumps(act_req)) == act_req

    act_res = ActionResult(
        ok=True,
        message="updated",
        files_written={"./packages/ci/pyproject.toml": b"[project]\n"},
        data={"changed": 1},
    )
    assert act_res.files_written == {"packages/ci/pyproject.toml": b"[project]\n"}
    assert ActionResult.from_data(act_res.to_data()) == act_res
    assert ActionResult.from_data({}) == ActionResult()
    assert pickle.loads(pickle.dumps(act_res)) == act_res

    with pytest.raises(SdkError) as exc_info:
        ActionResult(files_written={".": b"root"})
    assert exc_info.value.code == "invalid_path"

    target = DeployTarget(
        name="website",
        provider="cloudflare-workers",
        path="./packages/website/dist/",
        options={"script": "livery-sh"},
    )
    assert target.path == "packages/website/dist"
    assert DeployTarget.from_data(target.to_data()) == target
    assert DeployTarget.from_data(
        {"name": "docs", "provider": "pages", "path": "site"}
    ) == DeployTarget(name="docs", provider="pages", path="site")
    assert pickle.loads(pickle.dumps(target)) == target

    outcome = DeployOutcome(
        target="website",
        url="https://livery.sh/",
        uploaded=10,
        skipped=4,
        message="deployed",
    )
    assert DeployOutcome.from_data(outcome.to_data()) == outcome
    assert DeployOutcome.from_data({"target": "docs"}) == DeployOutcome(target="docs")
    assert pickle.loads(pickle.dumps(outcome)) == outcome


def test_cbor_payload_rejects_non_serializable_values_and_bad_containers() -> None:
    non_mapping: Any = ["not", "a", "dict"]
    with pytest.raises(SdkError) as exc_info:
        PackageInfo.from_data(non_mapping)
    assert exc_info.value.code == "invalid_payload"

    int_key_mapping: Any = {1: "bad"}
    with pytest.raises(SdkError) as exc_info:
        ActionRequest(action="sync", payload=int_key_mapping)
    assert exc_info.value.code == "invalid_payload"

    with pytest.raises(SdkError) as exc_info:
        PackageInfo.from_data({"path": "."})
    assert exc_info.value.code == "invalid_payload"

    non_str_field: Any = 99
    with pytest.raises(SdkError) as exc_info:
        ActionRequest(action=non_str_field)
    assert exc_info.value.code == "invalid_payload"

    non_seq_tuple: Any = "not-a-tuple"
    with pytest.raises(SdkError) as exc_info:
        StepInput(target=".", units=non_seq_tuple)
    assert exc_info.value.code == "invalid_payload"

    for forbidden in (Path("/tmp"), lambda: None, {"a", "b"}, math.nan, math.inf):
        with pytest.raises(SdkError) as exc_info:
            ActionRequest(action="run", payload={"bad": [forbidden]})
        assert exc_info.value.code == "invalid_payload"


class _Text(str):
    """A string type a host may answer with."""


@pytest.mark.parametrize(
    "value",
    [
        None,
        1.5,
        "text",
        b"\x00",
        [],
        {},
        [1, 2, 3],
        {"a": 1, "b": None},
        {"a": {"b": [1, {"c": b"x"}]}, "d": [[], {}], "e": 2.5},
        {"text": _Text("kept")},
        MappingProxyType({"a": MappingProxyType({"b": [True]})}),
    ],
)
def test_a_copied_answer_is_equal_and_shares_no_container(value: object) -> None:
    copied = _types._clone_cbor_value(value, context="answer")
    assert copied == value

    def containers(item: object) -> set[int]:
        if isinstance(item, Mapping):
            inner = list(item.values())
        elif isinstance(item, list):
            inner = item
        else:
            return set()
        return {id(item)}.union(*(containers(held) for held in inner))

    assert containers(copied).isdisjoint(containers(value))


def test_a_copied_tuple_becomes_a_list() -> None:
    assert _types._clone_cbor_value((1, ("a", [2])), context="answer") == [
        1,
        ["a", [2]],
    ]


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ({"a": [1, {2}]}, "answer.a[1] contains non-CBOR value of type set"),
        ({"a": {"b": float("nan")}}, "answer.a.b float must be finite, got nan"),
        ({"a": [{1: "x"}]}, "answer.a[0] keys must be strings, got int"),
        ([object()], "answer[0] contains non-CBOR value of type object"),
    ],
)
def test_a_refused_answer_names_where_the_value_is(value: object, reason: str) -> None:
    with pytest.raises(SdkError, match=re.escape(reason)):
        _types._clone_cbor_value(value, context="answer")
    if isinstance(value, dict):
        with pytest.raises(SdkError, match=re.escape(reason)):
            _types._clone_cbor_mapping(value, context="answer")
