"""The engine: refusals and fallbacks first, then installs, links, deltas, mirrors."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import Digest, FolderSource
from livery.toolroom import (
    Artifact,
    Event,
    Home,
    Layout,
    Record,
    RecordDelta,
    RecordError,
    Store,
    StoreError,
    _engine,
    resolve,
)
from toolroom_archives import make_tar, make_zip, sha

HOST = "linux-x64"
OTHER = "macos-arm64"
# The fixtures are Linux-shaped; on Windows the engine judges an
# executable by its suffix, so the fixtures carry one there.
EXE = ".exe" if sys.platform == "win32" else ""


def _record(
    name: str,
    artifacts: dict[str, bytes],
    *,
    kind: str = "download",
    root: str = "",
    file: str = "",
    format: str = "",
    paths: tuple[str, ...] = ("bin",),
    env: dict[str, str] | None = None,
    shims: dict[str, str] | None = None,
    version: str = "1.0.0",
    entry_points: tuple[str, ...] | None = None,
) -> Record:
    """A record tracking one *version* with one artifact per host in *artifacts*.

    The entry points default to the one executable the test archives
    carry: `bin/<name>` when `bin` is on PATH, else `<name>` at the top,
    the binary's `exe` for a binary.
    """
    if entry_points is None:
        if file:
            entry_points = (file,)
        elif "bin" in paths and root:
            entry_points = (f"bin/{name}{EXE}",)
        elif "bin" in paths:
            entry_points = (f"{name}-{version}/bin/{name}{EXE}",)
        else:
            entry_points = (f"{name}{EXE}",)
    found = {
        host: Artifact(f"https://origin.test/{name}/{version}/{host}.zip", sha(data))
        for host, data in artifacts.items()
    }
    layout = Layout(
        root=root or None,
        file=file or None,
        format=format or None,
        entry_points=entry_points,
        paths=paths or None,
        env=env or None,
        shims=shims or None,
    )
    return Record(
        name,
        kind=kind,
        hosts=tuple(artifacts),
        layout=layout,
        deltas=(RecordDelta(1, version, "", found),),
    )


@pytest.fixture
def origin(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """The origin's bytes by URL; the download seam reads them, never the network."""
    served: dict[str, bytes] = {}

    def download(url: str) -> bytes:
        if url not in served:
            raise OSError(f"no such origin {url}")
        return served[url]

    monkeypatch.setattr(_engine, "download", download)
    return served


def _serve(origin: dict[str, bytes], spec: Record, artifacts: dict[str, bytes]) -> None:
    for host, data in artifacts.items():
        origin[spec.deltas[-1].artifacts[host].url] = data


@pytest.fixture
def home(tmp_path: Path) -> Home:
    return Home(tmp_path / "home")


def _tool(name: str = "tool") -> tuple[dict[str, bytes], bytes]:
    data = make_zip(
        {
            f"{name}-1.0.0/bin/{name}{EXE}": b"#!/bin/sh\necho hi\n",
            f"{name}-1.0.0/README": b"r",
        },
        executable=(f"{name}-1.0.0/bin/{name}{EXE}",),
    )
    return {HOST: data, OTHER: data + b"\n"}, data


# --- refusals and fallbacks first ------------------------------------------


def test_a_host_no_spec_names_and_a_delegated_kind_are_refused(home: Home) -> None:
    with pytest.raises(StoreError, match="host 'plan9-mips' is not one of"):
        Store(home, host="plan9-mips")
    store = Store(home, host=HOST)
    artifacts, _ = _tool()
    with pytest.raises(RecordError, match="kind 'python' is not one of"):
        _record("bunx", artifacts, kind="python")
    with pytest.raises(StoreError, match=r"tool: a download needs its deployment"):
        store.supply("tool", "download", "1.0.0")
    with pytest.raises(StoreError, match=r"bunx: kind 'python' is delegated"):
        store.supply("bunx", "python", "1.0.0")
    with pytest.raises(RecordError, match="no host windows-arm64"):
        Store(home, host="windows-arm64").ensure(_record("tool", artifacts), "1.0.0")


def test_an_origin_serving_the_wrong_bytes_is_refused_naming_it(
    home: Home, origin: dict[str, bytes]
) -> None:
    artifacts, data = _tool()
    spec = _record("tool", artifacts)
    _serve(origin, spec, {HOST: data + b"tampered"})
    store = Store(home, host=HOST)
    with pytest.raises(StoreError, match="served bytes that are not sha256:"):
        store.ensure(spec, spec.versions[-1])
    assert store.probe(spec, spec.versions[-1]) is None
    assert store.objects.state(Digest("sha256", sha(data))) == "absent"


def test_an_offline_miss_fails_closed_naming_the_origin(
    home: Home, origin: dict[str, bytes]
) -> None:
    artifacts, _data = _tool()
    spec = _record("tool", artifacts)
    _serve(origin, spec, artifacts)
    store = Store(home, host=HOST, offline=True)
    with pytest.raises(
        StoreError,
        match=r"tool@1\.0\.0: sha256:.* is in no source and the store is offline; https://origin.test/tool/1.0.0/linux-x64.zip would have satisfied it",
    ):
        store.ensure(spec, spec.versions[-1])


def test_a_corrupt_mirror_entry_is_passed_over_for_the_next_tier(
    home: Home, origin: dict[str, bytes], tmp_path: Path
) -> None:
    artifacts, data = _tool()
    spec = _record("tool", artifacts)
    _serve(origin, spec, artifacts)
    mirror = Home(tmp_path / "mirror").open_store()
    digest = Digest("sha256", sha(data))
    # The mirror holds wrong bytes under the right name.
    wrong = mirror.object_path(digest)
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_bytes(b"not the tool")
    events: list[Event] = []
    store = Store(
        home, host=HOST, sources=[FolderSource(mirror.root)], progress=events.append
    )
    ensured = store.ensure(spec, spec.versions[-1])
    assert ensured.installed
    assert [e.action for e in events] == ["probe", "fetch", "install", "link"][:3]
    assert events[1].detail == resolve(spec, spec.versions[-1], HOST).url


def test_an_archive_without_the_declared_root_is_refused(
    home: Home, origin: dict[str, bytes]
) -> None:
    artifacts, _data = _tool()
    spec = _record("tool", artifacts, root="elsewhere")
    _serve(origin, spec, artifacts)
    with pytest.raises(
        StoreError, match=r"has no root 'elsewhere'; it holds tool-1\.0\.0"
    ):
        Store(home, host=HOST).ensure(spec, spec.versions[-1])
    # Nothing half-made stays: no ref, no scratch, no tool directory.
    assert Store(home, host=HOST).objects.refs("tools") == []
    assert not any(home.tools.glob(".build-*"))


def test_a_version_root_the_archive_lacks_is_refused_by_its_substituted_name(
    home: Home, origin: dict[str, bytes]
) -> None:
    """The refusal names the directory looked for, never the token."""
    artifacts, _data = _tool()  # the archive's top is tool-1.0.0
    spec = _record("tool", artifacts, root="tool-v{version}")
    _serve(origin, spec, artifacts)
    with pytest.raises(
        StoreError, match=r"has no root 'tool-v1\.0\.0'; it holds tool-1\.0\.0"
    ):
        Store(home, host=HOST).ensure(spec, spec.versions[-1])
    # The same token resolving to the real top installs.
    spec = _record("tool", artifacts, root="tool-{version}")
    _serve(origin, spec, artifacts)
    ensured = Store(home, host=HOST).ensure(spec, spec.versions[-1])
    assert (ensured.tool_dir / "bin").is_dir()


def test_a_binary_without_an_exe_and_a_non_archive_are_refused(
    home: Home, origin: dict[str, bytes]
) -> None:
    payload = b"#!/bin/sh\necho bin\n"
    # A binary that names no exe is refused by the record itself, at load.
    with pytest.raises(RecordError, match="a bare download names no file"):
        _record("bin", {HOST: payload}, format="file", paths=(".",))
    # A layout that says zip for bytes that are not one is refused with
    # the archive named: the format override is trusted, and its lie shows.
    not_an_archive = Record(
        "raw",
        hosts=(HOST,),
        layout=Layout(format="zip", entry_points=("raw",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1",
                "",
                {HOST: Artifact("https://origin.test/raw.bin", sha(payload))},
            ),
        ),
    )
    origin["https://origin.test/raw.bin"] = payload
    with pytest.raises(StoreError, match=r"raw\.bin will not extract"):
        Store(home, host=HOST).ensure(not_an_archive, not_an_archive.versions[-1])


def test_a_directory_the_store_did_not_make_is_never_removed(
    home: Home, origin: dict[str, bytes]
) -> None:
    artifacts, _data = _tool()
    spec = _record("tool", artifacts)
    _serve(origin, spec, artifacts)
    mine = home.tool_dir("tool", "1.0.0", resolve(spec, "1.0.0", HOST).digest())
    mine.mkdir(parents=True)
    (mine / "precious").write_text("mine")
    with pytest.raises(
        StoreError, match="exists and is not the store's view; the store never removes"
    ):
        Store(home, host=HOST).ensure(spec, spec.versions[-1])
    assert (mine / "precious").read_text() == "mine"


def test_a_ref_that_recorded_no_deployment_is_supplied_once_more(
    home: Home, origin: dict[str, bytes]
) -> None:
    """A ref made from another tree, or with no deployment beside it, is behind.

    Supplied again, the ref moved from what it named, and the second
    ensure a probe.
    """
    artifacts, _data = _tool()
    spec = _record("tool", artifacts)
    _serve(origin, spec, artifacts)
    store = Store(home, host=HOST)
    dep = resolve(spec, "1.0.0", HOST)
    key = _engine._tool_key("tool", "1.0.0", dep)
    other = store.objects.put(b"{}")
    store.objects.set_ref("tools", key, other, previous=None, by=_engine.BY)
    # Even when a view already sits at tool_dir, a ref with no deployment
    # metadata is behind and probes as absent.
    scratch = home.root / "seed-view"
    scratch.mkdir()
    (scratch / "old").write_text("old", encoding="utf-8")
    old_tree = store.objects.collect(scratch, ["old"]).digest()
    store.objects.set_ref("tools", key, old_tree, previous=other, by=_engine.BY)
    store.objects.view(old_tree, home.tool_dir("tool", "1.0.0", dep.digest()))
    assert store.probe(spec, "1.0.0") is None
    made = store.ensure(spec, "1.0.0")
    assert made.installed and store.objects.ref("tools", key) == made.tree
    moved = store.objects.record("tools", key)
    assert moved is not None and moved.previous == old_tree
    assert moved.meta == {_engine.DEPLOYMENT: str(dep.digest())}
    assert not store.ensure(spec, "1.0.0").installed


def test_a_layout_change_under_a_pinned_version_coexists_in_a_distinct_view(
    home: Home, origin: dict[str, bytes]
) -> None:
    """Distinct deployments of one version get distinct refs and views and coexist."""
    artifacts, _data = _tool()
    first = _record("tool", artifacts)
    _serve(origin, first, artifacts)
    store = Store(home, host=HOST)
    made = store.ensure(first, "1.0.0")
    first_dir = home.tool_dir("tool", "1.0.0", resolve(first, "1.0.0", HOST).digest())
    assert made.tool_dir == first_dir
    assert (first_dir / "tool-1.0.0" / "bin" / f"tool{EXE}").is_file()
    assert not store.ensure(first, "1.0.0").installed  # the same layout: a probe
    # The root hoisted: a new deployment and view from the same artifact,
    # leaving the first checkout's view untouched.
    second = _record("tool", artifacts, root="tool-1.0.0")
    moved = store.ensure(second, "1.0.0")
    second_dir = home.tool_dir("tool", "1.0.0", resolve(second, "1.0.0", HOST).digest())
    assert moved.installed and moved.tree != made.tree
    assert moved.tool_dir == second_dir and second_dir != first_dir
    first_key = _engine._tool_key("tool", "1.0.0", resolve(first, "1.0.0", HOST))
    second_key = _engine._tool_key("tool", "1.0.0", resolve(second, "1.0.0", HOST))
    assert first_key != second_key
    record = store.objects.record("tools", second_key)
    assert record is not None
    assert record.digest == moved.tree and record.previous is None
    assert record.meta == {
        _engine.DEPLOYMENT: str(resolve(second, "1.0.0", HOST).digest())
    }
    assert (second_dir / "bin" / f"tool{EXE}").is_file()
    assert (first_dir / "tool-1.0.0" / "bin" / f"tool{EXE}").is_file()
    assert not store.ensure(first, "1.0.0").installed
    assert not store.ensure(second, "1.0.0").installed
    # Both trees stay rooted by their respective deployment-keyed refs.
    store.objects.sweep()
    assert made.tree is not None and store.objects.state(made.tree) == "present"
    assert moved.tree is not None and store.objects.state(moved.tree) == "present"


