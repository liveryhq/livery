"""Parallel staged materialiser, `%XX` escaping, flat stat cache, and annotations."""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import os
import stat
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from livery.strongroom import _rungs, cbor
from livery.strongroom._backends._local import (
    read_bytes_retry,
    replace_atomic,
    unlink_atomic,
)
from livery.strongroom._errors import FormatError, MissingObject
from livery.strongroom._formats._annotation import (
    Annotation,
    resolve_annotation_claims,
    validate_prefix,
)
from livery.strongroom._formats._escape import (
    Profile,
    escape_siblings,
    unescape_name,
    validate_name,
)
from livery.strongroom._formats._records import ViewMarker
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_EXECUTABLE,
    KIND_LARGE_DIR,
    KIND_SYMLINK,
    KIND_TREE,
    TreeEntry,
)
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._prolly_map import (
    EngineBlockStore,
    iter_directory,
    write_directory,
)

VIEW_MARKER_NAME: Final = ".strongroom-view"
WINDOWS_MAX_PATH: Final = 260


@dataclass(frozen=True)
class ViewReport:
    """Result summary returned by `view`."""

    view_id: str
    at: Path
    entries: int
    escaped: dict[str, str]
    parked: tuple[str, ...]
    over_limit: tuple[str, ...]
    rungs: tuple[tuple[str, str], ...] = ()
    paths: tuple[str, ...] = ()


def normalize_sparse_paths(paths: Sequence[str] | None) -> tuple[str, ...]:
    """Validate, deduplicate, and UTF-8-sort sparse checkout path prefixes."""
    if paths is None:
        return ()
    if len(paths) == 0:
        raise FormatError(
            "sparse paths must not be empty; pass paths=None for a full view",
            code="invalid_path",
        )
    validated: list[str] = []
    for item in paths:
        if type(item) is not str or not item:
            raise FormatError(
                f"sparse path entry {item!r} must be a non-empty relative path",
                code="invalid_path",
            )
        validate_prefix(item)
        validated.append(item)
    ordered = sorted(set(validated), key=lambda p: p.encode("utf-8"))
    out: list[str] = []
    for item in ordered:
        if any(item.startswith(parent + "/") for parent in out):
            continue
        out.append(item)
    return tuple(out)


def _matches_sparse_target(rel_raw: str, norm_paths: tuple[str, ...]) -> bool:
    return any(rel_raw == p or rel_raw.startswith(p + "/") for p in norm_paths)


def _is_sparse_ancestor(rel_raw: str, norm_paths: tuple[str, ...]) -> bool:
    return any(p.startswith(rel_raw + "/") for p in norm_paths)


def _check_symlink_contained(view_root: Path, link_path: Path, target: str) -> None:
    """Refuse symlink targets whose resolved real path escapes *view_root*."""
    root_real = view_root.resolve()
    # Check both direct lexical resolution and real-path resolution through parents.
    candidate = link_path.parent.resolve() / target
    # Detect symlink cycles directly across POSIX and Windows.
    cur = Path(os.path.normpath(str(candidate)))
    seen_links: set[Path] = set()
    while cur.is_symlink():
        if cur in seen_links:
            raise FormatError(
                f"symlink {link_path.name!r} -> {target!r} forms a symlink loop",
                code="symlink_escape",
            )
        seen_links.add(cur)
        cur = Path(os.path.normpath(str(cur.parent / os.readlink(cur))))
    try:
        resolved = candidate.resolve()
    except RuntimeError:
        raise FormatError(
            f"symlink {link_path.name!r} -> {target!r} forms a symlink loop",
            code="symlink_escape",
        ) from None
    if resolved != root_real and root_real not in resolved.parents:
        raise FormatError(
            f"symlink {link_path.name!r} -> {target!r} escapes view root",
            code="symlink_escape",
        )


