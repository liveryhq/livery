"""The catalogue and the lock: the refusals first, then resolution and the round trip."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import Digest, Entry
from livery.toolroom import (
    Artifact,
    Catalogue,
    CatalogueError,
    Deployment,
    Graph,
    Layout,
    Lock,
    Locked,
    LockError,
    Record,
    RecordDelta,
    RecordError,
    Requirement,
    Surface,
    resolve,
    resolve_lock,
    version_key,
)

SHA = "d8b96221828ad6f97ac7ac0ab7e95872341af763001e8803e8267652c2652620"
THREE = ("linux-x64", "macos-arm64", "windows-x64")


def _surface() -> Surface:
    return Surface(
        ("Linux",),
        1,
        "A tool.",
        {
            "": {
                "help": "A tool.",
                "wraps": False,
                "positional": "any",
                "lead": "",
                "options": {},
            }
        },
    )


def _archive(name: str, *versions: tuple[str, tuple[str, ...]]) -> Record:
    """An archive tool whose versions each have the hosts named."""
    return Record(
        name,
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=(name,), paths=(".",)),
        deltas=tuple(
            RecordDelta(
                n,
                version,
                f"2026-01-{n:02d}",
                {
                    host: Artifact(f"https://x/{name}/{version}/{host}.zip", SHA)
                    for host in hosts
                },
            )
            for n, (version, hosts) in enumerate(versions, start=1)
        ),
    )


def _delegated(name: str, *versions: str) -> Record:
    """A pypi tool whose versions were read, never downloaded."""
    return Record(
        name,
        kind="pypi",
        deltas=tuple(
            RecordDelta(
                n, version, "", surface=_surface() if n == 1 else Surface(("Linux",), 1)
            )
            for n, version in enumerate(versions, start=1)
        ),
    )


def _records(tmp_path: Path, *records: Record) -> Path:
    root = tmp_path / "records"
    for record in records:
        record.save(root)
    return root


# --- the refusals ---------------------------------------------------------------


def test_a_requirement_is_a_name_or_a_name_with_a_floor():
    from livery.toolroom import Constraint, RequirementError

    assert Requirement.parse("ruff") == Requirement("ruff")
    assert Requirement.parse("ruff >= 0.16", site="here") == Requirement(
        "ruff", constraints=(Constraint(">=", "0.16"),), site="here"
    )
    assert str(Requirement.parse("git-cliff>=2.0")) == "git-cliff>=2.0"
    assert str(Requirement.parse("ruff==1")) == "ruff==1"
    assert str(Requirement.parse("ruff<2")) == "ruff<2"
    with pytest.raises(RequirementError) as caught_compat:
        Requirement.parse("ruff~=1", site="here")
    assert caught_compat.value.code == "unsupported_operator"
    with pytest.raises(RequirementError) as caught_caret:
        Requirement.parse("ruff^2")
    assert caught_caret.value.code == "unsupported_operator"


def test_a_scope_names_platforms_or_host_keys_and_refuses_anything_else():
    from livery.toolroom import Constraint, RequirementError, Scope

    # The refusals first: an empty scope, and a token that is neither.
    with pytest.raises(RequirementError) as caught_empty:
        Requirement.parse("tea@", site="here")
    assert caught_empty.value.code == "empty_scope"
    with pytest.raises(RequirementError) as caught_typo:
        Requirement.parse("tea@windwos")
    assert caught_typo.value.code == "unknown_scope_token"
    assert "windwos" in str(caught_typo.value)
    with pytest.raises(RequirementError) as caught_plan9:
        Requirement.parse("tea>=1@linux,plan9")
    assert caught_plan9.value.code == "unknown_scope_token"
    assert "plan9" in str(caught_plan9.value)
    scoped = Requirement.parse("tea >= 1.1 @ windows, macos-arm64", site="s")
    assert scoped == Requirement(
        "tea",
        constraints=(Constraint(">=", "1.1"),),
        scope=Scope(("windows", "macos-arm64")),
        site="s",
    )
    assert str(scoped) == "tea>=1.1@windows,macos-arm64"
    assert str(Requirement.parse("tea@linux")) == "tea@linux"
    # A platform means every locked host of it; a key means itself;
    # no scope means every locked host, in the lock's order.
    assert scoped.on(THREE) == ("macos-arm64", "windows-x64")
    assert Requirement.parse("tea@windows").on(("linux-x64", "macos-arm64")) == ()
    assert Requirement.parse("tea").on(THREE) == THREE


def test_an_optional_tool_absent_is_named_and_never_refused(tmp_path):
    # Not catalogued at all, an artifact missing on a host, a floor above
    # every version: an optional tool is left out where it cannot be
    # served, and the lock says so, never refuses.
    tea = _archive("tea", ("1.0.0", ("linux-x64", "macos-arm64")))
    catalogue = Catalogue.of_records(_records(tmp_path, tea))
    lock = resolve_lock(
        catalogue,
        [
            Requirement.parse("tea?", site="plugin acme"),
            Requirement.parse("ghost?", site="plugin acme"),
            Requirement.parse("tea?>=9", site="plugin late"),
        ],
        hosts=THREE,
    )
    assert lock.tools == {}
    assert any(
        note.startswith("ghost: optional and not catalogued") for note in lock.notes
    )
    assert any(note.startswith("tea: optional, and no version") for note in lock.notes)
    lock = resolve_lock(
        catalogue, [Requirement.parse("tea?", site="plugin acme")], hosts=THREE
    )
    entry = lock.tools["tea"]
    assert entry.optional and entry.on == ("linux-x64", "macos-arm64")
    assert lock.notes == (
        "tea: optional, 1.0.0 has no artifact for windows-x64; left out there",
    )
    # Written and read back, the entry keeps the word.
    path = tmp_path / "toolroom.lock"
    lock.save(path)
    assert tomllib.loads(path.read_text())["tools"]["tea"]["optional"] is True
    assert Lock.load(path).tools["tea"].optional
    # A required site wins: the tool is required on its hosts, and the
    # optional site's hosts join only where the version resolves.
    lock = resolve_lock(
        catalogue,
        [
            Requirement.parse("tea@linux", site="kind cpp"),
            Requirement.parse("tea?", site="plugin acme"),
        ],
        hosts=THREE,
    )
    assert not lock.tools["tea"].optional
    assert lock.tools["tea"].on == ("linux-x64", "macos-arm64")
    with pytest.raises(LockError, match="no version has host windows-x64"):
        resolve_lock(catalogue, [Requirement("tea")], hosts=THREE)


def test_an_exclusion_scope_removes_its_hosts(tmp_path):
    tea = _archive("tea", ("1.0.0", THREE))
    catalogue = Catalogue.of_records(_records(tmp_path, tea))
    lock = resolve_lock(
        catalogue, [Requirement.parse("tea@!windows", site="s")], hosts=THREE
    )
    assert lock.tools["tea"].on == ("linux-x64", "macos-arm64")
    lock = resolve_lock(
        catalogue,
        [Requirement.parse("tea@linux,macos,!macos-arm64", site="s")],
        hosts=THREE,
    )
    assert lock.tools["tea"].on == ("linux-x64",)


def test_a_scoped_tool_is_locked_on_its_hosts_alone(tmp_path):
    tea = _archive("tea", ("1.0.0", THREE), ("1.1.0", ("linux-x64", "macos-arm64")))
    catalogue = Catalogue.of_records(
        _records(tmp_path, tea, _delegated("ruff", "0.16.4"))
    )
    lock = resolve_lock(
        catalogue,
        [Requirement.parse("tea@linux,macos", site="kind cpp"), Requirement("ruff")],
        hosts=THREE,
    )
    # Windows is not asked for, so 1.1.0 resolves and the entry names
    # the hosts it is locked on, digests for those alone.
    assert lock.tools["tea"].version == "1.1.0"
    assert lock.tools["tea"].on == ("linux-x64", "macos-arm64")
    assert set(lock.tools["tea"].hosts) == {"linux-x64", "macos-arm64"}
    assert lock.tools["tea"].applies("linux-x64")
    assert not lock.tools["tea"].applies("windows-x64")
    assert lock.tools["ruff"].on == ()
    assert lock.on_host("windows-x64") == ("ruff",)
    assert lock.on_host("linux-x64") == ("ruff", "tea")
    # Scopes union across sites: a second site asking for Windows
    # widens the entry to every locked host, which 1.1.0 lacks.
    widened = resolve_lock(
        catalogue,
        [
            Requirement.parse("tea@linux,macos", site="kind cpp"),
            Requirement.parse("tea@windows-x64", site="workshop.toml"),
        ],
        hosts=THREE,
    )
    assert widened.tools["tea"].version == "1.0.0"
    assert widened.tools["tea"].on == ()
    # A scope reaching no locked host locks nothing for the tool.
    absent = resolve_lock(
        catalogue,
        [Requirement.parse("tea@windows"), Requirement("ruff")],
        hosts=("linux-x64", "macos-arm64"),
    )
    assert "tea" not in absent.tools
    # A kept entry stands on the scoped hosts alone.
    kept = resolve_lock(
        catalogue,
        [Requirement.parse("tea@linux,macos")],
        hosts=THREE,
        keep=lock,
    )
    assert kept.tools["tea"] == lock.tools["tea"]


def test_a_scoped_entry_round_trips_and_a_scope_outside_the_lock_is_refused(
    tmp_path,
):
    lock = Lock(
        THREE,
        {
            "tea": Locked(
                "1.1.0",
                {"linux-x64": Digest.parse(f"sha256:{SHA}")},
                on=("linux-x64",),
            ),
            "ruff": Locked("0.16.4"),
        },
    )
    path = tmp_path / "toolroom.lock"
    lock.save(path)
    assert Lock.load(path) == lock
    written = tomllib.loads(path.read_text())
    assert written["tools"]["tea"]["on"] == ["linux-x64"]
    assert "on" not in written["tools"]["ruff"]
    path.write_text(
        path.read_text().replace('on = ["linux-x64"]', 'on = ["linux-arm64"]')
    )
    with pytest.raises(LockError, match=r"tea: `on` names a host outside the lock's"):
        Lock.load(path)


def test_a_tool_the_catalogue_does_not_list_refuses_naming_the_site(tmp_path):
    catalogue = Catalogue.of_records(_records(tmp_path, _delegated("ruff", "1.0")))
    with pytest.raises(
        LockError,
        match=r"no record of black; the catalogue lists ruff; required by a/b",
    ):
        resolve_lock(catalogue, [Requirement("black", site="a/b")], hosts=THREE)
    with pytest.raises(CatalogueError) as raised:
        catalogue.listed("black")
    assert raised.value.code == "unknown_tool"
    assert "black" in str(raised.value)


def test_floors_no_version_reaches_refuse_naming_each_floor_and_its_site(tmp_path):
    catalogue = Catalogue.of_records(
        _records(tmp_path, _delegated("ruff", "0.15.0", "0.16.4"))
    )
    with pytest.raises(
        LockError,
        match=r"ruff: no version satisfies ruff>=0.16 \(packages/a\); ruff>=9.0"
        r" \(workshop.toml\); the newest version listed is 0.16.4",
    ):
        resolve_lock(
            catalogue,
            [
                Requirement.parse("ruff>=0.16", site="packages/a"),
                Requirement.parse("ruff>=9.0", site="workshop.toml"),
            ],
            hosts=THREE,
        )


def test_a_host_no_eligible_version_has_refuses_naming_the_first_that_has_it(
    tmp_path,
):
    lost = _archive(
        "tea",
        ("1.0.0", THREE),
        ("1.1.0", ("linux-x64", "macos-arm64")),  # Windows lost from 1.1.0 on
        ("1.2.0", ("linux-x64", "macos-arm64")),
    )
    catalogue = Catalogue.of_records(_records(tmp_path, lost))
    with pytest.raises(
        LockError,
        match=r"tea: no version satisfying tea>=1.1 has host windows-x64; the first"
        r" version that has it is 1.0.0",
    ):
        resolve_lock(catalogue, [Requirement.parse("tea>=1.1", site="s")], hosts=THREE)
    # A host no version has at all is named as such...
    with pytest.raises(LockError, match=r"tea: no version has host linux-arm64"):
        resolve_lock(catalogue, [Requirement("tea")], hosts=("linux-arm64",))
    # ...and a host outside the six is refused before anything resolves.
    with pytest.raises(LockError, match=r"host 'plan9' is not one of"):
        resolve_lock(catalogue, [Requirement("tea")], hosts=("plan9",))
    # Without the floor the lock steps back to the last version every host has.
    assert (
        resolve_lock(catalogue, [Requirement("tea")], hosts=THREE).tools["tea"].version
        == "1.0.0"
    )


def test_a_lock_file_off_the_shape_is_refused_naming_the_file(tmp_path):
    path = tmp_path / "toolroom.lock"
    path.write_text("[not toml")
    with pytest.raises(LockError, match=r"toolroom\.lock: not a lock \("):
        Lock.load(path)
    path.write_text("schema = 9\n")
    with pytest.raises(LockError, match=r"not a lock of schema 1"):
        Lock.load(path)
    path.write_text('schema = 1\nhosts = ["plan9"]\n[tools]\n')
    with pytest.raises(LockError, match=r"hosts outside linux-arm64"):
        Lock.load(path)
    path.write_text("schema = 1\nhosts = []\n[tools.ruff]\nversion = 1\n")
    with pytest.raises(LockError, match=r"the entry for ruff is not one"):
        Lock.load(path)
    path.write_text(
        'schema = 1\nhosts = []\n[tools.ruff]\nversion = "1"\n'
        '[tools.ruff.hosts]\nlinux-x64 = "x"\n'
    )
    with pytest.raises(LockError, match=r"toolroom\.lock: ruff:"):
        Lock.load(path)


def test_an_index_that_is_not_one_is_refused_naming_the_source(tmp_path):
    from livery.strongroom import cbor as _cbor
    from livery.toolroom import Home, encode_envelope

    home = Home(tmp_path / "home")
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(tmp_path / "nowhere"), home=home)
    assert raised.value.code == "pointer_unreachable"
    index = tmp_path / "index"
    index.mkdir()
    (index / "pointer.cbor").write_bytes(
        encode_envelope(
            {
                "schema": 1,
                "role": "pointer",
                "algorithm": "sha256",
                "tools": {"ruff": "x"},
            }
        )
    )
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home)
    assert raised.value.code == "invalid_pointer"
    (index / "pointer.cbor").write_bytes(
        _cbor.encode([_cbor.encode({"schema": 99, "role": "pointer", "tools": {}}), []])
    )
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home)
    assert raised.value.code == "invalid_pointer"


# --- resolution -------------------------------------------------------------------


def test_the_lock_takes_the_newest_version_that_satisfies_and_resolves_everywhere(
    tmp_path,
):
    tea = _archive(
        "tea",
        ("0.9.0", THREE),
        ("1.0.0", THREE),
        ("1.1.0", ("linux-x64", "macos-arm64")),  # Windows lost at 1.1.0
    )
    catalogue = Catalogue.of_records(
        _records(tmp_path, tea, _delegated("ruff", "0.15.0", "0.16.4"))
    )
    lock = resolve_lock(
        catalogue,
        [
            Requirement.parse("ruff>=0.15", site="kind python"),
            Requirement("tea", site="workshop.toml"),
        ],
        hosts=THREE,
    )
    assert lock.hosts == THREE
    assert lock.tools["ruff"] == Locked("0.16.4")  # delegated: no host digests
    assert lock.tools["tea"].version == "1.0.0"  # the newest on every locked host
    assert set(lock.tools["tea"].hosts) == set(THREE)
    assert (
        lock.tools["tea"].hosts["linux-x64"]
        == resolve(tea, "1.0.0", "linux-x64").digest()
    )
    # Locking for two hosts lets 1.1.0 through.
    two = resolve_lock(
        catalogue, [Requirement("tea")], hosts=("linux-x64", "macos-arm64")
    )
    assert two.tools["tea"].version == "1.1.0"


def test_a_kept_entry_stands_until_upgraded_and_leaves_when_nothing_requires_it(
    tmp_path,
):
    catalogue = Catalogue.of_records(
        _records(
            tmp_path,
            _delegated("ruff", "0.15.0", "0.16.0", "0.16.4"),
            _delegated("ty", "0.0.7"),
        )
    )
    held = Lock(THREE, {"ruff": Locked("0.16.0"), "ty": Locked("0.0.7")})
    kept = resolve_lock(
        catalogue, [Requirement.parse("ruff>=0.15")], hosts=THREE, keep=held
    )
    assert kept.tools["ruff"].version == "0.16.0"  # stands
    assert "ty" not in kept.tools  # nothing requires it any more
    moved = resolve_lock(
        catalogue,
        [Requirement.parse("ruff>=0.15")],
        hosts=THREE,
        keep=held,
        upgrade=("ruff",),
    )
    assert moved.tools["ruff"].version == "0.16.4"
    # A kept version below a new floor moves without being asked.
    raised = resolve_lock(
        catalogue, [Requirement.parse("ruff>=0.16.4")], hosts=THREE, keep=held
    )
    assert raised.tools["ruff"].version == "0.16.4"


def test_a_graph_off_its_shape_is_refused_naming_the_tool(tmp_path):
    from livery.strongroom import digest_of

    with pytest.raises(LockError, match="the graph is not a table"):
        Graph.from_table("no", where="toolroom.lock: mypy")
    with pytest.raises(LockError, match="graph format"):
        Graph.from_table({}, where="toolroom.lock: mypy")
    with pytest.raises(LockError, match="not a full lowercase sha256 digest"):
        Graph.from_table(
            {"format": "pylock", "digest": "sha256:xyz", "content": ""}, where="w"
        )
    with pytest.raises(LockError, match="graph content digest is"):
        Graph.from_table(
            {
                "format": "pylock",
                "digest": str(digest_of(b"expected")),
                "content": "tampered",
            },
            where="toolroom.lock: mypy",
        )
    # And through the file, where the tool is named.
    path = tmp_path / "toolroom.lock"
    path.write_text(
        'schema = 1\nhosts = ["linux-x64"]\n\n'
        '[tools.mypy]\nversion = "2.3.1"\n\n'
        "[tools.mypy.graph]\n"
        'format = "pylock"\n'
        f'digest = "{digest_of(b"original")}"\n'
        'content = "tampered"\n'
    )
    with pytest.raises(LockError, match=r"mypy: graph content digest is"):
        Lock.load(path)


def test_the_lock_round_trips_through_its_file(tmp_path):
    from livery.strongroom import digest_of
    from livery.toolroom import Home

    pylock_text = 'lock-version = "1.0"\n[[packages]]\nname = "mypy"\n'
    graph = Graph(
        "pylock",
        digest_of(pylock_text.encode("utf-8")),
        pylock_text,
        by="uv 0.13.0",
    )
    lock = Lock(
        THREE,
        {
            "tea": Locked(
                "1.0.0", {host: Digest.parse(f"sha256:{SHA}") for host in THREE}
            ),
            "ruff": Locked("0.16.4"),
            "mypy": Locked("2.3.1", graph=graph),
        },
    )
    path = tmp_path / "toolroom.lock"
    lock.save(path)
    assert Lock.load(path) == lock
    written = tomllib.loads(path.read_text())
    assert list(written) == ["schema", "hosts", "tools"]
    assert list(written["tools"]) == ["mypy", "ruff", "tea"]  # name order
    assert written["tools"]["ruff"] == {"version": "0.16.4"}
    assert written["tools"]["mypy"]["graph"] == {
        "format": "pylock",
        "digest": str(graph.digest),
        "by": "uv 0.13.0",
        "content": pylock_text,
    }
    # Materialising the embedded graph writes a PEP 751 filename under Home.graphs.
    home = Home(tmp_path / "home")
    materialised = home.materialize_graph(graph)
    assert materialised.parent == home.graphs
    assert materialised.name == f"pylock.{graph.digest.encoded}.toml"
    assert materialised.read_text(encoding="utf-8") == pylock_text
    # Special content (triple quotes / CRLF) still round-trips losslessly.
    tricky = "line1'''\r\nline2'"
    tricky_graph = Graph("npm-lock", digest_of(tricky.encode("utf-8")), tricky)
    tricky_lock = Lock(THREE, {"pkg": Locked("1.0.0", graph=tricky_graph)})
    tricky_lock.save(path)
    assert Lock.load(path) == tricky_lock
    npm_path = home.materialize_graph(tricky_graph)
    assert npm_path.name == f"npm-{tricky_graph.digest.encoded}.json"


# --- the catalogue from the index ----------------------------------------------


def _core_blob(store: Any, record: Record) -> Digest:
    """Materialise *record*'s core blob (tool axis + versions + deployments)."""
    from livery.strongroom import cbor as _cbor

    canonical = _cbor.encode

    versions: list[dict[str, Any]] = []
    for delta in record.deltas:
        item: dict[str, Any] = {"version": delta.version, "date": delta.date}
        if delta.published_at:
            item["published-at"] = delta.published_at
        if delta.yanked:
            item["yanked"] = delta.yanked
        if delta.provenance:
            item["provenance"] = dict(delta.provenance)
        if delta.hosts:
            item["hosts"] = {
                host: resolve(record, delta.version, host).to_json()
                for host in delta.hosts
            }
        versions.append(item)
    digest: Digest = store.put(
        canonical({"tool": record.to_json(), "versions": versions})
    )
    return digest