def test_a_launcher_stands_in_where_a_link_is_refused(
    home: Home,
    origin: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifacts, _data = _tool()
    spec = _record("tool", artifacts, root="tool-1.0.0")
    _serve(origin, spec, artifacts)
    store = Store(home, host=HOST)
    ensured = store.ensure(spec, spec.versions[-1])

    def refuse(target: Path, link: Path) -> None:
        raise OSError("symlinks refused here")

    monkeypatch.setattr(_engine, "symlink", refuse)
    (made,) = store.link([ensured], tmp_path / "bin")
    if sys.platform == "win32":
        from livery.toolroom import read_trampoline

        assert made.suffix == ".exe"
        parsed = read_trampoline(made)
        assert parsed is not None
        assert Path(parsed[0]).parent == ensured.tool_dir / "bin"
    else:
        assert not made.is_symlink()
        assert made.read_text().startswith("#!/bin/sh\nexec ")
        assert made.stat().st_mode & stat.S_IXUSR


def test_a_second_supply_of_a_version_waits_for_the_first_and_finds_it_present(
    home: Home, origin: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two supplies of one version at once would each drop and remake
    # the other's view. The second waits on the version's lock, saying
    # so, then probes and finds the view the first made whole.
    artifacts, _data = _tool()
    spec = _record("tool", artifacts)
    _serve(origin, spec, artifacts)
    staging = threading.Event()
    staged = threading.Event()
    stage = Store.stage

    def held_stage(self: Store, *args: Any, **kwargs: Any) -> tuple[str, ...]:
        staging.set()
        assert staged.wait(10)
        return stage(self, *args, **kwargs)

    monkeypatch.setattr(Store, "stage", held_stage)
    first_events: list[Event] = []
    second_events: list[Event] = []
    first = Store(home, host=HOST, progress=first_events.append)
    second = Store(home, host=HOST, progress=second_events.append)
    with ThreadPoolExecutor(2) as pool:
        made = pool.submit(first.ensure, spec, "1.0.0")
        assert staging.wait(10)
        found = pool.submit(second.ensure, spec, "1.0.0")
        deadline = time.monotonic() + 10
        while not second_events and time.monotonic() < deadline:
            time.sleep(0.01)
        assert [e.action for e in second_events] == ["wait"]
        staged.set()
        first_made, second_found = made.result(10), found.result(10)
    assert first_made.installed and not second_found.installed
    assert second_found.tree == first_made.tree
    assert [e.action for e in first_events] == ["probe", "fetch", "install"]
    assert [e.action for e in second_events] == ["wait", "probe"]
    assert home.lock("tool", "1.0.0", resolve(spec, "1.0.0", HOST).digest()).exists()


# --- the shapes -----------------------------------------------------------------


def test_an_install_lands_extracts_hoists_collects_and_views(
    home: Home, origin: dict[str, bytes]
) -> None:
    artifacts, _data = _tool()
    spec = _record(
        "tool",
        artifacts,
        root="tool-1.0.0",
        env={"TOOL_HOME": "$package/lib", "TOOL_MODE": "fast"},
        shims={"alias": "bin/tool"},
    )
    _serve(origin, spec, artifacts)
    events: list[Event] = []
    store = Store(home, host=HOST, progress=events.append)
    ensured = store.ensure(spec, spec.versions[-1])
    assert ensured.installed and ensured.version == "1.0.0"
    tool = ensured.tool_dir / "bin" / f"tool{EXE}"
    assert tool.read_bytes() == b"#!/bin/sh\necho hi\n"
    if sys.platform != "win32":
        assert tool.stat().st_mode & stat.S_IXUSR
        assert (ensured.tool_dir / "alias").is_symlink()
    else:
        assert (ensured.tool_dir / "alias.exe").read_bytes() == tool.read_bytes()
    assert (ensured.tool_dir / "README").read_text() == "r"
    ref_key = _engine._tool_key("tool", "1.0.0", resolve(spec, "1.0.0", HOST))
    assert store.objects.ref("tools", ref_key) == ensured.tree
    assert ensured.paths == (ensured.tool_dir / "bin",)
    assert ensured.env == {
        "TOOL_HOME": str(ensured.tool_dir / "lib"),
        "TOOL_MODE": "fast",
    }
    assert [e.action for e in events] == ["probe", "fetch", "install"]
    # The second call is a probe: nothing fetched, nothing installed.
    events.clear()
    again = store.ensure(spec, spec.versions[-1])
    assert not again.installed and again.tree == ensured.tree
    assert [e.action for e in events] == ["probe"]
    # A tool never supplied has no view to audit; a whole one audits empty.
    assert store.audit("tool", "9.9.9") is None
    assert store.audit("tool", "1.0.0") == ()
    # A damaged view is the doctor's, not the sync's: the probe keeps the
    # ref and the record checks and still answers present, the audit
    # names the path, and the resupply makes the view whole again. The
    # view's file is read-only, and Windows refuses to unlink one.
    tool.parent.chmod(tool.parent.stat().st_mode | stat.S_IWUSR)
    tool.chmod(tool.stat().st_mode | stat.S_IWUSR)
    tool.unlink()
    assert store.probe(spec, spec.versions[-1]) is not None
    # The alias is a link to the file where links are allowed, so it
    # dangles with it; on Windows it is a copy and stands.
    missing = {f"bin/tool{EXE}"} | ({"alias"} if sys.platform != "win32" else set())
    assert set(store.audit("tool", "1.0.0") or ()) == missing
    # A view the store made elsewhere is no tool's: the audit skips it.
    assert ensured.tree is not None
    store.objects.view(ensured.tree, home.root / "aside")
    assert [(d.name, d.version) for d in store.audit_views()] == [("tool", "1.0.0")]
    # The mend views the tree the store holds again: nothing is fetched.
    events.clear()
    store.mend_view("tool", "1.0.0")
    assert tool.exists() and events == []
    assert store.audit("tool", "1.0.0") == () and store.audit_views() == ()
    assert store.objects.ref("tools", ref_key) == ensured.tree
    with pytest.raises(StoreError, match="no view"):
        store.mend_view("tool", "9.9.9")
    # A view whose record is gone, the directory with it, is absent to the
    # probe although the ref still names the tree: the supply views the
    # tree again and moves no ref.
    for view in store.objects.views():
        if view.at == str(ensured.tool_dir):
            store.objects.drop_view(view.id)
    assert store.probe(spec, spec.versions[-1]) is None
    events.clear()
    again = store.ensure(spec, spec.versions[-1])
    assert again.installed and tool.exists()
    assert store.objects.ref("tools", ref_key) == ensured.tree
    # The artifact landed already: nothing is fetched for it.
    assert [e.action for e in events] == ["probe", "install"]


def test_a_tar_archive_and_a_binary_install_too(
    home: Home, origin: dict[str, bytes]
) -> None:
    tar = make_tar({"tool": b"#!/bin/sh\necho tar\n"}, executable=("tool",))
    url = "https://origin.test/tarred/1.0.0/linux-x64.tar.gz"
    spec = Record(
        "tarred",
        hosts=(HOST,),
        layout=Layout(entry_points=("tool",), paths=(".",)),
        deltas=(RecordDelta(1, "1.0.0", "", {HOST: Artifact(url, sha(tar))}),),
    )
    origin[url] = tar
    store = Store(home, host=HOST)
    ensured = store.ensure(spec, spec.versions[-1])
    assert (ensured.tool_dir / "tool").read_bytes().endswith(b"echo tar\n")
    payload = b"#!/bin/sh\necho bin\n"
    binary = _record("bin", {HOST: payload}, file="bin", format="file", paths=(".",))
    _serve(origin, binary, {HOST: payload})
    placed = store.ensure(binary, binary.versions[-1])
    assert (placed.tool_dir / "bin").read_bytes() == payload
    if sys.platform != "win32":
        assert (placed.tool_dir / "bin").stat().st_mode & stat.S_IXUSR
    # A file lands as a copy, never executable, never on PATH, and its
    # env names it in the installed tree.
    module = b"# a cmake module\n"
    file_url = "https://origin.test/provider/1.0.0/linux-x64"
    filed = Record(
        "provider",
        hosts=(HOST,),
        layout=Layout(
            file="provider.cmake", env={"PROVIDER": "$package/provider.cmake"}
        ),
        deltas=(RecordDelta(1, "1.0.0", "", {HOST: Artifact(file_url, sha(module))}),),
    )
    origin[file_url] = module
    landed = store.ensure(filed, filed.versions[-1])
    assert (landed.tool_dir / "provider.cmake").read_bytes() == module
    assert landed.paths == () and landed.deployment.entry_points == ()
    assert landed.env == {"PROVIDER": str(landed.tool_dir / "provider.cmake")}
    if sys.platform != "win32":
        assert not (landed.tool_dir / "provider.cmake").stat().st_mode & stat.S_IXUSR
    # A bundle of files is an archive of the same kind: unpacked whole,
    # its root hoisted, and still reached through env alone.
    bundle = make_zip(
        {"plugin-1.0.0/init.lua": b"-- init", "plugin-1.0.0/lib/a.lua": b"a"}
    )
    bundle_url = "https://origin.test/plugin/1.0.0/linux-x64.zip"
    bundled = Record(
        "plugin",
        hosts=(HOST,),
        layout=Layout(root="plugin-{version}", env={"PLUGIN": "$package/init.lua"}),
        deltas=(
            RecordDelta(1, "1.0.0", "", {HOST: Artifact(bundle_url, sha(bundle))}),
        ),
    )
    origin[bundle_url] = bundle
    viewed = store.ensure(bundled, "1.0.0")
    assert (viewed.tool_dir / "lib" / "a.lua").read_bytes() == b"a"
    assert viewed.env == {"PLUGIN": str(viewed.tool_dir / "init.lua")}


def test_link_fills_the_bin_directory_and_removes_only_what_it_made(
    home: Home, origin: dict[str, bytes], tmp_path: Path
) -> None:
    artifacts, _data = _tool()
    spec = _record("tool", artifacts, root="tool-1.0.0")
    _serve(origin, spec, artifacts)
    other_artifacts, _other_data = _tool("other")
    other = _record("other", other_artifacts, root="other-1.0.0")
    _serve(origin, other, other_artifacts)
    store = Store(home, host=HOST)
    installs = [
        store.ensure(spec, spec.versions[-1]),
        store.ensure(other, other.versions[-1]),
    ]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "mine").write_text("a person's file")
    made = store.link(installs, bin_dir)
    assert [p.name for p in made] == [f"tool{EXE}", f"other{EXE}"]
    if sys.platform != "win32":
        assert (bin_dir / "tool").is_symlink()
        assert os.access(bin_dir / "tool", os.X_OK)
    # The pins change: only the store's links listed in previous move; the person's file stays.
    made = store.link(installs[1:], bin_dir, previous=[p.name for p in made])
    assert [p.name for p in made] == [f"other{EXE}"]
    assert not (bin_dir / f"tool{EXE}").exists()
    assert (bin_dir / "mine").read_text() == "a person's file"
    delta = store.delta(installs, bin_dir)
    assert delta.paths == (bin_dir,)
    assert store.delta(installs).paths == (
        installs[0].tool_dir / "bin",
        installs[1].tool_dir / "bin",
    )


def test_fetch_builds_a_mirror_an_offline_store_installs_from(
    home: Home, origin: dict[str, bytes], tmp_path: Path
) -> None:
    artifacts, data = _tool()
    spec = _record("tool", artifacts, root="tool-1.0.0")
    _serve(origin, spec, artifacts)
    store = Store(Home(tmp_path / "fetcher"), host=HOST)
    mirror = tmp_path / "mirror"
    fetched = store.fetch([spec], into=mirror)
    assert sorted((f.host, f.landed) for f in fetched) == [(HOST, True), (OTHER, True)]
    # A second fetch lands nothing: the mirror already holds every artifact.
    assert all(not f.landed for f in store.fetch([spec], into=mirror))
    # Only the hosts asked for.
    fresh = tmp_path / "one-host"
    assert [f.host for f in store.fetch([spec], hosts=[OTHER], into=fresh)] == [OTHER]
    # An offline store installs from the mirror alone.
    offline = Store(
        home, host=HOST, offline=True, sources=[FolderSource(Home(mirror).store)]
    )
    ensured = offline.ensure(spec, spec.versions[-1])
    assert ensured.installed
    # One blob gone from the mirror: the next offline install fails closed, naming it.
    gone = Home(mirror).open_store()
    gone.evict(Digest("sha256", sha(data + b"\n")))
    other_home = Home(tmp_path / "other-home")
    with pytest.raises(StoreError, match="is in no source and the store is offline"):
        Store(
            other_home,
            host=OTHER,
            offline=True,
            sources=[FolderSource(Home(mirror).store)],
        ).ensure(spec, spec.versions[-1])


# --- the seams and the edges ------------------------------------------------------


def test_the_running_machine_is_the_default_host(home: Home) -> None:
    import platform

    from livery.toolroom import host_key

    assert Store(home).host == host_key(platform.system(), platform.machine())


def test_the_download_reads_the_origin_through_the_fetch_seam(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    seen: list[str] = []

    from livery.toolroom import _fetch

    @contextmanager
    def fake(
        url: str,
        *,
        connect_timeout: float,
        transfer_timeout: float,
        method: str = "GET",
        headers: dict[str, str] | None = None,
    ) -> Iterator[io.BytesIO]:
        seen.append(url)
        yield io.BytesIO(b"the bytes")

    monkeypatch.setattr(_fetch, "fetch_url", fake)
    assert _engine._download("https://origin.test/a.zip") == b"the bytes"
    assert seen == ["https://origin.test/a.zip"]


def test_an_archive_that_will_not_extract_is_refused(
    home: Home, origin: dict[str, bytes]
) -> None:
    broken = b"PK\x03\x04 not really a zip"
    spec = _record("broken", {HOST: broken})
    _serve(origin, spec, {HOST: broken})
    with pytest.raises(StoreError, match=r"the archive at .* will not extract"):
        Store(home, host=HOST).ensure(spec, spec.versions[-1])


def test_a_zip_with_directories_and_modeless_members_installs(
    home: Home, origin: dict[str, bytes]
) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("t/"), b"")  # a directory entry
        plain = zipfile.ZipInfo("t/bin/plain")  # no mode bits at all
        archive.writestr(plain, b"x")
        exe = zipfile.ZipInfo("t/bin/exe")
        exe.external_attr = 0o755 << 16
        archive.writestr(exe, b"#!/bin/sh\n")
        subdir = zipfile.ZipInfo("t/bin/")
        subdir.external_attr = 0o755 << 16
        archive.writestr(subdir, b"")
        # A member that names its way out of the archive: extracted
        # sanitised, and its mode never applied outside the root.
        escape = zipfile.ZipInfo("../escape")
        escape.external_attr = 0o755 << 16
        archive.writestr(escape, b"#!/bin/sh\n")
    data = buffer.getvalue()
    spec = _record("zipped", {HOST: data}, root="t", entry_points=("bin/exe",))
    _serve(origin, spec, {HOST: data})
    ensured = Store(home, host=HOST).ensure(spec, spec.versions[-1])
    assert (ensured.tool_dir / "bin" / "plain").read_bytes() == b"x"


def test_link_links_the_declared_entry_points_and_skips_a_name_taken(
    home: Home, origin: dict[str, bytes], tmp_path: Path
) -> None:
    data = make_zip(
        {
            f"t/bin/tool{EXE}": b"#!/bin/sh\n",
            "t/bin/README": b"prose",
            f"t/bin/sub/inner{EXE}": b"#!/bin/sh\n",
            "t/lib/only": b"",
        },
        executable=(f"t/bin/tool{EXE}", f"t/bin/sub/inner{EXE}"),
    )
    entry = (f"bin/tool{EXE}",)
    spec = _record(
        "first", {HOST: data}, root="t", paths=("bin", "missing"), entry_points=entry
    )
    _serve(origin, spec, {HOST: data})
    twin = _record(
        "second", {HOST: data + b"\n"}, root="t", paths=("bin",), entry_points=entry
    )
    _serve(origin, twin, {HOST: data + b"\n"})
    store = Store(home, host=HOST)
    installs = [
        store.ensure(spec, spec.versions[-1]),
        store.ensure(twin, twin.versions[-1]),
    ]
    bin_dir = tmp_path / "bin"
    made = store.link(installs, bin_dir)
    # One link: the annotation names tool alone, so the executable
    # under sub never reaches the bin directory, README is prose, and
    # the twin's tool is a name already taken.
    assert [p.name for p in made] == [f"tool{EXE}"]
    # A link named in previous that is already gone is no error.
    (bin_dir / f"tool{EXE}").unlink()
    assert [p.name for p in store.link(installs, bin_dir, previous=[f"tool{EXE}"])] == [
        f"tool{EXE}"
    ]
    # The same install twice contributes its directory once.
    assert store.delta([installs[0], installs[0]]).paths == installs[0].paths


def test_fetch_skips_a_delegated_kind_and_a_shim_never_overwrites(
    home: Home, origin: dict[str, bytes], tmp_path: Path
) -> None:
    data = make_zip(
        {f"t/bin/bun{EXE}": b"#!/bin/sh\n", f"t/node{EXE}": b"already here"},
        executable=(f"t/bin/bun{EXE}",),
    )
    spec = _record("bun", {HOST: data}, root="t", shims={"node": "bin/bun"})
    _serve(origin, spec, {HOST: data})
    delegated = _record("uvx", {HOST: b"unused"}, kind="pypi")
    store = Store(home, host=HOST)
    ensured = store.ensure(spec, spec.versions[-1])
    # The archive carried a `node` of its own: the shim leaves it alone.
    assert (ensured.tool_dir / f"node{EXE}").read_bytes() == b"already here"
    fetched = store.fetch([delegated, spec], into=tmp_path / "mirror")
    assert [f.name for f in fetched] == ["bun"]


# --- the delegated kinds ---------------------------------------------------------


def store_of(home: Home) -> Store:
    """A store on *home* for this host."""
    return Store(home, host=HOST)


def _uv_tool(name: str = "ruff", *versions: str) -> Record:
    from livery.toolroom import Surface

    return Record(
        name,
        kind="pypi",
        package="ruff-package" if name == "ruff" else "",
        deltas=tuple(
            RecordDelta(
                n, v, "", surface=Surface(("Linux",), 1, "A tool." if n == 1 else None)
            )
            for n, v in enumerate(versions or ("1.0.0",), start=1)
        ),
    )


def _uv_and_python(home: Home) -> tuple[Path, Path]:
    uv_exe = home.root / "tools" / "uv@0.6.0" / f"uv{EXE}"
    uv_exe.parent.mkdir(parents=True, exist_ok=True)
    uv_exe.write_text("")
    py_exe = home.root / "tools" / "python@3.14.0" / f"python{EXE}"
    py_exe.parent.mkdir(parents=True, exist_ok=True)
    py_exe.write_text("")
    return uv_exe, py_exe


def test_an_installer_that_fails_or_writes_no_launcher_leaves_nothing(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(home, host=HOST)
    uv_exe, py_exe = _uv_and_python(home)
    calls: list[tuple[list[str], dict[str, str]]] = []

    def failing(argv: list[str], env: dict[str, str]) -> int:
        calls.append((argv, env))
        return 3

    monkeypatch.setattr(_engine, "run_installer", failing)
    record = _uv_tool("ruff", "1.0.0")
    with pytest.raises(
        StoreError,
        match=r"ruff 1\.0\.0: `.*uv.* tool install --no-config.*ruff-package==1\.0\.0` exited 3",
    ):
        store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe)
    assert not (home.uv / "tools" / "ruff@1.0.0").exists()
    assert calls[0][0] == [
        str(uv_exe),
        "tool",
        "install",
        "--no-config",
        f"--python={py_exe}",
        "--no-python-downloads",
        "ruff-package==1.0.0",
    ]
    assert calls[0][1]["UV_TOOL_BIN_DIR"].endswith(os.path.join("ruff@1.0.0", "bin"))

    # An installer that exits 0 and writes no launcher is a failure too.
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 0)
    with pytest.raises(StoreError, match=r"exited 0 and left no launcher"):
        store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe)
    assert store.probe(record, "1.0.0") is None