def path(engine: ObjectEngine, digest: bytes, *, executable: bool = False) -> Path:
    """Return a local read-only path for *digest*, extracting packed blobs on demand."""
    info = engine.stat(digest)
    if info.location == "loose":
        candidate = engine._loose_path(digest)
        if candidate.is_file():
            return candidate
    extracted_dir = engine._extracted_dir
    extracted_dir.mkdir(parents=True, exist_ok=True)
    name = f"{digest.hex()}.x" if executable else digest.hex()
    cache_path = extracted_dir / name
    if not cache_path.is_file():
        data = engine.get(digest)
        tmp = extracted_dir / f".{name}.{uuid.uuid4().hex}.part"
        tmp.write_bytes(data)
        if os.name == "posix":
            os.chmod(tmp, 0o555 if executable else 0o444)
        try:
            os.link(tmp, cache_path)
            unlink_atomic(tmp, missing_ok=True)
        except FileExistsError:
            unlink_atomic(tmp, missing_ok=True)
        except OSError:
            if cache_path.is_file():
                unlink_atomic(tmp, missing_ok=True)
            else:
                replace_atomic(tmp, cache_path)
    return cache_path


def _materialize_blob(
    engine: ObjectEngine,
    digest: bytes,
    dest: Path,
    *,
    executable: bool,
    writable: bool,
) -> _rungs.MadeRung:
    info = engine.stat(digest)
    src_path = path(engine, digest, executable=executable)
    is_loose = info.location == "loose"

    rung: _rungs.MadeRung | None = None
    rung_table: tuple[tuple[_rungs.MadeRung, Callable[[Path, Path], None]], ...] = (
        ("clone", _rungs.CLONE),
        ("hardlink", _rungs.hardlink),
        ("copy", _rungs.copy),
    )
    for rung_name, rung_fn in rung_table:
        if rung_fn is _rungs.hardlink and (writable or (is_loose and executable)):
            continue
        try:
            rung_fn(src_path, dest)
            rung = rung_name
            break
        except _rungs.RungUnavailable:
            continue
    if rung is None:
        _rungs.copy(src_path, dest)
        rung = "copy"
    if os.name == "posix":
        if executable:
            os.chmod(dest, 0o755 if writable else 0o555)
        else:
            os.chmod(dest, 0o644 if writable else 0o444)
    return rung


def _seal_dirs_readonly(root: Path) -> None:
    if os.name != "posix":
        return
    dirs: list[Path] = []
    for parent, _sub, _files in os.walk(root):
        dirs.append(Path(parent))
    for d in reversed(dirs):
        os.chmod(d, 0o555)