def test_the_catalogue_reads_the_same_deployments_from_the_records_and_the_index(
    tmp_path,
):
    """The authoring site's lock names what a consumer fetches from the index.

    The deployment digests agree by construction.
    """
    from livery.strongroom import Store
    from livery.toolroom import Home

    tea = _archive("tea", ("1.0.0", THREE), ("1.1.0", ("linux-x64",)))
    root = _records(tmp_path, tea, _delegated("ruff", "0.16.4"))
    from_records = Catalogue.of_records(root)

    # An index laid out as the build lays it out: one core blob per tool.
    from livery.toolroom import encode_envelope, encode_pointer_payload

    index = tmp_path / "index"
    store = Store.create(index)
    pointer: dict[str, dict[str, object]] = {}
    for record in (tea, _delegated("ruff", "0.16.4")):
        pointer[record.name] = {
            "core": str(_core_blob(store, record)),
            "record": b"\x01" * 32,
        }
    (index / "pointer.cbor").write_bytes(
        encode_envelope(encode_pointer_payload(tools=pointer, version=1))
    )

    from_index = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    assert set(from_index.tools) == {"ruff", "tea"}
    assert from_index.tools["tea"].versions == ("1.0.0", "1.1.0")
    assert from_index.tools["tea"].hosts == from_records.tools["tea"].hosts
    assert from_index.tools["ruff"].kind == "pypi" and from_index.tools[
        "ruff"
    ].hosts == {"0.16.4": {}}
    fetched = from_index.deployment("tea", "1.0.0", "windows-x64")
    assert fetched == from_records.deployment("tea", "1.0.0", "windows-x64")
    assert fetched == from_index.deployment("tea", "1.0.0", "windows-x64")  # held
    with pytest.raises(
        CatalogueError,
        match=r"tea 1\.1\.0: no host macos-arm64; the version has linux-x64",
    ):
        from_index.deployment("tea", "1.1.0", "macos-arm64")
    # ...and the lock resolves the same from either.
    wants = [Requirement("tea"), Requirement("ruff")]
    assert resolve_lock(from_index, wants, hosts=THREE) == resolve_lock(
        from_records, wants, hosts=THREE
    )


