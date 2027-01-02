"""Refs, objects and config read in-process, and a root commit written in-process.

Every reader here opens the repository with dulwich, reads the files
git itself would read, and closes it again: no process starts, and the
one thing held between calls is what a tree holds, which its sha fixes
(`remembered`). A revision a reader cannot resolve on
its own, a reflog spelling or a date, is handed to git by the caller;
what this module resolves is the common grammar: a sha, ``HEAD``, a
branch, a tag, ``origin/<branch>``, a full ref, ``<rev>~<n>``,
``<rev>^{commit}``, ``<rev>^{tree}`` and ``<rev>:<path>``.

A ref write takes git's lock file beside the ref, as git does. Every
worktree of a checkout shares one git directory, so two processes
writing the same ref is ordinary, and a write that finds the lock held
waits `LOCK_WAIT` seconds for it before raising `RefLocked`.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import sys
import time
import zlib
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import NoReturn, ParamSpec, TypeVar

from dulwich import graph
from dulwich import pack as dulwich_pack
from dulwich.config import ConfigFile
from dulwich.diff_tree import tree_changes
from dulwich.errors import NotGitRepository
from dulwich.file import FileLocked
from dulwich.index import read_index
from dulwich.object_format import ObjectFormat
from dulwich.objects import (
    S_ISGITLINK,
    Blob,
    Commit,
    ObjectID,
    ShaFile,
    Tag,
    Tree,
    parse_tree,
)
from dulwich.refs import Ref
from dulwich.repo import Repo

import livery.tools as tools

_SHA = re.compile(r"^[0-9a-f]{4,40}$")
_FULL_SHA = re.compile(rb"[0-9a-f]{40}")
_TRUTHY_CONFIG = frozenset({"true", "yes", "on", "1"})

#: How long, in seconds, a ref write waits for a lock file another
#: process holds before it raises `RefLocked`. A ref write holds its
#: lock for milliseconds, so a lock held this long belongs to a process
#: that is stuck or died without removing it.
LOCK_WAIT = 5.0

#: How long, in seconds, a waiting ref write sleeps between tries.
LOCK_PAUSE = 0.05

#: Whether the host is Windows, where a refused path may be free a moment later.
_ON_WINDOWS = os.name == "nt"

#: The largest pack index, in bytes, macOS reads whole instead of mapping.
INDEX_READ_WHOLE = 32 * 1024 * 1024

_T = TypeVar("_T")
_P = ParamSpec("_P")

_map_index = dulwich_pack.load_pack_index


def read_index_whole(
    path: str | os.PathLike[str], object_format: ObjectFormat
) -> dulwich_pack.PackIndex:
    """Load the pack index at *path* by reading it, or by mapping a very large one.

    CPython flushes the disk (``F_FULLFSYNC``) before every `mmap` on
    macOS, which takes milliseconds, and looking an object up opens the
    index of each pack until one has it. Reading an index of a few
    megabytes takes less than one flush. Above `INDEX_READ_WHOLE` the
    flush costs less than the read and the memory it fills.
    """
    if os.path.getsize(path) > INDEX_READ_WHOLE:
        return _map_index(path, object_format)
    content = BytesIO(Path(path).read_bytes())
    return dulwich_pack.load_pack_index_file(path, content, object_format)


if sys.platform == "darwin":
    # dulwich has no setting for this, and looks its loader up by name each time.
    dulwich_pack.load_pack_index = read_index_whole  # ty: ignore[invalid-assignment]


class Unresolved(LookupError):
    """A revision the in-process resolver cannot name; git may still."""


class RefLocked(OSError):
    """A ref's lock file stayed held for the whole wait.

    An `OSError`, so a caller that turns a failed write into its reason
    reads this one the same way.

    Attributes:
        lock: The lock file's path.
        waited: How long the write waited, in seconds.
    """

    def __init__(self, lock: str, waited: float) -> None:
        """Name the lock file and how long the write waited for it."""
        self.lock = lock
        self.waited = waited
        super().__init__(
            f"{lock} stayed locked for {waited:.1f}s: another process is"
            " writing the ref, or one that died left the lock file behind"
        )


def _waiting(write: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """Call *write*, trying again while another process holds its lock.

    Also retries transient `FileNotFoundError` (`ENOENT` on Linux), `EINVAL`
    (`OSError` errno 22 on macOS APFS) when a concurrent `drop_ref` removes an
    empty parent ref directory between Dulwich's directory creation check and
    opening the `.lock` file. On Windows it also retries every
    `PermissionError`: a concurrent reader, or a file or directory another
    thread is deleting, briefly blocks opening or replacing a loose ref file.
    The error's `winerror` cannot narrow that, since `os.open` leaves it empty.

    Raises:
        RefLocked: When the lock is still held after `LOCK_WAIT` seconds.
        OSError: When a missing path or OS error persists past `LOCK_WAIT`, or
            immediately for non-transient OS errors.
    """
    start = time.monotonic()
    while True:
        try:
            return write(*args, **kwargs)
        except FileLocked as held:
            waited = time.monotonic() - start
            if waited >= LOCK_WAIT:
                lock = os.path.normpath(os.fsdecode(held.lockfilename))
                raise RefLocked(lock, waited) from held
            time.sleep(LOCK_PAUSE)
        except OSError as error:
            is_transient_race = (
                isinstance(error, FileNotFoundError)
                or error.errno == errno.EINVAL
                or (_ON_WINDOWS and isinstance(error, PermissionError))
            )
            if not is_transient_race or time.monotonic() - start >= LOCK_WAIT:
                raise
            time.sleep(LOCK_PAUSE)


@contextmanager
def opened(root: Path) -> Generator[Repo]:
    """The repository at *root*, a worktree included, closed after the block.

    Raises:
        NotGitRepository: When *root* is not inside a repository.
    """
    repo = Repo(str(root))
    objects = repo.object_store
    if objects.loose_compression_level == zlib.Z_DEFAULT_COMPRESSION:
        # The repository sets no level, where git itself writes loose objects at
        # the fastest one: a push or a repack compresses them again.
        objects.loose_compression_level = zlib.Z_BEST_SPEED
    try:
        yield repo
    finally:
        repo.close()


def holds(repo: Repo, sha: bytes) -> bool:
    """Whether the object store has the object *sha* names."""
    return ObjectID(sha) in repo.object_store


def holds_commit(repo: Repo, sha: bytes) -> bool:
    """Whether the object store has the commit whose full *sha* is given."""
    if not _FULL_SHA.fullmatch(sha):
        return False
    try:
        return isinstance(repo[ObjectID(sha)], Commit)
    except KeyError:
        return False


def promisor_remote(repo: Repo) -> str:
    """Return the first configured promisor remote name in *repo*, or ``""``."""
    for key, val in sorted(config_matching(repo, r"^remote\..+\.promisor$").items()):
        if val.strip().lower() in _TRUTHY_CONFIG:
            return key.removeprefix("remote.").removesuffix(".promisor")
    return ""


def is_partial_clone(repo: Repo) -> bool:
    """Return whether *repo* is configured with a partial-clone promisor remote."""
    return bool(promisor_remote(repo))


def fault_in(repo: Repo, shas: Sequence[bytes]) -> str:
    """Batch-fetch missing *shas* from a partial clone's promisor remote in one pack.

    Returns a diagnostic string when the promisor fetch exits non-zero and at
    least one requested object remains absent, or ``""`` otherwise.
    """
    missing = [sha for sha in dict.fromkeys(shas) if not holds(repo, sha)]
    remote = promisor_remote(repo) if missing else ""
    if not remote:
        return ""
    # Pass bytes so toolroom takes its binary lane without Windows CRLF translation:
    # `git fetch --stdin` reads lines with `strbuf_getline_lf` and rejects `<oid>\r`.
    payload = b"".join(sha + b"\n" for sha in missing)
    result = tools.git.opts(
        cwd=Path(repo.path), nofail=True, recorded=False, input=payload
    )(
        "-c",
        "fetch.negotiationAlgorithm=noop",
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-auto-gc",
        "--no-write-fetch-head",
        "--no-filter",
        "--stdin",
        remote,
    )
    if result.code != 0 and any(not holds(repo, sha) for sha in missing):
        detail = (result.stderr or result.stdout).strip()
        if detail:
            return f"promisor fetch exited {result.code}: {detail}"
        return f"promisor fetch exited {result.code}"
    return ""


def _raise_missing(oid: ObjectID, why: str, error: KeyError) -> NoReturn:
    """Re-raise *error*, attaching promisor fetch diagnostics when present."""
    if why:
        raise KeyError(f"{bytes(oid).decode('ascii', 'replace')}: {why}") from error
    raise error


def _lookup_object(repo: Repo, oid: ObjectID, why: str) -> ShaFile:
    """Read *oid* after a promisor fault-in, attaching *why* on `KeyError`."""
    try:
        return repo[oid]
    except KeyError as error:
        _raise_missing(oid, why, error)


def _lookup_raw(repo: Repo, oid: ObjectID, why: str) -> bytes:
    """Read raw bytes of *oid* after fault-in, attaching *why* on `KeyError`."""
    try:
        return repo.object_store.get_raw(oid)[1]
    except KeyError as error:
        _raise_missing(oid, why, error)


def _get_object(repo: Repo, sha: bytes) -> ShaFile:
    """Return the object *sha* names, faulting it in when *repo* is a partial clone."""
    oid = ObjectID(sha)
    try:
        return repo[oid]
    except KeyError:
        why = fault_in(repo, (bytes(oid),))
        return _lookup_object(repo, oid, why)


def _get_raw(repo: Repo, sha: ObjectID) -> bytes:
    """Return raw object bytes for *sha*, faulting from a promisor remote if needed."""
    try:
        return repo.object_store.get_raw(sha)[1]
    except KeyError:
        why = fault_in(repo, (bytes(sha),))
        return _lookup_raw(repo, sha, why)


def ref_value(repo: Repo, name: bytes) -> bytes | None:
    """The sha the ref *name* points at, followed to its end; ``None`` when absent."""
    try:
        return repo.refs[Ref(name)]
    except KeyError:
        return None


def head_target(repo: Repo) -> bytes:
    """What ``HEAD`` holds: ``ref: refs/heads/<branch>`` or a sha; empty without."""
    return repo.refs.read_ref(Ref(b"HEAD")) or b""


def point(repo: Repo, ref: bytes, sha: bytes) -> None:
    """Point *ref* at *sha*, whatever it held before.

    Raises:
        RefLocked: When another process holds the ref's lock for the
            whole wait.
    """
    _waiting(repo.refs.__setitem__, Ref(ref), ObjectID(sha))


def commit_of(repo: Repo, sha: bytes) -> Commit:
    """The commit *sha* names, a tag peeled; raises `Unresolved` for anything else."""
    obj = _get_object(repo, sha)
    while isinstance(obj, Tag):
        obj = _get_object(repo, bytes(obj.object[1]))
    if not isinstance(obj, Commit):
        raise Unresolved(sha.decode())
    return obj


def name_of(repo: Repo, rev: str) -> bytes:
    """The object id *rev* names in the common grammar, a tag left unpeeled.

    Raises:
        Unresolved: When *rev* is outside the grammar or names nothing.
    """
    rev = rev.strip()
    if rev.endswith("^{commit}"):
        return resolve(repo, rev[: -len("^{commit}")])
    if "~" in rev:
        head, _, count = rev.rpartition("~")
        steps = int(count) if count.isdigit() else 1 if count == "" else -1
        if steps < 0 or not head:
            raise Unresolved(rev)
        sha = resolve(repo, head)
        for _ in range(steps):
            parents = commit_of(repo, sha).parents
            if not parents:
                raise Unresolved(rev)
            sha = parents[0]
        return sha
    if rev == "HEAD":
        try:
            return repo.head()
        except KeyError as error:
            raise Unresolved(rev) from error
    name = rev.encode()
    candidates = (
        name,
        b"refs/heads/" + name,
        b"refs/tags/" + name,
        b"refs/remotes/" + name,
    )
    for candidate in candidates:
        found = ref_value(repo, candidate)
        if found is not None:
            return found
    if _SHA.match(rev):
        if len(rev) == 40:
            fault_in(repo, (name,))
            if holds(repo, name):
                return name
            raise Unresolved(rev)
        matches = [sha for sha in repo.object_store if sha.startswith(name)]
        if len(matches) == 1:
            return matches[0]
    raise Unresolved(rev)


def resolve(repo: Repo, rev: str) -> bytes:
    """The commit sha *rev* names, in the common grammar, a tag peeled.

    Raises:
        Unresolved: When *rev* is outside the grammar or names no commit.
    """
    return commit_of(repo, name_of(repo, rev)).id


def tree_at(repo: Repo, sha: bytes) -> Tree:
    """The tree of the commit *sha*, or the tree *sha* itself."""
    obj = _get_object(repo, sha)
    if isinstance(obj, Tree):
        return obj
    commit = commit_of(repo, sha)
    tree = _get_object(repo, bytes(commit.tree))
    assert isinstance(tree, Tree)
    return tree


def entry(repo: Repo, tree: Tree, path: str) -> tuple[int, bytes] | None:
    """The mode and sha of *path* under *tree*, or ``None`` when the tree lacks it."""
    try:
        mode, sha = tree.lookup_path(
            lambda oid: _get_object(repo, bytes(oid)), path.encode()
        )
    except KeyError:
        return None
    return mode, sha


def tree_children(repo: Repo, tree: Tree, path: str) -> dict[str, str] | None:
    """Direct child entries ``{name: sha_hex}`` of tree *path*, or ``None``."""
    found = entry(repo, tree, path)
    if found is None:
        return None
    obj = _get_object(repo, found[1])
    if not isinstance(obj, Tree):
        return None
    return {
        child.path.decode("utf-8", "replace"): child.sha.decode()
        for child in obj.items()
    }


def object_named(repo: Repo, spec: str) -> bytes | None:
    """The object id *spec* names: ``<rev>:<path>``, ``<rev>^{tree}``, a revision.

    ``None`` when the revision resolves and the path is absent;
    `Unresolved` when the revision itself cannot be named.
    """
    if spec.endswith("^{tree}"):
        return tree_at(repo, resolve(repo, spec[: -len("^{tree}")])).id
    rev, sep, path = spec.partition(":")
    if sep:
        tree = tree_at(repo, resolve(repo, rev))
        if not path:
            return tree.id
        found = entry(repo, tree, path)
        return None if found is None else found[1]
    return name_of(repo, spec)


def message_of(commit: Commit) -> str:
    """The commit's whole message as text."""
    return bytes(commit.message).decode("utf-8", "replace")