def view(
    engine: ObjectEngine,
    root_digest: bytes,
    at: Path,
    *,
    writable: bool = False,
    profile: Profile = "portable",
    max_workers: int = 4,
    view_id: str | None = None,
    paths: Sequence[str] | None = None,
) -> ViewReport:
    """Materialise *root_digest* into a sibling staging dir and rename into *at*."""
    norm_paths = normalize_sparse_paths(paths)
    if at.exists() or at.is_symlink():
        raise FormatError(
            f"view destination {at} already exists",
            code="view_exists",
        )
    vid = view_id if view_id is not None else uuid.uuid4().hex
    stage = at.with_name(f".{at.name}.{vid}.part")
    stage.mkdir(parents=True, exist_ok=False)
    adapter = EngineBlockStore(engine)
    escaped_map: dict[str, str] = {}
    parked: list[str] = []
    over_limit: list[str] = []
    blob_tasks: list[tuple[str, bytes, Path, bool]] = []
    link_tasks: list[tuple[str, Path, str]] = []
    placed_rungs: list[tuple[str, str]] = []

    def _walk(
        dir_digest: bytes,
        dest_dir: Path,
        rel_raw_prefix: str,
        rel_disk_prefix: str,
    ) -> int:
        entries = list(iter_directory(adapter, dir_digest))
        names = [e.name for e in entries]
        mapping = (
            escape_siblings(names) if profile == "portable" else {n: n for n in names}
        )
        count = 0
        for entry in entries:
            disk_name = mapping[entry.name]
            rel_raw = f"{rel_raw_prefix}/{entry.name}" if rel_raw_prefix else entry.name
            rel_disk = (
                f"{rel_disk_prefix}/{disk_name}" if rel_disk_prefix else disk_name
            )
            if norm_paths:
                matched = _matches_sparse_target(rel_raw, norm_paths)
                if entry.kind in (KIND_TREE, KIND_LARGE_DIR):
                    ancestor = not matched and _is_sparse_ancestor(rel_raw, norm_paths)
                    if not matched and not ancestor:
                        continue
                else:
                    if not matched:
                        continue
                    ancestor = False
            else:
                matched = True
                ancestor = False
            if disk_name != entry.name:
                escaped_map[rel_raw] = rel_disk
            dest = dest_dir / disk_name
            if not ancestor:
                full_str = str(at / Path(*rel_disk.split("/")))
                if len(full_str) > WINDOWS_MAX_PATH:
                    over_limit.append(rel_disk)
            if entry.kind in (KIND_BLOB, KIND_EXECUTABLE):
                assert entry.digest is not None
                dest_dir.mkdir(parents=True, exist_ok=True)
                blob_tasks.append(
                    (rel_disk, entry.digest, dest, entry.kind == KIND_EXECUTABLE)
                )
                count += 1
            elif entry.kind in (KIND_TREE, KIND_LARGE_DIR):
                assert entry.digest is not None
                if not ancestor:
                    dest.mkdir(parents=True, exist_ok=True)
                count += _walk(entry.digest, dest, rel_raw, rel_disk)
            elif entry.kind == KIND_SYMLINK:
                assert entry.target is not None
                dest_dir.mkdir(parents=True, exist_ok=True)
                link_tasks.append((rel_disk, dest, entry.target))
                count += 1
            else:
                parked.append(rel_raw)
                placed_rungs.append((rel_raw, "parked"))
        return count

    try:
        total_entries = _walk(root_digest, stage, "", "")
        # Validate symlink containment before creating links (blocking chained escapes).
        for rel_disk, link_dest, target in link_tasks:
            _check_symlink_contained(stage, link_dest, target)
            _rungs.symlink(target, link_dest)
            placed_rungs.append((rel_disk, "symlink"))
        # Re-verify every created symlink against resolved real paths.
        for _rel_disk, link_dest, target in link_tasks:
            _check_symlink_contained(stage, link_dest, target)
        # Hydrate and place blobs in parallel.
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, max_workers)
        ) as pool:
            futs = [
                (
                    rel_disk,
                    pool.submit(
                        _materialize_blob,
                        engine,
                        d,
                        dest,
                        executable=is_exec,
                        writable=writable,
                    ),
                )
                for rel_disk, d, dest, is_exec in blob_tasks
            ]
            for rel_disk, fut in futs:
                placed_rungs.append((rel_disk, fut.result()))
        marker = ViewMarker(
            view_id=vid,
            root=root_digest,
            store_id=engine.manifest.store_id,
            writable=writable,
            paths=norm_paths,
        )
        (stage / VIEW_MARKER_NAME).write_bytes(marker.encode())
        if not writable:
            _seal_dirs_readonly(stage)
        os.rename(stage, at)
    except BaseException:
        if stage.exists():
            _rungs.remove_tree(stage)
        raise

    return ViewReport(
        view_id=vid,
        at=at,
        entries=total_entries,
        escaped=escaped_map,
        parked=tuple(parked),
        over_limit=tuple(over_limit),
        rungs=tuple(sorted(placed_rungs)),
        paths=norm_paths,
    )


def drop_view(at: Path, expected_view_id: str) -> None:
    """Remove *at* only if its `.strongroom-view` marker matches *expected_view_id*."""
    marker_path = at / VIEW_MARKER_NAME
    if not marker_path.is_file():
        raise FormatError(
            f"view {at} is missing {VIEW_MARKER_NAME}",
            code="view_missing",
        )
    marker = ViewMarker.decode(marker_path.read_bytes())
    if marker.view_id != expected_view_id:
        raise FormatError(
            f"view {at} identity mismatch: found {marker.view_id!r},"
            f" expected {expected_view_id!r}",
            code="view_mismatch",
        )
    _rungs.remove_tree(at)