def test_a_deployment_round_trips_through_json_and_names_itself():
    deployment = Deployment(
        "https://x",
        SHA,
        "r",
        "",
        "",
        ("bin/t",),
        ("bin",),
        {"A": "b"},
        {"n": "t"},
        ("*.md",),
    )
    back = Deployment.from_json(deployment.to_json(), where="d")
    assert back == deployment and back.digest() == deployment.digest()
    with pytest.raises(RecordError, match=r"d: no exclude"):
        Deployment.from_json(
            {k: v for k, v in deployment.to_json().items() if k != "exclude"}, where="d"
        )


def test_versions_order_by_number_then_patchlevel_then_date():
    assert sorted(["9.9p2", "10.0p1", "9.9p1"], key=version_key) == [
        "9.9p1",
        "9.9p2",
        "10.0p1",
    ]
    assert version_key("2.55.0.windows.2", "") < version_key("2.55.0", "2026-01-01")


# --- an index off its shape -----------------------------------------------------


def _index_store(tmp_path: Path) -> Any:
    from livery.strongroom import Store

    return Store.create(tmp_path / "index")


def _blob(store: Any, name: str, value: Any) -> Any:
    from livery.strongroom import Entry, cbor

    data = cbor.encode(value)
    return Entry(name, "blob", store.put(data), len(data))


def _tree_entry(store: Any, name: str, entries: list[Any]) -> Any:
    from livery.strongroom import Entry, Tree

    data = Tree.of(entries).encode()
    return Entry(name, "tree", store.put(data), len(data))


def _pointer(index: Path, tools: dict[str, Any]) -> None:
    from livery.toolroom import encode_envelope, encode_pointer_payload

    normalized: dict[str, dict[str, Any]] = {}
    for name, entry in tools.items():
        if isinstance(entry, dict):
            row = dict(entry)
            rec = row.get("record")
            if isinstance(rec, str) and not rec.startswith("sha256:"):
                row["record"] = b"\x02" * 32
            normalized[name] = row
        else:
            normalized[name] = entry
    (index / "pointer.cbor").write_bytes(
        encode_envelope(encode_pointer_payload(tools=normalized, version=1))
    )


def test_an_index_version_whose_reading_is_off_its_shape_is_refused(tmp_path):
    """A version listed as read still refuses when its blobs are not a reading.

    The surface tree may lack the version's entry, a blob may not parse,
    or it may parse to something other than an object; each names the
    tool, the version and the fault.
    """
    from livery.strongroom import cbor as _cbor
    from livery.toolroom import Home

    canonical = _cbor.encode

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    axis = _delegated("ruff", "1.0.0").to_json()
    core = store.put(
        canonical(
            {
                "tool": axis,
                "versions": [
                    {"version": "1.0.0", "date": ""},
                    {"version": "1.1.0", "date": ""},
                    {"version": "1.2.0", "date": ""},
                    {"version": "1.3.0", "date": ""},
                ],
            }
        )
    )
    raw = b"not json"
    broken = Entry("surface", "blob", store.put(raw), len(raw))
    about = {"help": "", "platforms": ["Linux"], "extractor": 1, "absent": {}}
    surf_tree = _tree_entry(
        store,
        "ruff.surface",
        [
            _tree_entry(store, "1.0.0", [_blob(store, "observation", about), broken]),
            _tree_entry(
                store,
                "1.1.0",
                [_blob(store, "observation", about), _blob(store, "surface", [])],
            ),
            _tree_entry(store, "1.3.0", []),
        ],
    )
    _pointer(
        index,
        {
            "ruff": {
                "core": str(core),
                "surface": str(surf_tree.digest),
                "record": "x",
            }
        },
    )
    catalogue = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    with pytest.raises(CatalogueError) as raised:
        catalogue.observation("ruff", "1.0.0")
    assert raised.value.code == "invalid_surface"
    assert "ruff" in str(raised.value) and "1.0.0" in str(raised.value)
    with pytest.raises(CatalogueError) as raised:
        catalogue.observation("ruff", "1.1.0")
    assert raised.value.code == "invalid_surface"
    assert "ruff" in str(raised.value) and "1.1.0" in str(raised.value)
    with pytest.raises(CatalogueError) as raised:
        catalogue.observation("ruff", "1.2.0")
    assert raised.value.code == "missing_surface"
    assert "ruff" in str(raised.value) and "1.2.0" in str(raised.value)
    with pytest.raises(CatalogueError) as raised:
        catalogue.observation("ruff", "1.3.0")
    assert raised.value.code == "missing_surface"
    assert "ruff" in str(raised.value) and "1.3.0" in str(raised.value)


