"""Parallel staged materialiser, `%XX` escaping, racy-clean stat cache, conflicts."""

from __future__ import annotations

import concurrent.futures
import contextlib
import fnmatch
import hashlib
import os
import stat
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from livery.strongroom import _rungs, cbor
from livery.strongroom._backends._local import (
    read_bytes_retry,
    replace_atomic,
    unlink_atomic,
)
from livery.strongroom._digest import digest_stream
from livery.strongroom._errors import FormatError, MissingObject
from livery.strongroom._formats._annotation import (
    Annotation,
    resolve_annotation_claims,
    validate_prefix,
)
from livery.strongroom._formats._blake3 import compute_digest_bytes
from livery.strongroom._formats._escape import (
    Profile,
    escape_name,
    escape_siblings,
    unescape_name,
    validate_name,
)
from livery.strongroom._formats._records import ViewConflict, ViewMarker, ViewRecord
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_CONFLICT,
    KIND_EXECUTABLE,
    KIND_LARGE_DIR,
    KIND_SYMLINK,
    KIND_TREE,
    ConflictTerm,
    TreeEntry,
)
from livery.strongroom._objects import (
    KIND_HINT_STRUCTURED,
    ObjectEngine,
    ingest_chunked_stream,
)
from livery.strongroom._prolly_map import (
    EngineBlockStore,
    iter_directory,
    write_directory,
)

VIEW_MARKER_NAME: Final = ".strongroom-view"
WINDOWS_MAX_PATH: Final = 260
_DIR_KINDS: Final = (KIND_TREE, KIND_LARGE_DIR)
_BLOB_KINDS: Final = (KIND_BLOB, KIND_EXECUTABLE)
_COMPARE_CHUNK: Final = 65536

IgnoreSpec = Sequence[str] | Callable[[str], bool] | None
"""Optional glob-pattern sequence or predicate filtering view-relative POSIX paths."""
_StatEntry = tuple[int, int, int, int, bytes, bool]


@dataclass(frozen=True)
class ViewReport:
    """Result summary returned by `view` and `update_view`."""

    view_id: str
    at: Path
    entries: int
    escaped: dict[str, str]
    parked: tuple[str, ...]
    over_limit: tuple[str, ...]
    rungs: tuple[tuple[str, str], ...] = ()
    paths: tuple[str, ...] = ()
    conflicts: dict[str, ViewConflict] = field(default_factory=dict)


@dataclass(frozen=True)
class ViewStatus:
    """Read-only comparison of a materialised view against its recorded tree."""

    modified: tuple[str, ...]
    added: tuple[str, ...]
    removed: tuple[str, ...]
    conflicted: tuple[str, ...]

    @property
    def is_clean(self) -> bool:
        """Return `True` when no modified, added, removed, or conflicted paths exist."""
        return not (self.modified or self.added or self.removed or self.conflicted)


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


def _make_ignore_fn(ignore: IgnoreSpec) -> Callable[[str], bool]:
    if ignore is None:
        return lambda _rel: False
    if not isinstance(ignore, Sequence):
        return ignore
    patterns = tuple(ignore)

    def _match(rel: str) -> bool:
        parts = rel.split("/")
        return any(
            fnmatch.fnmatchcase(rel, pat)
            or any(fnmatch.fnmatchcase(seg, pat) for seg in parts)
            for pat in patterns
        )

    return _match


def _file_is_exec(st: os.stat_result) -> bool:
    return bool(st.st_mode & stat.S_IXUSR)


def _chmod_file(dest: Path, *, executable: bool, writable: bool) -> None:
    if os.name == "posix":
        if executable:
            os.chmod(dest, 0o755 if writable else 0o555)
        else:
            os.chmod(dest, 0o644 if writable else 0o444)


def _check_symlink_contained(view_root: Path, link_path: Path, target: str) -> None:
    """Refuse symlink targets whose resolved real path escapes *view_root*."""
    root_real = view_root.resolve()
    candidate = link_path.parent.resolve() / target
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
    is_loose = info.location == "loose"
    if not is_loose:
        dest.write_bytes(engine.get(digest))
        _chmod_file(dest, executable=executable, writable=writable)
        return "copy"
    src_path = engine._loose_path(digest)

    rung: _rungs.MadeRung | None = None
    rung_table: tuple[tuple[_rungs.MadeRung, Callable[[Path, Path], None]], ...] = (
        ("clone", _rungs.CLONE),
        ("hardlink", _rungs.hardlink),
        ("copy", _rungs.copy),
    )
    for rung_name, rung_fn in rung_table:
        if rung_fn is _rungs.hardlink and (
            writable or (os.name == "posix" and is_loose and executable)
        ):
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
    _chmod_file(dest, executable=executable, writable=writable)
    return rung


def _seal_dirs_readonly(root: Path) -> None:
    if os.name != "posix":
        return
    dirs: list[Path] = []
    for parent, _sub, _files in os.walk(root):
        dirs.append(Path(parent))
    for d in reversed(dirs):
        os.chmod(d, 0o555)


def _unseal_dirs_writable(root: Path) -> None:
    if os.name != "posix":
        return
    for parent, _sub, _files in os.walk(root):
        p = Path(parent)
        mode = os.lstat(p).st_mode
        os.chmod(p, mode | stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)


def _remove_dest(dest: Path) -> None:
    if not dest.exists() and not dest.is_symlink():
        return
    if dest.is_dir() and not dest.is_symlink():
        _rungs.remove_tree(dest)
    else:
        _rungs.remove(dest)