def _stat_cache_path(engine: ObjectEngine, at: Path) -> Path:
    key = hashlib.sha256(str(at.resolve()).encode("utf-8")).hexdigest()
    return engine._index_dir / "stat" / f"{key}.cbor"


def _load_stat_cache(
    engine: ObjectEngine, at: Path
) -> dict[str, tuple[int, int, bytes, bool]]:
    path = _stat_cache_path(engine, at)
    if not path.is_file():
        return {}
    try:
        raw = cbor.decode(read_bytes_retry(path))
    except (FileNotFoundError, cbor.CodecError):
        return {}
    if type(raw) is not dict:
        return {}
    out: dict[str, tuple[int, int, bytes, bool]] = {}
    for rel, row in raw.items():
        if (
            type(row) is list
            and len(row) == 4
            and type(row[0]) is int
            and type(row[1]) is int
            and type(row[2]) is bytes
            and type(row[3]) is bool
        ):
            out[rel] = (row[0], row[1], row[2], row[3])
    return out


def _save_stat_cache(
    engine: ObjectEngine,
    at: Path,
    cache: Mapping[str, tuple[int, int, bytes, bool]],
) -> None:
    path = _stat_cache_path(engine, at)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, cbor.Value] = {
        rel: [size, mtime_ns, digest, is_exec]
        for rel, (size, mtime_ns, digest, is_exec) in sorted(cache.items())
    }
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(cbor.encode(payload))
    replace_atomic(tmp, path)