def _npm(name: str, version: str, runtime: str = "") -> Record:
    from dataclasses import replace

    return replace(_uv_tool(name, version), kind="npm", package="", runtime=runtime)


def _dotnet(name: str, version: str) -> Record:
    from dataclasses import replace

    return replace(
        _uv_tool(name, version), kind="dotnet", package=name, runtime="dotnet"
    )


def _sdk(home: Home) -> Path:
    """A dotnet SDK's executable in the store's layout, the muxer at its root."""
    exe = home.root / "tools" / "dotnet@10.0.401" / f"dotnet{EXE}"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text("")
    return exe


def test_a_dotnet_tool_without_its_runtime_refuses_naming_it(home: Home) -> None:
    store = Store(home, host=HOST)
    with pytest.raises(
        StoreError, match=r"dotnet-coverage: a dotnet tool needs dotnet; lock dotnet"
    ):
        store.ensure(_dotnet("dotnet-coverage", "18.11.2"), "18.11.2")
    assert not (home.dotnet / "tools").exists()


def test_a_dotnet_install_that_fails_or_writes_no_shim_leaves_nothing(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = _sdk(home)
    record = _dotnet("dotnet-coverage", "18.11.2")
    store = Store(home, host=HOST)
    monkeypatch.setattr(_engine, "run_installer_in", lambda argv, env, cwd: 4)
    with pytest.raises(
        StoreError, match=r"dotnet-coverage 18\.11\.2: `.* tool install"
    ):
        store.ensure(record, "18.11.2", runtime=sdk)
    assert not (home.dotnet / "tools" / "dotnet-coverage@18.11.2").exists()
    monkeypatch.setattr(_engine, "run_installer_in", lambda argv, env, cwd: 0)
    with pytest.raises(StoreError, match=r"exited 0 and left no launcher"):
        store.ensure(record, "18.11.2", runtime=sdk)
    assert store.probe(record, "18.11.2") is None


def test_a_dotnet_tool_lands_through_the_sdk_into_its_own_bin(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`dotnet tool install --tool-path` into the tool's `bin`, with minimal NuGet.Config."""
    calls: list[tuple[list[str], dict[str, str], Path]] = []

    def installing(argv: list[str], env: dict[str, str], cwd: Path) -> int:
        calls.append((argv, env, cwd))
        bin_dir = Path(argv[argv.index("--tool-path") + 1])
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / f"dotnet-coverage{EXE}").write_text("")
        (bin_dir / ".store").mkdir()  # the package, beside the shim
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", installing)
    sdk = _sdk(home)
    record = _dotnet("dotnet-coverage", "18.11.2")
    store = Store(home, host=HOST)
    ensured = store.ensure(record, "18.11.2", runtime=sdk)
    tool_dir = home.dotnet / "tools" / "dotnet-coverage@18.11.2"
    assert ensured.installed and ensured.tool_dir == tool_dir
    assert ensured.deployment.entry_points == (f"bin/dotnet-coverage{EXE}",)
    assert ensured.paths == (tool_dir / "bin",)
    ((argv, env, cwd),) = calls
    nuget_cfg = tool_dir / "NuGet.Config"
    assert cwd == tool_dir
    assert nuget_cfg.is_file()
    assert "<clear />" in nuget_cfg.read_text(encoding="utf-8")
    assert argv == [
        str(sdk),
        "tool",
        "install",
        "dotnet-coverage",
        "--version",
        "18.11.2",
        "--tool-path",
        str(tool_dir / "bin"),
        "--configfile",
        str(nuget_cfg),
    ]
    assert env["DOTNET_ROOT"] == str(sdk.parent)
    assert env["PATH"].startswith(str(sdk.parent))
    assert env["DOTNET_CLI_TELEMETRY_OPTOUT"] == "1" and env["DOTNET_NOLOGO"] == "1"
    # Present already: the second ensure probes and installs nothing.
    again = store.ensure(record, "18.11.2", runtime=sdk)
    assert not again.installed and len(calls) == 1
    assert store.probe(record, "18.11.2") is not None


def test_an_npm_tool_without_its_runtime_or_without_an_npm_refuses_naming_it(
    home: Home,
) -> None:
    store = Store(home, host=HOST)
    with pytest.raises(StoreError, match=r"basedpyright: an npm tool needs node; lock"):
        store.ensure(_npm("basedpyright", "1.0.0"), "1.0.0")
    with pytest.raises(StoreError, match=r"cspell: an npm tool needs bun; lock bun"):
        store.ensure(_npm("cspell", "1.0.0", "bun"), "1.0.0")
    # A node with no npm-cli.js in either layout names both places.
    bare = home.root / "tools" / "node@1.0.0" / "bin" / f"node{EXE}"
    with pytest.raises(StoreError, match=r"no npm beside it; looked for .*lib.*and "):
        store.ensure(_npm("basedpyright", "1.0.0"), "1.0.0", runtime=bare)
    assert not (home.npm / "tools").exists()


def _node(home: Home, *, windows: bool = False) -> Path:
    """A node distribution in the layout of one platform, with npm-cli.js in place."""
    root = home.root / "tools" / "node@1.0.0"
    node = root / f"node{EXE}" if windows else root / "bin" / f"node{EXE}"
    npm = (
        root / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if windows
        else root / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
    )
    for path in (node, npm):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    return node


def test_an_npm_install_that_fails_or_strays_leaves_nothing(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _node(home)
    record = _npm("basedpyright", "1.0.0")
    store = Store(home, host=HOST)
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 4)
    with pytest.raises(StoreError, match=r"basedpyright 1\.0\.0: `.* install --global"):
        store.ensure(record, "1.0.0", runtime=node)
    assert not (home.npm / "tools" / "basedpyright@1.0.0").exists()
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 0)
    with pytest.raises(StoreError, match=r"exited 0 and left no launcher"):
        store.ensure(record, "1.0.0", runtime=node)
    assert store.probe(record, "1.0.0") is None
    # A launcher the runtime resolves outside the tool's directory is
    # refused naming where it points, and nothing of the install stays.
    elsewhere = home.root / "elsewhere" / "index.js"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text("#!/usr/bin/env node\n")

    def straying(argv: list[str], env: dict[str, str]) -> int:
        tool_dir = home.npm / "tools" / "basedpyright@1.0.0"
        os.symlink(elsewhere, tool_dir / "bin" / "basedpyright")
        return 0

    monkeypatch.setattr(_engine, "run_installer", straying)
    with pytest.raises(
        StoreError, match=r"node placed bin/basedpyright outside .* at "
    ):
        store.ensure(record, "1.0.0", runtime=node)
    assert not (home.npm / "tools" / "basedpyright@1.0.0").exists()


def test_an_npm_tool_lands_through_node_by_default(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`node npm-cli.js install --global` into the tool's own directory, node heading PATH."""
    from dataclasses import replace

    calls: list[tuple[list[str], dict[str, str]]] = []

    def installing(argv: list[str], env: dict[str, str]) -> int:
        calls.append((argv, env))
        prefix = Path(
            next(a for a in argv if a.startswith("--prefix=")).split("=", 1)[1]
        )
        bin_dir = prefix if prefix.name == "bin" else prefix / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / f"basedpyright{EXE}").write_text("#!/usr/bin/env node\n")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    node = _node(home)
    record = _npm("basedpyright", "1.0.0")
    store = Store(home, host=HOST)
    ensured = store.ensure(record, "1.0.0", runtime=node)
    assert ensured.installed and ensured.tree is None
    assert ensured.tool_dir == home.npm / "tools" / "basedpyright@1.0.0"
    assert ensured.deployment.entry_points == (f"bin/basedpyright{EXE}",)
    argv, env = calls[0]
    npm_cli = node.parent.parent / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
    assert argv == [
        str(node),
        str(npm_cli),
        "install",
        "--global",
        f"--prefix={ensured.tool_dir}",
        "basedpyright@1.0.0",
    ]
    assert env["PATH"].split(os.pathsep)[0] == str(node.parent)
    assert "BUN_INSTALL" not in env
    # A second ensure is a probe.
    assert not store.ensure(record, "1.0.0", runtime=node).installed
    assert len(calls) == 1
    # On a Windows host npm writes the launchers into the prefix itself,
    # so the prefix is the tool's bin, and npm-cli.js sits beside node.exe.
    windows = Store(home, host="windows-x64")
    node_win = _node(home, windows=True)
    made = windows.ensure(
        replace(record, deltas=_uv_tool("basedpyright", "2.0.0").deltas),
        "2.0.0",
        runtime=node_win,
    )
    argv, _ = calls[1]
    assert argv[1] == str(
        node_win.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    )
    assert f"--prefix={made.tool_dir / 'bin'}" in argv
    assert made.deployment.entry_points == (f"bin/basedpyright{EXE}",)