def blob_text(repo: Repo, sha: bytes) -> str:
    """The blob *sha* as text; empty when *sha* names no blob."""
    obj = _get_object(repo, sha)
    if not isinstance(obj, Blob):
        return ""
    return obj.data.decode("utf-8", "replace")


def subject_and_body(message: bytes) -> tuple[str, str]:
    """A commit message as git prints ``%s`` and ``%b``: first paragraph, and rest."""
    text = message.decode("utf-8", "replace").strip("\n")
    first, _, rest = text.partition("\n\n")
    subject = " ".join(line.strip() for line in first.splitlines() if line.strip())
    return subject, rest.strip()


def walk(
    repo: Repo,
    include: list[bytes],
    *,
    exclude: list[bytes] | None = None,
    paths: list[bytes] | None = None,
    limit: int | None = None,
) -> Generator[Commit]:
    """The commits reachable from *include* and not from *exclude*, newest first."""
    walker = repo.get_walker(
        include=[ObjectID(sha) for sha in include],
        exclude=[ObjectID(sha) for sha in exclude or []],
        paths=paths,
        max_entries=limit,
    )
    for item in walker:
        yield item.commit


def changed_paths_between(repo: Repo, old: bytes | None, new: bytes) -> list[str]:
    """The paths that differ between the trees *old* (none for a root) and *new*."""
    old_tree = tree_at(repo, old).id if old is not None else None
    paths: set[str] = set()
    for change in tree_changes(repo.object_store, old_tree, tree_at(repo, new).id):
        for side in (change.old, change.new):
            if side is not None and side.path is not None:
                paths.add(side.path.decode("utf-8", "replace"))
    return sorted(paths)