def test_an_index_whose_core_blobs_are_off_their_shape_refuses_naming_the_tool(
    tmp_path,
):
    """Each refusal lands when the tool is asked for; the pointer alone opens it."""
    from livery.strongroom import cbor as _cbor
    from livery.toolroom import Home

    canonical = _cbor.encode

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    home = Home(tmp_path / "home")
    missing = "sha256:" + "0" * 64

    # Invalid pointer surface field type.
    (index / "pointer.cbor").write_bytes(
        _cbor.encode(
            [
                _cbor.encode(
                    {
                        "schema": 1,
                        "role": "pointer",
                        "algorithm": "sha256",
                        "tools": {
                            "ruff": {
                                "core": b"\x00" * 32,
                                "record": b"\x00" * 32,
                                "surface": 123,
                            }
                        },
                    }
                ),
                [],
            ]
        )
    )
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home)
    assert raised.value.code == "invalid_pointer"
    assert "ruff" in str(raised.value) and "surface" in str(raised.value)

    # Invalid core digest string.
    (index / "pointer.cbor").write_bytes(
        _cbor.encode(
            [
                _cbor.encode(
                    {
                        "schema": 1,
                        "role": "pointer",
                        "algorithm": "sha256",
                        "tools": {
                            "ruff": {
                                "core": "not-a-digest",
                                "record": b"\x00" * 32,
                            }
                        },
                    }
                ),
                [],
            ]
        )
    )
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home).listed("ruff")
    assert raised.value.code == "invalid_pointer"
    assert "ruff" in str(raised.value) and "core" in str(raised.value)

    # A core blob the pointer names and no source holds.
    _pointer(index, {"ruff": {"core": missing, "record": "x"}})
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home).listed("ruff")
    assert raised.value.code == "missing_object"
    assert "ruff" in str(raised.value)

    # A core blob with no tool or versions key.
    bare = store.put(canonical({}))
    _pointer(index, {"ruff": {"core": str(bare), "record": "x"}})
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=Home(tmp_path / "home2")).listed("ruff")
    assert raised.value.code == "invalid_core"
    assert "ruff" in str(raised.value)

    # A tool axis that is not a record's axis.
    odd = store.put(canonical({"tool": {"nope": 1}, "versions": []}))
    _pointer(index, {"ruff": {"core": str(odd), "record": "x"}})
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=Home(tmp_path / "home3")).listed("ruff")
    assert raised.value.code == "invalid_record"
    assert "ruff" in str(raised.value)

    # A versions field that is not a list, or contains a malformed version entry.
    axis = _delegated("ruff", "1.0.0").to_json()
    bad_list = store.put(canonical({"tool": axis, "versions": "nope"}))
    _pointer(index, {"ruff": {"core": str(bad_list), "record": "x"}})
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=Home(tmp_path / "home4")).listed("ruff")
    assert raised.value.code == "invalid_core"
    assert "ruff" in str(raised.value)

    bad_entry = store.put(canonical({"tool": axis, "versions": [1]}))
    _pointer(index, {"ruff": {"core": str(bad_entry), "record": "x"}})
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=Home(tmp_path / "home5")).listed("ruff")
    assert raised.value.code == "invalid_core"
    assert "ruff" in str(raised.value)

    bad_hosts = store.put(
        canonical({"tool": axis, "versions": [{"version": "1.0.0", "hosts": []}]})
    )
    _pointer(index, {"ruff": {"core": str(bad_hosts), "record": "x"}})
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=Home(tmp_path / "home6")).listed("ruff")
    assert raised.value.code == "invalid_core"
    assert "ruff" in str(raised.value)

    bad_dep = store.put(
        canonical(
            {
                "tool": axis,
                "versions": [{"version": "1.0.0", "hosts": {"linux-x64": {"url": ""}}}],
            }
        )
    )
    _pointer(index, {"ruff": {"core": str(bad_dep), "record": "x"}})
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=Home(tmp_path / "home7")).listed("ruff")
    assert raised.value.code == "invalid_core"
    assert "ruff" in str(raised.value)

    # Invalid surface digest string refuses on pointer decode.
    good_core = store.put(
        canonical({"tool": axis, "versions": [{"version": "1.0.0", "date": ""}]})
    )
    (index / "pointer.cbor").write_bytes(
        _cbor.encode(
            [
                _cbor.encode(
                    {
                        "schema": 1,
                        "role": "pointer",
                        "algorithm": "sha256",
                        "tools": {
                            "ruff": {
                                "core": bytes.fromhex(good_core.encoded),
                                "record": b"\x02" * 32,
                                "surface": "bad-digest",
                            }
                        },
                    }
                ),
                [],
            ]
        )
    )
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=Home(tmp_path / "home8")).observation(
            "ruff", "1.0.0"
        )
    assert raised.value.code == "invalid_pointer"
    assert "ruff" in str(raised.value) and "surface" in str(raised.value)


def test_a_records_directory_skips_what_is_not_a_record(tmp_path):
    root = _records(tmp_path, _delegated("ruff", "1.0.0"))
    (root / "notes").mkdir()
    (root / "README.md").write_text("records")
    assert list(Catalogue.of_records(root).tools) == ["ruff"]


def test_a_published_index_is_read_by_url_through_an_http_source(tmp_path, monkeypatch):
    """The pointer comes over HTTP, is signature-verified, and objects use HttpSource."""
    from livery.strongroom import HttpSource
    from livery.toolroom import (
        Home,
        _catalogue,
        _engine,
        encode_envelope,
        encode_pointer_payload,
        generate_keypair,
        sign_document,
    )

    seed, pub = generate_keypair()
    served = sign_document(
        encode_pointer_payload(
            tools={},
            version=1,
            expires="2099-01-01T00:00:00Z",
        ),
        seed,
    )
    asked: list[str] = []

    def download(url: str) -> bytes:
        asked.append(url)
        return served

    monkeypatch.setattr(_engine, "download", download)
    catalogue = Catalogue.of_index(
        "https://x.test/index/", home=Home(tmp_path / "home"), index_key=pub
    )
    assert catalogue.tools == {} and asked == ["https://x.test/index/pointer.cbor"]
    assert isinstance(_catalogue._source_of("https://x.test/index"), HttpSource)

    # An unsigned HTTP pointer is refused cleanly.
    unsigned = encode_envelope(encode_pointer_payload(tools={}, version=1))
    monkeypatch.setattr(_engine, "download", lambda url: unsigned)
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index("https://x.test/index/", home=Home(tmp_path / "home2"))
    assert raised.value.code == "pointer_verification_failed"


def test_an_observation_is_read_from_the_index_and_refused_for_a_version_never_read(
    tmp_path,
):
    from livery.strongroom import cbor as _cbor
    from livery.toolroom import Home

    canonical = _cbor.encode

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    axis = _delegated("ruff", "1.0.0").to_json()
    surface = {
        "": {
            "help": "",
            "wraps": False,
            "positional": "any",
            "lead": "",
            "options": {
                "fix": {
                    "flags": ["--fix"],
                    "negation": "",
                    "help": "Apply fixes.",
                    "type": "bool",
                    "default": None,
                    "choices": [],
                }
            },
        }
    }
    about = {
        "help": "Ruff.",
        "platforms": ["Linux", "macOS"],
        "extractor": 3,
        "absent": {},
    }
    core = store.put(
        canonical(
            {
                "tool": axis,
                "versions": [
                    {"version": "1.0.0", "date": ""},
                    {"version": "1.1.0", "date": ""},
                ],
            }
        )
    )
    read = _tree_entry(
        store,
        "1.0.0",
        [_blob(store, "observation", about), _blob(store, "surface", surface)],
    )
    surf_tree = _tree_entry(store, "ruff.surface", [read])
    _pointer(
        index,
        {
            "ruff": {
                "core": str(core),
                "surface": str(surf_tree.digest),
                "record": "x",
            }
        },
    )
    catalogue = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    observed = catalogue.observation("ruff", "1.0.0")
    assert observed.version == "1.0.0"
    assert observed.platforms == ("Linux", "macOS")
    assert observed.help == "Ruff."
    assert "fix" in observed.verbs[""]["options"]
    with pytest.raises(CatalogueError) as raised:
        catalogue.observation("ruff", "1.1.0")
    assert raised.value.code == "missing_surface"
    assert "ruff" in str(raised.value) and "1.1.0" in str(raised.value)
    with pytest.raises(CatalogueError) as raised:
        catalogue.observation("ruff", "9.9.9")
    assert raised.value.code == "missing_surface"
    assert "ruff" in str(raised.value) and "9.9.9" in str(raised.value)
    with pytest.raises(CatalogueError) as raised:
        catalogue.observation("black", "1.0.0")
    assert raised.value.code == "unknown_tool"
    assert "black" in str(raised.value)

    # The records return the same observation for the same reading.
    records = tmp_path / "records"
    record = Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "",
                surface=Surface(("Linux", "macOS"), 3, "Ruff.", surface),
            ),
        ),
    )
    record.save(records)
    assert Catalogue.of_records(records).observation("ruff", "1.0.0") == observed
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_records(records).observation("ruff", "2.0.0")
    assert raised.value.code == "missing_surface"
    assert "ruff" in str(raised.value) and "2.0.0" in str(raised.value)


def test_the_index_is_read_on_demand_a_tool_at_a_time_and_surface_only_when_asked(
    tmp_path,
):
    """Opening reads the pointer alone; listing reads one core blob; surface stays unread."""
    from livery.strongroom import cbor as _cbor
    from livery.toolroom import Home, read_pointer

    canonical = _cbor.encode

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    tea = _archive("tea", ("1.0.0", ("linux-x64",)))
    missing = "sha256:" + "2" * 64
    core = _core_blob(store, tea)
    _pointer(
        index,
        {
            "tea": {
                "core": str(core),
                "surface": missing,  # never touched by listed() or deployment()
                "record": "x",
            },
            "gone": {"core": missing, "record": "x"},
        },
    )
    assert read_pointer(str(index))["schema"] == 1
    with pytest.raises(CatalogueError) as raised:
        read_pointer(str(tmp_path / "nowhere"))
    assert raised.value.code == "pointer_unreachable"
    catalogue = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    assert sorted(catalogue.tools) == ["gone", "tea"]  # the pointer's names
    listed = catalogue.listed("tea")
    assert listed.versions == ("1.0.0",)
    assert list(listed.hosts["1.0.0"]) == ["linux-x64"]
    assert catalogue.deployment("tea", "1.0.0", "linux-x64").url.endswith(
        "linux-x64.zip"
    )
    assert catalogue.listed("tea") is listed  # read once
    # Surface tree is only fetched on observation().
    with pytest.raises(CatalogueError) as raised:
        catalogue.observation("tea", "1.0.0")
    assert raised.value.code == "missing_object"
    assert "tea" in str(raised.value)
    with pytest.raises(CatalogueError) as raised:
        catalogue.listed("gone")
    assert raised.value.code == "missing_object"
    assert "gone" in str(raised.value)
    _ = canonical