def test_an_npm_tool_naming_bun_lands_through_bun(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`bun add --global` into the tool's own directory, bun's directory heading PATH."""
    from dataclasses import replace

    calls: list[tuple[list[str], dict[str, str]]] = []

    def installing(argv: list[str], env: dict[str, str]) -> int:
        calls.append((argv, env))
        # The global project is there before bun runs, so its walk up
        # for a project stops at the tool's directory.
        project = Path(env["BUN_INSTALL"]) / "install" / "global" / "package.json"
        assert project.read_text() == "{}\n"
        bin_dir = Path(env["BUN_INSTALL"]) / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / f"cspell{EXE}").write_text("#!/usr/bin/env node\n")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    bun = home.root / "tools" / "bun@1.0.0" / f"bun{EXE}"
    record = _npm("cspell", "1.0.0", "bun")
    store = Store(home, host=HOST)
    ensured = store.ensure(record, "1.0.0", runtime=bun)
    assert ensured.installed and ensured.tree is None
    assert ensured.tool_dir == home.npm / "tools" / "cspell@1.0.0"
    assert ensured.deployment.entry_points == (f"bin/cspell{EXE}",)
    argv, env = calls[0]
    assert argv == [str(bun), "add", "--global", "cspell@1.0.0"]
    assert env["BUN_INSTALL"] == str(ensured.tool_dir)
    assert env["PATH"].split(os.pathsep)[0] == str(bun.parent)
    # A second ensure is a probe; a failing bun leaves nothing behind.
    assert not store.ensure(record, "1.0.0", runtime=bun).installed and len(calls) == 1
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 7)
    with pytest.raises(
        StoreError,
        match=r"cspell 2\.0\.0: `.*bun.* add --global cspell@2\.0\.0` exited 7",
    ):
        store.ensure(
            replace(record, deltas=_uv_tool("cspell", "2.0.0").deltas),
            "2.0.0",
            runtime=bun,
        )
    assert not (home.npm / "tools" / "cspell@2.0.0").exists()


def test_a_pypi_graph_refuses_an_artifact_that_does_not_match_it(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusals first, each leaving nothing behind.

    An environment that will not be made, an install the graph turns
    back, and a package with no console script; each names what
    resolves it again.
    """
    graph = tmp_path / "ruff.txt"
    graph.write_text("ruff==1.0.0 --hash=sha256:00\n", encoding="utf-8")
    record = _uv_tool("ruff", "1.0.0")
    store = Store(home, host=HOST)
    uv_exe, py_exe = _uv_and_python(home)
    tool_dir = store._delegated_dir(
        "ruff", "pypi", "1.0.0", _engine._graph_marker(graph)
    )

    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 1)
    with pytest.raises(StoreError, match="made no environment"):
        store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph)
    assert not tool_dir.exists()

    calls: list[list[str]] = []

    def refuse_install(argv: list[str], env: dict[str, str]) -> int:
        calls.append(argv)
        return 0 if argv[1] == "venv" else 2

    monkeypatch.setattr(_engine, "run_installer", refuse_install)
    with pytest.raises(StoreError, match=r"the graph at .*ruff.txt is what this"):
        store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph)
    assert "--no-config" in calls[0]
    assert "--no-config" in calls[1]
    assert "--require-hashes" in calls[1] and str(graph) in calls[1]
    assert not tool_dir.exists()

    # An install that works and declares nothing to run is no tool.
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 0)
    monkeypatch.setattr(_engine, "read_version", lambda argv: "[]")
    with pytest.raises(StoreError, match="declares no console script"):
        store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph)
    assert not tool_dir.exists()


def test_what_a_graph_install_reads_of_a_package_and_what_it_refuses(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two readings, and the script an install promised and did not write.

    A console script list is read from the environment's own
    interpreter, so prose around it is ignored and prose alone answers
    nothing; a package's npm commands come from its manifest, whose
    `bin` is a name or a table, and an unreadable one answers nothing
    so the caller falls back to what was written.
    """
    # The reading of console scripts: the last line that parses wins.
    monkeypatch.setattr(_engine, "read_version", lambda argv: 'noise\n["a", "b"]\n')
    assert _engine._console_scripts(tmp_path, "ruff") == ("a", "b")
    monkeypatch.setattr(_engine, "read_version", lambda argv: "not json at all")
    assert _engine._console_scripts(tmp_path, "ruff") == ()
    monkeypatch.setattr(_engine, "read_version", lambda argv: '"a string"')
    assert _engine._console_scripts(tmp_path, "ruff") == ()

    # The npm manifest: a name, a table, something else, and none at all.
    where = tmp_path / "npmtool"
    manifest = where / "node_modules" / "@acme" / "cli" / "package.json"
    manifest.parent.mkdir(parents=True)
    assert _engine._package_bins(where, "@acme/cli") == []
    manifest.write_text('{"bin": "index.js"}', encoding="utf-8")
    assert _engine._package_bins(where, "@acme/cli") == ["cli"]
    manifest.write_text('{"bin": {"two": "b.js", "one": "a.js"}}', encoding="utf-8")
    assert _engine._package_bins(where, "@acme/cli") == ["one", "two"]
    manifest.write_text('{"bin": 7}', encoding="utf-8")
    assert _engine._package_bins(where, "@acme/cli") == []

    # A pypi install that writes none of the scripts it declared.
    uv_exe, py_exe = _uv_and_python(home)
    graph = tmp_path / "ruff.txt"
    graph.write_text("ruff==1.0.0 --hash=sha256:00\n", encoding="utf-8")
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 0)
    monkeypatch.setattr(_engine, "read_version", lambda argv: '["ruff"]')
    with pytest.raises(StoreError, match=r"declares ruff, which its install did"):
        store_of(home).ensure(
            _uv_tool("ruff", "1.0.0"),
            "1.0.0",
            runtime=py_exe,
            installer=uv_exe,
            graph=graph,
        )
    assert not list((home.uv / "tools").glob("ruff@1.0.0*"))

    # And an npm install whose manifest promises a command it did not write.
    lock = tmp_path / "cspell.json"
    lock.write_text("{}\n", encoding="utf-8")

    def installing(argv: list[str], env: dict[str, str], place: Path) -> int:
        made = place / "node_modules" / ".bin"
        made.mkdir(parents=True, exist_ok=True)
        (made / f"other{EXE}").write_text("#!/usr/bin/env node\n")
        promise = place / "node_modules" / "cspell" / "package.json"
        promise.parent.mkdir(parents=True, exist_ok=True)
        promise.write_text('{"bin": {"cspell": "x.js"}}', encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", installing)
    with pytest.raises(StoreError, match=r"declares cspell, which the install did"):
        store_of(home).ensure(
            _npm("cspell", "1.0.0"), "1.0.0", runtime=_node(home), graph=lock
        )
    assert not list((home.npm / "tools").glob("cspell@1.0.0*"))


def test_a_pypi_graph_installs_into_its_own_venv_and_places_its_own_scripts(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The graph is the answer, so nothing is resolved here.

    What reaches PATH is the package's own scripts: a dependency's
    script and the venv's interpreter stay where they are.
    """
    graph = tmp_path / "ruff.txt"
    graph.write_text("ruff==1.0.0 --hash=sha256:00\n", encoding="utf-8")
    record = _uv_tool("ruff", "1.0.0")
    store = store_of(home)
    tool_dir = store._delegated_dir(
        "ruff", "pypi", "1.0.0", _engine._graph_marker(graph)
    )
    calls: list[list[str]] = []

    def installing(argv: list[str], env: dict[str, str]) -> int:
        calls.append(argv)
        if argv[1] == "venv":
            made = _engine._venv_bin(Path(argv[-1]))
            made.mkdir(parents=True, exist_ok=True)
            for script in ("ruff", "ruff-lsp", "pygmentize", "python"):
                (made / f"{script}{EXE}").write_text("#!/bin/sh\n")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    monkeypatch.setattr(
        _engine, "read_version", lambda argv: f'["ruff{EXE}", "ruff-lsp{EXE}"]'
    )
    uv_exe, py_exe = _uv_and_python(home)
    ensured = store_of(home).ensure(
        record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph
    )
    assert ensured.installed and ensured.tree is None
    assert ensured.tool_dir == tool_dir
    assert calls[0][:3] == [str(uv_exe), "venv", "--no-config"]
    assert f"--python={py_exe}" in calls[0]
    assert "--no-python-downloads" in calls[0]
    assert calls[1][:4] == [str(uv_exe), "pip", "install", "--no-config"]
    assert "--no-python-downloads" in calls[1]
    assert "--require-hashes" in calls[1]
    # A set: the names sort against each other differently once the
    # platform gives them an extension.
    assert set(ensured.deployment.entry_points) == {
        f"bin/ruff{EXE}",
        f"bin/ruff-lsp{EXE}",
    }
    # The dependency's script and the interpreter are not this tool's.
    assert not (tool_dir / "bin" / f"pygmentize{EXE}").exists()
    assert not (tool_dir / "bin" / f"python{EXE}").exists()
    # A second ensure is a probe.
    assert (
        not store_of(home)
        .ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph)
        .installed
    )


class _PythonTool:
    """A `pypi` graph install whose venv records the Python it was made with.

    `runs` is what the venv's interpreter answers when asked its
    version, empty for an interpreter that does not start; `asked`
    counts the questions.
    """

    def __init__(self, tmp_path: Path, made_with: str, runs: str) -> None:
        self.graph = tmp_path / "clang_tidy.txt"
        self.graph.write_text("clang-tidy==20.1.0 --hash=sha256:00\n", encoding="utf-8")
        self.made_with = made_with
        self.runs = runs
        self.installs = 0
        self.asked = 0

    def install(self, argv: list[str], env: dict[str, str]) -> int:
        if argv[1] == "venv":
            self.installs += 1
            venv = Path(argv[-1])
            made = _engine._venv_bin(venv)
            made.mkdir(parents=True, exist_ok=True)
            for script in ("clang-tidy", "python"):
                (made / f"{script}{EXE}").write_text("#!/bin/sh\n")
            (venv / "pyvenv.cfg").write_text(
                f"home = /usr/bin\nversion_info = {self.made_with}\n", encoding="utf-8"
            )
        return 0

    def read(self, argv: list[str]) -> str:
        if "sys.version_info" in argv[-1]:
            self.asked += 1
            return self.runs
        return f'["clang-tidy{EXE}"]'


def test_a_pypi_venv_whose_interpreter_starts_another_python_is_installed_again(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operating system upgrade points the venv's interpreter at another Python.

    A venv made on 3.12 then starts on 3.14, which reads none of its
    packages, so the install is stale: the progress names both
    versions and the store installs it again.
    """
    tool = _PythonTool(tmp_path, made_with="3.12.3", runs="3.12")
    monkeypatch.setattr(_engine, "run_installer", tool.install)
    monkeypatch.setattr(_engine, "read_version", tool.read)
    uv_exe, py_exe = _uv_and_python(home)
    record = _uv_tool("clang_tidy", "20.1.0")
    assert (
        store_of(home)
        .ensure(record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph)
        .installed
    )
    tool.runs = "3.14"
    events: list[Event] = []
    store = Store(home, host=HOST, progress=events.append)
    again = store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    )
    assert again.installed and tool.installs == 2
    stale = [event.detail for event in events if event.action == "stale"]
    assert len(stale) == 1
    assert "made with Python 3.12" in stale[0] and "now starts Python 3.14" in stale[0]


def test_a_pypi_venv_whose_interpreter_is_gone_or_will_not_start_is_installed_again(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = _PythonTool(tmp_path, made_with="3.12.3", runs="3.12")
    monkeypatch.setattr(_engine, "run_installer", tool.install)
    monkeypatch.setattr(_engine, "read_version", tool.read)
    uv_exe, py_exe = _uv_and_python(home)
    record = _uv_tool("clang_tidy", "20.1.0")
    store = store_of(home)
    ensured = store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    )
    # Gone: the file the venv's interpreter resolved to is removed.
    _engine._venv_python(ensured.tool_dir / "venv").unlink()
    assert store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    ).installed
    assert tool.installs == 2
    # Will not start: the interpreter is there and answers nothing.
    tool.runs = ""
    marker = ensured.tool_dir / "venv" / _engine.RAN_ON
    marker.unlink(missing_ok=True)
    assert store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    ).installed
    assert tool.installs == 3


def test_an_unchanged_interpreter_is_asked_once_and_then_read_from_its_stamp(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe that finds the interpreter's file as last answered asks nothing.

    The first probe after the install asks the interpreter and records
    its stamp; every later one costs a stat. A changed file is asked
    again, and an answer that still matches keeps the install.
    """
    tool = _PythonTool(tmp_path, made_with="3.12.3", runs="3.12")
    monkeypatch.setattr(_engine, "run_installer", tool.install)
    monkeypatch.setattr(_engine, "read_version", tool.read)
    uv_exe, py_exe = _uv_and_python(home)
    record = _uv_tool("clang_tidy", "20.1.0")
    store = store_of(home)
    ensured = store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    )
    assert not store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    ).installed
    assert tool.asked == 1
    assert (ensured.tool_dir / "venv" / _engine.RAN_ON).is_file()
    assert not store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    ).installed
    assert tool.asked == 1
    # A patch release rewrites the interpreter's file: asked again, kept.
    python = _engine._venv_python(ensured.tool_dir / "venv")
    python.write_text("#!/bin/sh\n# 3.12.4\n")
    assert not store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    ).installed
    assert tool.asked == 2 and tool.installs == 1


def test_a_venv_that_records_no_version_is_not_judged(tmp_path: Path) -> None:
    """No `pyvenv.cfg`, or one that names no version, gives nothing to compare."""
    assert _engine._stale_venv(tmp_path) == ""
    (tmp_path / "pyvenv.cfg").write_text("home = /usr/bin\nversion_info = dev\n")
    assert _engine._stale_venv(tmp_path) == ""