def config_value(repo: Repo, key: str) -> str:
    """The config value *key* (``section.name`` or ``section.sub.name``) or empty."""
    parts = key.split(".")
    if len(parts) < 2:
        return ""
    section = (
        (parts[0].encode(),)
        if len(parts) == 2
        else (
            parts[0].encode(),
            ".".join(parts[1:-1]).encode(),
        )
    )
    try:
        value = repo.get_config_stack().get(section, parts[-1].encode())
    except KeyError:
        return ""
    return value.decode("utf-8", "replace")


def config_matching(repo: Repo, pattern: str) -> dict[str, str]:
    """Every config key matching *pattern*, spelled ``section.sub.name``, by value.

    The files are read from the least to the most specific, so the
    repository's own value wins over the person's, as git resolves it.
    """
    found: dict[str, str] = {}
    matcher = re.compile(pattern)
    for backend in reversed(repo.get_config_stack().backends):
        for section in backend.sections():
            head = b".".join(section).decode("utf-8", "replace")
            for name, value in backend.items(section):
                key = f"{head}.{name.decode('utf-8', 'replace')}"
                if matcher.search(key):
                    found[key] = value.decode("utf-8", "replace")
    return found


def _worktree_config_value(
    repo: Repo, section: tuple[bytes, ...], key: bytes
) -> str | None:
    """Return *section*/*key* from ``config.worktree``, or ``None`` when absent."""
    path = Path(repo.controldir()) / "config.worktree"
    if not path.is_file():
        return None
    try:
        value = ConfigFile.from_path(path).get(section, key)
    except KeyError:
        return None
    return value.decode("utf-8", "replace")


