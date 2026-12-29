"""Golden vector tests driven by `packages/toolroom/spec/vectors/*.json`."""

from __future__ import annotations

import itertools
import json
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from livery.strongroom import Digest, digest_of
from livery.toolroom import (
    HOSTS,
    STUBS_SCHEMA,
    Catalogue,
    Constraint,
    Env,
    EnvError,
    Graph,
    Listed,
    Lock,
    Locked,
    LockError,
    NameCollision,
    Option,
    Record,
    RecordError,
    Requirement,
    RequirementError,
    SignatureError,
    TableError,
    ToolReceipt,
    ToolSpec,
    Verb,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    inspect_elf,
    mode_of,
    normalize_option_type,
    parse_hosts,
    parse_stub_targets,
    patch_stub_targets_toml,
    platforms_phrase,
    render_python_handles,
    render_python_stub,
    resolve,
    resolve_lock,
    spec_from,
    verify_pointer,
    version_key,
)
from livery.toolroom._record import _canonical_json as canonical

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
    parsed = Requirement.parse(case["input"])
    assert parsed.name == case["name"]
    assert parsed.optional is case["optional"]
    assert parsed.floor == case["floor"]
    assert [str(c) for c in parsed.constraints] == case["constraints"]
    assert str(parsed) == case["canonical"]
    assert str(parsed.scope) == case["scope"]
    assert list(parsed.on(HOSTS)) == case["hosts"]


@pytest.mark.parametrize("case", _params("scope.json", "spec_refusals"))
def test_spec_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(RequirementError) as raised:
        Requirement.parse(case["input"])
    assert raised.value.code == case["code"]


@pytest.mark.parametrize("case", _params("scope.json", "constraint_eval_cases"))
def test_constraint_eval_vector(case: dict[str, Any]) -> None:
    constraint = Constraint.parse(case["clause"])
    assert constraint.satisfied_by(case["version"]) is case["expected"]


@pytest.mark.parametrize("case", _params("scope.json", "hosts_cases"))
def test_hosts_parse_vector(case: dict[str, Any]) -> None:
    assert list(parse_hosts(case["table"])) == case["hosts"]


@pytest.mark.parametrize("case", _params("scope.json", "hosts_refusals"))
def test_hosts_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(TableError) as raised:
        parse_hosts(case["table"])
    assert raised.value.code == case["code"]


@pytest.mark.parametrize("case", _params("elf.json", "cases"))
def test_elf_abi_vector(case: dict[str, Any]) -> None:
    result = inspect_elf(bytes.fromhex(case["hex"]))
    expected = case["expected"]
    if expected is None:
        assert result is None
        return
    assert result is not None
    assert result.libc == expected["libc"]
    assert result.interpreter == expected["interpreter"]
    assert result.min_glibc == expected["min_glibc"]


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


def _vector_catalogue(data: dict[str, Any]) -> Catalogue:
    return Catalogue(
        {
            name: Listed(
                name=name,
                kind=entry["kind"],
                description="",
                versions=tuple(entry["versions"]),
                hosts={},
            )
            for name, entry in data.items()
        }
    )


@pytest.mark.parametrize("case", _params("lock.json", "resolution_cases"))
def test_lock_resolution_vector(case: dict[str, Any]) -> None:
    hosts = tuple(case["hosts"])
    catalogue = _vector_catalogue(case["catalogue"])
    requirements = [
        Requirement.parse(item["spec"], site=item.get("site", ""))
        for item in case["requirements"]
    ]
    keep = (
        Lock(
            hosts,
            {name: Locked(ver) for name, ver in case["keep"].items()},
        )
        if "keep" in case
        else None
    )
    resolved = resolve_lock(catalogue, requirements, hosts=hosts, keep=keep)
    assert {name: entry.version for name, entry in resolved.tools.items()} == case[
        "expected"
    ]


@pytest.mark.parametrize("case", _params("lock.json", "resolution_refusals"))
def test_lock_resolution_refusal_vector(case: dict[str, Any]) -> None:
    hosts = tuple(case["hosts"])
    catalogue = _vector_catalogue(case["catalogue"])
    requirements = [
        Requirement.parse(item["spec"], site=item.get("site", ""))
        for item in case["requirements"]
    ]
    with pytest.raises(LockError) as raised:
        resolve_lock(catalogue, requirements, hosts=hosts)
    message = str(raised.value)
    for reason in case["reasons"]:
        assert reason in message


@pytest.mark.parametrize("case", _params("env.json", "mode_cases"))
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


@pytest.mark.parametrize("case", _params("env.json", "mode_refusals"))
def test_mode_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(EnvError) as raised:
        mode_of(case["modes"], case["tool"], case["kind"])
    assert case["reason"] in str(raised.value)


