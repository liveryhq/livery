"""Run one event of the strongroom comparison in a process of its own.

`fm ci.fitness` starts this module as ``python -m`` once for every
measurement, so that the peak memory of one event never includes
another. The process imports one of the two strongrooms, runs one
event, and prints one line of JSON: the time, the peak memory before
and after, and an answer that the command compares with what the event
should give. The answer is computed after the clock has stopped.

Each side keeps its own store. The two formats differ, so a store
written by one side is never read by the other.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol

if TYPE_CHECKING:
    from livery.strongroom_rust import Store as RustStore

#: The records of the proof events, and how many are saved at once. One
#: `fm check` saves its records together and moves the ref once.
RECORDS = 5000
RECORDS_PER_SAVE = 50

#: The documents of the index event: one for each tool of the registry.
DOCUMENTS = 70

#: The file by which both strongrooms mark a folder as placed by them.
VIEW_MARKER = ".strongroom-view"

_NAMESPACE = "records"
_REF = "units"


class Side(Protocol):
    """One strongroom, seen through what the events need.

    Attributes:
        module: The name of the module that the side imports.
    """

    module: ClassVar[str]

    def save(self, store: Path, folder: Path) -> str:
        """Save *folder* in a new store and return the digest of its tree."""
        ...

    def place(self, store: Path, tree: str, at: Path) -> None:
        """Write a saved tree to the new folder *at*."""
        ...

    def unchanged(self, store: Path, at: Path) -> bool:
        """Whether the placed folder *at* still has the files of its tree."""
        ...

    def publish(self, store: Path, documents: Sequence[bytes]) -> list[str]:
        """Save *documents* in a new store that a web server can serve."""
        ...

    def fetch(self, store: Path, url: str, digests: Sequence[str]) -> list[bytes]:
        """Read objects from the store at *url* through a new, empty store."""
        ...

    def record(self, store: Path, saves: Sequence[Mapping[bytes, bytes]]) -> None:
        """Save each group of records in a new store, and move the ref after each."""
        ...

    def look_up(self, store: Path, keys: Sequence[bytes]) -> list[bytes | None]:
        """The record of each key, or `None`."""
        ...

    def forget(self, store: Path, keys: Sequence[bytes]) -> None:
        """Remove the records of *keys* from the map."""
        ...

    def clean(self, store: Path) -> None:
        """Delete what no ref needs, and pack the rest again."""
        ...


class PythonSide:
    """The pure Python strongroom."""

    module: ClassVar[str] = "livery.strongroom"

    def save(self, store: Path, folder: Path) -> str:
        """Save *folder* in a new store and return the digest of its tree."""
        from livery.strongroom import Store

        opened = Store.create(store)
        tree = opened.collect(folder)
        opened.close()
        return str(tree.digest())

    def place(self, store: Path, tree: str, at: Path) -> None:
        """Write a saved tree to the new folder *at*."""
        from livery.strongroom import Digest, Store

        opened = Store.open(store)
        opened.view(Digest.parse(tree), at)
        opened.close()

    def unchanged(self, store: Path, at: Path) -> bool:
        """Whether the placed folder *at* still has the files of its tree."""
        from livery.strongroom import Store

        opened = Store.open(store)
        known = any(record.at == str(at) for record in opened.views())
        clean = opened.status(at).is_clean
        opened.close()
        return known and clean

    def publish(self, store: Path, documents: Sequence[bytes]) -> list[str]:
        """Save *documents* in a new store that a web server can serve."""
        from livery.strongroom import Store

        opened = Store.create(store)
        digests = [str(opened.put(document)) for document in documents]
        opened.seal()
        opened.write_listing()
        opened.close()
        return digests

    def fetch(self, store: Path, url: str, digests: Sequence[str]) -> list[bytes]:
        """Read objects from the store at *url* through a new, empty store."""
        from livery.strongroom import Digest, HttpSource, Store

        opened = Store.create(store, sources=[HttpSource(url)])
        found = [opened.fetch(Digest.parse(digest)).read_bytes() for digest in digests]
        opened.close()
        return found

    def record(self, store: Path, saves: Sequence[Mapping[bytes, bytes]]) -> None:
        """Save each group of records in a new store, and move the ref after each."""
        from livery.strongroom import (
            SCHEMA_BLOB_MAP,
            EngineBlockStore,
            Namespace,
            Store,
            prolly_apply_mutations,
            prolly_build_from_sorted,
        )

        space = Namespace(
            _NAMESPACE,
            mutation="volatile",
            merge="map-union",
            history="none",
            durability="os",
        )
        opened = Store.create(store, namespaces=[space])
        blocks = EngineBlockStore(opened.engine)
        for save in saves:
            digests = opened.engine.put_many([(value, None) for value in save.values()])
            root = opened.ref_engine.get_ref(_NAMESPACE, _REF)
            if root is None:
                root = prolly_build_from_sorted(blocks, [], schema_id=SCHEMA_BLOB_MAP)
            root = prolly_apply_mutations(
                blocks, root, dict(zip(save, digests, strict=True))
            )
            opened.ref_engine.set_refs(_NAMESPACE, {_REF: root})
        opened.close()

    def look_up(self, store: Path, keys: Sequence[bytes]) -> list[bytes | None]:
        """The record of each key, or `None`."""
        from livery.strongroom import EngineBlockStore, Namespace, Store, prolly_get

        opened = Store.open(
            store, namespaces=[Namespace(_NAMESPACE, mutation="volatile")]
        )
        blocks = EngineBlockStore(opened.engine)
        root = opened.ref_engine.get_ref(_NAMESPACE, _REF)
        assert root is not None
        found: list[bytes | None] = []
        for key in keys:
            there, digest = prolly_get(blocks, root, key)
            found.append(
                opened.engine.get(digest)
                if there and isinstance(digest, bytes)
                else None
            )
        opened.close()
        return found

    def forget(self, store: Path, keys: Sequence[bytes]) -> None:
        """Remove the records of *keys* from the map."""
        from livery.strongroom import (
            PROLLY_MISSING,
            EngineBlockStore,
            Namespace,
            Store,
            prolly_apply_mutations,
        )

        opened = Store.open(
            store,
            namespaces=[Namespace(_NAMESPACE, mutation="volatile", history="none")],
        )
        root = opened.ref_engine.get_ref(_NAMESPACE, _REF)
        assert root is not None
        root = prolly_apply_mutations(
            EngineBlockStore(opened.engine), root, dict.fromkeys(keys, PROLLY_MISSING)
        )
        opened.ref_engine.set_refs(_NAMESPACE, {_REF: root})
        opened.close()

    def clean(self, store: Path) -> None:
        """Delete what no ref needs, and pack the rest again."""
        from livery.strongroom import Namespace, Store, compact, sweep

        opened = Store.open(
            store,
            namespaces=[Namespace(_NAMESPACE, mutation="volatile", history="none")],
        )
        # `kept_digests` also has what shares a pack with a live object.
        live = sweep(opened.engine, opened.ref_engine, grace_ns=0).live_digests
        compact(
            opened.engine,
            live_digests=set(live),
            grace_ns=0,
            train_dict=True,
            auto_delta=True,
        )
        opened.close()


class RustSide:
    """The Rust strongroom, through its Python package."""

    module: ClassVar[str] = "livery.strongroom_rust"

    def save(self, store: Path, folder: Path) -> str:
        """Save *folder* in a new store and return the digest of its tree."""
        from livery.strongroom_rust import Store

        with Store.create(store) as opened, opened.batch() as batch:
            return str(batch.collect(folder).digest)

    def place(self, store: Path, tree: str, at: Path) -> None:
        """Write a saved tree to the new folder *at*."""
        from livery.strongroom_rust import Digest, Store

        with Store.open(store) as opened:
            opened.view(Digest.parse(tree), at, writable=False)

    def unchanged(self, store: Path, at: Path) -> bool:
        """Whether the placed folder *at* still has the files of its tree."""
        from livery.strongroom_rust import Store

        with Store.open(store) as opened:
            # Opening refuses a folder that does not belong to this store.
            return opened.open_view(at).status().is_clean

    def publish(self, store: Path, documents: Sequence[bytes]) -> list[str]:
        """Save *documents* in a new store that a web server can serve."""
        from livery.strongroom_rust import Store

        with Store.create(store) as opened:
            with opened.batch() as batch:
                digests = [str(batch.put(document)) for document in documents]
            opened.write_listing()
        return digests

    def fetch(self, store: Path, url: str, digests: Sequence[str]) -> list[bytes]:
        """Read objects from the store at *url* through a new, empty store."""
        from livery.strongroom_rust import Digest, HttpSource, Store

        wanted = [Digest.parse(digest) for digest in digests]
        with Store.create(store, sources=[HttpSource(url)]) as opened:
            opened.fetch_many(wanted)
            return [opened.get(digest) for digest in wanted]

    def _open(self, store: Path, *, create: bool = False) -> RustStore:
        from livery.strongroom_rust import Namespace, NamespaceConfig, Store

        space = Namespace(
            _NAMESPACE,
            NamespaceConfig(
                mutation="volatile",
                merge="map-union",
                history="none",
                durability="os",
            ),
        )
        return (Store.create if create else Store.open)(store, namespaces=[space])

    def record(self, store: Path, saves: Sequence[Mapping[bytes, bytes]]) -> None:
        """Save each group of records in a new store, and move the ref after each."""
        from livery.strongroom_rust import MapMutation

        with self._open(store, create=True) as opened:
            for save in saves:
                current = opened.ref_entry(_NAMESPACE, _REF)
                batch = opened.batch()
                changes = [
                    MapMutation.set(key, bytes(batch.put(value)))
                    for key, value in save.items()
                ]
                root = batch.edit_map(
                    None if current is None else current.target, "blob_map", changes
                )
                batch.set_ref(_REF, root)
                batch.commit_refs(_NAMESPACE)

    def look_up(self, store: Path, keys: Sequence[bytes]) -> list[bytes | None]:
        """The record of each key, or `None`."""
        with self._open(store) as opened:
            current = opened.ref_entry(_NAMESPACE, _REF)
            assert current is not None
            records = opened.map(current.target)
            digests = [records.get(key) for key in keys]
            return [
                opened.get(digest) if isinstance(digest, bytes) else None
                for digest in digests
            ]

    def forget(self, store: Path, keys: Sequence[bytes]) -> None:
        """Remove the records of *keys* from the map."""
        from livery.strongroom_rust import MapMutation

        with self._open(store) as opened:
            current = opened.ref_entry(_NAMESPACE, _REF)
            assert current is not None
            batch = opened.batch()
            root = batch.edit_map(
                current.target, "blob_map", [MapMutation.remove(key) for key in keys]
            )
            batch.set_ref(_REF, root)
            batch.commit_refs(_NAMESPACE)

    def clean(self, store: Path) -> None:
        """Delete what no ref needs, and pack the rest again."""
        with self._open(store) as opened:
            live = opened.sweep().live_digests
            opened.compact(live_digests=live, train_dict=True, auto_delta=True)


SIDES: Mapping[str, Callable[[], Side]] = {"python": PythonSide, "rust": RustSide}


def folder_digest(folder: Path) -> str:
    """The digest of every file under *folder*: its path, its mode and its bytes.

    The file in which a store marks a placed folder as its own is left out.
    """
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*"), key=lambda path: path.as_posix()):
        if path == folder / VIEW_MARKER or (path.is_dir() and not path.is_symlink()):
            continue
        digest.update(path.relative_to(folder).as_posix().encode() + b"\0")
        if path.is_symlink():
            digest.update(b"link" + os.readlink(path).encode())
            continue
        digest.update(b"program" if os.access(path, os.X_OK) else b"file")
        with path.open("rb") as file:
            digest.update(hashlib.file_digest(file, "sha256").digest())
    return digest.hexdigest()


def documents() -> list[bytes]:
    """The documents of the index event, from 2 KB to 250 KB."""
    out: list[bytes] = []
    for index in range(DOCUMENTS):
        lines = 20 + index * index // 2
        rows = (
            hashlib.sha256(f"{index} {line}".encode()).hexdigest()
            for line in range(lines)
        )
        out.append("".join(f'{{"option": "--{row}"}}\n' for row in rows).encode())
    return out


def records() -> dict[bytes, bytes]:
    """The records of the proof events, about 600 bytes each, by key."""
    out: dict[bytes, bytes] = {}
    for index in range(RECORDS):
        key = hashlib.sha256(f"record {index}".encode()).hexdigest()
        reads = [hashlib.sha256(f"{index} {n}".encode()).hexdigest() for n in range(6)]
        value = {
            "package": f"packages/p{index % 80}",
            "verdict": "pass",
            "reads": reads,
        }
        out[key.encode()] = json.dumps(value).encode()
    return out


def forgotten() -> list[bytes]:
    """The keys that the clean-up event removes: every second record."""
    return list(records())[::2]


def _saves() -> list[dict[bytes, bytes]]:
    items = list(records().items())
    return [
        dict(items[start : start + RECORDS_PER_SAVE])
        for start in range(0, len(items), RECORDS_PER_SAVE)
    ]


def _digest_of(parts: Sequence[bytes | None]) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(b"none" if part is None else hashlib.sha256(part).digest())
    return digest.hexdigest()


def expected(folder: Path) -> dict[str, str]:
    """The right answer of every event, by its name."""
    everything = records()
    gone = set(forgotten())
    left = [None if key in gone else value for key, value in everything.items()]
    tree = folder_digest(folder)
    return {
        "save": tree,
        "place": tree,
        "check": "unchanged",
        "index": _digest_of(documents()),
        "record": _digest_of(list(everything.values())),
        "look-up": _digest_of(list(everything.values())),
        "clean": _digest_of(left),
    }


def disk_bytes(folder: Path) -> int:
    """The size of all files under *folder*."""
    return sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())


def peak_memory() -> int:
    """The most memory this process has had so far, in bytes."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = (
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            )

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(Counters),
            wintypes.DWORD,
        )
        if not kernel32.K32GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(counters.PeakWorkingSetSize)
    if sys.platform == "linux":
        # `ru_maxrss` starts at the memory of the process that started this one.
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
        raise OSError("/proc/self/status has no VmHWM line")
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def prepare(side: Side, base: Path, folder: Path) -> None:
    """Make the stores in *base* that the events of *side* start from."""
    tree = side.save(base / "tools", folder)
    side.place(base / "tools", tree, base / "placed")
    digests = side.publish(base / "index", documents())
    side.record(base / "records", _saves())
    shutil.copytree(base / "records", base / "halved")
    side.forget(base / "halved", forgotten())
    module = sys.modules[type(side).module].__file__
    (base / "prepared.json").write_text(
        json.dumps({"tree": tree, "digests": digests, "module": module})
    )