def _prune_empty_dirs(root: Path, start_dir: Path) -> None:
    cur = start_dir
    while cur != root and root in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _decode_entry_name(
    child_name: str, *, should_unescape: bool, profile: Profile
) -> str:
    if should_unescape and profile == "portable":
        validate_name(child_name, profile="portable")
        return unescape_name(child_name)
    return validate_name(child_name, profile=profile)


def _find_disk_path_for_logical(
    at: Path, rel_path: str, *, profile: Profile
) -> Path | None:
    cur = at
    for part in rel_path.split("/"):
        if not cur.is_dir():
            return None
        direct = cur / part
        if direct.exists() or direct.is_symlink():
            cur = direct
            continue
        found: Path | None = None
        if profile == "portable":
            for child in cur.iterdir():
                with contextlib.suppress(FormatError):
                    if unescape_name(child.name) == part:
                        found = child
                        break
        if found is None:
            return None
        cur = found
    return cur


def _compute_disk_path_for_logical(
    at: Path, rel_path: str, *, profile: Profile
) -> Path:
    cur = at
    for part in rel_path.split("/"):
        if cur.is_dir():
            direct = cur / part
            if direct.exists() or direct.is_symlink():
                cur = direct
                continue
            if profile == "portable":
                found: Path | None = None
                for child in cur.iterdir():
                    with contextlib.suppress(FormatError):
                        if unescape_name(child.name) == part:
                            found = child
                            break
                if found is not None:
                    cur = found
                    continue
        disk_part = escape_name(part) if profile == "portable" else part
        cur = cur / disk_part
    return cur


def _is_utf8_text(data: bytes) -> str | None:
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _format_conflict_section(text: str) -> str:
    if text and not text.endswith("\n"):
        return text + "\n"
    return text


def _render_text_conflict(
    removes_texts: Sequence[str], adds_texts: Sequence[str]
) -> bytes:
    lines: list[str] = []
    for idx, add_txt in enumerate(adds_texts, start=1):
        if idx == 1:
            lines.append("<<<<<<< side 1\n")
            lines.append(_format_conflict_section(add_txt))
            if removes_texts:
                lines.append("||||||| base\n")
                lines.append(_format_conflict_section("".join(removes_texts)))
        elif idx < len(adds_texts):
            lines.append(f"======= side {idx}\n")
            lines.append(_format_conflict_section(add_txt))
        else:
            lines.append("=======\n")
            lines.append(_format_conflict_section(add_txt))
    lines.append(f">>>>>>> side {len(adds_texts)}\n")
    return "".join(lines).encode("utf-8")