def test_the_fingerprint_moves_with_a_file_and_the_build_record_gates_on_it(tmp_path):
    """The stat fingerprint reads no content, and the build record gates on it.

    A rewrite with the same bytes and a later mtime moves the
    fingerprint, an absent path is a fingerprint of its own, and one
    file fingerprints alone.
    `build_current` is false without a record, with one off its shape,
    and with a moved records tree, and true when the tree stands.
    """
    import os
    import time

    from livery.toolroom import BUILD_FILE, build_current, tree_fingerprint

    records = tmp_path / "records"
    records.mkdir(parents=True)
    (records / "ruff.jsonl").write_text("{}")
    first = tree_fingerprint([records])
    assert first == tree_fingerprint([records])
    assert tree_fingerprint([tmp_path / "nowhere"]) != tree_fingerprint(
        [tmp_path / "elsewhere"]
    )
    stamp = time.time_ns() + 2_000_000_000
    os.utime(records / "ruff.jsonl", ns=(stamp, stamp))
    assert tree_fingerprint([records]) != first
    # One file names itself, so a file and a directory of it differ.
    one = tree_fingerprint([records / "ruff.jsonl"])
    assert one == tree_fingerprint([records / "ruff.jsonl"])
    assert one != tree_fingerprint([records])

    index = tmp_path / "index"
    index.mkdir()
    assert build_current(index) is False  # no record, no pointer
    (index / BUILD_FILE).write_text('{"schema": 1}')
    assert build_current(index) is False  # a record, no pointer
    from livery.toolroom import encode_envelope, encode_pointer_payload

    (index / "pointer.cbor").write_bytes(
        encode_envelope(encode_pointer_payload(tools={}, version=1))
    )
    for off_shape in (
        "not json",
        "[]",
        '{"schema": 1}',
        '{"records": "bad"}',
        '{"records": {"path": 3}}',
        '{"records": {"path": ""}}',
    ):
        (index / BUILD_FILE).write_text(off_shape)
        assert build_current(index) is False, off_shape
    document = {
        "schema": 1,
        "records": {"path": str(records), "fingerprint": tree_fingerprint([records])},
    }
    (index / BUILD_FILE).write_text(json.dumps(document))
    assert build_current(index) is True
    # Relative records path resolves against the index directory.
    rel_document = {
        "schema": 1,
        "records": {"path": "../records", "fingerprint": tree_fingerprint([records])},
    }
    (index / BUILD_FILE).write_text(json.dumps(rel_document))
    assert build_current(index) is True
    # Fingerprint-only build.json (no leaked path) verifies when records is supplied.
    no_path_document = {
        "schema": 1,
        "records": {"fingerprint": tree_fingerprint([records])},
    }
    (index / BUILD_FILE).write_text(json.dumps(no_path_document))
    assert build_current(index) is False
    assert build_current(index, records=records) is True
    (records / "extra.jsonl").write_text("{}")
    assert build_current(index, records=records) is False
    (index / BUILD_FILE).write_text(json.dumps(document))
    assert build_current(index) is False


# --- the host allowance --------------------------------------------------------


def test_the_host_allowance_rides_the_entry_and_a_lock_without_it_reads_unchanged(
    tmp_path,
):
    """`allow-host` is written only when set, read as false when absent, refused off shape."""
    lock = Lock(
        THREE,
        {
            "tea": Locked(
                "1.0.0",
                {host: Digest.parse(f"sha256:{SHA}") for host in THREE},
                allow_host=True,
            ),
            "ruff": Locked("0.16.4"),
        },
    )
    path = tmp_path / "toolroom.lock"
    lock.save(path)
    assert Lock.load(path) == lock
    written = tomllib.loads(path.read_text())
    assert written["tools"]["tea"]["allow-host"] is True
    assert "allow-host" not in written["tools"]["ruff"]
    # A lock written without the field reads as one without the allowance.
    text = path.read_text()
    path.write_text(text.replace("allow-host = true\n", ""))
    assert Lock.load(path).tools["tea"].allow_host is False
    # A value that is not true or false refuses naming the tool.
    path.write_text(text.replace("allow-host = true", 'allow-host = "yes"'))
    with pytest.raises(
        LockError, match=r"tea: `allow-host` is 'yes', not true or false"
    ):
        Lock.load(path)
    # `optional` is judged the same way, and the lock is refused by name.
    path.write_text(
        text.replace("allow-host = true", 'allow-host = true\noptional = "maybe"')
    )
    with pytest.raises(
        LockError, match=r"tea: `optional` is 'maybe', not true or false"
    ):
        Lock.load(path)


def test_a_catalogue_read_roots_the_tools_core_blob_so_a_sweep_keeps_it(tmp_path):
    """Core blobs fetched from the index survive the store's sweep via `tools/index/<name>`."""
    from livery.strongroom import cbor as _cbor
    from livery.toolroom import TOOLS, Home

    canonical = _cbor.encode

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    axis = _delegated("ruff", "1.0.0").to_json()

    def _core(versions: list[str]) -> Digest:
        digest: Digest = store.put(
            canonical(
                {
                    "tool": axis,
                    "versions": [{"version": v, "date": ""} for v in versions],
                }
            )
        )
        return digest

    first = _core(["1.0.0"])
    _pointer(index, {"ruff": {"core": str(first), "record": "x"}})
    home = Home(tmp_path / "home")
    Catalogue.of_index(str(index), home=home).listed("ruff")
    kept = home.open_store()
    assert kept.ref(TOOLS, "index/ruff") == first
    orphan = kept.land(b"an archive nothing names").digest
    kept.sweep()
    assert kept.state(first) == "present"
    assert kept.state(orphan) != "present"
    # The same pointer writes nothing; a pointer naming another core blob moves the ref.
    Catalogue.of_index(str(index), home=home).listed("ruff")
    assert kept.ref(TOOLS, "index/ruff") == first
    moved = _core(["1.0.0", "1.1.0"])
    _pointer(index, {"ruff": {"core": str(moved), "record": "x"}})
    Catalogue.of_index(str(index), home=home).listed("ruff")
    assert kept.ref(TOOLS, "index/ruff") == moved


