"""Recursive structural diff over flat (`SRT1`) and prolly (`SRP1`) trees."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Literal

from livery.strongroom._errors import FormatError
from livery.strongroom._formats._prolly import SCHEMA_DIRECTORY, decode_prolly_node
from livery.strongroom._formats._tree import KIND_LARGE_DIR, KIND_TREE, TreeEntry
from livery.strongroom._objects import ObjectEngine
from livery.strongroom._prolly_map import (
    BlockStore,
    EngineBlockStore,
    iter_directory,
    prolly_diff,
)
from livery.strongroom._views import (
    _is_sparse_ancestor,
    _matches_sparse_target,
    normalize_sparse_paths,
)

_DIR_KINDS = (KIND_TREE, KIND_LARGE_DIR)


@dataclass(frozen=True)
class TreeDiffEntry:
    """One recursive path-level difference between two directory trees."""

    path: str
    kind: Literal["added", "removed", "modified"]
    old: TreeEntry | None
    new: TreeEntry | None


def _is_prolly_directory(adapter: BlockStore, root_digest: bytes) -> bool:
    raw = adapter.get_node(root_digest)
    if raw.startswith(b"\x84\x44SRT1"):
        return False
    node = decode_prolly_node(raw)
    if node.schema_id != SCHEMA_DIRECTORY:
        raise FormatError(
            f"expected prolly directory schema {SCHEMA_DIRECTORY},"
            f" got {node.schema_id}",
            code="invalid_format",
        )
    return True


def _iter_dir_deltas(
    adapter: BlockStore,
    old_root: bytes,
    new_root: bytes,
) -> Iterator[tuple[str, TreeEntry | None, TreeEntry | None]]:
    """Yield `(name, old_entry, new_entry)` diffs sorted by UTF-8 name bytes."""
    if _is_prolly_directory(adapter, old_root) and _is_prolly_directory(
        adapter, new_root
    ):
        for delta in prolly_diff(adapter, old_root, new_root):
            old_e = (
                TreeEntry.from_prolly_entry(delta.key, delta.old_value)
                if delta.old_value is not None
                else None
            )
            new_e = (
                TreeEntry.from_prolly_entry(delta.key, delta.new_value)
                if delta.new_value is not None
                else None
            )
            if old_e is not None:
                name = old_e.name
            else:
                assert new_e is not None
                name = new_e.name
            yield (name, old_e, new_e)
        return

    old_it = iter_directory(adapter, old_root)
    new_it = iter_directory(adapter, new_root)
    old_cur = next(old_it, None)
    new_cur = next(new_it, None)
    while old_cur is not None or new_cur is not None:
        if old_cur is None:
            assert new_cur is not None
            yield (new_cur.name, None, new_cur)
            new_cur = next(new_it, None)
        elif new_cur is None:
            yield (old_cur.name, old_cur, None)
            old_cur = next(old_it, None)
        else:
            old_k = old_cur.name.encode("utf-8")
            new_k = new_cur.name.encode("utf-8")
            if old_k < new_k:
                yield (old_cur.name, old_cur, None)
                old_cur = next(old_it, None)
            elif new_k < old_k:
                yield (new_cur.name, None, new_cur)
                new_cur = next(new_it, None)
            else:
                if old_cur != new_cur:
                    yield (old_cur.name, old_cur, new_cur)
                old_cur = next(old_it, None)
                new_cur = next(new_it, None)


def diff_trees(
    engine: ObjectEngine,
    old_root: bytes,
    new_root: bytes,
    *,
    paths: Sequence[str] | None = None,
) -> tuple[TreeDiffEntry, ...]:
    """Compute the recursive structural diff transforming *old_root* into *new_root*.

    Skips identical subtrees in `O(1)` and uses `prolly_diff` whenever both
    compared directories are `SRP1` `SCHEMA_DIRECTORY` roots. When *paths* is
    provided, results are restricted to matching prefixes and pruned early.
    """
    norm_paths = normalize_sparse_paths(paths)
    if old_root == new_root:
        return ()
    adapter = EngineBlockStore(engine)
    out: list[TreeDiffEntry] = []

    def _emit_subtree(
        dir_digest: bytes,
        prefix: str,
        change_kind: Literal["added", "removed"],
        *,
        filter_sparse: bool,
    ) -> None:
        for entry in iter_directory(adapter, dir_digest):
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            if filter_sparse and norm_paths:
                matched = _matches_sparse_target(rel, norm_paths)
                if entry.kind in _DIR_KINDS:
                    ancestor = not matched and _is_sparse_ancestor(rel, norm_paths)
                    if not matched and not ancestor:
                        continue
                    assert entry.digest is not None
                    _emit_subtree(
                        entry.digest,
                        rel,
                        change_kind,
                        filter_sparse=ancestor,
                    )
                elif matched:
                    if change_kind == "added":
                        out.append(TreeDiffEntry(rel, "added", None, entry))
                    else:
                        out.append(TreeDiffEntry(rel, "removed", entry, None))
                continue
            if entry.kind in _DIR_KINDS:
                assert entry.digest is not None
                _emit_subtree(entry.digest, rel, change_kind, filter_sparse=False)
            elif change_kind == "added":
                out.append(TreeDiffEntry(rel, "added", None, entry))
            else:
                out.append(TreeDiffEntry(rel, "removed", entry, None))

    def _walk_pair(old_d: bytes, new_d: bytes, prefix: str) -> None:
        for name, old_e, new_e in _iter_dir_deltas(adapter, old_d, new_d):
            rel = f"{prefix}/{name}" if prefix else name
            if norm_paths:
                matched = _matches_sparse_target(rel, norm_paths)
                ancestor = not matched and _is_sparse_ancestor(rel, norm_paths)
                if not matched and not ancestor:
                    continue
            else:
                matched = True
                ancestor = False

            if old_e is None:
                assert new_e is not None
                if new_e.kind in _DIR_KINDS:
                    assert new_e.digest is not None
                    _emit_subtree(new_e.digest, rel, "added", filter_sparse=ancestor)
                elif matched:
                    out.append(TreeDiffEntry(rel, "added", None, new_e))
            elif new_e is None:
                if old_e.kind in _DIR_KINDS:
                    assert old_e.digest is not None
                    _emit_subtree(old_e.digest, rel, "removed", filter_sparse=ancestor)
                elif matched:
                    out.append(TreeDiffEntry(rel, "removed", old_e, None))
            elif old_e.kind in _DIR_KINDS and new_e.kind in _DIR_KINDS:
                assert old_e.digest is not None and new_e.digest is not None
                if old_e.digest != new_e.digest:
                    _walk_pair(old_e.digest, new_e.digest, rel)
            elif old_e.kind in _DIR_KINDS:
                assert old_e.digest is not None
                _emit_subtree(old_e.digest, rel, "removed", filter_sparse=ancestor)
                if matched:
                    out.append(TreeDiffEntry(rel, "added", None, new_e))
            elif new_e.kind in _DIR_KINDS:
                if matched:
                    out.append(TreeDiffEntry(rel, "removed", old_e, None))
                assert new_e.digest is not None
                _emit_subtree(new_e.digest, rel, "added", filter_sparse=ancestor)
            elif matched:
                out.append(TreeDiffEntry(rel, "modified", old_e, new_e))

    _walk_pair(old_root, new_root, "")
    out.sort(key=lambda item: item.path.encode("utf-8"))
    return tuple(out)


__all__ = ["TreeDiffEntry", "diff_trees"]