@pytest.mark.parametrize("case", _params("env.json", "emit_cases"))
def test_env_emission_vector(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env.for_project(tmp_path)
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
        Env, "bin_dir", property(lambda self: PurePosixPath(case["bin_dir"]))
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
    keys_doc = (
        bytes.fromhex(case["keys_cbor_hex"])
        if case["keys_cbor_hex"] is not None
        else None
    )
    kid = verify_pointer(
        bytes.fromhex(case["pointer_cbor_hex"]),
        case["root_key"],
        keys_doc=keys_doc,
        now=now,
    )
    assert kid == case["expected_keyid"]


@pytest.mark.parametrize("case", _params("signing.json", "pointer_refusals"))
def test_pointer_signing_refusal_vector(case: dict[str, Any]) -> None:
    now = datetime.fromisoformat(case["now"].replace("Z", "+00:00"))
    keys_doc = (
        bytes.fromhex(case["keys_cbor_hex"])
        if case["keys_cbor_hex"] is not None
        else None
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(
            bytes.fromhex(case["pointer_cbor_hex"]),
            case["root_key"],
            keys_doc=keys_doc,
            now=now,
        )
    assert raised.value.code == case["code"]


@pytest.mark.parametrize("case", _params("stubs.json", "ir_cases"))
def test_stub_ir_vector(case: dict[str, Any]) -> None:
    canon, opt_val = normalize_option_type(
        case["type"], optional_value=bool(case["optional_value"])
    )
    assert canon == case["expected_type"]
    assert opt_val is case["expected_optional_value"]


@pytest.mark.parametrize("case", _params("stubs.json", "ir_refusals"))
def test_stub_ir_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(ValueError) as raised:
        if case["kind"] == "type":
            normalize_option_type(case["type"])
        else:
            Option(case["name"])
    assert case["reason"] in str(raised.value)


@pytest.mark.parametrize("case", _params("stubs.json", "config_cases"))
def test_stub_config_vector(case: dict[str, Any]) -> None:
    assert parse_stub_targets(case["table"]) == case["expected"]


@pytest.mark.parametrize("case", _params("stubs.json", "config_refusals"))
def test_stub_config_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(TableError) as raised:
        parse_stub_targets(case["table"])
    assert case["reason"] in str(raised.value)


@pytest.mark.parametrize("case", _params("stubs.json", "toml_patch_cases"))
def test_stub_toml_patch_vector(case: dict[str, Any]) -> None:
    assert (
        patch_stub_targets_toml(case["input"], add=case["add"], remove=case["remove"])
        == case["expected"]
    )


@pytest.mark.parametrize("case", _params("stubs.json", "receipt_cases"))
def test_stub_receipt_vector(case: dict[str, Any]) -> None:
    assert case["schema"] == STUBS_SCHEMA
    doc = case["document"]
    assert doc["schema"] == STUBS_SCHEMA
    assert "python" in doc["targets"]
    assert isinstance(doc["targets"]["python"]["written"], list)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(c, id=c["id"])
        for c in _load("stubs.json")["targets"]["python"]["platform_cases"]
    ],
)
def test_stub_python_platform_vector(case: dict[str, Any]) -> None:
    assert platforms_phrase(case["platforms"]) == case["expected"]


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(c, id=c["id"])
        for c in _load("stubs.json")["targets"]["python"]["cases"]
    ],
)
def test_stub_python_render_vector(case: dict[str, Any]) -> None:
    if "direct_ir" in case:
        verbs = tuple(
            Verb(
                name=v["name"],
                help=v.get("help", ""),
                options=tuple(
                    Option(
                        name=o["name"],
                        type_name=o.get("type", "str"),
                        help=o.get("help", ""),
                        since=o.get("since", ""),
                        until=o.get("until", ""),
                        not_on=tuple(o.get("not_on", ())),
                    )
                    for o in v.get("options", ())
                ),
            )
            for v in case["direct_ir"]["verbs"]
        )
        spec = ToolSpec(
            name=case["name"],
            version=case["version"],
            in_process=bool(case["in_process"]),
            verbs=verbs,
        )
    else:
        spec = spec_from(
            case["surface"],
            name=case["name"],
            version=case["version"],
            in_process=bool(case["in_process"]),
        )
    rendered = render_python_stub(spec, platform=case["platform"])
    assert rendered == case["expected"]


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(c, id=c["id"])
        for c in _load("stubs.json")["targets"]["python"]["index_cases"]
    ],
)
def test_stub_python_index_vector(case: dict[str, Any]) -> None:
    assert (
        render_python_handles(case["names"], banner=case["banner"]) == case["expected"]
    )


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(c, id=c["id"])
        for c in _load("stubs.json")["targets"]["python"]["refusals"]
    ],
)
def test_stub_python_refusal_vector(case: dict[str, Any]) -> None:
    spec = spec_from(case["surface"], name=case["name"], version=case["version"])
    with pytest.raises(NameCollision) as raised:
        render_python_stub(spec)
    assert case["reason"] in str(raised.value)