def test_home_open_store_survives_concurrent_create_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes racing to create a fresh store both open it cleanly."""
    from livery.strongroom import ManifestError, Store
    from livery.toolroom import Home

    home = Home(tmp_path / "home")
    real_create = Store.create

    def raced_create(*args: Any, **kwargs: Any) -> Store:
        # Simulate another worker creating the store just before us.
        real_create(*args, **kwargs)
        raise ManifestError("already exists")

    monkeypatch.setattr(Store, "create", raced_create)
    opened = home.open_store()
    assert opened.root == home.store


def test_catalogue_refreshes_pointer_when_index_moves_mid_read(tmp_path: Path) -> None:
    """Re-read `pointer.json` once when an index redeploy replaces objects mid-read.

    Covers core blob, surface tree, version surface subtree, and surface
    blob eviction, as well as refusals when the pointer has not moved or
    cannot be re-read.
    """
    from livery.strongroom import Digest
    from livery.strongroom import cbor as _cbor

    canonical = _cbor.encode
    from livery.toolroom import Deployment, Home

    index = tmp_path / "index"
    store = _index_store(tmp_path)
    axis = _delegated("ruff", "1.0.0").to_json()
    about_old = {
        "help": "old",
        "platforms": ["Linux"],
        "extractor": 1,
        "absent": {},
    }
    about_new = {
        "help": "new",
        "platforms": ["Linux"],
        "extractor": 1,
        "absent": {},
    }
    dep_old = Deployment(
        "https://example.test/ruff-old.tgz",
        "a" * 64,
        "",
        "tar.gz",
        "",
        ("ruff",),
        (),
        {},
        {},
        (),
    ).to_json()
    dep_new = Deployment(
        "https://example.test/ruff-new.tgz",
        "b" * 64,
        "",
        "tar.gz",
        "",
        ("ruff",),
        (),
        {},
        {},
        (),
    ).to_json()

    def _build_entry(
        about: dict[str, Any], dep: dict[str, Any], surface: dict[str, Any]
    ) -> tuple[Digest, Entry, Entry, Entry]:
        core = store.put(
            canonical(
                {
                    "tool": axis,
                    "versions": [
                        {"version": "1.0.0", "date": "", "hosts": {"linux-x64": dep}}
                    ],
                }
            )
        )
        obs_blob = _blob(store, "observation", about)
        surf_blob = _blob(store, "surface", surface)
        ver_tree = _tree_entry(store, "1.0.0", [obs_blob, surf_blob])
        surf_tree = _tree_entry(store, "ruff.surface", [ver_tree])
        return core, surf_tree, ver_tree, surf_blob

    surf_old: dict[str, Any] = {
        "old": {
            "help": "",
            "wraps": False,
            "positional": "any",
            "lead": "",
            "options": {},
        }
    }
    surf_new: dict[str, Any] = {}
    old_core, old_surf_tree, _old_ver, _old_surf = _build_entry(
        about_old, dep_old, surf_old
    )
    new_core, new_surf_tree, _new_ver, _new_surf = _build_entry(
        about_new, dep_new, surf_new
    )

    def _evict(digest: Digest) -> None:
        store.evict(digest)

    # 1. Missing core blob -> pointer moved -> listed() refreshes and succeeds.
    _pointer(
        index,
        {
            "ruff": {
                "core": str(old_core),
                "surface": str(old_surf_tree.digest),
                "record": "old",
            }
        },
    )
    cat = Catalogue.of_index(str(index), home=Home(tmp_path / "h1"))
    _evict(old_core)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(new_core),
                "surface": str(new_surf_tree.digest),
                "record": "new",
            }
        },
    )
    assert cat.listed("ruff").versions == ("1.0.0",)
    assert cat.deployment("ruff", "1.0.0", "linux-x64").sha256 == "b" * 64

    # 2. Surface tree evicted before observation() -> refreshes on tree miss.
    old_core2, old_st2, _old_v2, _old_sb2 = _build_entry(about_old, dep_old, surf_old)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(old_core2),
                "surface": str(old_st2.digest),
                "record": "old",
            }
        },
    )
    cat2 = Catalogue.of_index(str(index), home=Home(tmp_path / "h2"))
    cat2.listed("ruff")
    _evict(old_st2.digest)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(new_core),
                "surface": str(new_surf_tree.digest),
                "record": "new",
            }
        },
    )
    assert cat2.observation("ruff", "1.0.0").help == "new"

    # 3. Version surface tree evicted before observation() -> refreshes on tree miss.
    old_core3, old_st3, old_v3, _old_sb3 = _build_entry(about_old, dep_old, surf_old)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(old_core3),
                "surface": str(old_st3.digest),
                "record": "old",
            }
        },
    )
    cat3 = Catalogue.of_index(str(index), home=Home(tmp_path / "h3"))
    cat3.listed("ruff")
    _evict(old_v3.digest)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(new_core),
                "surface": str(new_surf_tree.digest),
                "record": "new",
            }
        },
    )
    assert cat3.observation("ruff", "1.0.0").help == "new"

    # 4. Surface blob evicted before observation() -> refreshes on blob miss.
    old_core4, old_st4, _old_v4, old_sb4 = _build_entry(about_old, dep_old, surf_old)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(old_core4),
                "surface": str(old_st4.digest),
                "record": "old",
            }
        },
    )
    cat4 = Catalogue.of_index(str(index), home=Home(tmp_path / "h4"))
    cat4.listed("ruff")
    _evict(old_sb4.digest)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(new_core),
                "surface": str(new_surf_tree.digest),
                "record": "new",
            }
        },
    )
    assert cat4.observation("ruff", "1.0.0").help == "new"

    # 5. Refusal paths: unchanged pointer or unreadable pointer names stale-index cause.
    missing_digest = Digest("sha256", "0" * 64)
    _pointer(index, {"ruff": {"core": str(missing_digest), "record": "bad"}})
    cat5 = Catalogue.of_index(str(index), home=Home(tmp_path / "h5"))
    with pytest.raises(CatalogueError) as raised:
        cat5.listed("ruff")
    assert raised.value.code == "missing_object"
    assert "ruff" in str(raised.value)
    # Second call does not loop or re-refresh the same tool.
    with pytest.raises(CatalogueError) as raised:
        cat5.listed("ruff")
    assert raised.value.code == "missing_object"
    assert "ruff" in str(raised.value)

    # Missing version tree before observation() with unchanged pointer refuses cleanly.
    old_core6, old_st6, old_v6, _old_sb6 = _build_entry(about_old, dep_old, surf_old)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(old_core6),
                "surface": str(old_st6.digest),
                "record": "old",
            }
        },
    )
    cat6 = Catalogue.of_index(str(index), home=Home(tmp_path / "h6"))
    cat6.listed("ruff")
    _evict(old_v6.digest)
    with pytest.raises(CatalogueError) as raised:
        cat6.observation("ruff", "1.0.0")
    assert raised.value.code == "missing_object"
    assert "ruff" in str(raised.value)

    # Missing surface blob with unreadable pointer on refresh refuses cleanly.
    old_core7, old_st7, _old_v7, old_sb7 = _build_entry(about_old, dep_old, surf_old)
    _evict(old_sb7.digest)
    _pointer(
        index,
        {
            "ruff": {
                "core": str(old_core7),
                "surface": str(old_st7.digest),
                "record": "old",
            }
        },
    )
    cat7 = Catalogue.of_index(str(index), home=Home(tmp_path / "h7"))
    cat7.listed("ruff")
    (index / "pointer.cbor").write_bytes(b"\xff\x00broken")
    with pytest.raises(CatalogueError) as raised:
        cat7.observation("ruff", "1.0.0")
    assert raised.value.code == "invalid_surface"
    assert "ruff" in str(raised.value)


def test_catalogue_retries_transient_http_fetches_and_stops_on_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry transient HTTP skips in `_read_object` and fail fast on HTTP 404."""
    from livery.strongroom import MissingObject
    from livery.toolroom import Home, _catalogue, _fetch

    pauses: list[float] = []
    monkeypatch.setattr(_fetch, "sleep", pauses.append)
    assert not _catalogue._transient_skip([])
    assert _catalogue._transient_skip(["skipped http https://x: timed out"])
    assert _catalogue._transient_skip(["skipped http https://x: HTTP 503"])
    assert _catalogue._transient_skip(["skipped http https://x: HTTP 429"])
    assert not _catalogue._transient_skip(["skipped http https://x: HTTP 404"])

    store = Home(tmp_path / "home").open_store()
    blob = store.land(b"payload").digest
    skips: list[str] = []
    calls = 0

    def flaky_fetch(digest: Digest) -> Path:
        nonlocal calls
        calls += 1
        if calls == 1:
            skips.append("skipped http https://example.test: HTTP 503")
            raise MissingObject(str(digest))
        return store.path(digest)

    monkeypatch.setattr(store, "fetch", flaky_fetch)
    assert (
        _catalogue._read_object(store, blob, retry_http=True, skips=skips) == b"payload"
    )
    assert calls == 2 and pauses == [_fetch.BACKOFF]

    # HTTP 404 does not retry or sleep.
    pauses.clear()
    calls_404 = 0

    def not_found_fetch(digest: Digest) -> Path:
        nonlocal calls_404
        calls_404 += 1
        skips.append("skipped http https://example.test: HTTP 404")
        raise MissingObject(str(digest))

    monkeypatch.setattr(store, "fetch", not_found_fetch)
    with pytest.raises(MissingObject):
        _catalogue._read_object(store, blob, retry_http=True, skips=skips)
    assert calls_404 == 1 and pauses == []