def measure(
    side: Side, event: str, *, base: Path, scratch: Path, folder: Path, url: str
) -> dict[str, object]:
    """Run *event* once and return its time, memory, store size and answer.

    Args:
        side: The strongroom to measure.
        event: One of the names that [livery.workshop_e2e._fitness_events.expected][]
            returns.
        base: The stores that `prepare` made.
        scratch: An empty folder for what the event writes.
        folder: The folder of the save event.
        url: Where the index of *side* is served.

    Raises:
        ValueError: The event is unknown.
    """
    prepared = json.loads((base / "prepared.json").read_text())
    tree: str = prepared["tree"]
    digests: list[str] = prepared["digests"]
    store = scratch / "store"
    placed = scratch / "placed"
    saves, keys = _saves(), list(records())
    if event == "clean":
        shutil.copytree(base / "halved", store)

    fetched: list[bytes] = []
    found: list[bytes | None] = []
    unchanged = False

    # What the library loads on first use is part of every command that uses it,
    # so it counts as part of the event.
    before = peak_memory()
    started = time.perf_counter()
    match event:
        case "save":
            tree = side.save(store, folder)
        case "place":
            side.place(base / "tools", tree, placed)
        case "check":
            unchanged = side.unchanged(base / "tools", base / "placed")
        case "index":
            fetched = side.fetch(store, url, digests)
        case "record":
            side.record(store, saves)
        case "look-up":
            found = side.look_up(base / "records", keys)
        case "clean":
            side.clean(store)
        case _:
            raise ValueError(f"no event {event!r}")
    seconds = time.perf_counter() - started
    after = peak_memory()
    disk = disk_bytes(store) if store.is_dir() else 0

    match event:
        case "save":
            side.place(store, tree, placed)
            answer = folder_digest(placed)
        case "place":
            answer = folder_digest(placed)
        case "check":
            answer = "unchanged" if unchanged else "changed"
        case "index":
            answer = _digest_of(fetched)
        case "look-up":
            answer = _digest_of(found)
        case _:
            answer = _digest_of(side.look_up(store, keys))
    return {
        "ms": seconds * 1000,
        "memory": after - before,
        "disk": disk,
        "answer": answer,
    }


def main(arguments: Sequence[str]) -> None:
    """Prepare the stores of one side, or measure one event, and print the result."""
    act, name, base, folder, *rest = arguments
    side = SIDES[name]()
    if act == "prepare":
        prepare(side, Path(base), Path(folder))
        return
    event, scratch, url = rest
    print(
        json.dumps(
            measure(
                side,
                event,
                base=Path(base),
                scratch=Path(scratch),
                folder=Path(folder),
                url=url,
            )
        )
    )


if __name__ == "__main__":
    main(sys.argv[1:])
