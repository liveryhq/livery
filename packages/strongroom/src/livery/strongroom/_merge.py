"""Conflict-preserving algebraic 3-way merge over flat and prolly trees."""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Final

from livery.strongroom._dag import merge_base
from livery.strongroom._digest import Digest
from livery.strongroom._formats._prolly import decode_prolly_node
from livery.strongroom._formats._tree import (
    KIND_BLOB,
    KIND_CONFLICT,
    KIND_EXECUTABLE,
    KIND_LARGE_DIR,
    KIND_TREE,
    ConflictTerm,
    TreeEntry,
    simplify_conflict_terms,
)
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._prolly_map import (
    BlockStore,
    EngineBlockStore,
    iter_directory,
    write_directory,
)

MAX_TEXT_MERGE_BYTES: Final = 16 * 1024 * 1024
_DIR_KINDS = (KIND_TREE, KIND_LARGE_DIR)
_BLOB_KINDS = (KIND_BLOB, KIND_EXECUTABLE)

_Edit = tuple[int, int, tuple[str, ...]]


@dataclass(frozen=True)
class MergeResult:
    """Result returned by `merge_trees` and `Store.merge_trees`."""

    tree: Digest
    kind: int
    conflicts: tuple[str, ...]


def _extract_edits(src: list[str], dst: list[str]) -> list[_Edit]:
    sm = difflib.SequenceMatcher(a=src, b=dst, autojunk=False)
    return [
        (i1, i2, tuple(dst[j1:j2]))
        for tag, i1, i2, j1, j2 in sm.get_opcodes()
        if tag != "equal"
    ]


def _edits_overlap(a: _Edit, b: _Edit) -> bool:
    a1, a2, _ = a
    b1, b2, _ = b
    if a1 == a2 and b1 == b2:
        return a1 == b1
    if a1 == a2:
        return b1 <= a1 <= b2
    if b1 == b2:
        return a1 <= b1 <= a2
    return a1 < b2 and b1 < a2


def _apply_edits(
    base_lines: list[str], lo: int, hi: int, edits: list[_Edit]
) -> list[str]:
    out: list[str] = []
    pos = lo
    for i1, i2, rep in edits:
        out.extend(base_lines[pos:i1])
        out.extend(rep)
        pos = i2
    out.extend(base_lines[pos:hi])
    return out