def test_catalogue_retries_http_404_when_current_pointer_is_propagating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unchanged HTTP pointer whose object returns 404 retries with bounded backoff."""
    from livery.strongroom import MissingObject
    from livery.toolroom import Home, _catalogue, _fetch

    pauses: list[float] = []
    monkeypatch.setattr(_fetch, "sleep", pauses.append)
    assert not _catalogue._not_found_skip([])
    assert not _catalogue._not_found_skip(["skipped http https://x: HTTP 503"])
    assert _catalogue._not_found_skip(["skipped http https://x: HTTP 404"])

    # Build a tiny split core+surface index in a local store behind a mocked HTTP source.
    from livery.strongroom import Entry, Tree, cbor

    source_store = Home(tmp_path / "remote").open_store()
    core_blob = source_store.put(
        cbor.encode(
            {
                "tool": {
                    "name": "ruff",
                    "description": "linter",
                    "kind": "pypi",
                    "hosts": ["linux-x64"],
                },
                "versions": [{"version": "1.0.0", "date": ""}],
            }
        )
    )
    obs_blob = source_store.land(
        cbor.encode({"date": "2026-12-03", "platforms": ["Linux"], "help": "ruff"})
    ).digest
    surf_blob = source_store.land(cbor.encode({"": {"help": "ruff"}})).digest
    ver_tree = source_store.put(
        Tree(
            (
                Entry("observation", "blob", obs_blob, 0),
                Entry("surface", "blob", surf_blob, 0),
            )
        ).encode()
    )
    surf_tree = source_store.put(Tree((Entry("1.0.0", "tree", ver_tree, 0),)).encode())
    tools_entries: dict[str, dict[str, Any]] = {
        "ruff": {"core": str(core_blob), "surface": str(surf_tree)}
    }
    pointer: dict[str, Any] = {"schema": 2, "tools": tools_entries}

    local_home = Home(tmp_path / "local")
    local_store = local_home.open_store()
    skips: list[str] = []
    attempts = 0

    def propagating_fetch(digest: Digest) -> Path:
        nonlocal attempts
        if digest == surf_blob and attempts == 0:
            attempts += 1
            skips.append("skipped http https://index.test: HTTP 404")
            raise MissingObject(str(digest))
        return source_store.path(digest)

    monkeypatch.setattr(local_store, "fetch", propagating_fetch)
    monkeypatch.setattr(
        _catalogue, "_read_verified_pointer", lambda src, key, **_kw: pointer
    )

    deployments: dict[tuple[str, str, str], Deployment] = {}
    lazy = _catalogue._LazyTools(
        local_store,
        dict(tools_entries),
        "https://index.test",
        deployments,
        home=local_home,
        retry_http=True,
        skips=skips,
    )
    cat = Catalogue(lazy, deployments, local_store)
    observed = cat.observation("ruff", "1.0.0")
    assert observed.version == "1.0.0"
    assert attempts == 1 and pauses == [_fetch.BACKOFF]

    # When the object never propagates, retries stop cleanly after TRIES - 1 pauses.
    pauses.clear()
    skips_always: list[str] = []
    local_home2 = Home(tmp_path / "local2")
    local_store2 = local_home2.open_store()

    def always_404(digest: Digest) -> Path:
        skips_always.append("skipped http https://index.test: HTTP 404")
        raise MissingObject(str(digest))

    monkeypatch.setattr(local_store2, "fetch", always_404)
    deployments2: dict[tuple[str, str, str], Deployment] = {}
    lazy2 = _catalogue._LazyTools(
        local_store2,
        dict(tools_entries),
        "https://index.test",
        deployments2,
        home=local_home2,
        retry_http=True,
        skips=skips_always,
    )
    cat2 = Catalogue(lazy2, deployments2, local_store2)
    with pytest.raises(CatalogueError) as raised:
        cat2.listed("ruff")
    assert raised.value.code == "missing_object"
    assert "ruff" in str(raised.value)
    assert pauses == [_fetch.BACKOFF * i for i in range(1, _fetch.TRIES)]


def test_yanked_versions_are_skipped_by_lock_resolution_and_named_when_none_left(
    tmp_path: Path,
) -> None:
    """Lock resolution skips yanked versions, upgrades off kept yanked versions, and names yank reasons."""
    from livery.toolroom import Home

    rec = Record(
        "tea",
        kind="download",
        hosts=THREE,
        verify={"method": "checksum"},
        allowed_origins=("https://x/",),
        layout=Layout(entry_points=("tea",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {h: Artifact(f"https://x/1.0/{h}.zip", SHA) for h in THREE},
                published_at="2026-01-01T00:00:00Z",
                provenance={"method": "checksum"},
            ),
            RecordDelta(
                2,
                "1.1.0",
                "2026-02-01",
                {h: Artifact(f"https://x/1.1/{h}.zip", SHA) for h in THREE},
                published_at="2026-02-01T00:00:00Z",
                yanked="compromised release",
                provenance={"method": "checksum"},
            ),
        ),
    )
    cat = Catalogue.of_records(_records(tmp_path, rec))
    assert cat.listed("tea").published_at["1.0.0"] == "2026-01-01T00:00:00Z"
    assert cat.listed("tea").provenance["1.0.0"] == {"method": "checksum"}

    # Round-trip the same metadata through an index (download-only, no surface tree).
    store = _index_store(tmp_path)
    index = tmp_path / "index"
    _pointer(index, {"tea": {"core": str(_core_blob(store, rec)), "record": "x"}})
    idx_cat = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    assert idx_cat.listed("tea").yanked == {"1.1.0": "compromised release"}
    assert idx_cat.listed("tea").published_at["1.0.0"] == "2026-01-01T00:00:00Z"
    assert idx_cat.listed("tea").provenance["1.0.0"] == {"method": "checksum"}
    with pytest.raises(CatalogueError) as raised:
        idx_cat.observation("tea", "1.0.0")
    assert raised.value.code == "missing_surface"

    locked = resolve_lock(cat, [Requirement("tea")], hosts=THREE)
    assert locked.tools["tea"].version == "1.0.0"

    # A lock previously holding the yanked version moves off it automatically.
    stale = Lock(THREE, {"tea": Locked("1.1.0")})
    refreshed = resolve_lock(cat, [Requirement("tea")], hosts=THREE, keep=stale)
    assert refreshed.tools["tea"].version == "1.0.0"

    # Optional requirements keep a valid held version and skip yanked ones.
    opt_lock = resolve_lock(cat, [Requirement("tea", optional=True)], hosts=THREE)
    assert opt_lock.tools["tea"].version == "1.0.0"
    opt_kept = resolve_lock(
        cat, [Requirement("tea", optional=True)], hosts=THREE, keep=opt_lock
    )
    assert opt_kept.tools["tea"].version == "1.0.0"
    opt_stale = resolve_lock(
        cat, [Requirement("tea", optional=True)], hosts=THREE, keep=stale
    )
    assert opt_stale.tools["tea"].version == "1.0.0"

    # When every version matching the floor is yanked, refuse naming the reason.
    with pytest.raises(
        LockError, match=r"every matching version is yanked.*compromised"
    ):
        resolve_lock(cat, [Requirement.parse("tea>=1.1.0")], hosts=THREE)


def test_layered_catalogue_resolves_disjoint_tools_records_sources_and_refuses_collisions(
    tmp_path: Path,
) -> None:
    """Layering local records over an index merges disjoint tools and refuses collisions."""
    base_dir = tmp_path / "base"
    local_dir = tmp_path / "records"
    Record(
        "ruff",
        kind="pypi",
        deltas=(RecordDelta(1, "1.0.0", "2026-01-01", {}, surface=_surface()),),
    ).save(base_dir)
    Record(
        "acme",
        kind="download",
        hosts=("linux-x64",),
        layout=Layout(entry_points=("bin/acme",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "2.0.0",
                "2026-01-01",
                {"linux-x64": Artifact("https://acme.test/acme.tgz", SHA)},
                surface=_surface(),
            ),
        ),
    ).save(local_dir)

    base = Catalogue.of_records(base_dir, source="https://index.test/tools")
    local = Catalogue.of_records(local_dir, source="records")
    layered = Catalogue.layer(base, local)

    assert len(layered.tools) == 2
    assert set(layered.tools) == {"ruff", "acme"}
    assert layered.listed("ruff").name == "ruff"
    assert layered.listed("acme").name == "acme"
    assert layered.deployment("acme", "2.0.0", "linux-x64").url.endswith("acme.tgz")
    assert layered.observation("ruff", "1.0.0").version == "1.0.0"
    assert layered.observation("acme", "2.0.0").version == "2.0.0"
    assert layered.source_of("ruff") == "https://index.test/tools"
    assert layered.source_of("acme") == "records"
    assert layered.source_of("missing") == ""

    lock = resolve_lock(
        layered,
        [Requirement("ruff"), Requirement("acme")],
        hosts=("linux-x64",),
    )
    assert lock.tools["ruff"].source == "https://index.test/tools"
    assert lock.tools["acme"].source == "records"
    lock_file = tmp_path / "toolroom.lock"
    lock.save(lock_file)
    reloaded = Lock.load(lock_file)
    assert reloaded == lock
    assert reloaded.tools["ruff"].source == "https://index.test/tools"
    assert reloaded.tools["acme"].source == "records"

    # A non-string source in a lock file refuses clearly.
    lock_file.write_text(
        lock_file.read_text(encoding="utf-8").replace(
            'source = "https://index.test/tools"', "source = 42"
        ),
        encoding="utf-8",
    )
    with pytest.raises(LockError, match="`source` is 42, not a string"):
        Lock.load(lock_file)

    # Explicit source overrides on Catalogue.layer and collision refusal naming both.
    Record(
        "ruff",
        kind="pypi",
        deltas=(RecordDelta(1, "9.0.0", "2026-01-01", {}, surface=_surface()),),
    ).save(local_dir)
    colliding = Catalogue.of_records(local_dir)
    with pytest.raises(
        CatalogueError,
        match=r"tool catalogue collision for ruff: present in both"
        r" https://index\.test/tools and records",
    ):
        Catalogue.layer(
            base,
            colliding,
            base_source="https://index.test/tools",
            overlay_source="records",
        )
    # Explicit override lets the local record win without duplication.
    overridden_cat = Catalogue.layer(
        base,
        colliding,
        base_source="https://index.test/tools",
        overlay_source="records",
        overrides=("ruff",),
    )
    assert len(overridden_cat.tools) == 2
    assert sorted(overridden_cat.tools) == ["acme", "ruff"]
    assert overridden_cat.listed("ruff").versions == ("9.0.0",)
    assert overridden_cat.source_of("ruff") == "records"
    # Unused override refuses naming the missing tool.
    with pytest.raises(
        CatalogueError,
        match=r"\[toolroom\] overrides names ghost, which is not in records",
    ):
        Catalogue.layer(
            base,
            colliding,
            base_source="https://index.test/tools",
            overlay_source="records",
            overrides=("ruff", "ghost"),
        )
    # Catalogue.from_table layers configured [toolroom] records + overrides and
    # refuses overrides without records.
    from livery.toolroom import Home

    home = Home(tmp_path / "home")
    with pytest.raises(
        CatalogueError,
        match=r"\[toolroom\] overrides requires \[toolroom\] records",
    ):
        Catalogue.from_table(
            tmp_path,
            {"index": str(base_dir), "overrides": ["ruff"]},
            home=home,
        )
    via_table = Catalogue.from_table(
        tmp_path,
        {
            "index": str(base_dir),
            "records": str(local_dir),
            "overrides": ["ruff"],
        },
        home=home,
    )
    assert via_table.listed("ruff").versions == ("9.0.0",)
    assert via_table.source_of("ruff") == str(local_dir)
    # Disjoint layering with explicit base_source and overlay_source overrides.
    Record(
        "solo",
        kind="pypi",
        deltas=(RecordDelta(1, "1.0.0", "2026-01-01", {}, surface=_surface()),),
    ).save(tmp_path / "solo")
    overridden = Catalogue.layer(
        Catalogue.of_records(base_dir),
        Catalogue.of_records(tmp_path / "solo"),
        base_source="custom-base",
        overlay_source="custom-overlay",
    )
    assert overridden.source_of("ruff") == "custom-base"
    assert overridden.source_of("solo") == "custom-overlay"

    # Catalogue.from_table with explicit index override, missing records dir, and defaults.
    from livery.toolroom import DEFAULT_INDEX, index_label, records_source

    assert index_label({}) == DEFAULT_INDEX
    assert records_source({}, tmp_path) is None
    explicit_idx = Catalogue.from_table(tmp_path, {}, home=home, index=str(base_dir))
    assert explicit_idx.source_of("ruff") == str(base_dir)
    with pytest.raises(CatalogueError) as raised:
        Catalogue.from_table(
            tmp_path, {"index": str(base_dir), "records": "no-such-dir"}, home=home
        )
    assert raised.value.code == "invalid_config"


def test_lock_and_home_edge_cases_for_full_coverage(tmp_path: Path) -> None:
    from livery.strongroom import digest_of
    from livery.toolroom import Home

    # Empty hosts and empty tools round-trip cleanly.
    empty = Lock((), {})
    lock_file = tmp_path / "empty.lock"
    empty.save(lock_file)
    assert Lock.load(lock_file) == empty

    # Missing lock file raises LockError.
    with pytest.raises(LockError, match="not a lock"):
        Lock.load(tmp_path / "missing.lock")

    # Unknown keys at root, tool, and graph levels refuse clearly.
    with pytest.raises(LockError, match="unknown key"):
        Lock.loads("schema = 1\nhosts = []\nextra = 1\n[tools]\n")
    with pytest.raises(LockError, match="unknown key"):
        Lock.loads('schema = 1\nhosts = []\n[tools.ruff]\nversion = "1"\nextra = 1\n')
    with pytest.raises(LockError, match="the entry for ruff is not one"):
        Lock.loads('schema = 1\nhosts = []\n[tools.ruff]\nversion = "1"\nhosts = 5\n')
    with pytest.raises(LockError, match="unknown graph key"):
        Graph.from_table({"format": "pylock", "bogus": 1}, where="w")
    with pytest.raises(LockError, match="the graph is not one"):
        Graph.from_table({"format": "pylock", "digest": 1, "content": ""}, where="w")

    # Home.materialize_graph idempotency, unknown format fallback, and mismatch refusal.
    home = Home(tmp_path / "home")
    custom = Graph("custom", digest_of(b"abc"), "abc")
    first = home.materialize_graph(custom)
    assert first.name == f"custom-{custom.digest.encoded}"
    assert home.materialize_graph(custom) == first
    with pytest.raises(ValueError, match="graph digest mismatch"):
        home.materialize_graph(Graph("pylock", digest_of(b"a"), "b"))


def test_resolve_lock_exclude_newer_cooldown_and_refusals(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from livery.toolroom import Listed

    anchor = datetime(2026, 12, 7, 0, 0, 0, tzinfo=UTC)
    records = tmp_path / "records"
    # Tool with published-at timestamps across old, cooldown-excluded, and undated.
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "0.14.0",
                "2026-10-01",
                {},
                surface=_surface(),
                published_at="2026-10-01T00:00:00Z",
            ),
            RecordDelta(
                2,
                "0.15.0",
                "2026-12-01",
                {},
                surface=Surface(("Linux",), 1),
                published_at="2026-12-01T00:00:00Z",
            ),
        ),
    ).save(records)
    # Legacy tool with only calendar `date` (no published-at) + an undated version.
    Record(
        "legacy",
        kind="pypi",
        deltas=(
            RecordDelta(1, "1.0.0", "2026-10-15", {}, surface=_surface()),
            RecordDelta(2, "2.0.0", "2026-11-25", {}, surface=Surface(("Linux",), 1)),
            RecordDelta(3, "3.0.0", "", {}, surface=Surface(("Linux",), 1)),
        ),
    ).save(records)
    # Optional tool whose only version is newer than the cooldown.
    Record(
        "freshopt",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-12-05",
                {},
                surface=_surface(),
                published_at="2026-12-05T00:00:00Z",
            ),
        ),
    ).save(records)

    cat = Catalogue.of_records(records)
    lock = resolve_lock(
        cat,
        [
            Requirement.parse("ruff"),
            Requirement.parse("legacy"),
            Requirement.parse("freshopt?"),
        ],
        hosts=("linux-x64",),
        exclude_newer="30d",
        now=anchor,
    )
    # 0.15.0 (Dec 1) and 2.0.0/3.0.0 (Nov 25 / undated) are excluded by 30d cooldown.
    assert lock.tools["ruff"].version == "0.14.0"
    assert lock.tools["legacy"].version == "1.0.0"
    assert "freshopt" not in lock.tools

    # Existing held pin stands without churn when keep is passed.
    pinned = Lock(("linux-x64",), {"ruff": Locked("0.15.0")})
    kept_lock = resolve_lock(
        cat,
        [Requirement.parse("ruff")],
        hosts=("linux-x64",),
        keep=pinned,
        exclude_newer="30d",
        now=anchor,
    )
    assert kept_lock.tools["ruff"].version == "0.15.0"

    # Explicit naive datetime cutoff and blank string are handled cleanly.
    naive_lock = resolve_lock(
        cat,
        [Requirement.parse("ruff")],
        hosts=("linux-x64",),
        exclude_newer=datetime(2026, 11, 7, 0, 0, 0),
    )
    assert naive_lock.tools["ruff"].version == "0.14.0"
    blank_lock = resolve_lock(
        cat,
        [Requirement.parse("ruff")],
        hosts=("linux-x64",),
        exclude_newer="   ",
    )
    assert blank_lock.tools["ruff"].version == "0.15.0"

    # Floor requiring a too-new version refuses clearly naming cutoff and version.
    with pytest.raises(
        LockError,
        match=r"ruff: every matching version is excluded by exclude-newer"
        r" \(2026-11-07T00:00:00Z\); newest excluded is 0\.15\.0"
        r" \(2026-12-01T00:00:00Z\)",
    ):
        resolve_lock(
            cat,
            [Requirement.parse("ruff>=0.15")],
            hosts=("linux-x64",),
            exclude_newer="30d",
            now=anchor,
        )

    # Undated version only -> refused naming 'undated'.
    with pytest.raises(LockError, match=r"newest excluded is 3\.0\.0 \(undated\)"):
        resolve_lock(
            cat,
            [Requirement.parse("legacy>=3.0")],
            hosts=("linux-x64",),
            exclude_newer="30d",
            now=anchor,
        )

    # Malformed exclude_newer string raises LockError.
    with pytest.raises(LockError, match="unsupported duration unit"):
        resolve_lock(
            cat,
            [Requirement.parse("ruff")],
            hosts=("linux-x64",),
            exclude_newer="1m",
            now=anchor,
        )

    # Malformed published_at / date strings on a synthetic Listed return None cleanly.
    from livery.toolroom._lock import _version_timestamp

    bad_listed = Listed(
        "bad",
        "pypi",
        "",
        ("1.0", "2.0", "3.0"),
        {},
        published_at={"1.0": "not-a-timestamp", "2.0": "2026-10-01T00:00:00"},
        dates={"3.0": "not-a-date"},
    )
    assert _version_timestamp(bad_listed, "1.0") is None
    assert _version_timestamp(bad_listed, "2.0") == datetime(
        2026, 10, 1, 0, 0, 0, tzinfo=UTC
    )
    assert _version_timestamp(bad_listed, "3.0") is None


def test_resolve_lock_keep_records_note_when_kept_deployment_digest_moves(
    tmp_path: Path,
) -> None:
    """When a kept version's deployment digest moves in the catalogue, `Lock.notes` says so."""
    first_dir = tmp_path / "r1"
    Record(
        "tea",
        hosts=("linux-x64",),
        layout=Layout(entry_points=("tea",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"linux-x64": Artifact("https://example.test/tea-1.zip", "1" * 64)},
            ),
        ),
    ).save(first_dir)
    cat1 = Catalogue.of_records(first_dir)
    held = resolve_lock(cat1, [Requirement.parse("tea")], hosts=("linux-x64",))
    assert held.notes == ()

    second_dir = tmp_path / "r2"
    Record(
        "tea",
        hosts=("linux-x64",),
        layout=Layout(entry_points=("tea",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"linux-x64": Artifact("https://example.test/tea-2.zip", "2" * 64)},
            ),
        ),
    ).save(second_dir)
    cat2 = Catalogue.of_records(second_dir)
    updated = resolve_lock(
        cat2, [Requirement.parse("tea")], hosts=("linux-x64",), keep=held
    )
    assert updated.tools["tea"].version == "1.0.0"
    assert (
        updated.tools["tea"].hosts["linux-x64"] != held.tools["tea"].hosts["linux-x64"]
    )
    assert any(
        "tea 1.0.0: deployment digest moved in the catalogue for linux-x64" in note
        for note in updated.notes
    )