def is_sparse_checkout(repo: Repo) -> bool:
    """Return whether *repo* has an active sparse checkout."""
    raw = _worktree_config_value(repo, (b"core",), b"sparsecheckout")
    if raw is None:
        raw = config_value(repo, "core.sparsecheckout")
    if raw.strip().lower() not in _TRUTHY_CONFIG:
        return False
    sparse_file = Path(repo.controldir()) / "info" / "sparse-checkout"
    return sparse_file.is_file() and bool(sparse_file.read_bytes().strip())


#: The most answers `remembered` keeps for each kind of question.
_REMEMBERED_MAX = 4096

_TREE_PATHS: dict[tuple[str, bytes], tuple[str, ...]] = {}
_TREE_GLOBS: dict[
    tuple[str, bytes, tuple[str, ...], frozenset[str]], Mapping[str, bytes]
] = {}

_K = TypeVar("_K")


def remembered(held: dict[_K, _T], key: _K, read: Callable[[], _T]) -> _T:
    """*read*'s answer, kept in *held* under *key*, the oldest dropped when full.

    Only for an answer the key fixes: a tree's sha names its content, so
    the same sha in the same repository is never read twice. The
    repository is part of the key, because a partial clone fetches the
    objects it lacks and its caller relies on that.
    """
    found = held.get(key)
    if found is None:
        found = read()
        if len(held) >= _REMEMBERED_MAX:
            held.pop(next(iter(held)), None)
        held[key] = found
    return found


