"""`SRV1` version DAG ancestry and maximal merge-base computation."""

from __future__ import annotations

from collections import deque

from livery.strongroom._backends._local import read_bytes_retry
from livery.strongroom._errors import FormatError, MissingObject
from livery.strongroom._formats._blake3 import DIGEST_SIZE
from livery.strongroom._formats._records import PrunedCut
from livery.strongroom._formats._version import Version
from livery.strongroom._objects import ObjectEngine


def _check_digest(digest: bytes, name: str) -> None:
    if type(digest) is not bytes or len(digest) != DIGEST_SIZE:
        raise FormatError(
            f"{name} must be a {DIGEST_SIZE}-byte raw digest",
            code="invalid_digest",
        )


def _load_pruned_cuts(engine: ObjectEngine) -> set[bytes]:
    pruned_dir = engine.root / "index" / "pruned"
    cuts: set[bytes] = set()
    if pruned_dir.exists():
        for path in sorted(pruned_dir.glob("*.cbor")):
            cut = PrunedCut.decode(read_bytes_retry(path))
            cuts.add(cut.version_digest)
    return cuts


def _collect_ancestors(
    engine: ObjectEngine,
    start: bytes,
    pruned: set[bytes],
    parents_map: dict[bytes, tuple[bytes, ...]],
) -> set[bytes]:
    seen: set[bytes] = set()
    queue: deque[bytes] = deque([start])
    while queue:
        cur = queue.popleft()
        if cur in seen or cur in pruned:
            continue
        parents = parents_map.get(cur)
        if parents is None:
            try:
                raw = engine.get(cur)
            except MissingObject:
                continue
            ver = Version.decode(raw)
            parents = ver.parents
            parents_map[cur] = parents
        seen.add(cur)
        for parent in parents:
            if parent not in seen and parent not in pruned:
                queue.append(parent)
    return seen


def merge_base(engine: ObjectEngine, v1: bytes, v2: bytes) -> tuple[bytes, ...]:
    """Return sorted maximal common ancestors of `SRV1` versions *v1* and *v2*.

    Traversal stops cleanly at `index/pruned/*.cbor` boundaries and missing
    ancestors. Criss-cross histories return all maximal lowest common ancestors.
    """
    _check_digest(v1, "v1")
    _check_digest(v2, "v2")
    pruned = _load_pruned_cuts(engine)
    if v1 == v2:
        if v1 not in pruned:
            Version.decode(engine.get(v1))
        return (v1,)
    parents_map: dict[bytes, tuple[bytes, ...]] = {}
    anc1 = _collect_ancestors(engine, v1, pruned, parents_map)
    anc2 = _collect_ancestors(engine, v2, pruned, parents_map)
    common = anc1 & anc2
    if not common:
        return ()
    non_maximal: set[bytes] = set()
    for node in common:
        stack = list(parents_map.get(node, ()))
        visited: set[bytes] = set()
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            if cur in common:
                non_maximal.add(cur)
            stack.extend(parents_map.get(cur, ()))
    return tuple(sorted(common - non_maximal))


__all__ = ["merge_base"]