def test_the_interpreter_home_names_is_stamped_on_windows(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Windows venv's interpreter is a launcher that stays put.

    The interpreter it starts, named by `home`, is stamped too, so a
    change there is asked again on Windows; elsewhere the venv's own
    interpreter is the link that moves, and `home` is not read.
    """
    tool = _PythonTool(tmp_path, made_with="3.12.3", runs="3.12")
    monkeypatch.setattr(_engine, "run_installer", tool.install)
    monkeypatch.setattr(_engine, "read_version", tool.read)
    uv_exe, py_exe = _uv_and_python(home)
    record = _uv_tool("clang_tidy", "20.1.0")
    store = store_of(home)
    ensured = store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    )
    base = tmp_path / "base"
    base.mkdir()
    (base / "python.exe").write_text("base\n")
    config = ensured.tool_dir / "venv" / "pyvenv.cfg"
    config.write_text(f"home = {base}\nversion_info = 3.12.3\n", encoding="utf-8")
    assert not store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    ).installed
    assert tool.asked == 1
    (base / "python.exe").write_text("base, patched\n")
    assert not store.ensure(
        record, "20.1.0", runtime=py_exe, installer=uv_exe, graph=tool.graph
    ).installed
    assert tool.asked == (2 if sys.platform == "win32" else 1)


def test_a_uv_tool_venv_whose_interpreter_changed_is_installed_again(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool locked before graphs installs through `uv tool`, venv and all."""
    answer = {"runs": "3.12"}
    installs: list[list[str]] = []
    uv_exe, py_exe = _uv_and_python(home)

    def installing(argv: list[str], env: dict[str, str]) -> int:
        installs.append(argv)
        bin_dir = Path(env["UV_TOOL_BIN_DIR"])
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / f"ruff{EXE}").write_text("launcher")
        venv = Path(env["UV_TOOL_DIR"]) / "ruff"
        made = _engine._venv_bin(venv)
        made.mkdir(parents=True, exist_ok=True)
        (made / f"python{EXE}").write_text("#!/bin/sh\n")
        (venv / "pyvenv.cfg").write_text("version_info = 3.12.3\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    monkeypatch.setattr(_engine, "read_version", lambda argv: answer["runs"])
    record = _uv_tool("ruff", "1.0.0")
    store = store_of(home)
    assert store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe).installed
    assert not store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe).installed
    answer["runs"] = "3.14"
    (home.uv / "tools" / "ruff@1.0.0" / "tools" / "ruff" / _engine.RAN_ON).unlink()
    assert store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe).installed
    assert len(installs) == 2