def _tree_paths(repo: Repo, sha: bytes) -> tuple[str, ...]:
    """Every path in the tree *sha*, read from the repository once."""
    return remembered(
        _TREE_PATHS,
        (repo.commondir(), sha),
        lambda: tuple(tree_entries(repo, sha)),
    )


def index_paths(repo: Repo) -> frozenset[str]:
    """Return every tracked or staged file path currently in *repo*'s index.

    Reads ``<controldir>/index`` directly so linked worktrees and sparse-index
    directory entries both resolve without starting git. Returns an empty
    frozenset when no index file exists yet.
    """
    index_file = Path(repo.controldir()) / "index"
    if not index_file.is_file():
        return frozenset()
    paths: set[str] = set()
    with index_file.open("rb") as handle:
        for item in read_index(handle, repo.object_format):
            name = item.name.decode("utf-8", "replace")
            if stat.S_ISDIR(item.mode):
                prefix = f"{name.rstrip('/')}/"
                for rel in _tree_paths(repo, item.sha):
                    paths.add(f"{prefix}{rel}")
            else:
                paths.add(name)
    return frozenset(paths)


def refs_under(repo: Repo, prefix: bytes, *, whole: bool = False) -> dict[str, str]:
    """The refs under *prefix* (``refs/heads/``), loose and packed, by sha.

    With *whole*, the prefix names whole path components, as a
    ``for-each-ref`` pattern does: ``refs/tags/pkg`` lists
    ``refs/tags/pkg/v1`` and not ``refs/tags/pkgx``.
    """
    if whole and not prefix.endswith(b"/"):
        prefix += b"/"
    found: dict[str, str] = {}
    # The directory the prefix names is the only one walked: a clone can
    # hold thousands of refs elsewhere.
    base = prefix[: prefix.rfind(b"/") + 1]
    names = (
        {base + name for name in repo.refs.subkeys(Ref(base))}
        if base.count(b"/") > 1
        else repo.refs.allkeys()
    )
    for name in names:
        if name.startswith(prefix) and name != b"HEAD":
            sha = ref_value(repo, name)
            if sha is not None:
                found[name.decode()] = sha.decode()
    return found