def _diff3_merge(base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
    """Pure-Python deterministic line-level 3-way text merge.

    Returns merged UTF-8 bytes when edits are disjoint or identical, or `None`
    for binary/oversized/non-UTF-8 inputs or overlapping conflicting edits.
    """
    if max(len(base), len(ours), len(theirs)) > MAX_TEXT_MERGE_BYTES:
        return None
    if b"\x00" in base or b"\x00" in ours or b"\x00" in theirs:
        return None
    try:
        base_text = base.decode("utf-8")
        ours_text = ours.decode("utf-8")
        theirs_text = theirs.decode("utf-8")
    except UnicodeDecodeError:
        return None

    base_lines = base_text.splitlines(keepends=True)
    ours_edits = _extract_edits(base_lines, ours_text.splitlines(keepends=True))
    theirs_edits = _extract_edits(base_lines, theirs_text.splitlines(keepends=True))

    merged: list[str] = []
    base_pos = 0
    oi = 0
    ti = 0
    while oi < len(ours_edits) or ti < len(theirs_edits):
        if ti >= len(theirs_edits):
            e = ours_edits[oi]
            merged.extend(base_lines[base_pos : e[0]])
            merged.extend(e[2])
            base_pos = e[1]
            oi += 1
            continue
        if oi >= len(ours_edits):
            e = theirs_edits[ti]
            merged.extend(base_lines[base_pos : e[0]])
            merged.extend(e[2])
            base_pos = e[1]
            ti += 1
            continue
        oe = ours_edits[oi]
        te = theirs_edits[ti]
        if not _edits_overlap(oe, te):
            if (oe[1], oe[0]) < (te[1], te[0]):
                merged.extend(base_lines[base_pos : oe[0]])
                merged.extend(oe[2])
                base_pos = oe[1]
                oi += 1
            else:
                merged.extend(base_lines[base_pos : te[0]])
                merged.extend(te[2])
                base_pos = te[1]
                ti += 1
            continue
        # Gather connected component of overlapping edits across both sides.
        cluster_o: list[_Edit] = [oe]
        cluster_t: list[_Edit] = [te]
        lo = min(oe[0], te[0])
        hi = max(oe[1], te[1])
        oi += 1
        ti += 1
        changed = True
        while changed:
            changed = False
            while oi < len(ours_edits) and any(
                _edits_overlap(ours_edits[oi], prev) for prev in cluster_t
            ):
                nxt = ours_edits[oi]
                cluster_o.append(nxt)
                hi = max(hi, nxt[1])
                oi += 1
                changed = True
            while ti < len(theirs_edits) and any(
                _edits_overlap(theirs_edits[ti], prev) for prev in cluster_o
            ):
                nxt = theirs_edits[ti]
                cluster_t.append(nxt)
                hi = max(hi, nxt[1])
                ti += 1
                changed = True
        o_slice = _apply_edits(base_lines, lo, hi, cluster_o)
        t_slice = _apply_edits(base_lines, lo, hi, cluster_t)
        if o_slice != t_slice:
            return None
        merged.extend(base_lines[base_pos:lo])
        merged.extend(o_slice)
        base_pos = hi

    merged.extend(base_lines[base_pos:])
    return "".join(merged).encode("utf-8")


def _dir_kind(adapter: BlockStore, root_digest: bytes) -> int:
    raw = adapter.get_node(root_digest)
    if raw.startswith(b"\x84\x44SRT1"):
        return KIND_TREE
    decode_prolly_node(raw)
    return KIND_LARGE_DIR


def _collect_conflicts(
    adapter: BlockStore, root_digest: bytes, prefix: str, out: list[str]
) -> None:
    for entry in iter_directory(adapter, root_digest):
        rel = f"{prefix}/{entry.name}" if prefix else entry.name
        if entry.kind == KIND_CONFLICT:
            out.append(rel)
        elif entry.kind in _DIR_KINDS and entry.digest is not None:
            _collect_conflicts(adapter, entry.digest, rel, out)


def _entry_terms(
    entry: TreeEntry | None,
) -> tuple[list[ConflictTerm], list[ConflictTerm]]:
    if entry is None:
        return ([], [])
    if entry.kind == KIND_CONFLICT:
        return (list(entry.removes), list(entry.adds))
    return ([], [ConflictTerm.from_tree_entry(entry)])


def merge_trees(
    engine: ObjectEngine,
    base_root: bytes | None,
    ours_root: bytes,
    theirs_root: bytes,
    *,
    text_merge: bool = True,
) -> MergeResult:
    """Perform a conflict-preserving algebraic 3-way merge of directory trees.

    Unresolved conflicts are stored inline as canonical `KIND_CONFLICT` entries
    and returned sorted by UTF-8 path bytes in `MergeResult.conflicts`.
    """
    adapter = EngineBlockStore(engine)
    conflicts: list[str] = []

    def _merge_dir(
        base_d: bytes | None, ours_d: bytes, theirs_d: bytes, prefix: str
    ) -> tuple[int, bytes]:
        if ours_d == theirs_d:
            _collect_conflicts(adapter, ours_d, prefix, conflicts)
            return (_dir_kind(adapter, ours_d), ours_d)
        if base_d is not None and ours_d == base_d:
            _collect_conflicts(adapter, theirs_d, prefix, conflicts)
            return (_dir_kind(adapter, theirs_d), theirs_d)
        if base_d is not None and theirs_d == base_d:
            _collect_conflicts(adapter, ours_d, prefix, conflicts)
            return (_dir_kind(adapter, ours_d), ours_d)

        base_map: dict[str, TreeEntry] = (
            {e.name: e for e in iter_directory(adapter, base_d)}
            if base_d is not None
            else {}
        )
        ours_map: dict[str, TreeEntry] = {
            e.name: e for e in iter_directory(adapter, ours_d)
        }
        theirs_map: dict[str, TreeEntry] = {
            e.name: e for e in iter_directory(adapter, theirs_d)
        }
        all_names = sorted(
            set(base_map) | set(ours_map) | set(theirs_map),
            key=lambda n: n.encode("utf-8"),
        )
        merged_entries: list[TreeEntry] = []
        for name in all_names:
            rel = f"{prefix}/{name}" if prefix else name
            b = base_map.get(name)
            o = ours_map.get(name)
            t = theirs_map.get(name)
            if o == t:
                if o is not None:
                    merged_entries.append(o)
                    if o.kind == KIND_CONFLICT:
                        conflicts.append(rel)
                    elif o.kind in _DIR_KINDS and o.digest is not None:
                        _collect_conflicts(adapter, o.digest, rel, conflicts)
                continue
            if o == b:
                if t is not None:
                    merged_entries.append(t)
                    if t.kind == KIND_CONFLICT:
                        conflicts.append(rel)
                    elif t.kind in _DIR_KINDS and t.digest is not None:
                        _collect_conflicts(adapter, t.digest, rel, conflicts)
                continue
            if t == b:
                if o is not None:
                    merged_entries.append(o)
                    if o.kind == KIND_CONFLICT:
                        conflicts.append(rel)
                    elif o.kind in _DIR_KINDS and o.digest is not None:
                        _collect_conflicts(adapter, o.digest, rel, conflicts)
                continue
            if (
                o is not None
                and t is not None
                and o.kind in _DIR_KINDS
                and t.kind in _DIR_KINDS
                and (b is None or b.kind in _DIR_KINDS)
            ):
                assert o.digest is not None and t.digest is not None
                sub_base = b.digest if b is not None else None
                sub_kind, sub_d = _merge_dir(sub_base, o.digest, t.digest, rel)
                merged_entries.append(TreeEntry(sub_kind, name, 0, sub_d))
                continue
            if (
                text_merge
                and b is not None
                and o is not None
                and t is not None
                and b.kind in _BLOB_KINDS
                and o.kind in _BLOB_KINDS
                and t.kind in _BLOB_KINDS
            ):
                assert b.digest is not None and o.digest is not None
                assert t.digest is not None
                merged_bytes = _diff3_merge(
                    engine.get(b.digest),
                    engine.get(o.digest),
                    engine.get(t.digest),
                )
                if merged_bytes is not None:
                    merged_digest = engine.put(merged_bytes)
                    if o.kind == t.kind or o.kind != b.kind:
                        merged_kind = o.kind
                    else:
                        merged_kind = t.kind
                    merged_entries.append(
                        TreeEntry(merged_kind, name, len(merged_bytes), merged_digest)
                    )
                    continue
            b_rem, b_add = _entry_terms(b)
            o_rem, o_add = _entry_terms(o)
            t_rem, t_add = _entry_terms(t)
            simplified = simplify_conflict_terms(
                [*o_rem, *t_rem, *b_add],
                [*o_add, *t_add, *b_rem],
            )
            if simplified is None:
                continue
            if isinstance(simplified, ConflictTerm):
                merged_entries.append(simplified.to_tree_entry(name))
            else:
                rem, add = simplified
                merged_entries.append(
                    TreeEntry(KIND_CONFLICT, name, removes=rem, adds=add)
                )
                conflicts.append(rel)
        return write_directory(adapter, merged_entries)

    out_kind, out_digest = _merge_dir(base_root, ours_root, theirs_root, "")
    conflicts.sort(key=lambda p: p.encode("utf-8"))
    return MergeResult(
        tree=Digest(engine.manifest.algorithm, out_digest.hex()),
        kind=out_kind,
        conflicts=tuple(conflicts),
    )


def merge_versions(
    engine: ObjectEngine,
    ours_version: bytes,
    theirs_version: bytes,
    *,
    text_merge: bool = True,
) -> MergeResult:
    """Merge two `SRV1` versions using `merge_base`, folding criss-cross LCAs."""
    ours_ver = Version.decode(engine.get(ours_version))
    theirs_ver = Version.decode(engine.get(theirs_version))
    bases = merge_base(engine, ours_version, theirs_version)
    if not bases:
        base_tree: bytes | None = None
    elif len(bases) == 1:
        base_tree = Version.decode(engine.get(bases[0])).tree
    else:
        acc = Version.decode(engine.get(bases[0])).tree
        for base_v in bases[1:]:
            base_t = Version.decode(engine.get(base_v)).tree
            merged_lca = merge_trees(engine, None, acc, base_t, text_merge=text_merge)
            acc = bytes.fromhex(merged_lca.tree.encoded)
        base_tree = acc
    return merge_trees(
        engine, base_tree, ours_ver.tree, theirs_ver.tree, text_merge=text_merge
    )


__all__ = ["MAX_TEXT_MERGE_BYTES", "MergeResult", "merge_trees", "merge_versions"]
