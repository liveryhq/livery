"""Golden vector tests driven by `packages/toolroom/spec/vectors/*.json`."""

from __future__ import annotations

import base64
import importlib
import itertools
import json
import pkgutil
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

import livery.toolroom as toolroom_pkg
from livery.strongroom import Digest, cbor, digest_of
from livery.toolroom import (
    HOSTS,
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
    ToolroomError,
    ToolSpec,
    Verb,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    inspect_elf,
    mode_of,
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
from livery.toolroom._signing import SSHSIG_KEYS_NAMESPACE, SSHSIG_POINTER_NAMESPACE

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
        raw = cbor.encode(deployment.to_cbor())
        assert raw.hex() == expected["cbor_hex"]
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
    assert raised.value.code == case["code"]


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
    assert raised.value.code == case["code"]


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
    assert raised.value.code == case["code"]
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
    assert raised.value.code == case["code"]


@pytest.mark.parametrize("case", _params("env.json", "emit_cases"))
def test_env_emission_vector(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env.for_project(tmp_path)
    monkeypatch.setattr(
        Env, "bin_dir", property(lambda self: PurePosixPath(case["bin_dir"]))
    )
    if case["receipts"]:
        receipts = [
            ToolReceipt(
                tool=item["tool"],
                version=item["version"],
                host=item["host"],
                kind=item["kind"],
                mode=item["mode"],
                paths=tuple(item["paths"]),
                env=dict(item["env"]),
            )
            for item in case["receipts"]
        ]
        env.write_receipts(receipts, host=case["receipts"][0]["host"])
    assert env.emit("posix") == case["posix"]
    assert env.emit("windows") == case["windows"]


@pytest.mark.parametrize("case", _params("env.json", "state_cases"))
def test_env_state_cbor_vector(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env.for_project(tmp_path)
    monkeypatch.setattr(
        Env, "bin_dir", property(lambda self: PurePosixPath(case["bin_dir"]))
    )
    receipts = [
        ToolReceipt(
            tool=item["tool"],
            version=item["version"],
            host=item["host"],
            kind=item["kind"],
            mode=item["mode"],
            digest=item.get("digest", ""),
            tree=item.get("tree", ""),
            tool_dir=item.get("tool_dir", ""),
            paths=tuple(item.get("paths", ())),
            entry_points=tuple(item.get("entry_points", ())),
            env=dict(item.get("env", {})),
        )
        for item in case["receipts"]
    ]
    env.write_receipts(
        receipts,
        host=case["host"],
        links=case.get("links", ()),
        lock_sha=bytes.fromhex(case["lock_sha_hex"]),
        lock_path=case.get("lock_path", ""),
        config_path=case.get("config_path", ""),
    )
    raw = env.state_path.read_bytes()
    assert raw.hex() == case["cbor_hex"]
    decoded = cbor.decode(raw)
    assert isinstance(decoded, dict)
    assert decoded["schema"] == case["expected_schema"]
    assert isinstance(decoded["fp"], bytes)
    assert len(decoded["fp"]) == 32
    assert decoded["fp"].hex() == case["expected_fp_hex"]
    assert isinstance(decoded["lock_sha"], bytes)
    assert len(decoded["lock_sha"]) == 32
    assert decoded["lock_sha"].hex() == case["expected_lock_sha_hex"]
    for tool_name, expected_tree_hex in case["expected_trees_hex"].items():
        tree_raw = decoded["receipts"][tool_name]["tree"]
        assert isinstance(tree_raw, bytes)
        assert len(tree_raw) == 32
        assert tree_raw.hex() == expected_tree_hex
    roundtripped = env.receipts()
    assert sorted(roundtripped) == sorted(item["tool"] for item in case["receipts"])


@pytest.mark.parametrize("case", _params("env.json", "isolated_emit_cases"))
def test_env_isolated_emit_vector(
    case: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = Env.for_project(tmp_path)
    monkeypatch.setattr(
        Env, "bin_dir", property(lambda self: PurePosixPath(case["bin_dir"]))
    )
    receipts = [
        ToolReceipt(
            tool=item["tool"],
            version=item["version"],
            host=item["host"],
            kind=item["kind"],
            mode=item["mode"],
            paths=tuple(item["paths"]),
            env=dict(item["env"]),
        )
        for item in case["receipts"]
    ]
    env.write_receipts(receipts, host=case["host"])
    assert (
        env.emit(case["shell"], isolated=True, environ=case["environ"])
        == case["expected"]
    )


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
    pointer_raw = bytes.fromhex(case["pointer_cbor_hex"])
    pointer_env = cbor.decode(pointer_raw)
    assert cbor.encode(pointer_env) == pointer_raw
    assert isinstance(pointer_env, list) and len(pointer_env) == 2
    pointer_payload = cbor.decode(pointer_env[0])
    assert isinstance(pointer_payload, dict)
    assert pointer_payload["role"] == "pointer"
    assert pointer_payload["schema"] == 1
    keys_doc = (
        bytes.fromhex(case["keys_cbor_hex"])
        if case["keys_cbor_hex"] is not None
        else None
    )
    if keys_doc is not None:
        keys_env = cbor.decode(keys_doc)
        assert cbor.encode(keys_env) == keys_doc
        assert isinstance(keys_env, list) and len(keys_env) == 2
        keys_payload = cbor.decode(keys_env[0])
        assert isinstance(keys_payload, dict)
        assert keys_payload["role"] == "keys"
        assert keys_payload["schema"] == 1
        if (
            isinstance(case["root_key"], str)
            and case["root_key"].startswith("ed25519:")
            and keys_env[1][0]["alg"] == "ed25519"
        ):
            root_pub = base64.b64decode(case["root_key"].split(":", 1)[1])
            k_sig = keys_env[1][0]["sig"]
            assert ed25519_verify(
                root_pub,
                SSHSIG_KEYS_NAMESPACE.encode("utf-8") + b"\x00" + keys_env[0],
                k_sig,
            )
            assert not ed25519_verify(
                root_pub,
                SSHSIG_POINTER_NAMESPACE.encode("utf-8") + b"\x00" + keys_env[0],
                k_sig,
            )
            ptr_pub = base64.b64decode(keys_payload["keys"][0]["key"].split(":", 1)[1])
            p_sig = pointer_env[1][0]["sig"]
            assert ed25519_verify(
                ptr_pub,
                SSHSIG_POINTER_NAMESPACE.encode("utf-8") + b"\x00" + pointer_env[0],
                p_sig,
            )
            assert not ed25519_verify(
                ptr_pub,
                SSHSIG_KEYS_NAMESPACE.encode("utf-8") + b"\x00" + pointer_env[0],
                p_sig,
            )
    kid = verify_pointer(
        pointer_raw,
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
    opt = Option(
        "flag",
        type_name=case["type"],
        optional_value=bool(case["optional_value"]),
    )
    assert opt.type_name == case["expected_type"]
    assert opt.optional_value is case["expected_optional_value"]


@pytest.mark.parametrize("case", _params("stubs.json", "ir_refusals"))
def test_stub_ir_refusal_vector(case: dict[str, Any], tmp_path: Path) -> None:
    assert case["code"] in RecordError.CODES
    with pytest.raises(ValueError):
        if case["kind"] == "type":
            Option("flag", type_name=case["type"])
        else:
            Option(case["name"])
    if case["kind"] == "type":
        record_path = tmp_path / "demo.jsonl"
        lines = [
            {"name": "demo", "kind": "pypi"},
            {
                "version": "1.0.0",
                "date": "2026-01-01",
                "read": {"platforms": ["Linux"], "extractor": 1, "help": "Demo."},
            },
            {"verb": "run", "help": "Run.", "positional": "any"},
            {
                "verb": "run",
                "option": "flag",
                "flags": ["--flag"],
                "type": case["type"],
            },
        ]
        record_path.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n",
            encoding="utf-8",
        )
        with pytest.raises(RecordError) as rec_raised:
            Record.load(record_path)
        assert rec_raised.value.code == case["code"]


@pytest.mark.parametrize("case", _params("stubs.json", "config_cases"))
def test_stub_config_vector(case: dict[str, Any]) -> None:
    assert parse_stub_targets(case["table"]) == case["expected"]


@pytest.mark.parametrize("case", _params("stubs.json", "config_refusals"))
def test_stub_config_refusal_vector(case: dict[str, Any]) -> None:
    with pytest.raises(TableError) as raised:
        parse_stub_targets(case["table"])
    assert raised.value.code == case["code"]


@pytest.mark.parametrize("case", _params("stubs.json", "toml_patch_cases"))
def test_stub_toml_patch_vector(case: dict[str, Any]) -> None:
    assert (
        patch_stub_targets_toml(case["input"], add=case["add"], remove=case["remove"])
        == case["expected"]
    )


@pytest.mark.parametrize("case", _params("stubs.json", "receipt_cases"))
def test_stub_receipt_vector(case: dict[str, Any]) -> None:
    doc = case["document"]
    assert doc["digest"].startswith("sha256:")
    assert "python" in doc["targets"]
    assert isinstance(doc["targets"]["python"]["files"], list)
    assert isinstance(doc["targets"]["python"]["dir"], str)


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
    assert raised.value.code == case["code"]


def _all_toolroom_error_subclasses() -> list[type[ToolroomError]]:
    for module_info in pkgutil.iter_modules(toolroom_pkg.__path__):
        importlib.import_module(f"livery.toolroom.{module_info.name}")
    seen: list[type[ToolroomError]] = []

    def walk(cls: type[ToolroomError]) -> None:
        for sub in cls.__subclasses__():
            if sub not in seen:
                seen.append(sub)
                walk(sub)

    walk(ToolroomError)
    return sorted(seen, key=lambda cls: cls.__name__)


def test_errors_md_documents_all_codes() -> None:
    errors_md = VECTORS.parent / "errors.md"
    assert errors_md.is_file(), f"missing {errors_md}"
    text = errors_md.read_text(encoding="utf-8")
    subclasses = _all_toolroom_error_subclasses()
    assert subclasses
    missing: list[str] = []
    for cls in subclasses:
        if cls.__name__ not in text:
            missing.append(f"class {cls.__name__}")
        for code in cls.CODES:
            if code not in text:
                missing.append(f"{cls.__name__}.{code}")
    assert not missing, f"errors.md missing: {', '.join(missing)}"