def when_made(repo: Repo, sha: bytes) -> datetime:
    """When the commit or tag *sha* was made, as an aware moment."""
    obj = _get_object(repo, sha)
    if isinstance(obj, Tag):
        stamp, offset = obj.tag_time, obj.tag_timezone
    else:
        commit = commit_of(repo, sha)
        stamp, offset = commit.commit_time, commit.commit_timezone
    return datetime.fromtimestamp(stamp, tz=timezone(timedelta(seconds=offset)))


def is_ancestor(repo: Repo, ancestor: bytes, descendant: bytes) -> bool:
    """Whether *ancestor* reaches *descendant*."""
    return graph.can_fast_forward(repo, ObjectID(ancestor), ObjectID(descendant))


def merge_base(repo: Repo, one: bytes, other: bytes) -> bytes | None:
    """The merge base of the two commits, or ``None`` without one."""
    bases = graph.find_merge_base(repo, [ObjectID(one), ObjectID(other)])
    return bases[0] if bases else None


def tree_files(
    repo: Repo, sha: bytes, wanted: Callable[[str], bool] | None = None
) -> tuple[dict[str, bytes], tuple[str, ...]]:
    """The blobs of the tree *sha* names (a commit's tree, or a tree), and every path.

    Returns the blobs by path, and the path of every blob the tree
    holds, sorted. With *wanted*, a blob whose path it refuses is
    named among the paths and never read: a caller that needs a few
    of many large blobs decompresses those alone.
    """
    files: dict[str, bytes] = {}
    paths: list[str] = []
    wanted_oids: list[tuple[str, ObjectID]] = []
    stack: list[tuple[str, Tree]] = [("", tree_at(repo, sha))]
    while stack:
        prefix, tree = stack.pop()
        for name, mode, child in tree.iteritems():
            path = f"{prefix}{name.decode('utf-8', 'replace')}"
            if stat.S_ISDIR(mode):
                stack.append((path + "/", tree_at(repo, child)))
                continue
            paths.append(path)
            if wanted is not None and not wanted(path):
                continue
            wanted_oids.append((path, child))
    resolved_objs: list[tuple[str, ShaFile]] = []
    missing: list[tuple[str, ObjectID]] = []
    for path, child in wanted_oids:
        try:
            resolved_objs.append((path, repo[child]))
        except KeyError:
            missing.append((path, child))
    if missing:
        why = fault_in(repo, [bytes(child) for _path, child in missing])
        for path, child in missing:
            resolved_objs.append((path, _lookup_object(repo, child, why)))
    for path, obj in resolved_objs:
        if isinstance(obj, Blob):
            files[path] = obj.data
    return files, tuple(sorted(paths))


def tree_entries(repo: Repo, sha: bytes) -> dict[str, bytes]:
    """Map every blob path in the tree *sha* names to its 40-byte hex OID.

    Walks only tree objects; no blob is read or decompressed.
    """
    return {path: oid for path, (_mode, oid) in tree_mode_entries(repo, sha).items()}


def tree_mode_entries(repo: Repo, sha: bytes) -> dict[str, tuple[int, bytes]]:
    """Map every non-directory entry path in tree *sha* to ``(mode, hex_oid)``.

    Walks only tree objects; no blob is read or decompressed, and gitlinks
    (submodules) are skipped so every returned entry is an in-repo object.
    """
    entries: dict[str, tuple[int, bytes]] = {}
    stack: list[tuple[str, Tree]] = [("", tree_at(repo, sha))]
    while stack:
        prefix, tree = stack.pop()
        for name, mode, child in tree.iteritems():
            path = f"{prefix}{name.decode('utf-8', 'replace')}"
            if stat.S_ISDIR(mode):
                stack.append((path + "/", tree_at(repo, child)))
                continue
            if S_ISGITLINK(mode):
                continue
            entries[path] = (mode, bytes(child))
    return entries