def _materialize_conflict_sidecars(
    engine: ObjectEngine,
    dest: Path,
    adds: tuple[ConflictTerm, ...],
    *,
    writable: bool,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    for idx, term in enumerate(adds):
        if term.kind in _BLOB_KINDS and term.digest is not None:
            sidecar = dest.with_name(f"{dest.name}.conflict-{idx + 1}")
            _remove_dest(sidecar)
            _materialize_blob(
                engine,
                term.digest,
                sidecar,
                executable=(term.kind == KIND_EXECUTABLE),
                writable=writable,
            )


def _materialize_conflict_entry(
    engine: ObjectEngine,
    view_root: Path,
    entry: TreeEntry,
    dest: Path,
    *,
    writable: bool,
    materialize_sides: bool,
) -> ViewConflict:
    removes = entry.removes
    adds = entry.adds
    # Case A: UTF-8 text modify/modify or add/add conflict.
    if len(adds) >= 2 and all(
        t.kind in _BLOB_KINDS and t.digest is not None for t in (*removes, *adds)
    ):
        rem_texts: list[str] = []
        add_texts: list[str] = []
        all_text = True
        for term in removes:
            assert term.digest is not None
            decoded = _is_utf8_text(engine.get(term.digest))
            if decoded is None:
                all_text = False
                break
            rem_texts.append(decoded)
        if all_text:
            for term in adds:
                assert term.digest is not None
                decoded = _is_utf8_text(engine.get(term.digest))
                if decoded is None:
                    all_text = False
                    break
                add_texts.append(decoded)
        if all_text:
            rendered = _render_text_conflict(rem_texts, add_texts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            _remove_dest(dest)
            dest.write_bytes(rendered)
            is_exec = all(t.kind == KIND_EXECUTABLE for t in adds)
            _chmod_file(dest, executable=is_exec, writable=writable)
            marker_digest = compute_digest_bytes(rendered, engine.manifest.algorithm)
            return ViewConflict(removes=removes, adds=adds, marker_digest=marker_digest)

    # Case B: Modify/delete conflict.
    if (
        len(adds) == 1
        and len(removes) >= 1
        and adds[0].kind in (KIND_BLOB, KIND_EXECUTABLE, KIND_SYMLINK)
    ):
        term = adds[0]
        dest.parent.mkdir(parents=True, exist_ok=True)
        _remove_dest(dest)
        if term.kind in _BLOB_KINDS:
            assert term.digest is not None
            _materialize_blob(
                engine,
                term.digest,
                dest,
                executable=(term.kind == KIND_EXECUTABLE),
                writable=writable,
            )
            return ViewConflict(removes=removes, adds=adds, marker_digest=term.digest)
        assert term.target is not None
        _check_symlink_contained(view_root, dest, term.target)
        _rungs.symlink(term.target, dest)
        return ViewConflict(removes=removes, adds=adds, marker_digest=None)

    # Case C: Binary modify/modify or entry-kind collision.
    _remove_dest(dest)
    if materialize_sides:
        _materialize_conflict_sidecars(engine, dest, adds, writable=writable)
    return ViewConflict(removes=removes, adds=adds, marker_digest=None)


def _materialize_tree_recursive(
    engine: ObjectEngine,
    view_root: Path,
    dir_digest: bytes,
    dest_dir: Path,
    *,
    writable: bool,
    profile: Profile,
) -> None:
    adapter = EngineBlockStore(engine)
    dest_dir.mkdir(parents=True, exist_ok=True)
    entries = list(iter_directory(adapter, dir_digest))
    names = [e.name for e in entries]
    mapping = escape_siblings(names) if profile == "portable" else {n: n for n in names}
    for entry in entries:
        child_dest = dest_dir / mapping[entry.name]
        if entry.kind in _BLOB_KINDS:
            assert entry.digest is not None
            _materialize_blob(
                engine,
                entry.digest,
                child_dest,
                executable=(entry.kind == KIND_EXECUTABLE),
                writable=writable,
            )
        elif entry.kind in _DIR_KINDS:
            assert entry.digest is not None
            _materialize_tree_recursive(
                engine,
                view_root,
                entry.digest,
                child_dest,
                writable=writable,
                profile=profile,
            )
        elif entry.kind == KIND_SYMLINK:
            assert entry.target is not None
            _check_symlink_contained(view_root, child_dest, entry.target)
            _rungs.symlink(entry.target, child_dest)


def _materialize_term(
    engine: ObjectEngine,
    view_root: Path,
    term: ConflictTerm,
    dest: Path,
    *,
    writable: bool,
    profile: Profile,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    _remove_dest(dest)
    if term.kind in _BLOB_KINDS:
        assert term.digest is not None
        _materialize_blob(
            engine,
            term.digest,
            dest,
            executable=(term.kind == KIND_EXECUTABLE),
            writable=writable,
        )
    elif term.kind == KIND_SYMLINK:
        assert term.target is not None
        _check_symlink_contained(view_root, dest, term.target)
        _rungs.symlink(term.target, dest)
    elif term.kind in _DIR_KINDS:
        assert term.digest is not None
        _materialize_tree_recursive(
            engine, view_root, term.digest, dest, writable=writable, profile=profile
        )


def _is_conflict_unresolved(
    engine: ObjectEngine,
    at: Path,
    rel_path: str,
    vc: ViewConflict,
    *,
    disk_path: Path | None = None,
) -> bool:
    p = disk_path if disk_path is not None else at / rel_path
    if not p.exists() and not p.is_symlink():
        return not (len(vc.adds) == 1 and vc.marker_digest is not None)
    if p.is_symlink():
        if len(vc.adds) == 1 and vc.adds[0].kind == KIND_SYMLINK:
            return os.readlink(p) == vc.adds[0].target
        return False
    if p.is_dir():
        return False
    data = p.read_bytes()
    actual_digest = compute_digest_bytes(data, engine.manifest.algorithm)
    if vc.marker_digest is not None and actual_digest == vc.marker_digest:
        return True
    return b"<<<<<<< side " in data and b">>>>>>> side " in data


def _read_view_marker(engine: ObjectEngine, at: Path) -> ViewMarker:
    marker_path = at / VIEW_MARKER_NAME
    if not marker_path.is_file():
        raise FormatError(
            f"view {at} is missing {VIEW_MARKER_NAME}",
            code="view_missing",
        )
    marker = ViewMarker.decode(read_bytes_retry(marker_path))
    if marker.store_id != engine.manifest.store_id:
        raise FormatError(
            f"view {at} belongs to a different store",
            code="view_mismatch",
        )
    return marker


def _write_view_marker(at: Path, marker: ViewMarker) -> None:
    marker_path = at / VIEW_MARKER_NAME
    tmp = at / f".{VIEW_MARKER_NAME}.{uuid.uuid4().hex}.tmp"
    tmp.write_bytes(marker.encode())
    replace_atomic(tmp, marker_path)


def _sync_view_record_conflicts(engine: ObjectEngine, marker: ViewMarker) -> None:
    rec_path = engine.root / "index" / "views" / f"{marker.view_id}.cbor"
    if not rec_path.is_file():
        return
    try:
        old = ViewRecord.decode(
            read_bytes_retry(rec_path), algorithm=engine.manifest.algorithm
        )
    except (OSError, FormatError):
        return
    updated = ViewRecord(
        id=old.id,
        at=old.at,
        tree=old.tree,
        writable=old.writable,
        entries=old.entries,
        paths=old.paths,
        conflicts=dict(marker.conflicts),
    )
    tmp = rec_path.with_name(f".{rec_path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(updated.encode())
    replace_atomic(tmp, rec_path)


def _stat_cache_path(engine: ObjectEngine, at: Path) -> Path:
    key = hashlib.sha256(str(at.resolve()).encode("utf-8")).hexdigest()
    return engine._index_dir / "stat" / f"{key}.cbor"


def _load_stat_cache(
    engine: ObjectEngine, at: Path
) -> tuple[dict[str, _StatEntry], int]:
    cache_path = _stat_cache_path(engine, at)
    if not cache_path.is_file():
        return ({}, 0)
    try:
        raw = cbor.decode(read_bytes_retry(cache_path))
    except (FileNotFoundError, cbor.CodecError):
        return ({}, 0)
    if type(raw) is not dict:
        return ({}, 0)
    synced_raw = raw.get("synced_at_ns")
    entries_raw = raw.get("entries")
    if type(synced_raw) is not int or synced_raw < 0 or type(entries_raw) is not dict:
        return ({}, 0)
    out: dict[str, _StatEntry] = {}
    for rel, row in entries_raw.items():
        if (
            type(rel) is str
            and type(row) is list
            and len(row) == 6
            and type(row[0]) is int
            and type(row[1]) is int
            and type(row[2]) is int
            and type(row[3]) is int
            and type(row[4]) is bytes
            and type(row[5]) is bool
        ):
            out[rel] = (row[0], row[1], row[2], row[3], row[4], row[5])
    return (out, synced_raw)


def _save_stat_cache(
    engine: ObjectEngine,
    at: Path,
    cache: Mapping[str, _StatEntry],
    *,
    synced_at_ns: int,
) -> None:
    cache_path = _stat_cache_path(engine, at)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, cbor.Value] = {
        "entries": {
            rel: [size, mtime_ns, ctime_ns, ino, digest, is_exec]
            for rel, (size, mtime_ns, ctime_ns, ino, digest, is_exec) in sorted(
                cache.items()
            )
        },
        "synced_at_ns": synced_at_ns,
    }
    tmp = cache_path.with_name(f".{cache_path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(cbor.encode(payload))
    replace_atomic(tmp, cache_path)


def _stat_entry_matches(
    st: os.stat_result,
    cached: _StatEntry,
    is_exec: bool,
    synced_at_ns: int,
) -> bool:
    size, mtime_ns, ctime_ns, ino, _digest, cached_exec = cached
    if (
        st.st_size != size
        or is_exec != cached_exec
        or st.st_mtime_ns != mtime_ns
        or st.st_mtime_ns >= synced_at_ns
    ):
        return False
    return not (ino != 0 and (st.st_ctime_ns != ctime_ns or st.st_ino != ino))


def _make_stat_entry(st: os.stat_result, digest: bytes, is_exec: bool) -> _StatEntry:
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, digest, is_exec)


def _bytes_match_recipe(
    engine: ObjectEngine, expected_digest: bytes, file_path: Path
) -> bool:
    midx = engine._midx
    if midx is not None:
        rec = midx.lookup(expected_digest)
        if rec is None or rec.kind_hint != KIND_HINT_STRUCTURED:
            return False
    raw = engine.get(expected_digest)
    if not raw.startswith(b"\x84\x44SRR1"):
        return False
    with engine.open_stream(expected_digest) as exp_fh, file_path.open("rb") as got_fh:
        while True:
            a = exp_fh.read(_COMPARE_CHUNK)
            b = got_fh.read(_COMPARE_CHUNK)
            if a != b:
                return False
            if not a:
                return True


def _flatten_expected(
    engine: ObjectEngine,
    root_digest: bytes,
    norm_paths: tuple[str, ...],
) -> dict[str, TreeEntry]:
    adapter = EngineBlockStore(engine)
    out: dict[str, TreeEntry] = {}

    def _walk(dir_digest: bytes, prefix: str) -> None:
        for entry in iter_directory(adapter, dir_digest):
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            if norm_paths:
                matched = _matches_sparse_target(rel, norm_paths)
                if entry.kind in _DIR_KINDS:
                    ancestor = not matched and _is_sparse_ancestor(rel, norm_paths)
                    if not matched and not ancestor:
                        continue
                    assert entry.digest is not None
                    _walk(entry.digest, rel)
                    continue
                if not matched:
                    continue
            elif entry.kind in _DIR_KINDS:
                assert entry.digest is not None
                _walk(entry.digest, rel)
                continue
            if entry.kind in (KIND_BLOB, KIND_EXECUTABLE, KIND_SYMLINK, KIND_CONFLICT):
                out[rel] = entry

    _walk(root_digest, "")
    return out


def _walk_disk_logical(
    at: Path,
    *,
    profile: Profile,
    ignore_fn: Callable[[str], bool],
    expected_leaves: frozenset[str] = frozenset(),
) -> dict[str, Path]:
    out: dict[str, Path] = {}

    def _walk(cur: Path, prefix: str) -> None:
        for child in sorted(cur.iterdir(), key=lambda p: p.name):
            if cur == at and child.name == VIEW_MARKER_NAME:
                continue
            logical = _decode_entry_name(
                child.name, should_unescape=(profile == "portable"), profile=profile
            )
            rel = f"{prefix}/{logical}" if prefix else logical
            if ignore_fn(rel):
                continue
            info = child.lstat()
            if stat.S_ISDIR(info.st_mode):
                if rel in expected_leaves:
                    out[rel] = child
                else:
                    _walk(child, rel)
            else:
                out[rel] = child

    _walk(at, "")
    return out


def status(
    engine: ObjectEngine,
    at: Path,
    *,
    ignore: IgnoreSpec = None,
    profile: Profile = "portable",
) -> ViewStatus:
    """Compare view *at* against its recorded tree without writing to the store."""
    marker = _read_view_marker(engine, at)
    ignore_fn = _make_ignore_fn(ignore)
    cached, synced_at_ns = _load_stat_cache(engine, at)
    expected = _flatten_expected(engine, marker.root, marker.paths)
    disk = _walk_disk_logical(
        at,
        profile=profile,
        ignore_fn=ignore_fn,
        expected_leaves=frozenset(expected),
    )

    modified: list[str] = []
    added: list[str] = []
    removed: list[str] = []
    conflicted: list[str] = []

    all_paths = sorted(
        set(expected) | set(disk) | set(marker.conflicts),
        key=lambda s: s.encode("utf-8"),
    )
    alg = engine.manifest.algorithm
    for rel in all_paths:
        if rel in marker.conflicts:
            vc = marker.conflicts[rel]
            disk_p = disk.get(rel)
            if _is_conflict_unresolved(engine, at, rel, vc, disk_path=disk_p):
                conflicted.append(rel)
            elif disk_p is not None:
                modified.append(rel)
            else:
                removed.append(rel)
            continue
        exp = expected.get(rel)
        disk_p = disk.get(rel)
        if exp is not None and disk_p is None:
            removed.append(rel)
            continue
        if disk_p is not None and exp is None:
            added.append(rel)
            continue
        assert exp is not None and disk_p is not None
        st = disk_p.lstat()
        is_lnk = stat.S_ISLNK(st.st_mode)
        if exp.kind == KIND_SYMLINK:
            if not is_lnk or os.readlink(disk_p) != exp.target:
                modified.append(rel)
            continue
        if is_lnk or not stat.S_ISREG(st.st_mode):
            modified.append(rel)
            continue
        assert exp.digest is not None
        is_exec = (
            _file_is_exec(st) if os.name == "posix" else (exp.kind == KIND_EXECUTABLE)
        )
        if is_exec != (exp.kind == KIND_EXECUTABLE) or st.st_size != exp.size:
            modified.append(rel)
            continue
        prev = cached.get(rel)
        if (
            prev is not None
            and _stat_entry_matches(st, prev, is_exec, synced_at_ns)
            and prev[4] == exp.digest
        ):
            continue
        with disk_p.open("rb") as fh:
            actual_digest = bytes.fromhex(digest_stream(fh, algorithm=alg).encoded)
        if actual_digest == exp.digest:
            continue
        if _bytes_match_recipe(engine, exp.digest, disk_p):
            continue
        modified.append(rel)

    return ViewStatus(
        modified=tuple(modified),
        added=tuple(added),
        removed=tuple(removed),
        conflicted=tuple(conflicted),
    )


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
    materialize_sides: bool = False,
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
    blob_tasks: list[tuple[str, str, bytes, Path, bool]] = []
    link_tasks: list[tuple[str, Path, str]] = []
    placed_rungs: list[tuple[str, str]] = []
    conflicts_map: dict[str, ViewConflict] = {}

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
                if entry.kind in _DIR_KINDS:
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
            if entry.kind in _BLOB_KINDS:
                assert entry.digest is not None
                dest_dir.mkdir(parents=True, exist_ok=True)
                blob_tasks.append(
                    (
                        rel_raw,
                        rel_disk,
                        entry.digest,
                        dest,
                        entry.kind == KIND_EXECUTABLE,
                    )
                )
                count += 1
            elif entry.kind in _DIR_KINDS:
                assert entry.digest is not None
                if not ancestor:
                    dest.mkdir(parents=True, exist_ok=True)
                count += _walk(entry.digest, dest, rel_raw, rel_disk)
            elif entry.kind == KIND_SYMLINK:
                assert entry.target is not None
                dest_dir.mkdir(parents=True, exist_ok=True)
                link_tasks.append((rel_disk, dest, entry.target))
                count += 1
            elif entry.kind == KIND_CONFLICT:
                vc = _materialize_conflict_entry(
                    engine,
                    stage,
                    entry,
                    dest,
                    writable=writable,
                    materialize_sides=materialize_sides,
                )
                conflicts_map[rel_raw] = vc
                placed_rungs.append((rel_raw, "conflict"))
                count += 1
            else:
                parked.append(rel_raw)
                placed_rungs.append((rel_raw, "parked"))
        return count

    seeded_cache: dict[str, _StatEntry] = {}
    try:
        total_entries = _walk(root_digest, stage, "", "")
        for rel_disk, link_dest, target in link_tasks:
            _check_symlink_contained(stage, link_dest, target)
            _rungs.symlink(target, link_dest)
            placed_rungs.append((rel_disk, "symlink"))
        for _rel_disk, link_dest, target in link_tasks:
            _check_symlink_contained(stage, link_dest, target)
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, max_workers)
        ) as pool:
            futs = [
                (
                    rel_raw,
                    rel_disk,
                    d,
                    dest,
                    is_exec,
                    pool.submit(
                        _materialize_blob,
                        engine,
                        d,
                        dest,
                        executable=is_exec,
                        writable=writable,
                    ),
                )
                for rel_raw, rel_disk, d, dest, is_exec in blob_tasks
            ]
            for rel_raw, rel_disk, d, dest, is_exec, fut in futs:
                rung = fut.result()
                placed_rungs.append((rel_disk, rung))
                seeded_cache[rel_raw] = _make_stat_entry(dest.lstat(), d, is_exec)
        marker = ViewMarker(
            view_id=vid,
            root=root_digest,
            store_id=engine.manifest.store_id,
            writable=writable,
            paths=norm_paths,
            conflicts=conflicts_map,
        )
        (stage / VIEW_MARKER_NAME).write_bytes(marker.encode())
        if not writable:
            _seal_dirs_readonly(stage)
        os.rename(stage, at)
    except BaseException:
        if stage.exists():
            _rungs.remove_tree(stage)
        raise

    if seeded_cache:
        _save_stat_cache(engine, at, seeded_cache, synced_at_ns=time.time_ns())
    else:
        _save_stat_cache(engine, at, {}, synced_at_ns=time.time_ns())

    return ViewReport(
        view_id=vid,
        at=at,
        entries=total_entries,
        escaped=escaped_map,
        parked=tuple(parked),
        over_limit=tuple(over_limit),
        rungs=tuple(sorted(placed_rungs)),
        paths=norm_paths,
        conflicts=conflicts_map,
    )


def update_view(
    engine: ObjectEngine,
    at: Path,
    target_root: bytes,
    *,
    paths: Sequence[str] | None = None,
    force: bool = False,
    profile: Profile = "portable",
    materialize_sides: bool = False,
) -> ViewReport:
    """Incrementally switch view *at* to *target_root*, applying only changed paths."""
    from livery.strongroom._diff import diff_trees

    marker = _read_view_marker(engine, at)
    new_paths = normalize_sparse_paths(paths)
    st = status(engine, at, profile=profile)
    old_cache, _old_synced = _load_stat_cache(engine, at)

    to_remove: set[str] = set()
    to_write: dict[str, TreeEntry] = {}

    if new_paths == marker.paths:
        deltas = diff_trees(engine, marker.root, target_root, paths=new_paths or None)
        for delta in deltas:
            if delta.kind == "removed":
                to_remove.add(delta.path)
            else:
                assert delta.new is not None
                to_write[delta.path] = delta.new
        new_conflicts: dict[str, ViewConflict] = {
            k: v
            for k, v in marker.conflicts.items()
            if k not in to_remove and k not in to_write
        }
    else:
        old_exp = _flatten_expected(engine, marker.root, marker.paths)
        new_exp = _flatten_expected(engine, target_root, new_paths)
        for rel in set(old_exp) - set(new_exp):
            to_remove.add(rel)
        for rel, entry in new_exp.items():
            if old_exp.get(rel) != entry:
                to_write[rel] = entry
        new_conflicts = {
            k: v
            for k, v in marker.conflicts.items()
            if k in new_exp and k not in to_write
        }

    affected = to_remove | set(to_write)
    dirty = set(st.modified) | set(st.added) | set(st.removed) | set(st.conflicted)
    blocking = sorted(dirty & affected, key=lambda s: s.encode("utf-8"))
    if blocking and not force:
        raise FormatError(
            f"view {at} has dirty paths on target delta: {', '.join(blocking)}",
            code="dirty_view",
        )

    next_cache: dict[str, _StatEntry] = {
        k: v for k, v in old_cache.items() if k not in to_remove and k not in to_write
    }
    placed_rungs: list[tuple[str, str]] = []
    parked: list[str] = []

    if not marker.writable:
        _unseal_dirs_writable(at)
    try:
        for rel in sorted(to_remove, key=lambda s: s.encode("utf-8")):
            disk_p = _find_disk_path_for_logical(at, rel, profile=profile)
            if disk_p is not None:
                parent = disk_p.parent
                _remove_dest(disk_p)
                _prune_empty_dirs(at, parent)
            next_cache.pop(rel, None)

        for rel in sorted(to_write, key=lambda s: s.encode("utf-8")):
            entry = to_write[rel]
            dest = _compute_disk_path_for_logical(at, rel, profile=profile)
            if entry.kind in _BLOB_KINDS:
                assert entry.digest is not None
                dest.parent.mkdir(parents=True, exist_ok=True)
                _remove_dest(dest)
                is_exec = entry.kind == KIND_EXECUTABLE
                rung = _materialize_blob(
                    engine,
                    entry.digest,
                    dest,
                    executable=is_exec,
                    writable=marker.writable,
                )
                placed_rungs.append((rel, rung))
                next_cache[rel] = _make_stat_entry(dest.lstat(), entry.digest, is_exec)
            elif entry.kind == KIND_SYMLINK:
                assert entry.target is not None
                dest.parent.mkdir(parents=True, exist_ok=True)
                _remove_dest(dest)
                _check_symlink_contained(at, dest, entry.target)
                _rungs.symlink(entry.target, dest)
                placed_rungs.append((rel, "symlink"))
                next_cache.pop(rel, None)
            elif entry.kind == KIND_CONFLICT:
                vc = _materialize_conflict_entry(
                    engine,
                    at,
                    entry,
                    dest,
                    writable=marker.writable,
                    materialize_sides=materialize_sides,
                )
                new_conflicts[rel] = vc
                placed_rungs.append((rel, "conflict"))
                next_cache.pop(rel, None)
            else:
                _remove_dest(dest)
                parked.append(rel)
                placed_rungs.append((rel, "parked"))
                next_cache.pop(rel, None)

        updated_marker = ViewMarker(
            view_id=marker.view_id,
            root=target_root,
            store_id=marker.store_id,
            writable=marker.writable,
            paths=new_paths,
            conflicts=new_conflicts,
        )
        _write_view_marker(at, updated_marker)
    finally:
        if not marker.writable:
            _seal_dirs_readonly(at)

    _save_stat_cache(engine, at, next_cache, synced_at_ns=time.time_ns())
    return ViewReport(
        view_id=marker.view_id,
        at=at,
        entries=len(placed_rungs),
        escaped={},
        parked=tuple(parked),
        over_limit=(),
        rungs=tuple(sorted(placed_rungs)),
        paths=new_paths,
        conflicts=new_conflicts,
    )


def resolve_conflict(
    engine: ObjectEngine,
    at: Path,
    rel_path: str,
    *,
    choice: Literal["base", "delete", "working"] | int = "working",
    materialize_sides: bool = False,
    profile: Profile = "portable",
) -> ViewMarker:
    """Resolve one conflicted path in view *at* and clear it from `conflicts`."""
    marker = _read_view_marker(engine, at)
    vc = marker.conflicts.get(rel_path)
    if vc is None:
        raise FormatError(
            f"path {rel_path!r} is not conflicted in view {at}",
            code="invalid_path",
        )
    dest = _compute_disk_path_for_logical(at, rel_path, profile=profile)
    if not marker.writable:
        _unseal_dirs_writable(at)
    try:
        if materialize_sides:
            _materialize_conflict_sidecars(
                engine, dest, vc.adds, writable=marker.writable
            )
            return marker
        cached, _synced = _load_stat_cache(engine, at)
        if isinstance(choice, int) and not isinstance(choice, bool):
            if choice < 0 or choice >= len(vc.adds):
                last_idx = len(vc.adds) - 1
                raise FormatError(
                    f"conflict side index {choice} out of range (0..{last_idx})",
                    code="out_of_range",
                )
            term = vc.adds[choice]
            _materialize_term(
                engine, at, term, dest, writable=marker.writable, profile=profile
            )
            if term.kind in _BLOB_KINDS and term.digest is not None:
                cached[rel_path] = _make_stat_entry(
                    dest.lstat(), term.digest, term.kind == KIND_EXECUTABLE
                )
            else:
                cached.pop(rel_path, None)
        elif choice == "base":
            if not vc.removes:
                raise FormatError(
                    f"conflict at {rel_path!r} has no base term",
                    code="invalid_format",
                )
            term = vc.removes[0]
            _materialize_term(
                engine, at, term, dest, writable=marker.writable, profile=profile
            )
            if term.kind in _BLOB_KINDS and term.digest is not None:
                cached[rel_path] = _make_stat_entry(
                    dest.lstat(), term.digest, term.kind == KIND_EXECUTABLE
                )
            else:
                cached.pop(rel_path, None)
        elif choice == "delete":
            parent = dest.parent
            _remove_dest(dest)
            _prune_empty_dirs(at, parent)
            cached.pop(rel_path, None)
        elif choice == "working":
            cached.pop(rel_path, None)
        else:
            raise FormatError(
                f"unknown conflict resolution choice {choice!r}",
                code="unknown_kind",
            )
        remaining = {k: v for k, v in marker.conflicts.items() if k != rel_path}
        updated_marker = ViewMarker(
            view_id=marker.view_id,
            root=marker.root,
            store_id=marker.store_id,
            writable=marker.writable,
            paths=marker.paths,
            conflicts=remaining,
        )
        _write_view_marker(at, updated_marker)
        _sync_view_record_conflicts(engine, updated_marker)
        _save_stat_cache(engine, at, cached, synced_at_ns=time.time_ns())
        return updated_marker
    finally:
        if not marker.writable:
            _seal_dirs_readonly(at)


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


def collect(
    engine: ObjectEngine,
    at: Path,
    *,
    names: Sequence[str] | None = None,
    executable: Iterable[str] = (),
    profile: Profile = "portable",
    stat_cache: bool = True,
    unescape: bool | Literal["auto"] = "auto",
    ignore: IgnoreSpec = None,
    chunk_threshold: int | None = None,
    allow_conflicts: bool = False,
) -> tuple[int, bytes]:
    """Snapshot directory *at* into the store, restoring `%XX` escaped names.

    When collecting a sparse view carrying `.strongroom-view` `paths` (and
    `names is None`), collected subtrees are spliced back onto
    `ViewMarker.root` so unmaterialised sibling entries stay intact. Unresolved
    conflicts fail closed with `code="unresolved_conflict"` unless
    `allow_conflicts=True`, which round-trips them as `KIND_CONFLICT` entries.
    """
    if not at.is_dir():
        raise FormatError(
            f"collect path {at} is not a directory",
            code="invalid_path",
        )
    effective_threshold = (
        engine.policy.chunk_threshold if chunk_threshold is None else chunk_threshold
    )
    if effective_threshold is not None and (
        type(effective_threshold) is not int or effective_threshold < 1
    ):
        raise FormatError(
            "chunk_threshold must be a positive integer",
            code="invalid_policy",
        )
    marker_path = at / VIEW_MARKER_NAME
    marker_exists = marker_path.is_file()
    should_unescape = marker_exists if unescape == "auto" else unescape
    allow_names = set(names) if names is not None else None
    exec_set = {p.replace("\\", "/").lstrip("./") for p in executable}
    ignore_fn = _make_ignore_fn(ignore)
    adapter = EngineBlockStore(engine)
    cached, synced_at_ns = _load_stat_cache(engine, at) if stat_cache else ({}, 0)
    next_cache: dict[str, _StatEntry] = {}

    view_marker: ViewMarker | None = None
    sparse_marker: ViewMarker | None = None
    if marker_exists:
        with contextlib.suppress(OSError, FormatError):
            candidate = ViewMarker.decode(read_bytes_retry(marker_path))
            if candidate.store_id == engine.manifest.store_id:
                view_marker = candidate
                if (
                    allow_names is None
                    and candidate.paths
                    and engine.stat(candidate.root).location != "absent"
                ):
                    sparse_marker = candidate

    unresolved_conflicts: dict[str, ViewConflict] = {}
    resolved_conflict_paths: set[str] = set()
    if view_marker is not None and view_marker.conflicts:
        for rel_path, vc in sorted(view_marker.conflicts.items()):
            disk_p = _find_disk_path_for_logical(at, rel_path, profile=profile)
            if _is_conflict_unresolved(engine, at, rel_path, vc, disk_path=disk_p):
                if not allow_conflicts:
                    raise FormatError(
                        f"unresolved conflict at {rel_path}",
                        code="unresolved_conflict",
                    )
                unresolved_conflicts[rel_path] = vc
            else:
                resolved_conflict_paths.add(rel_path)

    unresolved_by_dir: dict[str, dict[str, ViewConflict]] = {}
    for rel_path, vc in unresolved_conflicts.items():
        if "/" in rel_path:
            parent_rel, leaf_name = rel_path.rsplit("/", 1)
        else:
            parent_rel, leaf_name = "", rel_path
        unresolved_by_dir.setdefault(parent_rel, {})[leaf_name] = vc

    def _collect_entry(child: Path, logical_name: str, rel: str) -> TreeEntry | None:
        if rel in unresolved_conflicts:
            vc = unresolved_conflicts[rel]
            return TreeEntry(
                KIND_CONFLICT, logical_name, removes=vc.removes, adds=vc.adds
            )
        info = child.lstat()
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(child)
            return TreeEntry(KIND_SYMLINK, logical_name, target=target)
        if stat.S_ISDIR(info.st_mode):
            kind, sub_d = _walk_dir(child, rel)
            return TreeEntry(kind, logical_name, 0, sub_d)
        if stat.S_ISREG(info.st_mode):
            is_exec = _file_is_exec(info) or (rel in exec_set)
            prev = cached.get(rel)
            if (
                stat_cache
                and prev is not None
                and _stat_entry_matches(info, prev, is_exec, synced_at_ns)
                and engine.stat(prev[4]).location != "absent"
            ):
                digest = prev[4]
                size = info.st_size
            elif (
                effective_threshold is not None and info.st_size >= effective_threshold
            ):
                with child.open("rb") as fh:
                    digest, recipe = ingest_chunked_stream(engine, fh)
                size = recipe.total_size
            else:
                with child.open("rb") as fh:
                    digest, size, _fresh = engine.put_stream(fh)
            next_cache[rel] = _make_stat_entry(info, digest, is_exec)
            kind = KIND_EXECUTABLE if is_exec else KIND_BLOB
            return TreeEntry(kind, logical_name, size, digest)
        return None

    def _append_collected(
        entries: list[TreeEntry], child: Path, logical_name: str, rel: str
    ) -> None:
        item = _collect_entry(child, logical_name, rel)
        if item is not None:
            entries.append(item)

    def _inject_missing_conflicts(
        entries: list[TreeEntry], rel_prefix: str, seen_names: set[str]
    ) -> None:
        pending = unresolved_by_dir.get(rel_prefix)
        if not pending:
            return
        for leaf_name, vc in pending.items():
            if leaf_name not in seen_names:
                entries.append(
                    TreeEntry(
                        KIND_CONFLICT, leaf_name, removes=vc.removes, adds=vc.adds
                    )
                )

    def _walk_dir(cur: Path, rel_prefix: str) -> tuple[int, bytes]:
        entries: list[TreeEntry] = []
        seen_names: set[str] = set()
        for child in sorted(cur.iterdir(), key=lambda p: p.name):
            if cur == at and allow_names is not None and child.name not in allow_names:
                continue
            if child.name == VIEW_MARKER_NAME and cur == at:
                continue
            logical_name = _decode_entry_name(
                child.name, should_unescape=should_unescape, profile=profile
            )
            rel = f"{rel_prefix}/{logical_name}" if rel_prefix else logical_name
            if ignore_fn(rel):
                continue
            seen_names.add(logical_name)
            _append_collected(entries, child, logical_name, rel)
        _inject_missing_conflicts(entries, rel_prefix, seen_names)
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
                logical_name = _decode_entry_name(
                    child.name, should_unescape=should_unescape, profile=profile
                )
                rel = (
                    f"{rel_raw_prefix}/{logical_name}"
                    if rel_raw_prefix
                    else logical_name
                )
                if ignore_fn(rel):
                    continue
                if logical_name in disk_by_name:
                    raise FormatError(
                        f"duplicate logical name {logical_name!r} in {cur_disk_dir}",
                        code="duplicate_entry",
                    )
                disk_by_name[logical_name] = child
        entries: list[TreeEntry] = []
        pending_conflicts = unresolved_by_dir.get(rel_raw_prefix, {})
        all_names = sorted(
            set(base_by_name) | set(disk_by_name) | set(pending_conflicts),
            key=lambda s: s.encode("utf-8"),
        )
        for logical_name in all_names:
            child_rel = (
                f"{rel_raw_prefix}/{logical_name}" if rel_raw_prefix else logical_name
            )
            disk_child = disk_by_name.get(logical_name)
            base_entry = base_by_name.get(logical_name)
            if child_rel in unresolved_conflicts:
                vc = unresolved_conflicts[child_rel]
                entries.append(
                    TreeEntry(
                        KIND_CONFLICT, logical_name, removes=vc.removes, adds=vc.adds
                    )
                )
                continue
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
                        if (base_entry is not None and base_entry.kind in _DIR_KINDS)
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
    if resolved_conflict_paths and view_marker is not None:
        remaining = {
            k: v
            for k, v in view_marker.conflicts.items()
            if k not in resolved_conflict_paths
        }
        updated_marker = ViewMarker(
            view_id=view_marker.view_id,
            root=view_marker.root,
            store_id=view_marker.store_id,
            writable=view_marker.writable,
            paths=view_marker.paths,
            conflicts=remaining,
        )
        _write_view_marker(at, updated_marker)
        _sync_view_record_conflicts(engine, updated_marker)
    if stat_cache:
        _save_stat_cache(engine, at, next_cache, synced_at_ns=time.time_ns())
    return result


def shed(engine: ObjectEngine, digest: bytes) -> bool:
    """Evict a loose local copy of *digest*; return `True` if removed."""
    loose = engine._loose_path(digest)
    if not loose.is_file():
        return False
    unlink_atomic(loose, missing_ok=False)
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
                if entry.kind in _DIR_KINDS and entry.digest is not None:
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
            if entry.kind not in _DIR_KINDS or entry.digest is None:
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
            if entry.kind in _DIR_KINDS:
                assert entry.digest is not None
                _walk(entry.digest, rel)
            elif entry.kind in _BLOB_KINDS:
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
    "IgnoreSpec",
    "MissingObject",
    "ViewReport",
    "ViewStatus",
    "check_required_annotations",
    "collect",
    "drop_view",
    "normalize_sparse_paths",
    "path",
    "prefetch",
    "resolve_conflict",
    "shed",
    "status",
    "update_view",
    "view",
]