def test_an_npm_graph_installs_the_lockfile_and_resolves_nothing(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`npm ci` installs a lockfile and resolves nothing.

    A refusal names the graph and what resolves it again.
    """
    graph = tmp_path / "basedpyright.json"
    graph.write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    node = _node(home)
    record = _npm("basedpyright", "1.0.0")
    store = store_of(home)
    tool_dir = store._delegated_dir(
        "basedpyright", "npm", "1.0.0", _engine._graph_marker(graph)
    )
    calls: list[tuple[list[str], Path]] = []

    def installing(argv: list[str], env: dict[str, str], where: Path) -> int:
        calls.append((argv, where))
        made = where / "node_modules" / ".bin"
        made.mkdir(parents=True, exist_ok=True)
        (made / f"basedpyright{EXE}").write_text("#!/usr/bin/env node\n")
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", installing)
    ensured = store.ensure(record, "1.0.0", runtime=node, graph=graph)
    argv, where = calls[0]
    assert argv[2:] == ["ci", "--no-audit", "--no-fund"] and where == tool_dir
    # The manifest beside the lockfile is what npm ci judges it against.
    manifest = json.loads((tool_dir / "package.json").read_text())
    assert manifest["dependencies"] == {"basedpyright": "1.0.0"}
    assert (tool_dir / "package-lock.json").read_bytes() == graph.read_bytes()
    assert ensured.deployment.entry_points == (f"bin/basedpyright{EXE}",)

    monkeypatch.setattr(_engine, "run_installer_in", lambda argv, env, where: 1)
    other = _npm("cspell", "1.0.0")
    with pytest.raises(StoreError, match=r"the graph at .* is what this version"):
        store.ensure(other, "1.0.0", runtime=node, graph=graph)
    assert not list((home.npm / "tools").glob("cspell@1.0.0*"))


def test_a_uv_tool_is_installed_once_into_its_own_directory(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    def installing(argv: list[str], env: dict[str, str]) -> int:
        bin_dir = Path(env["UV_TOOL_BIN_DIR"])
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / f"ruff{EXE}").write_text("launcher")
        (bin_dir / "helper").write_text("launcher")
        return 0

    calls: list[list[str]] = []

    def counting(argv: list[str], env: dict[str, str]) -> int:
        calls.append(argv)
        return installing(argv, env)

    monkeypatch.setattr(_engine, "run_installer", counting)
    events: list[Event] = []
    store = Store(home, host=HOST, progress=events.append)
    uv_exe, py_exe = _uv_and_python(home)
    record = _uv_tool("ruff", "1.0.0")
    ensured = store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe)
    assert ensured.installed and ensured.tree is None
    assert ensured.tool_dir == home.uv / "tools" / "ruff@1.0.0"
    assert ensured.deployment.entry_points == ("bin/helper", f"bin/ruff{EXE}")
    assert ensured.paths == (ensured.tool_dir / "bin",)
    assert [e.action for e in events] == ["probe", "install"]
    # A second ensure is a probe: nothing installs again.
    again = store.ensure(record, "1.0.0", runtime=py_exe, installer=uv_exe)
    assert not again.installed and len(calls) == 1
    assert store.probe(record, "1.0.0") is not None
    # Offline, the installer is told so.
    Store(home, host=HOST, offline=True).ensure(
        _uv_tool("ruff", "2.0.0"), "2.0.0", runtime=py_exe, installer=uv_exe
    )
    assert calls[-1] == [
        str(uv_exe),
        "tool",
        "install",
        "--no-config",
        f"--python={py_exe}",
        "--no-python-downloads",
        "ruff-package==2.0.0",
        "--offline",
    ]
    # The launchers link like any entry point.
    links = store.link([ensured], home.root / "bin")
    assert sorted(p.name for p in links) == [f"helper{EXE}", f"ruff{EXE}"]


def test_a_system_tool_is_found_on_path_and_held_to_its_floor(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(home, host=HOST)
    record = Record(
        "git",
        kind="system",
        min_version="2.40",
        deltas=_uv_tool("git", "2.55.0").deltas,
    )
    monkeypatch.setattr("shutil.which", lambda name, path=None: None)
    with pytest.raises(StoreError, match=r"git: not on PATH .* a system tool"):
        store.ensure(record, "2.55.0")
    assert store.probe(record, "2.55.0") is None
    monkeypatch.setattr("shutil.which", lambda name, path=None: "/usr/bin/git")
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.39.1")
    with pytest.raises(
        StoreError, match=r"git: /usr/bin/git reports 2\.39\.1, below the floor 2\.40"
    ):
        store.ensure(record, "2.55.0")
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.55.0")
    ensured = store.ensure(record, "2.55.0")
    assert not ensured.installed and ensured.tool_dir == Path("/usr/bin")
    assert ensured.deployment.entry_points == ("git",) and ensured.paths == (
        Path("/usr/bin"),
    )
    # The version the machine's copy printed rides the outcome, so a
    # receipt can say what answered.
    assert ensured.answered == "2.55.0"
    probed = store.probe(record, "2.55.0")
    assert probed is not None and probed.tool_dir == Path("/usr/bin")
    # No floor in the record: the locked version is the newest reading, not
    # a floor, so the machine's own tool passes at any version, or at none.
    bare = Record("git", kind="system", deltas=record.deltas)
    monkeypatch.setattr(_engine, "read_version", lambda argv: "git version 2.39.1")
    unfloored = store.ensure(bare, "2.55.0")
    assert unfloored.tool_dir == Path("/usr/bin") and unfloored.answered == "2.39.1"
    monkeypatch.setattr(_engine, "read_version", lambda argv: "")
    silent = store.ensure(bare, "2.55.0")
    assert silent.tool_dir == Path("/usr/bin") and silent.answered == ""
    # A floored record still refuses a tool that prints no version.
    monkeypatch.setattr(_engine, "read_version", lambda argv: "")
    with pytest.raises(StoreError, match=r"reports no version, below the floor 2\.40"):
        store.ensure(record, "2.55.0")


def test_the_version_reader_reads_the_first_numeric_run_and_survives_no_tool(
    tmp_path: Path,
) -> None:
    printed = _engine._read_version([sys.executable, "--version"])
    assert _engine._version_in(printed).count(".") >= 1
    assert _engine._read_version([str(tmp_path / "nope")]) == ""
    assert _engine._version_in("none") == ""


def test_a_delegated_install_runs_its_installer_with_the_environment_handed_over(
    tmp_path: Path,
) -> None:
    script = tmp_path / "echo.py"
    script.write_text(
        "import os, sys; open(sys.argv[1], 'w').write(os.environ['UV_TOOL_DIR'])"
    )
    out = tmp_path / "out"
    code = _engine._run_installer(
        [sys.executable, str(script), str(out)], {"UV_TOOL_DIR": "here"}
    )
    assert code == 0 and out.read_text() == "here"


def test_an_install_that_reads_its_directory_is_run_inside_it(tmp_path: Path) -> None:
    # `npm ci` reads the manifest and the lockfile beside it, so its
    # seam takes the directory to run in rather than the caller's.
    script = tmp_path / "here.py"
    script.write_text("import os, sys; open(sys.argv[1], 'w').write(os.getcwd())")
    where = tmp_path / "inside"
    where.mkdir()
    out = tmp_path / "out"
    code = _engine._run_installer_in([sys.executable, str(script), str(out)], {}, where)
    assert code == 0 and Path(out.read_text()).resolve() == where.resolve()


def test_an_offline_store_tells_the_graph_install_so(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Offline is the store's, so the install asks no index: the graph
    # names everything it needs and the cache either has it or it does not.
    graph = tmp_path / "ruff.txt"
    graph.write_text("ruff==1.0.0 --hash=sha256:00\n", encoding="utf-8")
    calls: list[list[str]] = []

    def installing(argv: list[str], env: dict[str, str]) -> int:
        calls.append(argv)
        if argv[1] == "venv":
            made = _engine._venv_bin(Path(argv[-1]))
            made.mkdir(parents=True, exist_ok=True)
            (made / f"ruff{EXE}").write_text("#!/bin/sh\n")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    monkeypatch.setattr(_engine, "read_version", lambda argv: f'["ruff{EXE}"]')
    uv_exe, py_exe = _uv_and_python(home)
    store = Store(home, host=HOST, offline=True)
    assert store.ensure(
        _uv_tool("ruff", "1.0.0"),
        "1.0.0",
        runtime=py_exe,
        installer=uv_exe,
        graph=graph,
    ).installed
    assert "--offline" in calls[1]


def test_an_origin_that_does_not_answer_is_a_store_refusal_naming_the_url(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source's refusal is the store's to name.

    The workspace reports it and goes on, which a raw exception would
    not let it do.
    """
    from livery.strongroom import Unreachable

    artifacts, _data = _tool()
    record = _record("tool", artifacts)

    def unreachable(url: str) -> bytes:
        raise Unreachable(f"{url}: HTTP 302")

    monkeypatch.setattr(_engine, "download", unreachable)
    with pytest.raises(StoreError, match=r"tool@1\.0\.0: the origin .* did not answer"):
        Store(home, host=HOST).ensure(record, "1.0.0")

    def refused(url: str) -> bytes:
        raise OSError("connection reset")

    monkeypatch.setattr(_engine, "download", refused)
    with pytest.raises(StoreError, match=r"connection reset"):
        Store(home, host=HOST).ensure(record, "1.0.0")


def test_a_stage_without_exclusion_keeps_what_the_deployment_would_leave_out(
    home: Home, origin: dict[str, bytes], tmp_path: Path
) -> None:
    from dataclasses import replace

    artifacts, _data = _tool()
    spec = _record("tool", artifacts, root="tool-1.0.0")
    spec = replace(spec, layout=replace(spec.layout, exclude=("README",)))
    _serve(origin, spec, artifacts)
    store = Store(home, host=HOST)
    deployment = resolve(spec, "1.0.0", HOST)
    # The exclusion applied first: the README goes.
    kept = tmp_path / "kept"
    members = store.stage("tool", "download", "1.0.0", deployment, kept)
    assert "README" in members and not (kept / "README").exists()
    # A look at the whole artifact leaves every member in place.
    whole = tmp_path / "whole"
    members = store.stage("tool", "download", "1.0.0", deployment, whole, exclude=False)
    assert "README" in members and (whole / "README").read_text() == "r"


def test_windows_npm_graph_wraps_cmd_launchers_instead_of_linking_posix_shims(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expose npm `.cmd` wrappers via `.cmd` launchers on Windows.

    On Windows, `npm ci` writes extensionless POSIX shims beside `.cmd`
    and `.ps1` wrappers in `node_modules/.bin`. Linking the POSIX shim
    leaves the command invisible to `PATHEXT`, and symlinking the `.cmd`
    wrapper breaks `%~dp0` inside it, so `bin` holds a `.cmd` launcher
    invoking the `.cmd` wrapper by absolute path.
    """
    monkeypatch.setattr(sys, "platform", "win32")
    graph = tmp_path / "basedpyright.json"
    graph.write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
    node = _node(home)

    # Refusal first: declared command has neither `.cmd` nor bare file.
    def install_missing(argv: list[str], env: dict[str, str], where: Path) -> int:
        made = where / "node_modules" / ".bin"
        made.mkdir(parents=True, exist_ok=True)
        (made / "other.cmd").write_text("@echo off\r\n", encoding="utf-8")
        manifest = where / "node_modules" / "cspell" / "package.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text('{"bin": {"cspell": "index.js"}}', encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", install_missing)
    with pytest.raises(StoreError, match=r"declares cspell, which the install did"):
        store_of(home).ensure(
            _npm("cspell", "1.0.0"), "1.0.0", runtime=node, graph=graph
        )
    assert not list((home.npm / "tools").glob("cspell@1.0.0*"))

    # Manifest names bare commands; only the package's `.cmd` wrappers reach `bin`.
    def install_manifest(argv: list[str], env: dict[str, str], where: Path) -> int:
        made = where / "node_modules" / ".bin"
        made.mkdir(parents=True, exist_ok=True)
        for cmd in ("basedpyright", "pyright", "dep-only"):
            (made / cmd).write_text("#!/bin/sh\n", encoding="utf-8")
            (made / f"{cmd}.cmd").write_text("@echo off\r\n", encoding="utf-8")
            (made / f"{cmd}.ps1").write_text("# ps1\n", encoding="utf-8")
        manifest = where / "node_modules" / "basedpyright" / "package.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            '{"bin": {"basedpyright": "index.js", "pyright": "pyright.js"}}',
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", install_manifest)
    # A pre-existing Windows install with only extensionless POSIX shims is
    # treated as stale and reinstalled with `.cmd` launchers.
    events: list[Event] = []
    store = Store(home, host=HOST, progress=events.append)
    marker = _engine._graph_marker(graph)
    stale_dir = store._delegated_dir("basedpyright", "npm", "1.0.0", marker)
    stale_bin = stale_dir / "bin"
    stale_bin.mkdir(parents=True)
    (stale_bin / "basedpyright").write_text("#!/bin/sh\n", encoding="utf-8")
    _engine._write_delegated_marker(stale_dir, marker)
    ensured = store.ensure(
        _npm("basedpyright", "1.0.0"), "1.0.0", runtime=node, graph=graph
    )
    assert ensured.installed
    assert any(e.action == "stale" for e in events)
    assert ensured.deployment.entry_points == (
        "bin/basedpyright.cmd",
        "bin/pyright.cmd",
    )
    launcher = ensured.tool_dir / "bin" / "basedpyright.cmd"
    assert not launcher.is_symlink()
    target = ensured.tool_dir / "node_modules" / ".bin" / "basedpyright.cmd"
    assert launcher.read_text(encoding="utf-8") == f'@echo off\n"{target}" %*\n'
    # Once `.cmd` launchers are present, a second ensure is a probe.
    again = store.ensure(
        _npm("basedpyright", "1.0.0"), "1.0.0", runtime=node, graph=graph
    )
    assert not again.installed

    # Unreadable manifest falls back to `.cmd` files in `.bin`, skipping shims.
    def install_fallback_cmd(argv: list[str], env: dict[str, str], where: Path) -> int:
        made = where / "node_modules" / ".bin"
        made.mkdir(parents=True, exist_ok=True)
        (made / "tool").write_text("#!/bin/sh\n", encoding="utf-8")
        (made / "tool.cmd").write_text("@echo off\r\n", encoding="utf-8")
        (made / "tool.ps1").write_text("# ps1\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", install_fallback_cmd)
    fallback = store_of(home).ensure(
        _npm("fallback", "1.0.0"), "1.0.0", runtime=node, graph=graph
    )
    assert fallback.deployment.entry_points == ("bin/tool.cmd",)

    # Fallback with no `.cmd` wrappers links the bare executable as before.
    def install_fallback_exe(argv: list[str], env: dict[str, str], where: Path) -> int:
        made = where / "node_modules" / ".bin"
        made.mkdir(parents=True, exist_ok=True)
        (made / "plain.exe").write_text("exe", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", install_fallback_exe)
    plain = store_of(home).ensure(
        _npm("plain", "1.0.0"), "1.0.0", runtime=node, graph=graph
    )
    assert plain.deployment.entry_points == ("bin/plain.exe",)


def test_windows_pypi_graph_copies_exe_console_scripts(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copy `<script>.exe` from `Scripts/` when console script names omit `.exe`.

    `importlib.metadata` reports bare `console_scripts` names (`py.test`,
    `pytest`) on Windows while `uv pip install` writes `<name>.exe`
    under `venv/Scripts/`.
    """
    monkeypatch.setattr(sys, "platform", "win32")
    uv_exe, py_exe = _uv_and_python(home)
    graph = tmp_path / "pytest.txt"
    graph.write_text("pytest==9.2.0 --hash=sha256:00\n", encoding="utf-8")

    # Refusal when neither `<script>.exe` nor `<script>` exists in Scripts/.
    monkeypatch.setattr(_engine, "run_installer", lambda argv, env: 0)
    monkeypatch.setattr(_engine, "read_version", lambda argv: '["missing"]')
    with pytest.raises(StoreError, match=r"declares missing, which its install did"):
        store_of(home).ensure(
            _uv_tool("missing", "1.0.0"),
            "1.0.0",
            runtime=py_exe,
            installer=uv_exe,
            graph=graph,
        )
    assert not list((home.uv / "tools").glob("missing@1.0.0*"))

    def installing(argv: list[str], env: dict[str, str]) -> int:
        if argv[1] == "venv":
            scripts = _engine._venv_bin(Path(argv[-1]))
            scripts.mkdir(parents=True, exist_ok=True)
            for exe in (
                "clang-format-diff.exe",
                "py.test.exe",
                "pytest.exe",
                "python.exe",
                "ruff.exe",
            ):
                (scripts / exe).write_text("exe", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    monkeypatch.setattr(
        _engine,
        "read_version",
        lambda argv: '["clang-format-diff.py", "py.test", "pytest"]',
    )
    ensured = store_of(home).ensure(
        _uv_tool("pytest", "9.2.0"),
        "9.2.0",
        runtime=py_exe,
        installer=uv_exe,
        graph=graph,
    )
    assert ensured.deployment.entry_points == (
        "bin/clang-format-diff.exe",
        "bin/py.test.exe",
        "bin/pytest.exe",
    )
    assert not (ensured.tool_dir / "bin" / "python.exe").exists()

    # A script name that already carries `.exe` still resolves cleanly.
    monkeypatch.setattr(_engine, "read_version", lambda argv: '["ruff.exe"]')
    direct = store_of(home).ensure(
        _uv_tool("ruff", "1.0.0"),
        "1.0.0",
        runtime=py_exe,
        installer=uv_exe,
        graph=graph,
    )
    assert direct.deployment.entry_points == ("bin/ruff.exe",)


def test_supply_many_runs_concurrently_orders_runtimes_and_isolates_failures(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Store.supply_many` bounds concurrency, orders runtimes, and keeps going on error."""
    from livery.toolroom import SupplyRequest

    alpha_zip = make_zip({"bin/alpha": b"#!/bin/sh\n"})
    beta_zip = make_zip({"bin/beta": b"#!/bin/sh\n"})
    node_zip = make_zip(
        {
            "bin/node": b"#!/bin/sh\n",
            "lib/node_modules/npm/bin/npm-cli.js": b"// npm\n",
        }
    )
    dotnet_zip = make_zip({"dotnet": b"#!/bin/sh\n"})

    alpha_rec = _record("alpha", {HOST: alpha_zip}, entry_points=("bin/alpha",))
    beta_rec = _record("beta", {HOST: beta_zip}, entry_points=("bin/beta",))
    node_rec = _record(
        "node", {HOST: node_zip}, version="22.0.0", entry_points=("bin/node",)
    )
    dotnet_rec = _record(
        "dotnet",
        {HOST: dotnet_zip},
        version="9.0.0",
        paths=(".",),
        entry_points=("dotnet",),
    )

    alpha_dep = resolve(alpha_rec, "1.0.0", HOST)
    beta_dep = resolve(beta_rec, "1.0.0", HOST)
    node_dep = resolve(node_rec, "22.0.0", HOST)
    dotnet_dep = resolve(dotnet_rec, "9.0.0", HOST)

    payloads = {
        alpha_dep.url: alpha_zip,
        beta_dep.url: beta_zip,
        node_dep.url: node_zip,
        dotnet_dep.url: dotnet_zip,
    }
    barrier = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    in_flight = 0
    peak = 0

    def downloading(url: str) -> bytes:
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        try:
            if url in (alpha_dep.url, beta_dep.url):
                barrier.wait()
            return payloads[url]
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(_engine, "download", downloading)

    seen_runtime: dict[str, str] = {}

    def installing(argv: list[str], env: dict[str, str]) -> int:
        if "--global" in argv:
            seen_runtime["lint"] = argv[0]
            prefix = Path(
                next(a for a in argv if a.startswith("--prefix=")).split("=", 1)[1]
            )
            bin_dir = prefix if prefix.name == "bin" else prefix / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "lint").write_text("#!/bin/sh\n", encoding="utf-8")
            if sys.platform == "win32":
                (bin_dir / "lint.cmd").write_text("@echo off\r\n", encoding="utf-8")
        elif "tool" in argv and "install" in argv:
            seen_runtime["toolx"] = argv[0]
            tool_path = Path(argv[argv.index("--tool-path") + 1])
            tool_path.mkdir(parents=True, exist_ok=True)
            (tool_path / "toolx").write_text("#!/bin/sh\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    monkeypatch.setattr(
        _engine,
        "run_installer_in",
        lambda argv, env, cwd: installing(argv, env),
    )

    # Progress callback must never be entered concurrently.
    active_progress = 0
    overlap = False
    events: list[Event] = []

    def progress(event: Event) -> None:
        nonlocal active_progress, overlap
        if active_progress:
            overlap = True
        active_progress += 1
        time.sleep(0.002)
        events.append(event)
        active_progress -= 1

    store = Store(home, host=HOST, progress=progress)

    with pytest.raises(ValueError, match="max_workers"):
        store.supply_many((), max_workers=0)
    assert store.supply_many(()) == ()

    # Deliberately place dependents ahead of their runtimes, plus one failing tool.
    requests = (
        SupplyRequest("lint", "npm", "1.0.0"),
        SupplyRequest("toolx", "dotnet", "1.0.0"),
        SupplyRequest("broken", "download", "1.0.0", None),
        SupplyRequest("alpha", "download", "1.0.0", alpha_dep),
        SupplyRequest("beta", "download", "1.0.0", beta_dep),
        SupplyRequest("node", "download", "22.0.0", node_dep),
        SupplyRequest("dotnet", "download", "9.0.0", dotnet_dep),
    )
    outcomes = store.supply_many(requests, max_workers=2)
    assert [o.name for o in outcomes] == [r.name for r in requests]
    assert peak == 2
    assert not overlap
    assert events

    by_name = {o.name: o for o in outcomes}
    assert by_name["alpha"].ensured is not None and by_name["alpha"].ensured.installed
    assert by_name["beta"].ensured is not None and by_name["beta"].ensured.installed
    assert by_name["node"].ensured is not None
    assert by_name["dotnet"].ensured is not None
    assert by_name["lint"].ensured is not None
    assert by_name["toolx"].ensured is not None
    assert seen_runtime["lint"] == str(
        by_name["node"].ensured.tool_dir / "bin" / "node"
    )
    assert seen_runtime["toolx"] == str(by_name["dotnet"].ensured.tool_dir / "dotnet")
    assert by_name["broken"].ensured is None
    assert "broken" in by_name["broken"].error

    # A failing runtime still unblocks its dependent with a clear StoreError.
    failed_runtime = store.supply_many(
        (
            SupplyRequest("cspell", "npm", "9.0.0", runtime="bun"),
            SupplyRequest("bun", "download", "1.3.0", None),
        )
    )
    assert failed_runtime[0].ensured is None and "bun" in failed_runtime[0].error
    assert failed_runtime[1].ensured is None and "bun" in failed_runtime[1].error

    # A request handed a pre-resolved runtime_exe runs immediately without waiting.
    pre_resolved = store.supply_many(
        (
            SupplyRequest(
                "lint",
                "npm",
                "1.0.0",
                runtime_exe=by_name["node"].ensured.tool_dir / "bin" / "node",
            ),
        )
    )
    assert pre_resolved[0].ensured is not None


def test_fetch_lands_artifacts_concurrently_and_deduplicates_digests(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Store.fetch` downloads distinct digests in parallel and deduplicates shared ones."""
    one_bytes = make_zip({"bin/one": b"one"})
    two_bytes = make_zip({"bin/two": b"two"})

    # Record `one` shares one digest across HOST and OTHER; `two` has a distinct digest.
    rec_one = _record(
        "one", {HOST: one_bytes, OTHER: one_bytes}, entry_points=("bin/one",)
    )
    rec_two = _record("two", {HOST: two_bytes}, entry_points=("bin/two",))

    barrier = threading.Barrier(2, timeout=5)
    downloads: list[str] = []
    lock = threading.Lock()

    def downloading(url: str) -> bytes:
        with lock:
            downloads.append(url)
        barrier.wait()
        return one_bytes if "/one/" in url else two_bytes

    monkeypatch.setattr(_engine, "download", downloading)
    store = store_of(home)

    with pytest.raises(ValueError, match="max_workers"):
        store.fetch([rec_one], into=tmp_path / "bad", max_workers=0)

    mirror = tmp_path / "mirror"
    fetched = store.fetch(
        [rec_one, rec_two], hosts=(HOST, OTHER), into=mirror, max_workers=2
    )
    assert [(f.name, f.host, f.landed) for f in fetched] == [
        ("one", HOST, True),
        ("one", OTHER, False),
        ("two", HOST, True),
    ]
    assert len(downloads) == 2

    # Failing downloads propagate StoreError cleanly even when multiple fail at once.
    bad_one = _record(
        "bad1", {HOST: make_zip({"bin/bad1": b"bad1"})}, entry_points=("bin/bad1",)
    )
    bad_two = _record(
        "bad2", {HOST: make_zip({"bin/bad2": b"bad2"})}, entry_points=("bin/bad2",)
    )
    fail_barrier = threading.Barrier(2, timeout=5)

    def failing_download(url: str) -> bytes:
        fail_barrier.wait()
        raise OSError("connection refused")

    monkeypatch.setattr(_engine, "download", failing_download)
    with pytest.raises(StoreError, match=r"bad[12]@1\.0\.0"):
        store.fetch(
            [bad_one, bad_two],
            hosts=(HOST,),
            into=tmp_path / "mirror-fail",
            max_workers=2,
        )


def test_run_subprocess_flushes_stdout_and_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Installer subprocesses buffer output and flush stdout/stderr atomically."""
    code = _engine._run_installer(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('out\\n'); sys.stderr.write('err\\n')",
        ],
        {},
    )
    assert code == 0
    captured = capsys.readouterr()
    assert captured.out == "out\n"
    assert captured.err == "err\n"

    code = _engine._run_installer(
        [sys.executable, "-c", "import sys; sys.stdout.write('only-out\\n')"], {}
    )
    assert code == 0
    captured = capsys.readouterr()
    assert captured.out == "only-out\n"
    assert captured.err == ""

    code = _engine._run_installer(
        [sys.executable, "-c", "import sys; sys.stderr.write('only-err\\n')"], {}
    )
    assert code == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "only-err\n"


def test_rename_layout_installs_links_and_refuses_missing_or_escaping_paths(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`rename` moves unpacked assets before entry-point checks, linking, and collection."""
    from livery.toolroom import Deployment

    # Archive ships a platform-suffixed binary; rename lands it under its command name.
    raw_name = f"mytool-linux-amd64{EXE}"
    cmd_name = f"mytool{EXE}"
    archive = make_zip({f"bin/{raw_name}": b"#!/bin/sh\necho ok\n"})
    record = Record(
        "mytool",
        kind="download",
        hosts=(HOST,),
        layout=Layout(
            entry_points=(f"bin/{cmd_name}",),
            paths=("bin",),
            rename={f"bin/{raw_name}": f"bin/{cmd_name}"},
        ),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {HOST: Artifact("https://origin.test/mytool.zip", sha(archive))},
            ),
        ),
    )
    monkeypatch.setattr(_engine, "download", lambda url: archive)
    store = Store(home, host=HOST)
    ensured = store.ensure(record, "1.0.0")
    assert ensured.installed
    assert (ensured.tool_dir / "bin" / cmd_name).is_file()
    assert not (ensured.tool_dir / "bin" / raw_name).exists()

    # Linking exposes the renamed executable under its command name on POSIX and Windows.
    bin_dir = tmp_path / "bin"
    store.link([ensured], bin_dir)
    assert (bin_dir / cmd_name).exists()

    # Missing rename source refuses clearly.
    bad_src = Deployment(
        "https://origin.test/mytool.zip",
        sha(archive),
        "",
        "",
        "zip",
        (f"bin/{cmd_name}",),
        ("bin",),
        {},
        {},
        (),
        rename={"bin/no-such-binary": f"bin/{cmd_name}"},
    )
    with pytest.raises(
        StoreError, match=r"rename source 'bin/no-such-binary' is missing"
    ):
        store.supply("mytool-miss", "download", "1.0.0", deployment=bad_src)

    # Path traversal escape in _apply_renames refuses clearly.
    escaping = Deployment(
        "https://origin.test/mytool.zip",
        sha(archive),
        "",
        "",
        "zip",
        (f"bin/{cmd_name}",),
        ("bin",),
        {},
        {},
        (),
        rename={"../outside": f"bin/{cmd_name}"},
    )
    with pytest.raises(StoreError, match=r"escapes the install directory"):
        _engine._apply_renames("mytool-esc", "1.0.0", escaping, tmp_path / "scratch")


def test_interrupted_download_view_recovers_via_intent_marker(
    home: Home, origin: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A half-made view marked by the store's intent file is cleaned up and rebuilt."""
    artifacts, _data = _tool()
    spec = _record("tool", artifacts)
    _serve(origin, spec, artifacts)
    dep_digest = resolve(spec, "1.0.0", HOST).digest()
    target = home.tool_dir("tool", "1.0.0", dep_digest)
    target.mkdir(parents=True)
    partial = target / "partial-bin"
    partial.write_text("half", encoding="utf-8")
    partial.chmod(stat.S_IRUSR)
    if sys.platform != "win32":
        os.symlink("partial-bin", target / "partial-link")
    intent = _engine._view_intent(target)
    intent.write_text("sha256:" + "0" * 64, encoding="utf-8")

    ensured = Store(home, host=HOST).ensure(spec, "1.0.0")
    assert ensured.installed and ensured.tool_dir == target
    assert not intent.exists()
    assert not partial.exists()
    assert (target / "tool-1.0.0" / "bin" / f"tool{EXE}").is_file()

    # Failed view fill cleans up partial target and removes the intent file.
    store = Store(home, host=HOST)
    fresh_target = home.tools / "failing@1.0.0"

    def explode(tree_digest: Any, at: Path) -> Any:
        _ = tree_digest
        at.mkdir(parents=True, exist_ok=True)
        (at / "half").write_text("partial", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(store.objects, "view", explode)
    assert ensured.tree is not None
    with pytest.raises(OSError, match="disk full"):
        store._populate_view("failing", "1.0.0", ensured.tree, fresh_target)
    assert not fresh_target.exists()
    assert not _engine._view_intent(fresh_target).exists()

    def explode_early(tree_digest: Any, at: Path) -> Any:
        _ = (tree_digest, at)
        raise OSError("missing blob")

    monkeypatch.setattr(store.objects, "view", explode_early)
    with pytest.raises(OSError, match="missing blob"):
        store._populate_view("failing", "1.0.0", ensured.tree, fresh_target)
    assert not _engine._view_intent(fresh_target).exists()

    # Legacy view names (without deployment suffix) and non-tool views parse cleanly.
    assert _engine._parse_view_name("plain") is None
    assert _engine._parse_view_name("@1.0.0") is None
    assert _engine._parse_view_name("tool@1.0.0") == ("tool", "1.0.0", "")
    monkeypatch.undo()
    store.objects.view(ensured.tree, home.tools / "not-a-tool-view")
    assert store.audit_views() == ()


def test_delegated_install_requires_completion_marker_and_coexists_across_graphs(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Partial installs without the marker are ignored; distinct graphs coexist."""
    graph_a = tmp_path / "a.toml"
    graph_a.write_text("ruff==1.0.0 --hash=sha256:aa\n", encoding="utf-8")
    graph_b = tmp_path / "b.toml"
    graph_b.write_text("ruff==1.0.0 --hash=sha256:bb\n", encoding="utf-8")
    record = _uv_tool("ruff", "1.0.0")
    store = Store(home, host=HOST)
    dir_a = store._delegated_dir(
        "ruff", "pypi", "1.0.0", _engine._graph_marker(graph_a)
    )

    # Partial install: bin/ has a launcher, but DELEGATED_MARKER is missing.
    (dir_a / "bin").mkdir(parents=True)
    (dir_a / "bin" / f"ruff{EXE}").write_text("stale", encoding="utf-8")
    (dir_a / "leftover").write_text("garbage", encoding="utf-8")
    assert store.probe(record, "1.0.0", graph=graph_a) is None

    # A wrong marker value or a missing graph file also probes absent / refuses supply.
    _engine._write_delegated_marker(dir_a, "sha256:" + "0" * 64)
    assert store.probe(record, "1.0.0", graph=graph_a) is None
    missing_graph = tmp_path / "does-not-exist.toml"
    assert store.probe(record, "1.0.0", graph=missing_graph) is None
    with pytest.raises(StoreError, match=r"graph file .* cannot be read"):
        store.ensure(record, "1.0.0", graph=missing_graph)

    calls: list[list[str]] = []

    def installing(argv: list[str], env: dict[str, str]) -> int:
        calls.append(argv)
        if argv[1] == "venv":
            made = _engine._venv_bin(Path(argv[-1]))
            made.mkdir(parents=True, exist_ok=True)
            (made / f"ruff{EXE}").write_text("#!/bin/sh\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer", installing)
    monkeypatch.setattr(_engine, "read_version", lambda argv: f'["ruff{EXE}"]')

    uv_exe, py_exe = _uv_and_python(home)
    ensured_a = store.ensure(
        record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph_a
    )
    assert ensured_a.installed and ensured_a.tool_dir == dir_a
    assert not (dir_a / "leftover").exists()
    assert (dir_a / _engine.DELEGATED_MARKER).read_text(encoding="utf-8").strip() == (
        _engine._graph_marker(graph_a)
    )
    assert store.probe(record, "1.0.0", graph=graph_a) is not None

    # A changed graph installs into its own directory while keeping graph_a intact.
    ensured_b = store.ensure(
        record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph_b
    )
    assert ensured_b.installed and ensured_b.tool_dir != dir_a
    assert (dir_a / "bin" / f"ruff{EXE}").is_file()
    assert (ensured_b.tool_dir / "bin" / f"ruff{EXE}").is_file()
    assert not store.ensure(
        record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph_a
    ).installed
    assert not store.ensure(
        record, "1.0.0", runtime=py_exe, installer=uv_exe, graph=graph_b
    ).installed

    # A partial dotnet directory without a marker is wiped and reinstalled cleanly.
    sdk = _sdk(home)
    dotnet_rec = _dotnet("dotnet-coverage", "18.11.2")
    partial_dn = home.dotnet / "tools" / "dotnet-coverage@18.11.2"
    (partial_dn / "bin").mkdir(parents=True)
    (partial_dn / "stale").write_text("old", encoding="utf-8")

    def fake_dotnet(argv: list[str], env: dict[str, str], cwd: Path) -> int:
        _ = (env, cwd)
        bin_dir = Path(argv[argv.index("--tool-path") + 1])
        bin_dir.mkdir(parents=True, exist_ok=True)
        (bin_dir / f"dotnet-coverage{EXE}").write_text("shim", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", fake_dotnet)
    dn_ensured = store.ensure(dotnet_rec, "18.11.2", runtime=sdk)
    assert dn_ensured.installed and not (partial_dn / "stale").exists()


def test_engine_containment_refuses_escaping_file_root_shim_and_entry_point(
    home: Home, tmp_path: Path
) -> None:
    """Engine enforces install-directory containment even on synthetic Deployments."""
    from livery.toolroom import Deployment

    store = Store(home, host=HOST)
    into = tmp_path / "scratch"
    into.mkdir()
    artifact = tmp_path / "payload.bin"
    artifact.write_bytes(b"payload")
    archive = make_zip({"ok/tool": b"x"})
    archive_path = tmp_path / "a.zip"
    archive_path.write_bytes(archive)

    bad_file = Deployment(
        "https://origin.test/tool",
        sha(b"payload"),
        "",
        "../escape",
        "file",
        (),
        (),
        {},
        {},
        (),
    )
    with pytest.raises(StoreError, match=r"file '\.\./escape' escapes"):
        store._unpack("t", "download", bad_file, artifact, into)

    bad_root = Deployment(
        "https://origin.test/a.zip",
        sha(archive),
        "../../../victim",
        "",
        "zip",
        (),
        (),
        {},
        {},
        (),
    )
    with pytest.raises(StoreError, match=r"root '\.\./\.\./\.\./victim' escapes"):
        store._unpack("t", "download", bad_root, archive_path, into)

    bad_shim_link = Deployment(
        "https://origin.test/a.zip",
        sha(archive),
        "",
        "",
        "zip",
        (),
        (),
        {},
        {"../../escape": "tool"},
        (),
    )
    with pytest.raises(StoreError, match=r"shim '\.\./\.\./escape' -> 'tool' escapes"):
        _engine._apply_shims("t", "1.0.0", bad_shim_link, into)

    bad_shim_target = Deployment(
        "https://origin.test/a.zip",
        sha(archive),
        "",
        "",
        "zip",
        (),
        (),
        {},
        {"alias": "/bin/sh"},
        (),
    )
    with pytest.raises(StoreError, match=r"shim 'alias' -> '/bin/sh' escapes"):
        _engine._apply_shims("t", "1.0.0", bad_shim_target, into)

    bad_shim_rel = Deployment(
        "https://origin.test/a.zip",
        sha(archive),
        "",
        "",
        "zip",
        (),
        (),
        {},
        {"alias": "../escape"},
        (),
    )
    with pytest.raises(StoreError, match=r"shim 'alias' -> '\.\./escape' escapes"):
        _engine._apply_shims("t", "1.0.0", bad_shim_rel, into)

    bad_entry = Deployment(
        "https://origin.test/a.zip",
        sha(archive),
        "",
        "",
        "zip",
        ("/bin/sh",),
        (".",),
        {},
        {},
        (),
    )
    with pytest.raises(StoreError, match=r"entry point '/bin/sh' escapes"):
        _engine._require_entry_points("t", "1.0.0", HOST, bad_entry, into)


def test_cache_dirs_exclude_tools_and_offline_rematerialises_view_from_objects(
    home: Home,
    origin: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring a cached home without tools/ re-materialises views offline.

    Archives only CACHE_DIRS (excluding tools/) and verifies that:
    - Deleting tools/ while leaving store/ (including stale view index
      records) causes probe() to report absent and offline ensure() to
      re-materialise from store/objects/ with zero network calls.
    - POSIX store/objects/ blobs stay read-only (0o444) after re-view.
    - When a tree object is missing from store/objects/, ensure() cleanly
      falls back to staging the artifact again.
    """
    from livery.toolroom import CACHE_DIRS

    assert CACHE_DIRS == ("store", "uv", "npm", "dotnet", "graphs", "indexes")
    assert "tools" not in CACHE_DIRS
    assert home.cache_dirs == tuple(home.root / name for name in CACHE_DIRS)

    artifacts, _data = _tool()
    spec = _record("tool", artifacts, root="tool-1.0.0")
    _serve(origin, spec, artifacts)
    online = Store(home, host=HOST)
    ensured = online.ensure(spec, spec.versions[-1])
    assert ensured.installed and ensured.tree is not None
    exe_path = ensured.tool_dir / "bin" / f"tool{EXE}"
    assert exe_path.is_file()

    # Enforce 0o444 on every POSIX blob under store/objects/ before cache restore.
    blob_paths = [
        path for path in (home.store / "objects").rglob("*") if path.is_file()
    ]
    assert blob_paths
    if os.name == "posix":
        for path in blob_paths:
            path.chmod(0o444)

    # Simulate restoring a CI cache containing only CACHE_DIRS (no tools/),
    # leaving stale store/index/views/*.json intact inside store/.
    _engine._rmtree_writable(home.tools)
    assert not home.tools.exists()

    def refuse_fetch(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError(
            "network fetch must not run when store/objects/ holds tree"
        )

    monkeypatch.setattr(_engine, "_download", refuse_fetch)
    events: list[Event] = []
    offline = Store(home, host=HOST, offline=True, progress=events.append)
    assert offline.probe(spec, spec.versions[-1]) is None
    restored = offline.ensure(spec, spec.versions[-1])
    assert restored.installed
    assert restored.tree == ensured.tree
    assert exe_path.read_bytes() == b"#!/bin/sh\necho hi\n"
    assert [e.action for e in events] == ["probe", "install"]
    if os.name == "posix":
        assert exe_path.stat().st_mode & stat.S_IXUSR
        for path in blob_paths:
            assert stat.S_IMODE(path.stat().st_mode) == 0o444

    # Corrupt/evict the collected tree object while keeping the archive in
    # store/objects/: ensure() falls back from the fast path to stage().
    _engine._rmtree_writable(home.tools)
    online.objects.evict(ensured.tree)
    recovered = online.ensure(spec, spec.versions[-1])
    assert recovered.installed
    assert exe_path.read_bytes() == b"#!/bin/sh\necho hi\n"


def test_multi_component_overlay_install_executables_link_and_fetch(
    home: Home,
    origin: dict[str, bytes],
    tmp_path: Path,
) -> None:
    """Multi-archive component overlays merge trees, keep executables, and mirror."""
    from livery.toolroom import Component

    rustc_tar = make_tar(
        {
            "rustc-1.0.0/install.sh": b"#!/bin/sh\nexit 1\n",
            "rustc-1.0.0/rustc/bin/rustc" + EXE: b"#!/bin/sh\necho rustc\n",
            "rustc-1.0.0/rustc/lib/rustlib/bin/rust-lld" + EXE: b"#!/bin/sh\n",
            "rustc-1.0.0/rustc/lib/note.txt": b"old",
        },
        executable=(
            "rustc-1.0.0/install.sh",
            "rustc-1.0.0/rustc/bin/rustc" + EXE,
            "rustc-1.0.0/rustc/lib/rustlib/bin/rust-lld" + EXE,
            "rustc-1.0.0/rustc/lib/note.txt",
        ),
    )
    cargo_zip = make_zip(
        {
            "cargo-1.0.0/cargo/bin/cargo" + EXE: b"#!/bin/sh\necho cargo\n",
            "cargo-1.0.0/cargo/lib/note.txt": b"merged",
        },
        executable=("cargo-1.0.0/cargo/bin/cargo" + EXE,),
    )
    u1 = "https://origin.test/dist/rustc-1.0.0.tar.gz"
    u2 = "https://origin.test/dist/cargo-1.0.0.zip"
    origin[u1] = rustc_tar
    origin[u2] = cargo_zip

    c1 = Component(u1, sha(rustc_tar), "rustc-{version}/rustc")
    c2 = Component(u2, sha(cargo_zip), "cargo-{version}/cargo")
    art = Artifact.from_json({"components": [c1.to_json(), c2.to_json()]}, where="art")
    spec = Record(
        "rust",
        hosts=(HOST,),
        layout=Layout(
            entry_points=(f"bin/rustc{EXE}", f"bin/cargo{EXE}"),
            executables=(f"lib/rustlib/bin/rust-lld{EXE}",),
            paths=("bin",),
        ),
        deltas=(RecordDelta(1, "1.0.0", "", {HOST: art}),),
    )

    store = Store(home, host=HOST)
    ensured = store.ensure(spec, "1.0.0")
    assert ensured.installed
    # Outer install.sh wrapper sibling was discarded by nested component root hoisting.
    assert not (ensured.tool_dir / "install.sh").exists()
    assert (ensured.tool_dir / "lib" / "note.txt").read_bytes() == b"merged"
    rustc_bin = ensured.tool_dir / "bin" / f"rustc{EXE}"
    cargo_bin = ensured.tool_dir / "bin" / f"cargo{EXE}"
    lld_bin = ensured.tool_dir / "lib" / "rustlib" / "bin" / f"rust-lld{EXE}"
    assert rustc_bin.is_file() and cargo_bin.is_file() and lld_bin.is_file()
    if os.name == "posix":
        assert rustc_bin.stat().st_mode & stat.S_IXUSR
        assert lld_bin.stat().st_mode & stat.S_IXUSR
        assert not (
            (ensured.tool_dir / "lib" / "note.txt").stat().st_mode & stat.S_IXUSR
        )

    # Store.link exposes entry_points in bin_dir, NOT internal executables.
    bin_dir = tmp_path / "linked-bin"
    linked = store.link([ensured], bin_dir)
    assert {p.name for p in linked} == {f"rustc{EXE}", f"cargo{EXE}"}
    assert not (bin_dir / f"rust-lld{EXE}").exists()

    # Store.fetch mirrors every component archive of a multi-component record.
    fetched = store.fetch([spec], into=tmp_path / "mirror", hosts=(HOST,))
    assert len(fetched) == 2
    assert {f.digest.encoded for f in fetched} == {sha(rustc_tar), sha(cargo_zip)}

    # Deployment-level root hoisting on a multi-component overlay + error branches.
    sub_zip = make_zip({"inner/bin/t" + EXE: b"#!/bin/sh\n"})
    u_sub = "https://origin.test/dist/sub.zip"
    origin[u_sub] = sub_zip
    sub_art = Artifact.from_json(
        {"components": [Component(u_sub, sha(sub_zip)).to_json()]}, where="art"
    )
    hoisted_spec = Record(
        "subtool",
        hosts=(HOST,),
        layout=Layout(root="inner", entry_points=(f"bin/t{EXE}",), paths=("bin",)),
        deltas=(RecordDelta(1, "1.0.0", "", {HOST: sub_art}),),
    )
    ensured_sub = store.ensure(hoisted_spec, "1.0.0")
    assert (ensured_sub.tool_dir / "bin" / f"t{EXE}").is_file()

    # Missing executable in archive is refused.
    bad_exe_spec = Record(
        "badexe",
        hosts=(HOST,),
        layout=Layout(
            root="inner",
            entry_points=(f"bin/t{EXE}",),
            executables=("lib/missing",),
            paths=("bin",),
        ),
        deltas=(RecordDelta(1, "1.0.0", "", {HOST: sub_art}),),
    )
    with pytest.raises(StoreError, match=r"declared executable 'lib/missing' is not"):
        store.ensure(bad_exe_spec, "1.0.0")


def test_merge_tree_and_hoist_root_edge_cases(home: Home, tmp_path: Path) -> None:
    """_merge_tree, _hoist_root, and _unpack_archive refuse bad archives and roots."""
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    # File replaced by directory and directory replaced by file during overlay merge.
    (dst / "become_dir").write_text("file")
    (dst / "become_file").mkdir()
    (dst / "become_file" / "old").write_text("x")
    (src / "become_dir").mkdir()
    (src / "become_dir" / "child").write_text("ok")
    (src / "become_file").write_text("new")
    _engine._merge_tree(src, dst)
    assert (dst / "become_dir" / "child").read_text() == "ok"
    assert (dst / "become_file").read_text() == "new"
    (dst / "sibling_file").write_text("drop")
    (dst / "sibling_dir").mkdir()
    (dst / "sibling_dir" / "sub").write_text("drop")
    _engine._hoist_root("t", "become_dir", dst)
    assert (dst / "child").read_text() == "ok"
    assert not (dst / "sibling_file").exists()
    assert not (dst / "sibling_dir").exists()

    with pytest.raises(StoreError, match=r"escapes the install directory"):
        _engine._hoist_root("t", "../outside", dst)
    with pytest.raises(StoreError, match=r"has no root 'nope'"):
        _engine._hoist_root("t", "nope", dst)

    store = Store(home, host=HOST)
    bad_file = tmp_path / "bad.zip"
    bad_file.write_bytes(b"not a zip")
    into = tmp_path / "into"
    into.mkdir()
    with pytest.raises(StoreError, match=r"will not extract"):
        store._unpack_archive(
            "t", bad_file, into, url="https://x/bad.zip", form="zip", root="sub"
        )
    good_file = tmp_path / "good.zip"
    good_file.write_bytes(make_zip({"top/a": b"1"}))
    with pytest.raises(StoreError, match=r"escapes the install directory"):
        store._unpack_archive(
            "t", good_file, into, url="https://x/good.zip", form="zip", root="../out"
        )


def test_run_subprocess_oserror_returns_minus_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = _engine._run_subprocess(
        ["/nonexistent-toolroom-installer-xyz"], {}, tmp_path
    )
    assert code == -1
    assert capsys.readouterr().err.strip() != ""


def test_supply_many_policy_denied_cancels_and_captures_strongroom_oserror(
    home: Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.strongroom import StoreError as StrongroomError
    from livery.toolroom import PolicyDenied, SupplyRequest

    store = Store(home, host=HOST)

    def _fail_per_tool(self: Store, name: str, *args: object, **kwargs: object) -> Any:
        _ = (self, args, kwargs)
        if name == "sr":
            raise StrongroomError("bad store")
        if name == "os":
            raise OSError("disk error")
        raise StoreError("normal error", code="deployment_required")

    monkeypatch.setattr(Store, "supply", _fail_per_tool)
    outcomes = store.supply_many(
        (
            SupplyRequest("sr", "download", "1.0.0", None),
            SupplyRequest("os", "download", "1.0.0", None),
            SupplyRequest("st", "download", "1.0.0", None),
        ),
        max_workers=2,
    )
    assert [o.ensured for o in outcomes] == [None, None, None]
    assert "bad store" in outcomes[0].error
    assert "disk error" in outcomes[1].error
    assert "normal error" in outcomes[2].error

    def _deny(self: Store, name: str, *args: object, **kwargs: object) -> Any:
        _ = (self, name, args, kwargs)
        raise PolicyDenied("https://x/private: 403", status=403, code="policy_denied")

    monkeypatch.setattr(Store, "supply", _deny)
    with pytest.raises(PolicyDenied, match="403"):
        store.supply_many(
            (
                SupplyRequest("a", "download", "1.0.0", None),
                SupplyRequest("b", "download", "1.0.0", None),
            ),
            max_workers=2,
        )


def test_supply_bun_graph_success_missing_launcher_and_failure(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.toolroom import Surface

    graph = tmp_path / "bun.lock"
    graph.write_text('{"lockfileVersion": 1}\n', encoding="utf-8")
    bun_bin = tmp_path / "bun"
    bun_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    surface = Surface(("Linux",), 1, "Cspell.", {})
    record = Record(
        "cspell",
        kind="npm",
        runtime="bun",
        deltas=(RecordDelta(1, "1.0.0", "2026-01-01", {}, surface=surface),),
    )
    store = Store(home, host=HOST)
    calls: list[tuple[list[str], dict[str, str], Path]] = []

    def _ok_bun(argv: list[str], env: dict[str, str], where: Path) -> int:
        calls.append((argv, env, where))
        made = where / "node_modules" / ".bin"
        made.mkdir(parents=True, exist_ok=True)
        (made / f"cspell{EXE}").write_text("#!/usr/bin/env bun\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(_engine, "run_installer_in", _ok_bun)
    ensured = store.ensure(record, "1.0.0", runtime=bun_bin, graph=graph)
    assert ensured.installed
    argv, env, where = calls[0]
    assert argv == [str(bun_bin), "install", "--frozen-lockfile", "--ignore-scripts"]
    assert env["BUN_INSTALL_CACHE_DIR"] == str(home.npm / "bun-cache")
    assert (where / "bun.lock").read_bytes() == graph.read_bytes()
    assert ensured.deployment.entry_points == (f"bin/cspell{EXE}",)

    # Exit 0 but no launcher produced.
    monkeypatch.setattr(_engine, "run_installer_in", lambda *_a: 0)
    with pytest.raises(StoreError, match="left no launcher"):
        store.ensure(
            Record("nol", kind="npm", runtime="bun", deltas=record.deltas),
            "1.0.0",
            runtime=bun_bin,
            graph=graph,
        )

    # Non-zero exit leaves nothing and names --relock-graph.
    monkeypatch.setattr(_engine, "run_installer_in", lambda *_a: 2)
    with pytest.raises(StoreError, match="--relock-graph=failb"):
        store.ensure(
            Record("failb", kind="npm", runtime="bun", deltas=record.deltas),
            "1.0.0",
            runtime=bun_bin,
            graph=graph,
        )


def test_audit_views_reports_viewing_markers_and_unrecorded_dirs(
    home: Home,
) -> None:
    store = Store(home, host=HOST)
    home.tools.mkdir(parents=True, exist_ok=True)
    # Leftover .viewing-* matching tool@ver-short and non-matching name.
    (home.tools / ".viewing-alpha@1.0.0-abcdef012345").mkdir()
    (home.tools / ".viewing-weird").mkdir()
    # Unrecorded tool@ver-short dir, unrecorded non-matching dir, dotfile, plain file.
    (home.tools / "beta@2.0.0-123456789abc").mkdir()
    (home.tools / "not-a-tool-name").mkdir()
    (home.tools / ".build-staging").mkdir()
    (home.tools / "stray-file").write_text("x", encoding="utf-8")

    # Also test a recorded view is NOT flagged as unrecorded.
    recorded_dir = home.tools / "gamma@3.0.0-000000000000"
    src = home.root / "gamma-src"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "gamma").write_bytes(b"ok")
    tree = store.objects.collect(src)
    store.objects.view(tree.digest(), recorded_dir)

    damaged = store.audit_views()
    by_name = {d.name: d for d in damaged}
    assert set(by_name) == {"alpha", "weird", "beta"}
    assert "incomplete view marker" in by_name["alpha"].missing[0]
    assert by_name["alpha"].version == "1.0.0"
    assert by_name["alpha"].deployment == "abcdef012345"
    assert "incomplete view marker" in by_name["weird"].missing[0]
    assert by_name["weird"].version == ""
    assert "unrecorded view directory" in by_name["beta"].missing[0]
    assert by_name["beta"].version == "2.0.0"
    assert by_name["beta"].deployment == "123456789abc"

    # A symlinked view directory whose resolved target is recorded under home.tools
    # matches via resolve() and is not reported as unrecorded.
    resolved_alias = home.tools / "delta@4.0.0-111111111111"
    resolved_alias.symlink_to(recorded_dir)
    assert {d.name for d in store.audit_views()} == {"alpha", "weird", "beta"}