def tree_glob_blobs(
    repo: Repo,
    sha: bytes,
    *,
    roots: Sequence[str] = (),
    filenames: Collection[str] = (),
) -> dict[str, bytes]:
    """Read matching blobs from tree *sha* without decompressing skipped entries.

    Walks only the subtrees named in *roots* when non-empty, skipping missing
    or non-directory entries. When *filenames* is non-empty, reads only blobs
    whose basename is in *filenames*. The answer for named files is kept
    for the next call; one for every file is not, since it can hold the
    whole repository.
    """
    if not filenames:
        return _tree_glob_blobs(repo, sha, roots, filenames)
    return dict(
        remembered(
            _TREE_GLOBS,
            (repo.commondir(), sha, tuple(roots), frozenset(filenames)),
            lambda: _tree_glob_blobs(repo, sha, roots, filenames),
        )
    )


def _tree_glob_blobs(
    repo: Repo, sha: bytes, roots: Sequence[str], filenames: Collection[str]
) -> dict[str, bytes]:
    """The blobs `tree_glob_blobs` returns, read from the repository."""
    top_tree = tree_at(repo, sha)
    stack: list[tuple[str, ObjectID]] = []
    if roots:
        for raw_root in roots:
            cleaned = raw_root.strip("/")
            if not cleaned:
                stack.append(("", top_tree.id))
                continue
            found = entry(repo, top_tree, cleaned)
            if found is None or not stat.S_ISDIR(found[0]):
                continue
            stack.append((f"{cleaned}/", ObjectID(found[1])))
    else:
        stack.append(("", top_tree.id))

    wanted = frozenset(name.encode("utf-8") for name in filenames)
    get_raw = repo.object_store.get_raw
    oid_len = repo.object_format.oid_length
    blobs: dict[str, bytes] = {}
    wanted_entries: list[tuple[str, ObjectID]] = []
    while stack:
        prefix, tree_sha = stack.pop()
        raw_tree = _get_raw(repo, tree_sha)
        for name, mode, child in parse_tree(raw_tree, oid_len):
            if stat.S_ISDIR(mode):
                child_prefix = f"{prefix}{name.decode('utf-8', 'replace')}/"
                stack.append((child_prefix, ObjectID(child)))
                continue
            if wanted and name not in wanted:
                continue
            if S_ISGITLINK(mode):
                continue
            wanted_entries.append(
                (f"{prefix}{name.decode('utf-8', 'replace')}", ObjectID(child))
            )
    missing_blobs: list[tuple[str, ObjectID]] = []
    for path, oid in wanted_entries:
        try:
            blobs[path] = get_raw(oid)[1]
        except KeyError:
            missing_blobs.append((path, oid))
    if missing_blobs:
        why = fault_in(repo, [bytes(oid) for _path, oid in missing_blobs])
        for path, oid in missing_blobs:
            blobs[path] = _lookup_raw(repo, oid, why)
    return blobs


def read_blob(repo: Repo, oid: bytes) -> bytes:
    """The raw bytes of the blob *oid* in *repo*."""
    obj = _get_object(repo, oid)
    if not isinstance(obj, Blob):
        raise Unresolved(f"{oid.decode('ascii', 'replace')[:12]} is not a blob")
    return obj.data