def collect(
    engine: ObjectEngine,
    at: Path,
    *,
    names: Sequence[str] | None = None,
    executable: Iterable[str] = (),
    profile: Profile = "portable",
    stat_cache: bool = True,
    unescape: bool | Literal["auto"] = "auto",
) -> tuple[int, bytes]:
    """Snapshot directory *at* into the store, restoring `%XX` escaped names.

    When collecting a sparse view carrying `.strongroom-view` `paths` (and
    `names is None`), collected subtrees are spliced back onto
    `ViewMarker.root` so unmaterialised sibling entries stay intact.
    """
    if not at.is_dir():
        raise FormatError(
            f"collect path {at} is not a directory",
            code="invalid_path",
        )
    marker_path = at / VIEW_MARKER_NAME
    marker_exists = marker_path.is_file()
    should_unescape = marker_exists if unescape == "auto" else unescape
    allow_names = set(names) if names is not None else None
    exec_set = {p.replace("\\", "/").lstrip("./") for p in executable}
    adapter = EngineBlockStore(engine)
    cached = _load_stat_cache(engine, at) if stat_cache else {}
    next_cache: dict[str, tuple[int, int, bytes, bool]] = {}

    sparse_marker: ViewMarker | None = None
    if allow_names is None and marker_exists:
        with contextlib.suppress(OSError, FormatError):
            candidate = ViewMarker.decode(read_bytes_retry(marker_path))
            if (
                candidate.paths
                and candidate.store_id == engine.manifest.store_id
                and engine.stat(candidate.root).location != "absent"
            ):
                sparse_marker = candidate

    def _decode_name(child_name: str) -> str:
        if should_unescape and profile == "portable":
            validate_name(child_name, profile="portable")
            return unescape_name(child_name)
        return validate_name(child_name, profile=profile)

    def _collect_entry(child: Path, logical_name: str, rel: str) -> TreeEntry | None:
        info = child.lstat()
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(child)
            return TreeEntry(KIND_SYMLINK, logical_name, target=target)
        if stat.S_ISDIR(info.st_mode):
            kind, sub_d = _walk_dir(child, rel)
            return TreeEntry(kind, logical_name, 0, sub_d)
        if stat.S_ISREG(info.st_mode):
            is_exec = bool(info.st_mode & stat.S_IXUSR) or (rel in exec_set)
            prev = cached.get(rel)
            if (
                stat_cache
                and prev is not None
                and prev[0] == info.st_size
                and prev[1] == info.st_mtime_ns
                and prev[3] == is_exec
                and engine.stat(prev[2]).location != "absent"
            ):
                digest = prev[2]
                size = info.st_size
            else:
                with child.open("rb") as fh:
                    digest, size, _fresh = engine.put_stream(fh)
            next_cache[rel] = (size, info.st_mtime_ns, digest, is_exec)
            kind = KIND_EXECUTABLE if is_exec else KIND_BLOB
            return TreeEntry(kind, logical_name, size, digest)
        return None

    def _append_collected(
        entries: list[TreeEntry], child: Path, logical_name: str, rel: str
    ) -> None:
        item = _collect_entry(child, logical_name, rel)
        if item is not None:
            entries.append(item)

    def _walk_dir(cur: Path, rel_prefix: str) -> tuple[int, bytes]:
        entries: list[TreeEntry] = []
        for child in sorted(cur.iterdir(), key=lambda p: p.name):
            if cur == at and allow_names is not None and child.name not in allow_names:
                continue
            if child.name == VIEW_MARKER_NAME and cur == at:
                continue
            logical_name = _decode_name(child.name)
            rel = f"{rel_prefix}/{logical_name}" if rel_prefix else logical_name
            _append_collected(entries, child, logical_name, rel)
        return write_directory(adapter, entries)

    def _splice_dir(
        base_dir_digest: bytes | None,
        cur_disk_dir: Path | None,
        rel_raw_prefix: str,
        norm_paths: tuple[str, ...],
    ) -> tuple[int, bytes]:
        base_by_name: dict[str, TreeEntry] = (
            {e.name: e for e in iter_directory(adapter, base_dir_digest)}
            if base_dir_digest is not None
            else {}
        )
        disk_by_name: dict[str, Path] = {}
        if cur_disk_dir is not None and cur_disk_dir.is_dir():
            for child in sorted(cur_disk_dir.iterdir(), key=lambda p: p.name):
                if child.name == VIEW_MARKER_NAME and cur_disk_dir == at:
                    continue
                logical_name = _decode_name(child.name)
                if logical_name in disk_by_name:
                    raise FormatError(
                        f"duplicate logical name {logical_name!r} in {cur_disk_dir}",
                        code="duplicate_entry",
                    )
                disk_by_name[logical_name] = child
        entries: list[TreeEntry] = []
        all_names = sorted(
            set(base_by_name) | set(disk_by_name), key=lambda s: s.encode("utf-8")
        )
        for logical_name in all_names:
            child_rel = (
                f"{rel_raw_prefix}/{logical_name}" if rel_raw_prefix else logical_name
            )
            disk_child = disk_by_name.get(logical_name)
            base_entry = base_by_name.get(logical_name)
            if _matches_sparse_target(child_rel, norm_paths):
                if disk_child is not None:
                    _append_collected(entries, disk_child, logical_name, child_rel)
            elif _is_sparse_ancestor(child_rel, norm_paths):
                if disk_child is not None and not stat.S_ISDIR(
                    disk_child.lstat().st_mode
                ):
                    _append_collected(entries, disk_child, logical_name, child_rel)
                else:
                    sub_base = (
                        base_entry.digest
                        if (
                            base_entry is not None
                            and base_entry.kind in (KIND_TREE, KIND_LARGE_DIR)
                        )
                        else None
                    )
                    sub_kind, sub_d = _splice_dir(
                        sub_base, disk_child, child_rel, norm_paths
                    )
                    if disk_child is not None or any(
                        True for _ in iter_directory(adapter, sub_d)
                    ):
                        entries.append(TreeEntry(sub_kind, logical_name, 0, sub_d))
            elif disk_child is not None:
                _append_collected(entries, disk_child, logical_name, child_rel)
            else:
                assert base_entry is not None
                entries.append(base_entry)
        return write_directory(adapter, entries)

    if sparse_marker is not None:
        result = _splice_dir(sparse_marker.root, at, "", sparse_marker.paths)
    else:
        result = _walk_dir(at, "")
    engine.seal()
    if stat_cache:
        _save_stat_cache(engine, at, next_cache)
    return result