def test_resolve_lock_constraints_evict_kept_pin_and_refuse_env_mismatch(
    tmp_path: Path,
) -> None:
    """Constraints select matching versions, evict stale kept pins, and refuse bad env versions."""
    records_dir = tmp_path / "records"
    Record(
        "node",
        kind="pypi",
        deltas=tuple(
            RecordDelta(
                idx,
                ver,
                "2026-01-01",
                {},
                surface=_surface() if idx == 1 else Surface(("Linux",), 1, None, {}),
            )
            for idx, ver in enumerate(
                ("20.18.0", "22.9.0", "22.14.0", "23.1.0"), start=1
            )
        ),
    ).save(records_dir)
    cat = Catalogue.of_records(records_dir)

    first = resolve_lock(cat, [Requirement.parse("node>=22")], hosts=("linux-x64",))
    assert first.tools["node"].version == "23.1.0"

    tightened = resolve_lock(
        cat,
        [Requirement.parse("node>=22,<23", site="workshop.toml")],
        hosts=("linux-x64",),
        keep=first,
    )
    assert tightened.tools["node"].version == "22.14.0"

    with pytest.raises(
        LockError,
        match=r"node: environment version 23\.1\.0 does not satisfy node<23 \(workshop\.toml\)",
    ):
        resolve_lock(
            cat,
            [Requirement.parse("node<23", site="workshop.toml")],
            hosts=("linux-x64",),
            env_tools={"node": "23.1.0"},
        )

    opt_env = resolve_lock(
        cat,
        [Requirement.parse("node?<23", site="workshop.toml")],
        hosts=("linux-x64",),
        env_tools={"node": "23.1.0"},
    )
    assert "node" not in opt_env.tools
    assert any("does not satisfy node?<23" in note for note in opt_env.notes)
