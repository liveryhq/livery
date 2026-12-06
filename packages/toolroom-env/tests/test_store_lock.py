"""The catalogue and the lock: the refusals first, then resolution and the round trip."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import Digest, Entry
from livery.toolroom.env import (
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
THREE = ("linux-x64", "macos-arm", "windows-x64")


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
    assert Requirement.parse("ruff") == Requirement("ruff", "", "")
    assert Requirement.parse("ruff >= 0.16", site="here") == Requirement(
        "ruff", "0.16", "here"
    )
    assert str(Requirement.parse("git-cliff>=2.0")) == "git-cliff>=2.0"
    with pytest.raises(
        LockError, match=r"here: 'ruff==1' is not a requirement; spell it"
    ):
        Requirement.parse("ruff==1", site="here")
    with pytest.raises(LockError, match=r"a requirement: 'ruff<2'"):
        Requirement.parse("ruff<2")


def test_a_scope_names_platforms_or_host_keys_and_refuses_anything_else():
    # The refusals first: an empty scope, and a token that is neither.
    with pytest.raises(LockError, match=r"here: 'tea@' names no host after @"):
        Requirement.parse("tea@", site="here")
    with pytest.raises(
        LockError,
        match=r"'windwos' in 'tea@windwos' is neither a platform \(windows, macos,"
        r" linux\) nor a host key",
    ):
        Requirement.parse("tea@windwos")
    with pytest.raises(LockError, match=r"'plan9' in 'tea>=1@linux,plan9'"):
        Requirement.parse("tea>=1@linux,plan9")
    scoped = Requirement.parse("tea >= 1.1 @ windows, macos-arm", site="s")
    assert scoped == Requirement("tea", "1.1", "s", ("windows", "macos-arm"))
    assert str(scoped) == "tea>=1.1@windows,macos-arm"
    assert str(Requirement.parse("tea@linux")) == "tea@linux"
    # A platform means every locked host of it; a key means itself;
    # no scope means every locked host, in the lock's order.
    assert scoped.on(THREE) == ("macos-arm", "windows-x64")
    assert Requirement.parse("tea@windows").on(("linux-x64", "macos-arm")) == ()
    assert Requirement.parse("tea").on(THREE) == THREE


def test_an_optional_tool_absent_is_named_and_never_refused(tmp_path):
    # Not catalogued at all, an artifact missing on a host, a floor above
    # every version: an optional tool is left out where it cannot be
    # served, and the lock says so, never refuses.
    tea = _archive("tea", ("1.0.0", ("linux-x64", "macos-arm")))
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
    assert entry.optional and entry.on == ("linux-x64", "macos-arm")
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
    assert lock.tools["tea"].on == ("linux-x64", "macos-arm")
    with pytest.raises(LockError, match="no version has host windows-x64"):
        resolve_lock(catalogue, [Requirement("tea")], hosts=THREE)


def test_an_exclusion_scope_removes_its_hosts(tmp_path):
    tea = _archive("tea", ("1.0.0", THREE))
    catalogue = Catalogue.of_records(_records(tmp_path, tea))
    lock = resolve_lock(
        catalogue, [Requirement.parse("tea@!windows", site="s")], hosts=THREE
    )
    assert lock.tools["tea"].on == ("linux-x64", "macos-arm")
    lock = resolve_lock(
        catalogue,
        [Requirement.parse("tea@linux,macos,!macos-arm", site="s")],
        hosts=THREE,
    )
    assert lock.tools["tea"].on == ("linux-x64",)


def test_a_scoped_tool_is_locked_on_its_hosts_alone(tmp_path):
    tea = _archive("tea", ("1.0.0", THREE), ("1.1.0", ("linux-x64", "macos-arm")))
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
    assert lock.tools["tea"].on == ("linux-x64", "macos-arm")
    assert set(lock.tools["tea"].hosts) == {"linux-x64", "macos-arm"}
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
        hosts=("linux-x64", "macos-arm"),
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
        path.read_text().replace('on = ["linux-x64"]', 'on = ["linux-arm"]')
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
    with pytest.raises(CatalogueError, match=r"no record of black"):
        catalogue.listed("black")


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
                Requirement("ruff", "0.16", "packages/a"),
                Requirement("ruff", "9.0", "workshop.toml"),
            ],
            hosts=THREE,
        )


def test_a_host_no_eligible_version_has_refuses_naming_the_first_that_has_it(
    tmp_path,
):
    lost = _archive(
        "tea",
        ("1.0.0", THREE),
        ("1.1.0", ("linux-x64", "macos-arm")),  # Windows lost from 1.1.0 on
        ("1.2.0", ("linux-x64", "macos-arm")),
    )
    catalogue = Catalogue.of_records(_records(tmp_path, lost))
    with pytest.raises(
        LockError,
        match=r"tea: no version satisfying tea>=1.1 has host windows-x64; the first"
        r" version that has it is 1.0.0",
    ):
        resolve_lock(catalogue, [Requirement("tea", "1.1", "s")], hosts=THREE)
    # A host no version has at all is named as such...
    with pytest.raises(LockError, match=r"tea: no version has host linux-arm"):
        resolve_lock(catalogue, [Requirement("tea")], hosts=("linux-arm",))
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
    with pytest.raises(LockError, match=r"hosts outside the six"):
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
    from livery.toolroom.env import Home

    home = Home(tmp_path / "home")
    with pytest.raises(CatalogueError, match=r"no pointer can be read"):
        Catalogue.of_index(str(tmp_path / "nowhere"), home=home)
    index = tmp_path / "index"
    index.mkdir()
    (index / "pointer.json").write_text('{"schema": 1, "tools": {"ruff": "x"}}')
    with pytest.raises(
        CatalogueError, match=r"the pointer's entry for ruff is not one"
    ):
        Catalogue.of_index(str(index), home=home)
    (index / "pointer.json").write_text('{"schema": 2, "tools": {}}')
    with pytest.raises(CatalogueError, match=r"not a pointer document of schema 1"):
        Catalogue.of_index(str(index), home=home)


# --- resolution -------------------------------------------------------------------


def test_the_lock_takes_the_newest_version_that_satisfies_and_resolves_everywhere(
    tmp_path,
):
    tea = _archive(
        "tea",
        ("0.9.0", THREE),
        ("1.0.0", THREE),
        ("1.1.0", ("linux-x64", "macos-arm")),  # Windows lost at 1.1.0
    )
    catalogue = Catalogue.of_records(
        _records(tmp_path, tea, _delegated("ruff", "0.15.0", "0.16.4"))
    )
    lock = resolve_lock(
        catalogue,
        [
            Requirement("ruff", "0.15", "kind python"),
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
        catalogue, [Requirement("tea")], hosts=("linux-x64", "macos-arm")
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
        catalogue, [Requirement("ruff", "0.15")], hosts=THREE, keep=held
    )
    assert kept.tools["ruff"].version == "0.16.0"  # stands
    assert "ty" not in kept.tools  # nothing requires it any more
    moved = resolve_lock(
        catalogue,
        [Requirement("ruff", "0.15")],
        hosts=THREE,
        keep=held,
        upgrade=("ruff",),
    )
    assert moved.tools["ruff"].version == "0.16.4"
    # A kept version below a new floor moves without being asked.
    raised = resolve_lock(
        catalogue, [Requirement("ruff", "0.16.4")], hosts=THREE, keep=held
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
    from livery.toolroom.env import Home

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


def test_the_catalogue_reads_the_same_deployments_from_the_records_and_the_index(
    tmp_path,
):
    """The authoring site's lock names what a consumer fetches from the index.

    The deployment digests agree by construction.
    """
    from livery.strongroom import Entry, Store, Tree, canonical
    from livery.toolroom.env import Home

    tea = _archive("tea", ("1.0.0", THREE), ("1.1.0", ("linux-x64",)))
    root = _records(tmp_path, tea, _delegated("ruff", "0.16.4"))
    from_records = Catalogue.of_records(root)

    # An index laid out as the build lays it out: tool, versions, hosts.
    index = tmp_path / "index"
    store = Store.create(index)

    def blob(name: str, value: Any) -> Entry:
        data = canonical(value)
        return Entry(name, "blob", store.put(data), len(data))

    def tree(name: str, entries: list[Entry]) -> Entry:
        data = Tree.of(entries).encode()
        return Entry(name, "tree", store.put(data), len(data))

    pointer: dict[str, object] = {}
    for record in (tea, _delegated("ruff", "0.16.4")):
        entries = [
            blob("tool", record.to_json()),
            blob("versions", list(record.versions)),
        ]
        for delta in record.deltas:
            parts = []
            if delta.hosts:
                parts.append(
                    tree(
                        "hosts",
                        [
                            blob(host, resolve(record, delta.version, host).to_json())
                            for host in delta.hosts
                        ],
                    )
                )
            entries.append(tree(delta.version, parts))
        top = tree(record.name, entries)
        pointer[record.name] = {"tree": str(top.digest), "record": "x"}
    (index / "pointer.json").write_text(json.dumps({"schema": 1, "tools": pointer}))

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
        match=r"tea 1\.1\.0: no host macos-arm; the version has linux-x64",
    ):
        from_index.deployment("tea", "1.1.0", "macos-arm")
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
    from livery.strongroom import Entry, canonical

    data = canonical(value)
    return Entry(name, "blob", store.put(data), len(data))


def _tree_entry(store: Any, name: str, entries: list[Any]) -> Any:
    from livery.strongroom import Entry, Tree

    data = Tree.of(entries).encode()
    return Entry(name, "tree", store.put(data), len(data))


def _pointer(index: Path, tools: dict[str, Any]) -> None:
    (index / "pointer.json").write_text(json.dumps({"schema": 1, "tools": tools}))


def test_an_index_version_whose_reading_is_off_its_shape_is_refused(tmp_path):
    """A version listed as read still refuses when its blobs are not a reading.

    The tree may lack the version's entry, a blob may not parse, or it
    may parse to something other than an object; each names the tool,
    the version and the fault.
    """
    from livery.toolroom.env import Home

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    axis = _delegated("ruff", "1.0.0").to_json()
    raw = b"not json"
    broken = Entry("surface", "blob", store.put(raw), len(raw))
    about = {"help": "", "platforms": ["Linux"], "extractor": 1, "absent": {}}
    top = _tree_entry(
        store,
        "ruff",
        [
            _blob(store, "tool", axis),
            _blob(store, "versions", ["1.0.0", "1.1.0", "1.2.0"]),
            _tree_entry(store, "1.0.0", [_blob(store, "observation", about), broken]),
            _tree_entry(
                store,
                "1.1.0",
                [_blob(store, "observation", about), _blob(store, "surface", [])],
            ),
        ],
    )
    _pointer(index, {"ruff": {"tree": str(top.digest), "record": "x"}})
    catalogue = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    with pytest.raises(CatalogueError, match=r"ruff 1.0.0: the surface cannot be read"):
        catalogue.observation("ruff", "1.0.0")
    with pytest.raises(CatalogueError, match=r"ruff 1.1.0: the surface is not one"):
        catalogue.observation("ruff", "1.1.0")
    with pytest.raises(CatalogueError, match=r"ruff 1.2.0: the tree has no entry"):
        catalogue.observation("ruff", "1.2.0")


def test_an_index_whose_trees_are_off_their_shape_refuses_naming_the_tool(tmp_path):
    """Each refusal lands when the tool, or its version, is asked for.

    The catalogue reads on demand, and the pointer alone opens it.
    """
    from livery.toolroom.env import Home

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    home = Home(tmp_path / "home")
    missing = "sha256:" + "0" * 64

    # A tree the pointer names and no source holds.
    _pointer(index, {"ruff": {"tree": missing, "record": "x"}})
    with pytest.raises(
        CatalogueError, match=r"index ruff: the tree sha256:0+ cannot be read"
    ):
        Catalogue.of_index(str(index), home=home).listed("ruff")

    # A tool's tree with no tool or versions blob.
    bare = _tree_entry(store, "ruff", [])
    _pointer(index, {"ruff": {"tree": str(bare.digest), "record": "x"}})
    with pytest.raises(CatalogueError, match=r"names no tool or versions"):
        Catalogue.of_index(str(index), home=Home(tmp_path / "home2")).listed("ruff")

    # A tool blob that is not a record's axis.
    odd = _tree_entry(
        store, "ruff", [_blob(store, "tool", {"nope": 1}), _blob(store, "versions", [])]
    )
    _pointer(index, {"ruff": {"tree": str(odd.digest), "record": "x"}})
    with pytest.raises(CatalogueError, match=r"the tool's axis cannot be read"):
        Catalogue.of_index(str(index), home=Home(tmp_path / "home3")).listed("ruff")

    # A versions blob that is not a list of strings.
    axis = _delegated("ruff", "1.0.0").to_json()
    listed = _tree_entry(
        store, "ruff", [_blob(store, "tool", axis), _blob(store, "versions", [1])]
    )
    _pointer(index, {"ruff": {"tree": str(listed.digest), "record": "x"}})
    with pytest.raises(
        CatalogueError, match=r"the versions blob is not a list of strings"
    ):
        Catalogue.of_index(str(index), home=Home(tmp_path / "home4")).listed("ruff")

    # A version the versions blob names and the tree lacks.
    gap = _tree_entry(
        store, "ruff", [_blob(store, "tool", axis), _blob(store, "versions", ["1.0.0"])]
    )
    _pointer(index, {"ruff": {"tree": str(gap.digest), "record": "x"}})
    with pytest.raises(CatalogueError, match=r"the tree has no entry for 1\.0\.0"):
        Catalogue.of_index(str(index), home=Home(tmp_path / "home5")).listed(
            "ruff"
        ).hosts["1.0.0"]


def test_a_deployment_the_source_cannot_serve_refuses_naming_it(tmp_path):
    from livery.strongroom import Digest as _Digest
    from livery.toolroom.env import Home

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    tea = _archive("tea", ("1.0.0", THREE))
    gone = _Digest.parse("sha256:" + "1" * 64)
    hosts = _tree_entry(
        store,
        "hosts",
        [
            _blob(store, "linux-x64", resolve(tea, "1.0.0", "linux-x64").to_json()),
        ],
    )
    # The pointer's tree names a host blob the store never landed.
    from livery.strongroom import Entry

    version = _tree_entry(
        store,
        "1.0.0",
        [
            Entry(
                "hosts",
                "tree",
                store.put(
                    __import__("livery.strongroom", fromlist=["Tree"])
                    .Tree.of([Entry("windows-x64", "blob", gone, 1)])
                    .encode()
                ),
                1,
            )
        ],
    )
    del hosts
    top = _tree_entry(
        store,
        "tea",
        [
            _blob(store, "tool", tea.to_json()),
            _blob(store, "versions", ["1.0.0"]),
            version,
        ],
    )
    _pointer(index, {"tea": {"tree": str(top.digest), "record": "x"}})
    catalogue = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    assert catalogue.tools["tea"].hosts == {"1.0.0": {"windows-x64": gone}}
    with pytest.raises(
        CatalogueError,
        match=r"tea 1\.0\.0 windows-x64: the deployment sha256:1+ cannot be read",
    ):
        catalogue.deployment("tea", "1.0.0", "windows-x64")


def test_a_records_directory_skips_what_is_not_a_record(tmp_path):
    root = _records(tmp_path, _delegated("ruff", "1.0.0"))
    (root / "notes").mkdir()
    (root / "README.md").write_text("records")
    assert list(Catalogue.of_records(root).tools) == ["ruff"]


def test_a_published_index_is_read_by_url_through_an_http_source(tmp_path, monkeypatch):
    """The pointer comes over HTTP and the objects through an HTTP source.

    The pointer's fetch is faked and the source's kind asserted, since no
    server serves the layout in a test.
    """
    from livery.strongroom import HttpSource
    from livery.toolroom.env import Home, _catalogue, _engine

    served = json.dumps({"schema": 1, "tools": {}}).encode("utf-8")
    asked: list[str] = []

    def download(url: str) -> bytes:
        asked.append(url)
        return served

    monkeypatch.setattr(_engine, "download", download)
    catalogue = Catalogue.of_index(
        "https://x.test/index/", home=Home(tmp_path / "home")
    )
    assert catalogue.tools == {} and asked == ["https://x.test/index/pointer.json"]
    assert isinstance(_catalogue._source_of("https://x.test/index"), HttpSource)


def test_an_observation_is_read_from_the_index_and_refused_for_a_version_never_read(
    tmp_path,
):
    from livery.toolroom.env import Home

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
    read = _tree_entry(
        store,
        "1.0.0",
        [_blob(store, "observation", about), _blob(store, "surface", surface)],
    )
    top = _tree_entry(
        store,
        "ruff",
        [
            _blob(store, "tool", axis),
            _blob(store, "versions", ["1.0.0", "1.1.0"]),
            read,
            _tree_entry(store, "1.1.0", []),  # downloaded, never read
        ],
    )
    _pointer(index, {"ruff": {"tree": str(top.digest), "record": "x"}})
    catalogue = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    observed = catalogue.observation("ruff", "1.0.0")
    assert observed.version == "1.0.0"
    assert observed.platforms == ("Linux", "macOS")
    assert observed.help == "Ruff."
    assert "fix" in observed.verbs[""]["options"]
    with pytest.raises(CatalogueError, match=r"ruff 1.1.0: the version was never read"):
        catalogue.observation("ruff", "1.1.0")
    with pytest.raises(
        CatalogueError, match=r"ruff 9.9.9: never read; the versions read"
    ):
        catalogue.observation("ruff", "9.9.9")
    with pytest.raises(CatalogueError, match=r"no record of black"):
        catalogue.observation("black", "1.0.0")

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
    with pytest.raises(
        CatalogueError, match=r"ruff 2.0.0: never read; the versions read"
    ):
        Catalogue.of_records(records).observation("ruff", "2.0.0")


def test_the_index_is_read_on_demand_a_tool_and_a_version_at_a_time(tmp_path):
    """Opening the catalogue reads the pointer alone.

    A tool's tree is read when the tool is asked for and a version's
    hosts when they are, so a version tree nobody asks for can be
    missing without a refusal.
    """
    from livery.toolroom.env import Home

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    from livery.strongroom import Link
    from livery.toolroom.env import read_pointer

    axis = _delegated("ruff", "1.0.0").to_json()
    missing = "sha256:" + "2" * 64
    # A version tree as the build lays it out, a link among the members: the
    # observation blob is not hosts, and a link is not a host.
    deployed = _tree_entry(
        store,
        "1.0.0",
        [
            _blob(store, "observation", {"who": "x"}),
            _tree_entry(
                store,
                "hosts",
                [_blob(store, "linux-x64", {"d": 1}), Link("aside", "linux-x64")],
            ),
        ],
    )
    top = _tree_entry(
        store,
        "ruff",
        [
            _blob(store, "tool", axis),
            _blob(store, "versions", ["1.0.0", "1.1.0"]),
            deployed,
            Entry("1.1.0", "tree", Digest.parse(missing), 3),
        ],
    )
    stubs = _tree_entry(
        store, "ruff", [_blob(store, "1.0.0", "stub"), Link("latest", "1.0.0")]
    )
    _pointer(
        index,
        {
            "ruff": {
                "tree": str(top.digest),
                "record": "x",
                "stubs": str(stubs.digest),
            },
            "gone": {"tree": missing, "record": "x"},
        },
    )
    assert read_pointer(str(index))["schema"] == 1
    with pytest.raises(CatalogueError, match=r"no pointer can be read"):
        read_pointer(str(tmp_path / "nowhere"))
    catalogue = Catalogue.of_index(str(index), home=Home(tmp_path / "home"))
    assert sorted(catalogue.tools) == ["gone", "ruff"]  # the pointer's names
    listed = catalogue.listed("ruff")
    assert listed.versions == ("1.0.0", "1.1.0")
    assert list(listed.hosts) == ["1.0.0", "1.1.0"] and len(listed.hosts) == 2
    assert list(listed.hosts["1.0.0"]) == ["linux-x64"]  # the link is no host
    with pytest.raises(CatalogueError, match=r"ruff 1.1.0: the tree sha256:2+ cannot"):
        listed.hosts["1.1.0"]
    with pytest.raises(KeyError):
        listed.hosts["9.9.9"]
    assert catalogue.listed("ruff") is listed  # read once
    with pytest.raises(
        CatalogueError, match=r"gone: the tree sha256:2+ cannot be read"
    ):
        catalogue.listed("gone")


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

    from livery.toolroom.env import BUILD_FILE, build_current, tree_fingerprint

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
    (index / "pointer.json").write_text('{"schema": 1, "tools": {}}')
    for off_shape in ("not json", "[]", '{"schema": 1}', '{"records": {"path": 3}}'):
        (index / BUILD_FILE).write_text(off_shape)
        assert build_current(index) is False, off_shape
    document = {
        "schema": 1,
        "records": {"path": str(records), "fingerprint": tree_fingerprint([records])},
    }
    (index / BUILD_FILE).write_text(json.dumps(document))
    assert build_current(index) is True
    (records / "extra.jsonl").write_text("{}")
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


def test_a_catalogue_read_roots_the_tools_tree_so_a_sweep_keeps_it(tmp_path):
    """The records, versions and surfaces a read fetched survive the store's sweep.

    They reach the home's store by digest and nothing names them, so a
    sweep would evict them and the next read would fetch them all again,
    which on a runner is the entry every job paid. The read names the
    tree under `tools/index/<name>`, and a pointer naming another tree
    moves the ref.
    """
    from livery.toolroom.env import TOOLS, Home

    store = _index_store(tmp_path)
    index = tmp_path / "index"
    axis = _delegated("ruff", "1.0.0").to_json()
    about = {"help": "", "platforms": ["Linux"], "extractor": 1, "absent": {}}

    def _top(versions: list[str]) -> Any:
        return _tree_entry(
            store,
            "ruff",
            [
                _blob(store, "tool", axis),
                _blob(store, "versions", versions),
                *(
                    _tree_entry(
                        store,
                        version,
                        [
                            _blob(store, "observation", about),
                            _blob(store, "surface", []),
                        ],
                    )
                    for version in versions
                ),
            ],
        )

    top = _top(["1.0.0"])
    _pointer(index, {"ruff": {"tree": str(top.digest), "record": "x"}})
    home = Home(tmp_path / "home")
    Catalogue.of_index(str(index), home=home).listed("ruff")
    kept = home.open_store()
    assert kept.ref(TOOLS, "index/ruff") == top.digest
    orphan = kept.land(b"an archive nothing names").digest
    kept.sweep()
    assert kept.state(top.digest) == "present"
    assert kept.state(orphan) != "present"
    # The same pointer writes nothing; a pointer naming another tree moves the ref.
    Catalogue.of_index(str(index), home=home).listed("ruff")
    assert kept.ref(TOOLS, "index/ruff") == top.digest
    moved = _top(["1.0.0", "1.1.0"])
    _pointer(index, {"ruff": {"tree": str(moved.digest), "record": "x"}})
    Catalogue.of_index(str(index), home=home).listed("ruff")
    assert kept.ref(TOOLS, "index/ruff") == moved.digest


def test_home_open_store_survives_concurrent_create_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two processes racing to create a fresh store both open it cleanly."""
    from livery.strongroom import ManifestError, Store
    from livery.toolroom.env import Home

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

    Covers all four lazy read paths (tool tree, version hosts, deployment
    blob, and observation/surface blobs) as well as refusals when the
    pointer has not moved, cannot be re-read, or is still missing after
    one refresh.
    """
    from livery.strongroom import Digest, Entry
    from livery.toolroom.env import Deployment, Home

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

    def _build_tree(
        about: dict[str, Any], dep: dict[str, Any], surface: dict[str, Any]
    ) -> tuple[Entry, ...]:
        dep_blob = _blob(store, "linux-x64", dep)
        hosts_tree = _tree_entry(store, "hosts", [dep_blob])
        obs_blob = _blob(store, "observation", about)
        surf_blob = _blob(store, "surface", surface)
        ver_tree = _tree_entry(store, "1.0.0", [hosts_tree, obs_blob, surf_blob])
        top = _tree_entry(
            store,
            "ruff",
            [_blob(store, "tool", axis), _blob(store, "versions", ["1.0.0"]), ver_tree],
        )
        return top, ver_tree, dep_blob, surf_blob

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
    old_top, _old_ver, _old_dep, _old_surf = _build_tree(about_old, dep_old, surf_old)
    new_top, _new_ver, _new_dep, _new_surf = _build_tree(about_new, dep_new, surf_new)

    def _evict(digest: Digest) -> None:
        store.object_path(digest).unlink(missing_ok=True)

    # 1. Missing tool tree -> pointer moved -> listed() refreshes and succeeds.
    _pointer(index, {"ruff": {"tree": str(old_top.digest), "record": "old"}})
    cat = Catalogue.of_index(str(index), home=Home(tmp_path / "h1"))
    _evict(old_top.digest)
    _pointer(index, {"ruff": {"tree": str(new_top.digest), "record": "new"}})
    assert cat.listed("ruff").versions == ("1.0.0",)

    # 2. Tool tree already read, then version tree evicted -> _LazyHosts refreshes.
    old_top2, old_ver2, _old_dep2, _old_surf2 = _build_tree(
        about_old, dep_old, surf_old
    )
    _pointer(index, {"ruff": {"tree": str(old_top2.digest), "record": "old"}})
    cat2 = Catalogue.of_index(str(index), home=Home(tmp_path / "h2"))
    listed2 = cat2.listed("ruff")
    _evict(old_ver2.digest)
    _pointer(index, {"ruff": {"tree": str(new_top.digest), "record": "new"}})
    assert "linux-x64" in listed2.hosts["1.0.0"]

    # 3. Hosts already read, then deployment blob evicted -> deployment() refreshes.
    old_top3, _old_ver3, old_dep3, _old_surf3 = _build_tree(
        about_old, dep_old, surf_old
    )
    _pointer(index, {"ruff": {"tree": str(old_top3.digest), "record": "old"}})
    cat3 = Catalogue.of_index(str(index), home=Home(tmp_path / "h3"))
    assert "linux-x64" in cat3.listed("ruff").hosts["1.0.0"]
    _evict(old_dep3.digest)
    _pointer(index, {"ruff": {"tree": str(new_top.digest), "record": "new"}})
    assert cat3.deployment("ruff", "1.0.0", "linux-x64").sha256 == "b" * 64

    # 4. Version tree evicted before observation() -> refreshes on tree miss.
    old_top4, old_ver4, _old_dep4, _old_surf4 = _build_tree(
        about_old, dep_old, surf_old
    )
    _pointer(index, {"ruff": {"tree": str(old_top4.digest), "record": "old"}})
    cat4 = Catalogue.of_index(str(index), home=Home(tmp_path / "h4"))
    cat4.listed("ruff")
    _evict(old_ver4.digest)
    _pointer(index, {"ruff": {"tree": str(new_top.digest), "record": "new"}})
    assert cat4.observation("ruff", "1.0.0").version == "1.0.0"

    # 5. Surface blob evicted before observation() -> refreshes on blob miss.
    old_top5, _old_ver5, _old_dep5, old_surf5 = _build_tree(
        about_old, dep_old, surf_old
    )
    _pointer(index, {"ruff": {"tree": str(old_top5.digest), "record": "old"}})
    cat5 = Catalogue.of_index(str(index), home=Home(tmp_path / "h5"))
    cat5.listed("ruff")
    _evict(old_surf5.digest)
    _pointer(index, {"ruff": {"tree": str(new_top.digest), "record": "new"}})
    assert cat5.observation("ruff", "1.0.0").version == "1.0.0"

    # 6. Refusal paths: pointer unchanged or unreadable names stale-index cause.
    missing_digest = Digest("sha256", "0" * 64)
    broken_axis = _tree_entry(
        store,
        "ruff",
        [
            Entry("tool", "blob", missing_digest, 0),
            _blob(store, "versions", ["1.0.0"]),
        ],
    )
    _pointer(index, {"ruff": {"tree": str(broken_axis.digest), "record": "bad"}})
    cat6 = Catalogue.of_index(str(index), home=Home(tmp_path / "h6"))
    with pytest.raises(CatalogueError, match="the tool index may have moved"):
        cat6.listed("ruff")
    # Second call does not loop or re-refresh the same tool.
    with pytest.raises(CatalogueError, match="the tool index may have moved"):
        cat6.listed("ruff")

    # Missing deployment with unchanged pointer names stale-index cause.
    old_top7, old_ver7, old_dep7, _old_surf7 = _build_tree(about_old, dep_old, surf_old)
    _pointer(index, {"ruff": {"tree": str(old_top7.digest), "record": "old"}})
    cat7 = Catalogue.of_index(str(index), home=Home(tmp_path / "h7"))
    assert "linux-x64" in cat7.listed("ruff").hosts["1.0.0"]
    _evict(old_dep7.digest)
    with pytest.raises(CatalogueError, match="the tool index may have moved"):
        cat7.deployment("ruff", "1.0.0", "linux-x64")

    # Missing version tree before observation() with unchanged pointer refuses cleanly.
    _evict(old_ver7.digest)
    cat8 = Catalogue.of_index(str(index), home=Home(tmp_path / "h8"))
    cat8.listed("ruff")
    with pytest.raises(CatalogueError, match="the tool index may have moved"):
        cat8.observation("ruff", "1.0.0")

    # Missing surface blob with unreadable pointer on refresh refuses cleanly.
    old_top9, _old_ver9, _old_dep9, old_surf9 = _build_tree(
        about_old, dep_old, surf_old
    )
    _evict(old_surf9.digest)
    _pointer(index, {"ruff": {"tree": str(old_top9.digest), "record": "old"}})
    cat9 = Catalogue.of_index(str(index), home=Home(tmp_path / "h9"))
    cat9.listed("ruff")
    (index / "pointer.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(CatalogueError, match="the tool index may have moved"):
        cat9.observation("ruff", "1.0.0")


def test_catalogue_retries_transient_http_fetches_and_stops_on_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry transient HTTP skips in `_read_object` and fail fast on HTTP 404."""
    from livery.strongroom import MissingObject
    from livery.toolroom.env import Home, _catalogue, _fetch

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
        return store.object_path(digest)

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
    from livery.toolroom.env import Home, _catalogue, _fetch

    pauses: list[float] = []
    monkeypatch.setattr(_fetch, "sleep", pauses.append)
    assert not _catalogue._not_found_skip([])
    assert not _catalogue._not_found_skip(["skipped http https://x: HTTP 503"])
    assert _catalogue._not_found_skip(["skipped http https://x: HTTP 404"])

    # Build a tiny index tree in a local store and serve it behind a mocked HTTP source.
    from livery.strongroom import Entry, Tree

    source_store = Home(tmp_path / "remote").open_store()
    tool_blob = source_store.land(
        json.dumps(
            {
                "name": "ruff",
                "description": "linter",
                "kind": "pypi",
                "hosts": ["linux-x64"],
            }
        ).encode()
    ).digest
    versions_blob = source_store.land(json.dumps(["1.0.0"]).encode()).digest
    obs_blob = source_store.land(
        json.dumps(
            {"date": "2026-12-03", "platforms": ["Linux"], "help": "ruff"}
        ).encode()
    ).digest
    surf_blob = source_store.land(json.dumps({"": {"help": "ruff"}}).encode()).digest
    hosts_tree = source_store.put(Tree(()).encode())
    ver_tree = source_store.put(
        Tree(
            (
                Entry("hosts", "tree", hosts_tree, 0),
                Entry("observation", "blob", obs_blob, 0),
                Entry("surface", "blob", surf_blob, 0),
            )
        ).encode()
    )
    tool_tree = source_store.put(
        Tree(
            (
                Entry("1.0.0", "tree", ver_tree, 0),
                Entry("tool", "blob", tool_blob, 0),
                Entry("versions", "blob", versions_blob, 0),
            )
        ).encode()
    )
    tools_entries: dict[str, dict[str, Any]] = {"ruff": {"tree": str(tool_tree)}}
    pointer: dict[str, Any] = {"schema": 1, "tools": tools_entries}

    local_store = Home(tmp_path / "local").open_store()
    skips: list[str] = []
    attempts = 0

    def propagating_fetch(digest: Digest) -> Path:
        nonlocal attempts
        if digest == surf_blob and attempts == 0:
            attempts += 1
            skips.append("skipped http https://index.test: HTTP 404")
            raise MissingObject(str(digest))
        return source_store.object_path(digest)

    monkeypatch.setattr(local_store, "fetch", propagating_fetch)
    monkeypatch.setattr(_catalogue, "_read_pointer", lambda src: pointer)

    lazy = _catalogue._LazyTools(
        local_store,
        dict(tools_entries),
        "https://index.test",
        retry_http=True,
        skips=skips,
    )
    cat = Catalogue(lazy, {}, local_store)
    observed = cat.observation("ruff", "1.0.0")
    assert observed.version == "1.0.0"
    assert attempts == 1 and pauses == [_fetch.BACKOFF]

    # When the object never propagates, retries stop cleanly after TRIES - 1 pauses.
    pauses.clear()
    skips_always: list[str] = []
    local_store2 = Home(tmp_path / "local2").open_store()

    def always_404(digest: Digest) -> Path:
        skips_always.append("skipped http https://index.test: HTTP 404")
        raise MissingObject(str(digest))

    monkeypatch.setattr(local_store2, "fetch", always_404)
    lazy2 = _catalogue._LazyTools(
        local_store2,
        dict(tools_entries),
        "https://index.test",
        retry_http=True,
        skips=skips_always,
    )
    cat2 = Catalogue(lazy2, {}, local_store2)
    with pytest.raises(CatalogueError, match="cannot be read"):
        cat2.listed("ruff")
    assert pauses == [_fetch.BACKOFF * i for i in range(1, _fetch.TRIES)]

    # `_LazyHosts` also retries when a version's hosts tree returns HTTP 404 once.
    pauses.clear()
    skips_hosts: list[str] = []
    local_store3 = Home(tmp_path / "local3").open_store()
    host_attempts = 0

    def propagating_hosts(digest: Digest) -> Path:
        nonlocal host_attempts
        if digest == hosts_tree and host_attempts == 0:
            host_attempts += 1
            skips_hosts.append("skipped http https://index.test: HTTP 404")
            raise MissingObject(str(digest))
        return source_store.object_path(digest)

    monkeypatch.setattr(local_store3, "fetch", propagating_hosts)
    lazy3 = _catalogue._LazyTools(
        local_store3,
        dict(tools_entries),
        "https://index.test",
        retry_http=True,
        skips=skips_hosts,
    )
    cat3 = Catalogue(lazy3, {}, local_store3)
    assert dict(cat3.listed("ruff").hosts["1.0.0"]) == {}
    assert host_attempts == 1 and pauses == [_fetch.BACKOFF]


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
    from livery.toolroom.env import Home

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
    from livery.toolroom.env import DEFAULT_INDEX, index_label, records_source

    assert index_label({}) == DEFAULT_INDEX
    assert records_source({}, tmp_path) is None
    explicit_idx = Catalogue.from_table(tmp_path, {}, home=home, index=str(base_dir))
    assert explicit_idx.source_of("ruff") == str(base_dir)
    with pytest.raises(CatalogueError, match="is not a directory"):
        Catalogue.from_table(
            tmp_path, {"index": str(base_dir), "records": "no-such-dir"}, home=home
        )


def test_lock_and_home_edge_cases_for_full_coverage(tmp_path: Path) -> None:
    from livery.strongroom import digest_of
    from livery.toolroom.env import Home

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