def shed(engine: ObjectEngine, digest: bytes) -> bool:
    """Evict a loose local copy of *digest*; return `True` if removed."""
    path = engine._loose_path(digest)
    if not path.is_file():
        return False
    unlink_atomic(path, missing_ok=False)
    unlink_atomic(engine._outboards_dir / f"{digest.hex()}.bao", missing_ok=True)
    return True


def prefetch(
    engine: ObjectEngine,
    root_digest: bytes,
    *,
    paths: Sequence[str] | None = None,
) -> int:
    """Fetch only structured directory nodes under *root_digest*, never leaf blobs."""
    norm_paths = normalize_sparse_paths(paths)
    adapter = EngineBlockStore(engine)
    if not norm_paths:
        visited = 0
        stack = [root_digest]
        seen: set[bytes] = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            visited += 1
            for entry in iter_directory(adapter, cur):
                if (
                    entry.kind in (KIND_TREE, KIND_LARGE_DIR)
                    and entry.digest is not None
                ):
                    stack.append(entry.digest)
        return visited

    visited = 0
    seen_nodes: set[bytes] = set()
    seen_full: set[bytes] = set()
    work: list[tuple[bytes, str, bool]] = [(root_digest, "", False)]
    while work:
        cur, rel_prefix, full_subtree = work.pop()
        if full_subtree and cur in seen_full:
            continue
        if full_subtree:
            seen_full.add(cur)
        if cur not in seen_nodes:
            seen_nodes.add(cur)
            visited += 1
        for entry in iter_directory(adapter, cur):
            if entry.kind not in (KIND_TREE, KIND_LARGE_DIR) or entry.digest is None:
                continue
            if full_subtree:
                if entry.digest not in seen_full:
                    work.append((entry.digest, "", True))
            else:
                child_rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                if _matches_sparse_target(child_rel, norm_paths):
                    work.append((entry.digest, child_rel, True))
                elif _is_sparse_ancestor(child_rel, norm_paths):
                    work.append((entry.digest, child_rel, False))
    return visited


def check_required_annotations(
    engine: ObjectEngine,
    root_digest: bytes,
    annotation: Annotation,
    required_keys: Sequence[str],
) -> None:
    """Verify every file entry under *root_digest* carries all *required_keys*."""
    if annotation.target != root_digest:
        raise FormatError(
            "annotation target digest does not match tree root",
            code="invalid_digest",
        )
    if not required_keys:
        return
    adapter = EngineBlockStore(engine)

    def _walk(dir_digest: bytes, rel_prefix: str) -> None:
        for entry in iter_directory(adapter, dir_digest):
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if entry.kind in (KIND_TREE, KIND_LARGE_DIR):
                assert entry.digest is not None
                _walk(entry.digest, rel)
            elif entry.kind in (KIND_BLOB, KIND_EXECUTABLE):
                claims = resolve_annotation_claims(annotation, rel)
                missing = [k for k in required_keys if k not in claims]
                if missing:
                    raise FormatError(
                        f"entry {rel!r} missing required annotation keys:"
                        f" {', '.join(missing)}",
                        code="missing_annotation",
                    )

    _walk(root_digest, "")


__all__ = [
    "VIEW_MARKER_NAME",
    "WINDOWS_MAX_PATH",
    "MissingObject",
    "ViewReport",
    "check_required_annotations",
    "collect",
    "drop_view",
    "normalize_sparse_paths",
    "path",
    "prefetch",
    "shed",
    "view",
]