def root_commit_from_entries(
    repo: Repo,
    entries: Mapping[str, bytes | tuple[int, bytes]],
    new_files: Mapping[str, bytes],
    message: str,
    *,
    identity: tuple[str, str],
    when: datetime,
) -> bytes:
    """Write a root commit reusing existing blob OIDs in *entries* plus *new_files*.

    Paths in *new_files* write new `Blob` objects (overriding any same path in
    *entries*); paths only in *entries* link their existing ``(mode, oid)`` (or
    ``0o100644`` when given a bare OID) directly into the tree without reading,
    re-hashing, or rewriting those blobs.
    """
    objects: list[Blob | Tree | Commit] = []
    mode_oids: dict[str, tuple[int, ObjectID]] = {}
    for path, raw_entry in entries.items():
        if path in new_files:
            continue
        if isinstance(raw_entry, tuple):
            entry_mode, entry_oid = raw_entry
        else:
            entry_mode, entry_oid = 0o100644, raw_entry
        mode_oids[path] = (entry_mode, ObjectID(entry_oid))
    for path in sorted(new_files):
        blob = Blob.from_string(new_files[path])
        objects.append(blob)
        mode_oids[path] = (0o100644, blob.id)
    trees: dict[str, Tree] = {"": Tree()}
    for path in sorted(mode_oids):
        directory, _, name = path.rpartition("/")
        parts = directory.split("/") if directory else []
        for depth in range(len(parts)):
            child = "/".join(parts[: depth + 1])
            trees.setdefault(child, Tree())
        entry_mode, oid = mode_oids[path]
        trees[directory].add(name.encode(), entry_mode, oid)
    # A parent tree's id depends on its children's: attach each finalized
    # child tree bottom-up so every tree is serialized and hashed only once.
    for directory in sorted(trees, key=lambda d: d.count("/"), reverse=True):
        if directory:
            parent, _, leaf = directory.rpartition("/")
            trees[parent].add(leaf.encode(), 0o040000, trees[directory].id)
        objects.append(trees[directory])
    commit = Commit()
    commit.tree = trees[""].id
    name, email = identity
    commit.author = commit.committer = f"{name} <{email}>".encode()
    commit.author_time = commit.commit_time = int(when.timestamp())
    commit.author_timezone = commit.commit_timezone = 0
    commit.encoding = b"UTF-8"
    commit.message = message.encode()
    objects.append(commit)
    store = repo.object_store
    for obj in objects:
        if obj.id not in store:
            try:
                _waiting(store.add_object, obj)
            except (FileExistsError, PermissionError):
                if obj.id not in store:
                    raise
    return commit.id


def root_commit(
    repo: Repo,
    files: dict[str, bytes],
    message: str,
    *,
    identity: tuple[str, str],
    when: datetime,
) -> bytes:
    """Write a root commit holding *files* and return its sha; nothing else moves.

    Every object is written loose, as git writes a small commit: a
    pack written per commit would be walked against the pack list
    on its way in (dulwich 1.2.17, ``_complete_pack``), and a pack
    that git's own background ``gc --auto`` removed between the
    listing and the walk raises there, where the loose path lists
    nothing. Git packs the loose objects at its own pace, after the
    refs that reach them are in place.
    """
    return root_commit_from_entries(
        repo, {}, files, message, identity=identity, when=when
    )


def set_ref(repo: Repo, ref: bytes, new: bytes, old: bytes | None) -> bool:
    """Point *ref* at *new* when it is at *old* (``None``: absent); whether it moved.

    The comparison is made under the ref's lock, so of two writers that
    read the same *old*, one moves the ref and the other gets ``False``.

    Raises:
        RefLocked: When another process holds the ref's lock for the
            whole wait.
    """
    if old is None:
        # dulwich's set_if_equals reads an old value of None as "set
        # whatever the ref holds", which would let a second writer
        # overwrite a ref the first one created; add_if_new compares.
        return _waiting(repo.refs.add_if_new, Ref(ref), ObjectID(new))
    return _waiting(repo.refs.set_if_equals, Ref(ref), ObjectID(old), ObjectID(new))


def drop_ref(repo: Repo, ref: bytes) -> bool:
    """Delete *ref*; whether it was there.

    Raises:
        RefLocked: When another process holds the ref's lock, or the
            packed refs' lock, for the whole wait.
    """
    if ref_value(repo, ref) is None:
        return False
    return _waiting(repo.refs.remove_if_equals, Ref(ref), None)


__all__ = [
    "LOCK_PAUSE",
    "LOCK_WAIT",
    "NotGitRepository",
    "RefLocked",
    "Unresolved",
    "blob_text",
    "changed_paths_between",
    "commit_of",
    "config_matching",
    "config_value",
    "drop_ref",
    "entry",
    "fault_in",
    "head_target",
    "holds",
    "index_paths",
    "is_ancestor",
    "is_partial_clone",
    "is_sparse_checkout",
    "merge_base",
    "message_of",
    "name_of",
    "object_named",
    "opened",
    "point",
    "ref_value",
    "refs_under",
    "resolve",
    "root_commit",
    "set_ref",
    "subject_and_body",
    "tree_at",
    "tree_entries",
    "tree_files",
    "tree_glob_blobs",
    "tree_mode_entries",
    "walk",
    "when_made",
]
