"""Golden vector tests driven by `packages/toolroom-env/spec/vectors/*.json`."""

from __future__ import annotations

import itertools
import json
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from livery.strongroom import Digest, digest_of
from livery.toolroom.env import (
    HOSTS,
    Graph,
    Lock,
    Locked,
    LockError,
    Record,
    RecordError,
    SignatureError,
    Spec,
    SpecError,
    TableError,
    Toolenv,
    ToolenvError,
    ToolReceipt,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    mode_of,
    parse_hosts,
    resolve,
    verify_pointer,
    version_key,
)
from livery.toolroom.env._record import _canonical_json as canonical

VECTORS = Path(__file__).resolve().parents[1] / "spec" / "vectors"


def _load(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((VECTORS / name).read_text(encoding="utf-8"))
    return loaded


def _params(name: str, key: str) -> list[Any]:
    return [pytest.param(case, id=case["id"]) for case in _load(name)[key]]


@pytest.mark.parametrize("case", _params("version.json", "cases"))
def test_version_key_vector(case: dict[str, Any]) -> None:
    nums, patch, date = version_key(case["version"], case["date"])
    assert [list(nums), patch, date] == case["key"]


@pytest.mark.parametrize("case", _params("version.json", "orderings"))
def test_version_ordering_vector(case: dict[str, Any]) -> None:
    keys = [version_key(ver, date) for ver, date in case["ascending"]]
    for earlier, later in itertools.pairwise(keys):
        assert earlier < later


@pytest.mark.parametrize("case", _params("scope.json", "spec_cases"))
def test_spec_parse_vector(case: dict[str, Any]) -> None:
    parsed = Spec.parse(case["input"])
    assert parsed.name == case["name"]
    assert list(parsed.options) == case["options"]
    assert parsed.optional is case["optional"]
    assert parsed.floor == case["floor"]
    assert (str(parsed.scope) if parsed.scope is not None else None) == case["scope"]
    resolved_hosts = (
        list(parsed.scope.hosts(HOSTS)) if parsed.scope is not None else list(HOSTS)
    )
    assert resolved_hosts == case["hosts"]


@pytest.mark.parametrize("case", _params("scope.json", "spec_refusals"))
def test_spec_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(SpecError) as raised:
        Spec.parse(case["input"])
    assert case["reason"] in str(raised.value)


@pytest.mark.parametrize("case", _params("scope.json", "hosts_cases"))
def test_hosts_parse_vector(case: dict[str, Any]) -> None:
    assert list(parse_hosts(case["table"])) == case["hosts"]


@pytest.mark.parametrize("case", _params("scope.json", "hosts_refusals"))
def test_hosts_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(TableError) as raised:
        parse_hosts(case["table"])
    assert case["reason"] in str(raised.value)


@pytest.mark.parametrize("case", _params("record.json", "cases"))
def test_record_deployment_vector(case: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / f"{case['lines'][0]['name']}.jsonl"
    path.write_text(
        "\n".join(json.dumps(line) for line in case["lines"]) + "\n",
        encoding="utf-8",
    )
    record = Record.load(path)
    version = case["lines"][1]["version"]
    for host, expected in case["deployments"].items():
        deployment = resolve(record, version, host)
        raw = canonical(deployment.to_json())
        assert raw.decode("utf-8") == expected["canonical"]
        assert str(deployment.digest()) == expected["digest"]


@pytest.mark.parametrize("case", _params("record.json", "refusals"))
def test_record_refusal_vector(case: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / f"{case['lines'][0]['name']}.jsonl"
    path.write_text(
        "\n".join(json.dumps(line) for line in case["lines"]) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(RecordError) as raised:
        Record.load(path)
    assert case["reason"] in str(raised.value)


@pytest.mark.parametrize("case", _params("lock.json", "canonical_cases"))
def test_lock_canonical_vector(case: dict[str, Any]) -> None:
    tools: dict[str, Locked] = {}
    for name, entry in case["tools"].items():
        graph_data = entry.get("graph")
        graph = (
            Graph(
                graph_data["format"],
                Digest.parse(graph_data["digest"]),
                graph_data["content"],
                by=graph_data.get("by", ""),
            )
            if graph_data is not None
            else None
        )
        hosts = {h: Digest.parse(d) for h, d in entry.get("hosts", {}).items()}
        tools[name] = Locked(
            entry["version"],
            hosts,
            on=tuple(entry.get("on", ())),
            allow_host=bool(entry.get("allow_host", False)),
            optional=bool(entry.get("optional", False)),
            source=entry.get("source", ""),
            graph=graph,
        )
    lock = Lock(tuple(case["hosts"]), tools)
    rendered = lock.to_toml()
    assert rendered == case["toml"]
    assert str(digest_of(rendered.encode("utf-8"))) == case["digest"]
    assert Lock.loads(rendered) == lock


@pytest.mark.parametrize("case", _params("lock.json", "parse_refusals"))
def test_lock_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(LockError) as raised:
        Lock.loads(case["toml"])
    assert case["reason"] in str(raised.value)


@pytest.mark.parametrize("case", _params("toolenv.json", "mode_cases"))
def test_mode_resolution_vector(case: dict[str, Any]) -> None:
    assert (
        mode_of(
            case["modes"],
            case["tool"],
            case["kind"],
            case["record_mode"],
            paths=tuple(case["paths"]),
        )
        == case["expected"]
    )


@pytest.mark.parametrize("case", _params("toolenv.json", "mode_refusals"))
def test_mode_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(ToolenvError) as raised:
        mode_of(case["modes"], case["tool"], case["kind"])
    assert case["reason"] in str(raised.value)


@pytest.mark.parametrize("case", _params("toolenv.json", "emit_cases"))
def test_toolenv_emission_vector(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Toolenv.for_project(tmp_path)
    if case["receipts"]:
        env.receipts_dir.mkdir(parents=True)
        for item in case["receipts"]:
            ToolReceipt(
                tool=item["tool"],
                version=item["version"],
                host=item["host"],
                kind=item["kind"],
                mode=item["mode"],
                paths=tuple(item["paths"]),
                env=dict(item["env"]),
            ).save(env.receipts_dir / f"{item['tool']}.json")
    monkeypatch.setattr(
        Toolenv, "bin_dir", property(lambda self: PurePosixPath(case["bin_dir"]))
    )
    assert env.emit("posix") == case["posix"]
    assert env.emit("windows") == case["windows"]


@pytest.mark.parametrize("case", _params("signing.json", "ed25519_vectors"))
def test_ed25519_vector(case: dict[str, Any]) -> None:
    seed = bytes.fromhex(case["seed_hex"])
    pub = bytes.fromhex(case["public_key_hex"])
    msg = bytes.fromhex(case["message_hex"])
    sig = bytes.fromhex(case["signature_hex"])
    assert ed25519_public_key(seed) == pub
    assert ed25519_sign(seed, msg) == sig
    assert ed25519_verify(pub, msg, sig) is True


@pytest.mark.parametrize("case", _params("signing.json", "pointer_cases"))
def test_pointer_signing_vector(case: dict[str, Any]) -> None:
    now = datetime.fromisoformat(case["now"].replace("Z", "+00:00"))
    kid = verify_pointer(
        case["pointer"],
        case["root_key"],
        keys_doc=case["keys_doc"],
        now=now,
    )
    assert kid == case["expected_keyid"]


@pytest.mark.parametrize("case", _params("signing.json", "pointer_refusals"))
def test_pointer_signing_refusal_vector(case: dict[str, Any]) -> None:
    now = datetime.fromisoformat(case["now"].replace("Z", "+00:00"))
    with pytest.raises(SignatureError) as raised:
        verify_pointer(
            case["pointer"],
            case["root_key"],
            keys_doc=case["keys_doc"],
            now=now,
        )
    assert case["reason"] in str(raised.value)
