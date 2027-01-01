"""Local git operations for one repository, as functions of its root.

Every function takes the repository's working directory first and
returns strings or raises [livery.git.GitError][]. Nothing that can
change is held between calls: a fact is read when it is asked for, and
a function that moves the repository, a fetch, a push, a commit, a
switch, says so in its name.

A reader of refs, objects, history or config opens the repository's
own files in-process and starts no git; a mover, and a reader of the
index, the working tree or the remote, runs git through the tool
store's pinned handle and carries git's own words in its error.
[livery.git.call][] is the one door every such call takes and returns
the result whatever the exit code; [livery.git.run][] raises on a
non-zero exit.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit

import livery.tools as tools
from livery.git import _environment, _objects

if TYPE_CHECKING:
    from dulwich.objects import Commit
    from dulwich.repo import Repo


_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


class GitError(RuntimeError):
    """A git command failed; the message carries git's words verbatim."""


_DRY_RUN: ContextVar[bool] = ContextVar("livery_git_dry_run", default=False)

#: Leading git global flags that consume the following argument token.
_GIT_VALUE_GLOBALS = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--config-env",
        "--super-prefix",
        "--exec-path",
    }
)

#: Git subcommands that never mutate the repository, working tree, index, or remotes.
_READ_ONLY_GIT_COMMANDS = frozenset(
    {
        "blame",
        "cat-file",
        "check-attr",
        "check-ignore",
        "check-ref-format",
        "describe",
        "diff",
        "diff-files",
        "diff-index",
        "diff-tree",
        "for-each-ref",
        "grep",
        "help",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "name-rev",
        "rev-list",
        "rev-parse",
        "shortlog",
        "show",
        "show-ref",
        "status",
        "var",
        "version",
    }
)

_BRANCH_WRITE_FLAGS = frozenset(
    {
        "-d",
        "-D",
        "-m",
        "-M",
        "-c",
        "-C",
        "-f",
        "--delete",
        "--move",
        "--copy",
        "--force",
        "--set-upstream-to",
        "--unset-upstream",
        "--edit-description",
    }
)

_BRANCH_READ_FLAGS = frozenset(
    {
        "-l",
        "--list",
        "--show-current",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
    }
)

_BRANCH_DISPLAY_FLAGS = frozenset(
    {"-v", "-vv", "--verbose", "-a", "--all", "-r", "--remotes"}
)

_CONFIG_READ_FLAGS = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
)

_CONFIG_WRITE_FLAGS = frozenset(
    {
        "--unset",
        "--unset-all",
        "--add",
        "--replace-all",
        "--rename-section",
        "--remove-section",
        "--edit",
        "-e",
    }
)


def is_dry_run() -> bool:
    """Whether the dry-run write fence is currently armed in this context."""
    return _DRY_RUN.get()


@contextmanager
def dry_run_guard(active: bool = True) -> Generator[None]:
    """Arm or disarm the dry-run write fence for the enclosed block."""
    token = _DRY_RUN.set(active)
    try:
        yield
    finally:
        _DRY_RUN.reset(token)


def _is_read_only_git_command(args: Sequence[str]) -> bool:
    """Whether git *args* invoke an allowlisted read-only subcommand."""
    idx = 0
    total = len(args)
    while idx < total:
        tok = args[idx]
        if tok in ("--version", "-v", "--help", "-h"):
            return True
        if tok in _GIT_VALUE_GLOBALS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        break
    if idx >= total:
        return False
    cmd = args[idx]
    rest = args[idx + 1 :]
    if cmd in _READ_ONLY_GIT_COMMANDS:
        return True
    if cmd == "worktree":
        return bool(rest) and rest[0] == "list"
    if cmd == "sparse-checkout":
        return bool(rest) and rest[0] == "list"
    if cmd == "remote":
        return not rest or rest[0] in ("get-url", "show", "-v", "--verbose")
    if cmd == "branch":
        if not rest:
            return True
        if any(
            tok in _BRANCH_WRITE_FLAGS
            or tok.startswith(("--set-upstream-to=", "--delete="))
            for tok in rest
        ):
            return False
        if any(
            tok in _BRANCH_READ_FLAGS
            or tok.startswith(
                ("--contains=", "--no-contains=", "--merged=", "--no-merged=")
            )
            for tok in rest
        ):
            return True
        return all(
            tok in _BRANCH_DISPLAY_FLAGS or tok.startswith(("--format=", "--sort="))
            for tok in rest
        )
    if cmd == "tag":
        return not rest or rest[0] in ("-l", "--list", "-v", "--verify")
    if cmd == "config":
        return any(tok in _CONFIG_READ_FLAGS for tok in rest) and not any(
            tok in _CONFIG_WRITE_FLAGS for tok in rest
        )
    if cmd == "symbolic-ref":
        if any(tok in ("-d", "--delete") for tok in rest):
            return False
        positionals = [tok for tok in rest if not tok.startswith("-")]
        return len(positionals) <= 1
    if cmd == "hash-object":
        return not any(tok in ("-w", "--write") for tok in rest)
    if cmd == "clean":
        return any(
            tok == "--dry-run"
            or (tok.startswith("-") and not tok.startswith("--") and "n" in tok[1:])
            for tok in rest
        )
    if cmd == "submodule":
        return bool(rest) and rest[0] == "status"
    if cmd == "lfs":
        return bool(rest) and rest[0] in ("ls-files", "env", "version")
    return False


@contextmanager
def _opened(root: Path) -> Generator[Repo]:
    """The repository at *root* for the block; a `GitError` names what is not there.

    No repository at *root*, and an object a reader in the block asks
    for that the repository lacks, both raise `GitError`, as the git
    process they replace exited non-zero.
    """
    try:
        with _objects.opened(root) as repo:
            yield repo
    except _objects.NotGitRepository as error:
        raise GitError(f"{root} is not a git repository") from error
    except KeyError as error:
        missing = error.args[0] if error.args else error
        name = missing.decode() if isinstance(missing, bytes) else str(missing)
        raise GitError(f"{name} is not in the repository at {root}") from error


def _resolved(repo: Repo, rev: str, root: Path) -> bytes:
    """*rev* as a commit sha: in-process in the common grammar, else through git."""
    try:
        return _objects.resolve(repo, rev)
    except _objects.Unresolved:
        return _parsed(root, f"{rev}^{{commit}}")


def _named(repo: Repo, rev: str, root: Path) -> bytes:
    """The object *rev* names, a tree or tag included: in-process, else through git."""
    try:
        return _objects.name_of(repo, rev)
    except _objects.Unresolved:
        return _parsed(root, rev)


def _parsed(root: Path, rev: str) -> bytes:
    """The sha ``rev-parse --verify`` gives *rev*; a `GitError` for any other answer."""
    sha = run(root, "rev-parse", "--verify", rev).strip()
    if not _FULL_SHA.match(sha):
        raise GitError(f"git rev-parse --verify {rev} named no object: {sha!r}")
    return sha.encode()


def auth_env(
    url: str,
    token: str,
    *,
    username: str = "oauth2",
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a git subprocess env with origin-scoped HTTP Basic auth for *url*.

    Appends ``http.<scheme>://<host>[:port].extraHeader`` via Git's
    ``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_N`` / ``GIT_CONFIG_VALUE_N``
    variables so existing ``GIT_CONFIG_*`` entries are preserved and no token
    ever appears in git command-line arguments or ``.git/config``. Non-HTTP(S)
    URLs or empty *token* values return a plain copy of *base_env* unchanged.
    """
    env = dict(os.environ if base_env is None else base_env)
    if not token:
        return env
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return env
    host_label = f"[{host}]" if ":" in host else host
    port = parts.port
    default_port = 80 if scheme == "http" else 443
    origin = (
        f"{scheme}://{host_label}:{port}"
        if port is not None and port != default_port
        else f"{scheme}://{host_label}"
    )
    pair = f"{username}:{token}".encode()
    encoded = base64.b64encode(pair).decode("ascii")
    extra = _environment.config_environment(
        env,
        [(f"http.{origin}.extraHeader", f"AUTHORIZATION: Basic {encoded}")],
    )
    env.update(extra)
    return env


def call(
    root: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    input: str | bytes | None = None,
) -> tools.Result:
    """Run git with *args* in *root* and return the result whatever the exit code.

    The one door every git call takes. A caller that treats a non-zero
    exit as an answer reads the code; one that treats it as a failure
    calls [livery.git.run][] instead. Each argument reaches the tool
    handle as the object it is, so a [livery.footman.Secret][] stays
    marked, and every command line footman shows, a profile trace
    included, carries ``***`` in its place. When *env* is given it
    replaces the process environment for the call. When *input* is given
    it is fed to git's standard input.
    """
    if is_dry_run() and not _is_read_only_git_command(args):
        raise GitError(f"git write refused under --dry-run: git {_spelled(args)}")
    return tools.git.opts(
        cwd=root,
        nofail=True,
        recorded=False,
        env=dict(env) if env is not None else None,
        input=input,
    )(*args)


def run(root: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    """Run git with *args* in *root* and return its standard output.

    When *env* is given it replaces the process environment for the
    call, as in [livery.git.call][].

    Raises:
        GitError: On a non-zero exit, with git's words. The message
            names the call with ``***`` for an argument that redacts
            itself.
    """
    result = call(root, *args, env=env)
    if result.code != 0:
        raise GitError(
            f"git {_spelled(args)} exited {result.code}:"
            f"\n{result.stdout}{result.stderr}"
        )
    return result.stdout


def _spelled(args: Sequence[str]) -> str:
    """*args* as an error message names them, ``***`` for one that redacts itself.

    A value that redacts itself carries ``reveal``, as
    [livery.footman.Secret][] does; the method is the test, so this
    package imports no footman. A plain join would write the value
    into the message.
    """
    return " ".join("***" if hasattr(arg, "reveal") else arg for arg in args)


def main_checkout(root: Path) -> Path:
    """The repository's main checkout, the same from any of its worktrees.

    Every worktree shares the main checkout's ``.git`` directory,
    which git reports as the common directory; its parent is the
    main checkout.
    """
    with _opened(root) as repo:
        common = os.path.normpath(os.path.abspath(repo.commondir()))
    return Path(common).parent


def unmerged_paths(root: Path) -> list[str]:
    """The paths a stopped merge or rebase left conflicted, as git names them."""
    out = run(root, "diff", "--name-only", "--diff-filter=U")
    return [line for line in out.splitlines() if line]


def staged_text(root: Path, path: str, stage: int) -> str:
    """*path*'s text at index *stage* of a conflict; empty when that side has none.

    Stage 1 is the common ancestor, 2 the side being merged into
    (the base, in a rebase), 3 the side merged in (the commit
    replayed, in a rebase).
    """
    result = call(root, "show", f":{stage}:{path}")
    return result.stdout if result.code == 0 else ""


def object_texts(root: Path, names: Sequence[str]) -> dict[str, str | None]:
    """The text of each object in *names*, all read by one git process.

    A name is anything git resolves to a file's content: a blob's sha,
    ``<commit>:<path>``, or ``:<stage>:<path>`` for the index. A name
    that resolves to nothing, or to something other than a file, maps
    to ``None``. Bytes that are not UTF-8 read as replacement
    characters, and every line ending reads as a line feed, as in the
    output of [livery.git.run][].

    Raises:
        GitError: When git cannot read the repository.
    """
    found: dict[str, str | None] = dict.fromkeys(names)
    # git reads one name a line, so a name with a line break in it is asked alone.
    listed = [name for name in found if "\n" not in name]
    for name in found.keys() - set(listed):
        alone = call(root, "cat-file", "blob", name)
        found[name] = alone.stdout if alone.code == 0 else None
    if not listed:
        return found
    # Bytes in, so the sizes git prints count what the capture holds.
    asked = "".join(f"{name}\n" for name in listed).encode("utf-8", "surrogateescape")
    result = call(root, "cat-file", "--batch", input=asked)
    if result.code != 0:
        raise GitError(f"git cat-file --batch exited {result.code}:\n{result.stderr}")
    answer = result.stdout.encode("utf-8", "surrogateescape")
    at = 0
    for name in listed:
        end = answer.index(b"\n", at)
        header = answer[at:end]
        at = end + 1
        if header.endswith((b" missing", b" ambiguous")):
            continue
        _sha, kind, size = header.split(b" ")
        if kind == b"blob":
            text = answer[at : at + int(size)].decode("utf-8", "replace")
            found[name] = text.replace("\r\n", "\n").replace("\r", "\n")
        at += int(size) + 1
    return found


def staged_texts(
    root: Path, paths: Sequence[str]
) -> dict[str, tuple[str | None, str | None, str | None]]:
    """Each conflicted path's text at index stages 1, 2 and 3, read by one git process.

    The stages are the ones [livery.git.staged_text][] names. ``None``
    stands for a side that has no such file, which an empty file is not.
    """
    texts = object_texts(
        root, [f":{stage}:{path}" for path in paths for stage in (1, 2, 3)]
    )
    return {
        path: (texts[f":1:{path}"], texts[f":2:{path}"], texts[f":3:{path}"])
        for path in paths
    }


def add(root: Path, *paths: str) -> None:
    """Stage *paths* as they stand in the working tree, removals included.

    Nothing is staged, and git is not started, when none is given.
    """
    if paths:
        run(root, "add", "--all", "--", *paths)


def current_branch(root: Path) -> str:
    """The checked-out branch name; empty when detached."""
    with _opened(root) as repo:
        return _branch_of(repo)


def _branch_of(repo: Repo) -> str:
    target = _objects.head_target(repo)
    if target.startswith(b"ref: refs/heads/"):
        return target.removeprefix(b"ref: refs/heads/").decode()
    return ""


def position(root: Path) -> tuple[str, str]:
    """The checked-out branch name, empty when detached, and HEAD's commit.

    Both read in-process from the checkout's own files, so a flow that
    asks where it stands pays no process for either.

    Raises:
        GitError: When HEAD names no commit yet.
    """
    with _opened(root) as repo:
        return _branch_of(repo), _head_of(repo)


def _head_of(repo: Repo) -> str:
    try:
        return repo.head().decode()
    except KeyError as error:
        raise GitError("HEAD names no commit") from error


def object_id(root: Path, spec: str) -> str:
    """The object id *spec* names (``HEAD:packages/forge`` is a tree id).

    Raises:
        GitError: When *spec* names nothing.
    """
    with _opened(root) as repo:
        try:
            found = _objects.object_named(repo, spec)
        except (_objects.Unresolved, KeyError):
            found = None
    if found is None:
        raise GitError(f"{spec} names nothing in {root}")
    return found.decode()


def object_ids(root: Path, ref: str, paths: Sequence[str]) -> dict[str, str]:
    """The object ids *ref* holds at *paths*, read in-process.

    Args:
        root: The repository's working directory.
        ref: The commit or tree to read, ``HEAD`` for the tip.
        paths: Repository-relative paths, files or directories.

    Returns:
        Each path the tree holds, mapped to its object id: a tree
        id for a directory, a blob id for a file. A path the tree
        lacks is absent, so a caller that tolerates one reads the
        mapping and a caller that does not raises on its own
        behalf.
    """
    if not paths:
        return {}
    with _opened(root) as repo:
        tree = _objects.tree_at(repo, _named(repo, ref, root))
        found: dict[str, str] = {}
        for path in paths:
            item = _objects.entry(repo, tree, path)
            if item is not None:
                found[path] = item[1].decode()
    return found


def tree_entries(
    root: Path, ref: str, paths: Sequence[str]
) -> dict[str, dict[str, str]]:
    """Direct child entries ``{name: object_id}`` for each directory in *paths*.

    Args:
        root: The repository's working directory.
        ref: The commit or tree to read, ``HEAD`` for the tip.
        paths: Repository-relative directory paths.

    Returns:
        Each path in *paths* that names a tree at *ref*, mapped to its
        direct child entry names and hex object ids. Missing or non-tree
        paths are omitted.
    """
    if not paths:
        return {}
    with _opened(root) as repo:
        tree = _objects.tree_at(repo, _named(repo, ref, root))
        found: dict[str, dict[str, str]] = {}
        for path in paths:
            children = _objects.tree_children(repo, tree, path)
            if children is not None:
                found[path] = children
    return found


def working_tree_id(root: Path) -> str:
    """The tree id of the working tree as it stands.

    Tracked changes and untracked files count and ignored files do
    not, the view ``status`` gives, written through a scratch copy
    of the index so the real index is never touched. A clean
    checkout answers HEAD's tree, so a commit that takes everything
    has the id a check on the dirty tree recorded.
    """
    # A hook's environment can name another index than the checkout's own.
    named = os.environ.get("GIT_INDEX_FILE", "")
    real = root / named if named else git_dirs(root).own / "index"
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / "index"
        if real.is_file():
            # copy2, so the copy keeps the index's own timestamps.
            # git trusts a cached stat only when the entry is older
            # than the index file; an entry as new as the index is
            # racily clean and its content is read again. A copy
            # stamped with the time of the copy looks newer than
            # every entry, which switches that rule off, and a
            # rewrite of the same size in the same second as the
            # cached stat then reads as no change at all (git
            # compares whole seconds where it is built without
            # nanosecond stat, as it is on macOS).
            shutil.copy2(real, copy)
        env = {**os.environ, "GIT_INDEX_FILE": str(copy)}
        git = tools.git.opts(cwd=root, env=env, nofail=True, recorded=False)
        for args in (("add", "-A"), ("write-tree",)):
            result = git(*args)
            if result.code != 0:
                raise GitError(
                    f"git {' '.join(args)} exited {result.code}:"
                    f"\n{result.stdout}{result.stderr}"
                )
        return result.stdout.strip()


def tree_diff(root: Path, old: str, new: str) -> list[str]:
    """The paths differing between the trees *old* and *new*.

    A rename is both sides.
    """
    with _opened(root) as repo:
        return _objects.changed_paths_between(repo, old.encode(), new.encode())


def first_parent_trees(root: Path, count: int) -> list[str]:
    """HEAD's tree id and its first-parent ancestors', newest first.

    *count* commits deep at most.
    """
    trees: list[str] = []
    with _opened(root) as repo:
        sha: bytes | None = _resolved(repo, "HEAD", root)
        while sha is not None and len(trees) < count:
            commit = _objects.commit_of(repo, sha)
            trees.append(commit.tree.decode())
            sha = commit.parents[0] if commit.parents else None
    return trees


def head_sha(root: Path) -> str:
    """The commit HEAD points at.

    Raises:
        GitError: When HEAD names no commit yet.
    """
    with _opened(root) as repo:
        return _head_of(repo)


def has_commits(root: Path) -> bool:
    """Whether HEAD names a commit; false with no commit or no repository."""
    try:
        with _objects.opened(root) as repo:
            repo.head()
    except (_objects.NotGitRepository, KeyError):
        return False
    return True


def head_subject(root: Path) -> str:
    """HEAD's commit subject."""
    return head_message(root)[0]


def head_body(root: Path) -> str:
    """HEAD's commit body, without the subject."""
    return head_message(root)[1]


def head_message(root: Path) -> tuple[str, str]:
    """HEAD's commit subject and its body, read in-process."""
    with _opened(root) as repo:
        commit = _objects.commit_of(repo, _resolved(repo, "HEAD", root))
        return _objects.subject_and_body(commit.message)


def fetch(
    root: Path,
    *refs: str,
    prune: bool = False,
    force: bool = False,
    remote: str = "origin",
) -> None:
    """Freshen ``<remote>/*``, or the *refs* named, from *remote*.

    *prune* drops the remote-tracking refs *remote* no longer has, so a
    branch the forge deleted does not linger; *force* takes a ref that
    moved to an unrelated commit, a receipt tag recut by a later wave.
    """
    flags = [flag for flag, on in (("--prune", prune), ("--force", force)) if on]
    run(root, "fetch", "--quiet", *flags, remote, *refs)


def fetch_tag(root: Path, tag: str) -> None:
    """Take *tag* from origin as it is there, replacing the one held here."""
    run(root, "fetch", "--quiet", "--force", "origin", "tag", tag)


def switch_new(root: Path, name: str, start: str = "") -> None:
    """Create or reset the branch *name* at *start* (HEAD when empty); switch to it."""
    run(root, "switch", "-C", name, *([start] if start else []))


def reset_hard(root: Path, ref: str) -> None:
    """Move the branch, the index and the working tree to *ref*; every change goes."""
    run(root, "reset", "--hard", ref)


def clean(root: Path, *, keep: Sequence[str] = (), dry_run: bool = False) -> list[str]:
    """Remove every untracked and ignored file but the patterns in *keep*; the paths.

    Under *dry_run* nothing goes and the paths are what would.
    """
    kept = [flag for name in keep for flag in ("-e", name)]
    out = run(root, "clean", "-ndx" if dry_run else "-fdx", *kept)
    return [
        line.removeprefix("Would remove ").removeprefix("Removing ").strip()
        for line in out.splitlines()
        if line.strip()
    ]


def oneline(root: Path, span: str) -> list[str]:
    """The commits in *span* (``a..b``), one line each, newest first."""
    with _opened(root) as repo:
        return [
            f"{commit.id.decode()[:7]} {_objects.subject_and_body(commit.message)[0]}"
            for commit in _walk_span(repo, span, root)
        ]


def _walk_span(
    repo: Repo, span: str, root: Path, paths: Sequence[str] = ()
) -> list[Commit]:
    """The commits of *span*, ``a..b`` or a single revision, newest first."""
    left, sep, right = span.partition("..")
    include = _resolved(repo, right if sep else left, root)
    exclude = [_resolved(repo, left, root)] if sep else []
    # "." and "" name the whole tree to git, and dulwich takes them as
    # literal paths that match nothing: no filter is the same answer.
    wanted = [path.encode() for path in paths if path not in (".", "")]
    return list(_objects.walk(repo, [include], exclude=exclude, paths=wanted or None))


def unpushed(root: Path) -> list[str]:
    """The commits on any local branch that origin holds on no branch, one line each."""
    with _opened(root) as repo:
        heads = [
            sha.encode() for sha in _objects.refs_under(repo, b"refs/heads/").values()
        ]
        remote = [
            sha.encode()
            for sha in _objects.refs_under(repo, b"refs/remotes/origin/").values()
        ]
        if not heads:
            return []
        return [
            f"{commit.id.decode()[:7]} {_objects.subject_and_body(commit.message)[0]}"
            for commit in _objects.walk(repo, heads, exclude=remote)
        ]


def ls_remote(
    root: Path, *refs: str, tags: bool = False, remote: str = "origin"
) -> dict[str, str]:
    """The refs *remote* holds among *refs* (every one when none is named), by sha.

    *tags* lists the tags alone, the peeled entries left out; *remote*
    is a name or a URL, and asking a URL needs no remote configured.
    """
    out = run(root, "ls-remote", *(["--tags"] if tags else []), remote, *refs)
    found: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        if name.strip() and not name.endswith("^{}"):
            found[name.strip()] = sha.strip()
    return found


def push_refspec(root: Path, refspec: str, *, remote: str = "origin") -> None:
    """Push *refspec* to *remote* as given: a tag, or ``:refs/tags/x`` to delete one."""
    run(root, "push", "--quiet", remote, refspec)


def worktree_add(root: Path, path: Path, ref: str, *, detach: bool = False) -> None:
    """Check *ref* out as a linked worktree at *path*, detached under *detach*."""
    run(root, "worktree", "add", *(["--detach"] if detach else []), str(path), ref)


def worktree_remove(root: Path, path: Path) -> None:
    """Remove the linked worktree at *path*, its changes with it."""
    run(root, "worktree", "remove", "--force", str(path))


def restore(root: Path, *paths: str) -> str:
    """Put *paths* back as HEAD has them; empty, or git's words when it could not.

    A path HEAD lacks refuses the whole pathspec, so a caller restoring
    several files it is unsure of restores them one by one.
    """
    result = call(root, "checkout", "HEAD", "--", *paths)
    return "" if result.code == 0 else (result.stderr or result.stdout).strip()


def tracks(root: Path, spec: str) -> bool:
    """Whether the repository holds the object *spec* names: ``HEAD:uv.lock``, a sha."""
    with _opened(root) as repo:
        try:
            if len(spec) == 40 and all(c in "0123456789abcdef" for c in spec):
                sha = spec.encode()
                _objects.fault_in(repo, (sha,))
                return _objects.holds(repo, sha)
            return _objects.object_named(repo, spec) is not None
        except (_objects.Unresolved, KeyError):
            return False


def unstage(root: Path, path: str) -> None:
    """Take *path* out of the index and leave the file; an untracked path is fine."""
    run(root, "rm", "--cached", "--quiet", "--ignore-unmatch", "--", path)


def ls_files(
    root: Path, *paths: str, others: bool = False, cached: bool = True
) -> list[str]:
    """The paths git lists under *paths* (the whole tree when none), sorted.

    *cached* lists what the index holds, *others* the untracked files
    the ignore rules do not cover; both together are what a check
    reads. Names come back as written, through ``-z``.

    Raises:
        GitError: When git cannot list, with its words.
    """
    flags = [flag for flag, on in (("--cached", cached), ("--others", others)) if on]
    if others:
        flags.append("--exclude-standard")
    out = run(root, "ls-files", "-z", *flags, "--", *paths)
    return sorted({name for name in out.split("\0") if name})


def remote_url(root: Path, name: str = "origin") -> str:
    """The URL of the remote *name*.

    Raises:
        GitError: When *root* has no such remote.
    """
    with _opened(root) as repo:
        url = _objects.config_value(repo, f"remote.{name}.url")
    if not url:
        raise GitError(f"{root} has no remote {name}")
    return url


def set_remote_url(root: Path, name: str, url: str) -> None:
    """Point the remote *name* at *url*."""
    run(root, "remote", "set-url", name, url)


def add_remote(root: Path, name: str, url: str) -> None:
    """Add the remote *name* at *url*."""
    run(root, "remote", "add", name, url)


def remotes(root: Path) -> tuple[str, ...]:
    """The names of the repository's remotes."""
    with _opened(root) as repo:
        found = _objects.config_matching(repo, r"^remote\.[^.]+\.url$")
    return tuple(sorted(key.split(".", 1)[1].rsplit(".", 1)[0] for key in found))


def tag_dates(root: Path, prefix: str) -> list[tuple[str, str]]:
    """Every tag under *prefix* with the date it was made, ``YYYY-MM-DD``."""
    with _opened(root) as repo:
        refs = _objects.refs_under(repo, prefix.encode(), whole=True)
        return [
            (
                name.removeprefix("refs/tags/"),
                _objects.when_made(repo, sha.encode()).date().isoformat(),
            )
            for name, sha in sorted(refs.items())
        ]


def fetch_tags(root: Path) -> None:
    """Freshen ``origin/*`` and take every tag origin holds.

    A tag cut on the remote at a commit this clone already has is
    fetched here too, which a plain fetch's tag following does not
    promise.
    """
    run(root, "fetch", "--tags", "origin")


def has_remote(root: Path, name: str = "origin") -> bool:
    """Whether this clone has a remote called *name*.

    Raises:
        GitError: When *root* is not in a repository.
    """
    with _opened(root) as repo:
        return bool(_objects.config_value(repo, f"remote.{name}.url"))


def holds_commit(root: Path, sha: str) -> bool:
    """Whether this clone holds the commit whose full *sha* is given.

    Read without a git process. Anything but the full sha of a commit,
    a tag's or a tree's included, is False. A partial clone fetches
    nothing for the answer.

    Raises:
        GitError: When *root* is not in a repository.
    """
    with _opened(root) as repo:
        return _objects.holds_commit(repo, sha.encode())


def is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    """Whether *ancestor* reaches *descendant* in this clone.

    A commit this clone does not know cannot be an ancestor, so
    an unknown *ancestor* answers False rather than raising.
    """
    with _opened(root) as repo:
        try:
            first = _resolved(repo, ancestor, root)
            second = _resolved(repo, descendant, root)
        except GitError:
            return False
        return _objects.is_ancestor(repo, first, second)


def push(
    root: Path, branch: str, *, remote: str = "origin", force: bool = False
) -> None:
    """Push *branch* to *remote*, setting upstream; *force* replaces what is there.

    A bare force, for a repository seconds old whose history this
    checkout authored; a branch others may have moved takes
    [livery.git.push_force][] and its lease.
    """
    run(root, "push", "--quiet", *(["--force"] if force else []), "-u", remote, branch)


def push_force(root: Path, branch: str) -> None:
    """Force-push *branch*, leased on the last-seen remote state.

    ``--force-with-lease``, never a bare force: the push is
    refused when origin moved past what this clone last fetched,
    so a colleague's commits pushed since then cannot be
    clobbered blind.
    """
    run(root, "push", "--force-with-lease", "-u", "origin", branch)


def subjects_ahead(root: Path, base: str, *, remote: str = "origin") -> list[str]:
    """The subjects of the commits HEAD carries beyond ``<remote>/<base>``."""
    with _opened(root) as repo:
        return [
            _objects.subject_and_body(commit.message)[0]
            for commit in _walk_span(repo, f"{remote}/{base}..HEAD", root)
        ]


def behind_base(
    root: Path, base: str, head: str = "HEAD", *, remote: str = "origin"
) -> int:
    """How many commits ``<remote>/<base>`` is ahead of *head*."""
    with _opened(root) as repo:
        return len(_walk_span(repo, f"{head}..{remote}/{base}", root))


def conflicts_with_base(
    root: Path, base: str, head: str = "HEAD", *, remote: str = "origin"
) -> bool:
    """Whether merging ``<remote>/<base>`` into *head* would conflict.

    Probed with ``git merge-tree`` so nothing in the working tree
    moves; exit 1 with conflicts is the answer, any other failure
    raises.
    """
    result = call(
        root, "merge-tree", "--write-tree", "--name-only", head, f"{remote}/{base}"
    )
    if result.code in (0, 1):
        return result.code == 1
    raise GitError(
        f"git merge-tree exited {result.code}:\n{result.stdout}{result.stderr}"
    )


def integrate(root: Path, base: str, *, remote: str = "origin") -> None:
    """Merge ``<remote>/<base>`` into the current branch, after a fetch.

    A conflict raises [livery.git.GitError][] with git's words and
    leaves the merging state in place for a person to resolve;
    re-running the caller after the resolution is the recovery.
    """
    fetch(root, remote=remote)
    run(root, "merge", "--no-edit", f"{remote}/{base}")


def changed_between(
    root: Path, old: str, new: str, patterns: tuple[str, ...]
) -> list[str]:
    """The paths matching *patterns* that differ between *old* and *new*.

    Repo-relative, as git prints them; empty when nothing matching
    changed. A pattern is a path or a glob as git reads one.
    """
    import fnmatch

    with _opened(root) as repo:
        changed = _objects.changed_paths_between(
            repo, _resolved(repo, old, root), _resolved(repo, new, root)
        )
    return [
        path
        for path in changed
        if any(
            fnmatch.fnmatch(path, pattern)
            or path.startswith(pattern.rstrip("/") + "/")
            or path == pattern
            for pattern in patterns
        )
    ]


_PATHS_BETWEEN: dict[tuple[str, str], tuple[str, ...]] = {}


def paths_between(
    root: Path, old: str, new: str, *, since_fork: bool = False
) -> tuple[str, ...]:
    """The paths that differ between *old* and *new*, both names of a moved file.

    Under *since_fork* the comparison starts at the commit the two share
    (``old...new``), which leaves out what *old* gained since. Git
    answers, because it finds that commit in a long history faster than
    an in-process walk. Two full shas always differ in the same paths,
    so that answer is kept for the process; one for a name that can move
    is not.

    Raises:
        GitError: When this clone lacks a commit, or the two share none.
    """
    spec = f"{old}...{new}" if since_fork else f"{old}..{new}"

    def read() -> tuple[str, ...]:
        listed = run(root, "diff", "--name-only", "--no-renames", "-z", spec)
        return tuple(path for path in listed.split("\0") if path)

    if not (_FULL_SHA.match(old) and _FULL_SHA.match(new)):
        return read()
    return _objects.remembered(_PATHS_BETWEEN, (str(root), spec), read)


def is_clean(root: Path) -> bool:
    """Whether the working tree has no changes, staged or not."""
    return not run(root, "status", "--porcelain").strip()


def dirty_paths(root: Path) -> list[str]:
    """The paths the working tree changed, staged or not, in status order."""
    lines = run(root, "status", "--porcelain").splitlines()
    return [line[3:].strip() for line in lines if line.strip()]


def commits_since(root: Path, ref: str) -> int:
    """How many commits HEAD carries beyond *ref*."""
    with _opened(root) as repo:
        return len(_walk_span(repo, f"{ref}..HEAD", root))


def detach(root: Path, ref: str) -> None:
    """Check *ref* out as a detached HEAD."""
    run(root, "switch", "--detach", ref)


def delete_branch(root: Path, name: str) -> None:
    """Delete the local branch *name*, merged or not."""
    run(root, "branch", "-D", name)


def create_branch(root: Path, name: str) -> None:
    """Create and switch to *name*."""
    run(root, "checkout", "-b", name)


def switch(root: Path, name: str) -> None:
    """Switch to the existing branch *name*."""
    run(root, "switch", name)


def commit_all(root: Path, message: str) -> None:
    """Stage everything and commit with *message*."""
    run(root, "add", "-A")
    run(root, "commit", "-m", message)


def amend_all(root: Path) -> None:
    """Stage everything and fold it into HEAD, message kept."""
    run(root, "add", "-A")
    run(root, "commit", "--amend", "--no-edit")


def local_branch_exists(root: Path, branch: str) -> bool:
    """Whether *branch* exists locally."""
    with _opened(root) as repo:
        return _objects.ref_value(repo, b"refs/heads/" + branch.encode()) is not None


def remote_head(root: Path, branch: str) -> str:
    """``origin/<branch>``'s commit, or empty when it does not exist.

    Reads the local remote-tracking ref, so call [livery.git.fetch][]
    first for a fresh answer.
    """
    with _opened(root) as repo:
        sha = _objects.ref_value(repo, b"refs/remotes/origin/" + branch.encode())
    return sha.decode() if sha is not None else ""


def author_email(root: Path) -> str:
    """The address the next commit in *root* would carry as its author.

    Resolved as git resolves it, the environment's `GIT_AUTHOR_EMAIL`
    ahead of the config, so a checkout whose identity rides the
    environment answers the same as one configured.
    """
    ident = run(root, "var", "GIT_AUTHOR_IDENT")
    _, _, rest = ident.partition("<")
    email, _, _ = rest.partition(">")
    return email.strip()


def config_get(root: Path, key: str) -> str:
    """The repository's git config value for *key*; empty when unset or no repository.

    Read in-process from the config files git itself reads.
    """
    try:
        with _objects.opened(root) as repo:
            return _objects.config_value(repo, key)
    except _objects.NotGitRepository:
        return ""


def config_set(root: Path, key: str, value: str) -> None:
    """Set *key* to *value* in the repository's git config."""
    run(root, "config", key, value)


def config_unset(root: Path, key: str) -> None:
    """Remove *key* from the repository's git config; a key already absent is fine."""
    call(root, "config", "--unset", key)


def config_regexp(root: Path, pattern: str) -> dict[str, str]:
    """Every config key matching *pattern*, with its value, read in-process.

    Empty when nothing matches or *root* is no repository; a key set
    twice keeps its last value.
    """
    try:
        with _objects.opened(root) as repo:
            return _objects.config_matching(repo, pattern)
    except _objects.NotGitRepository:
        return {}


def sha_of(root: Path, ref: str) -> str:
    """The commit *ref* resolves to; empty when this checkout cannot.

    For a caller taking a commit-ish from a person: a sha, a branch,
    a tag, ``HEAD``, ``HEAD~3``. The common grammar resolves in-process;
    anything else is asked of git, and a name that resolves to nothing
    is an empty answer the caller reports.
    """
    with _opened(root) as repo:
        try:
            return _objects.resolve(repo, ref).decode()
        except _objects.Unresolved:
            pass
    # `~0` peels to the commit as `^{commit}` does. A caret never
    # reaches git on Windows: the store runs git through a `.cmd`
    # launcher, and cmd.exe takes `^` as its escape character.
    result = call(root, "rev-parse", "--verify", f"{ref}~0")
    return result.stdout.strip() if result.code == 0 else ""


def merge_base(root: Path, base: str) -> str:
    """The merge base of HEAD and ``origin/<base>``; raises without one.

    A shallow clone, or a base the fetch did not bring, has none.

    Raises:
        GitError: When HEAD and ``origin/<base>`` share no commit.
    """
    with _opened(root) as repo:
        found = _objects.merge_base(
            repo, _resolved(repo, "HEAD", root), _resolved(repo, f"origin/{base}", root)
        )
    if found is None:
        raise GitError(f"HEAD and origin/{base} share no commit")
    return found.decode()


def merge_parents(root: Path) -> tuple[str, str] | None:
    """HEAD's two parents when HEAD is a merge: the base, then the head merged in.

    A pull request's run on GitHub checks out the merge the forge
    made of the pull request's head onto its base branch; any other
    checkout answers None.
    """
    with _opened(root) as repo:
        parents = _objects.commit_of(repo, _resolved(repo, "HEAD", root)).parents
    if len(parents) != 2:
        return None
    return parents[0].decode(), parents[1].decode()


def merge_tree(root: Path, base: str, head: str, *, merge_base: str = "") -> str:
    """The tree a merge of *head* onto *base* yields, written to this clone.

    When *merge_base* is given, passes ``--merge-base=<merge_base>`` so a
    synthetic three-way merge uses that exact ancestor (such as combining a
    PR branched from ``main`` onto an intermediate batch tip). No working
    tree or index is touched; only the objects are written.

    Raises:
        GitError: On a conflict, with git's words.
    """
    args = ["merge-tree", "--write-tree"]
    if merge_base:
        args.append(f"--merge-base={merge_base}")
    args.extend((base, head))
    return run(root, *args).splitlines()[0].strip()


def commit_tree(
    root: Path,
    tree: str,
    *,
    parents: Sequence[str] = (),
    message: str,
    author: tuple[str, str] | None = None,
    committer: tuple[str, str] | None = None,
) -> str:
    """Create a commit object for *tree* purely in ``.git/objects``.

    Never touches the working tree, the index, ``HEAD``, or any git hook.
    *message* is passed via a temporary ``-F`` file so multi-line text and
    Windows command-line metacharacters are preserved verbatim.

    Args:
        root: The repository's working directory.
        tree: Tree object id to record in the commit.
        parents: Zero or more parent commit ids, in order.
        message: Commit message text.
        author: Optional ``(name, email)`` tuple for ``GIT_AUTHOR_*``.
        committer: Optional ``(name, email)`` tuple for ``GIT_COMMITTER_*``.

    Returns:
        The new commit's 40-character SHA.

    Raises:
        GitError: When ``git commit-tree`` rejects *tree* or *parents*.
    """
    env: dict[str, str] | None = None
    if author is not None or committer is not None:
        env = dict(os.environ)
        if author is not None:
            env["GIT_AUTHOR_NAME"] = author[0]
            env["GIT_AUTHOR_EMAIL"] = author[1]
        if committer is not None:
            env["GIT_COMMITTER_NAME"] = committer[0]
            env["GIT_COMMITTER_EMAIL"] = committer[1]
    with tempfile.TemporaryDirectory() as scratch:
        msg_file = Path(scratch) / "message.txt"
        msg_file.write_text(message, encoding="utf-8", newline="\n")
        args = ["commit-tree", tree]
        for parent in parents:
            args.extend(("-p", parent))
        args.extend(("-F", str(msg_file)))
        return run(root, *args, env=env).strip()


def changed_paths(root: Path, base: str) -> list[str]:
    """Repo-relative paths this branch touches, committed or not.

    The committed half diffs against the merge base with
    ``origin/<base>``; the uncommitted half comes from the status
    listing, renames counted on both sides and untracked files
    named one by one (a collapsed directory reads as neither
    prose nor package).
    """
    since = merge_base(root, base)
    with _opened(root) as repo:
        committed = _objects.changed_paths_between(
            repo, since.encode(), _resolved(repo, "HEAD", root)
        )
    pending: list[str] = []
    for line in run(
        root, "status", "--porcelain", "--untracked-files=all"
    ).splitlines():
        pending.extend(part for part in line[3:].split(" -> ") if part)
    return sorted({path for path in committed + pending if path})


def tags(root: Path) -> tuple[str, ...]:
    """Every tag name the repository knows."""
    with _opened(root) as repo:
        return tuple(
            sorted(
                name.removeprefix("refs/tags/")
                for name in _objects.refs_under(repo, b"refs/tags/")
            )
        )


def remote_tags(root: Path) -> tuple[str, ...]:
    """Tag names on origin, asked of the remote.

    ``ls-remote``, never the local list: a tag cut elsewhere (a
    CI wave's receipt) is only guaranteed visible at the remote.
    """
    out = run(root, "ls-remote", "--tags", "origin")
    names: list[str] = []
    for line in out.splitlines():
        _, _, ref = line.partition("refs/tags/")
        ref = ref.strip().removesuffix("^{}")
        if ref:
            names.append(ref)
    return tuple(dict.fromkeys(names))


def recent_commits(
    root: Path, count: int, ref: str = "HEAD"
) -> tuple[tuple[str, str], ...]:
    """(sha, subject) for the newest *count* commits reachable from *ref*."""
    with _opened(root) as repo:
        return tuple(
            (commit.id.decode(), _objects.subject_and_body(commit.message)[0])
            for commit in _objects.walk(repo, [_resolved(repo, ref, root)], limit=count)
        )


def local_branches(root: Path, prefix: str) -> tuple[str, ...]:
    """Local branch names under *prefix* (``workflow/``), short form."""
    with _opened(root) as repo:
        found = _objects.refs_under(repo, b"refs/heads/" + prefix.encode(), whole=True)
    return tuple(sorted(name.removeprefix("refs/heads/") for name in found))


def remote_branches(root: Path, prefix: str) -> tuple[str, ...]:
    """Branch names under *prefix* on origin, asked of the remote.

    ``ls-remote``, never the remote-tracking refs: a plain fetch
    does not prune, so a stale tracking ref outlives the forge's
    auto-delete and would resurrect a finished workflow.
    """
    out = run(root, "ls-remote", "--heads", "origin", f"refs/heads/{prefix}*")
    names: list[str] = []
    for line in out.splitlines():
        _, _, ref = line.partition("refs/heads/")
        if ref.strip():
            names.append(ref.strip())
    return tuple(names)


def tracking_branches(root: Path, prefix: str) -> tuple[str, ...]:
    """Branch names under *prefix* among origin's remote-tracking refs.

    Read locally, so no network and no wait, and as fresh as the
    last fetch: a branch pushed since is missing, and one the forge
    deleted lingers until a fetch prunes it. A caller that only
    names a branch takes that; one that deletes or protects asks
    origin through [livery.git.remote_branches][].
    """
    with _opened(root) as repo:
        found = _objects.refs_under(
            repo, b"refs/remotes/origin/" + prefix.encode(), whole=True
        )
    names = (name.removeprefix("refs/remotes/origin/") for name in sorted(found))
    return tuple(name for name in names if name and name != "HEAD")


def any_head(root: Path, branch: str) -> str:
    """*branch*'s head sha: local when present, else the remote's, else empty.

    A *root* that is no repository has no local branch, so the remote
    is asked.
    """
    sha: bytes | None = None
    try:
        with _objects.opened(root) as repo:
            sha = _objects.ref_value(repo, b"refs/heads/" + branch.encode())
    except _objects.NotGitRepository:
        pass
    if sha is not None:
        return sha.decode()
    result = call(root, "ls-remote", "origin", f"refs/heads/{branch}")
    if result.code == 0 and result.stdout.strip():
        return result.stdout.split()[0]
    return ""


def log_paths(root: Path, span: str, paths: tuple[str, ...]) -> tuple[str, ...]:
    """The subjects in *span* touching *paths* (``a..b`` git range)."""
    with _opened(root) as repo:
        return tuple(
            _objects.subject_and_body(commit.message)[0]
            for commit in _walk_span(repo, span, root, paths)
        )


def last_commit_touching(root: Path, path: str, *, ref: str = "HEAD") -> str:
    """The newest commit at or before *ref* that changed *path*; empty if none."""
    with _opened(root) as repo:
        for commit in _objects.walk(
            repo, [_resolved(repo, ref, root)], paths=[path.encode()], limit=1
        ):
            return commit.id.decode()
    return ""


def files_in_commit(root: Path, ref: str) -> list[str]:
    """The paths the commit at *ref* changed, against its first parent."""
    with _opened(root) as repo:
        sha = _resolved(repo, ref, root)
        commit = _objects.commit_of(repo, sha)
        parent = commit.parents[0] if commit.parents else None
        return _objects.changed_paths_between(repo, parent, sha)


def file_at(root: Path, ref: str, path: str) -> str:
    """The contents of *path* as committed at *ref*; empty when absent."""
    with _opened(root) as repo:
        try:
            found = _objects.object_named(repo, f"{ref}:{path}")
        except (_objects.Unresolved, KeyError):
            return ""
        if found is None:
            return ""
        return _objects.blob_text(repo, found)


def blob_at(root: Path, digest: str) -> str:
    """The text of the blob *digest* names in the object store; empty when none.

    *digest* is a full blob id, forty hex digits. The blob is read by
    its id alone, so a content no tree names any more, one a change
    replaced, is still read while the object store holds it. Empty
    when the store holds no such object, when *digest* is no full id,
    and when the id names a tree or a commit.

    Raises:
        GitError: When *root* is not inside a repository.
    """
    if not _FULL_SHA.match(digest):
        return ""
    with _opened(root) as repo:
        sha = digest.encode("ascii")
        _objects.fault_in(repo, (sha,))
        if not _objects.holds(repo, sha):
            return ""
        return _objects.blob_text(repo, sha)


def blobs_at(root: Path, digests: Collection[str]) -> dict[str, str]:
    """The texts of the blobs *digests* name in the object store, by digest.

    Each digest is a full blob id, forty hex digits. Missing blobs on a
    partial clone are faulted in together in one promisor fetch rather
    than one network round-trip per blob; if the batch fetch fails (for
    example because one requested id is absent on the remote), each still
    missing id is tried individually so present blobs still succeed. Any
    id that is not a full hex sha, is absent, or names a tree or commit
    maps to ``""``.

    Raises:
        GitError: When *root* is not inside a repository.
    """
    unique = tuple(dict.fromkeys(digests))
    out = dict.fromkeys(unique, "")
    valid = [digest for digest in unique if _FULL_SHA.match(digest)]
    if not valid:
        return out
    shas = [digest.encode("ascii") for digest in valid]
    with _opened(root) as repo:
        if _objects.fault_in(repo, shas):
            for sha in shas:
                _objects.fault_in(repo, (sha,))
        for digest, sha in zip(valid, shas, strict=True):
            if _objects.holds(repo, sha):
                out[digest] = _objects.blob_text(repo, sha)
    return out


def commit_time(root: Path, ref: str = "HEAD") -> datetime:
    """When *ref*'s commit was committed, in the committer's own time zone.

    Raises:
        GitError: When *ref* names no commit.
    """
    with _opened(root) as repo:
        return _objects.when_made(repo, _resolved(repo, ref, root))


def commit_message(root: Path, ref: str) -> str:
    """*ref*'s full commit message, subject and body."""
    with _opened(root) as repo:
        commit = _objects.commit_of(repo, _resolved(repo, ref, root))
    return _objects.message_of(commit)


_FileStamp = tuple[int, int, int, int, int] | None
_SPARSE_CACHE_MAX = 128
_SPARSE_CHECKOUT_CACHE: dict[str, tuple[tuple[object, ...], bool]] = {}


def _stat_stamp(path: str) -> _FileStamp:
    """Return ``(st_dev, st_ino, st_mtime_ns, st_ctime_ns, st_size)`` or None."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return (
        found.st_dev,
        found.st_ino,
        found.st_mtime_ns,
        found.st_ctime_ns,
        found.st_size,
    )


def _git_control_and_common_dirs(abs_root: str) -> tuple[_FileStamp, str, str]:
    """Resolve ``(dot_git_stamp, controldir, commondir)`` without opening dulwich."""
    dot_git = os.path.join(abs_root, ".git")
    try:
        found = os.stat(dot_git)
    except OSError:
        return None, "", ""
    dot_stamp: _FileStamp = (
        found.st_dev,
        found.st_ino,
        found.st_mtime_ns,
        found.st_ctime_ns,
        found.st_size,
    )
    if stat.S_ISDIR(found.st_mode):
        return dot_stamp, dot_git, dot_git
    raw = ""
    with suppress(OSError):
        raw = Path(dot_git).read_text("utf-8", errors="replace").strip()
    if not raw.startswith("gitdir:"):
        return dot_stamp, "", ""
    target = raw.removeprefix("gitdir:").strip()
    controldir = os.path.normpath(os.path.join(abs_root, target))
    rel = ""
    with suppress(OSError):
        rel = (
            Path(os.path.join(controldir, "commondir"))
            .read_text("utf-8", errors="replace")
            .strip()
        )
    commondir = os.path.normpath(os.path.join(controldir, rel)) if rel else controldir
    return dot_stamp, controldir, commondir


class GitDirs(NamedTuple):
    """Where a checkout keeps git's own files.

    Attributes:
        own: The directory with what belongs to this checkout alone: its
            ``HEAD``, its index, and the state of a stopped merge or rebase.
        common: The directory with what every worktree of the repository
            shares: the objects, the refs and the config. The same as
            *own* in a main checkout.
    """

    own: Path
    common: Path

    @property
    def linked(self) -> bool:
        """Whether the checkout is a linked worktree, not the main checkout."""
        return self.own != self.common


def git_dirs(root: Path) -> GitDirs:
    """The git directories of the checkout at *root*.

    Read from ``.git`` without starting git when *root* is the top of a
    checkout. git answers where that is not enough: below the top, in a
    bare repository, and when the environment names the directory itself
    (``GIT_DIR``, ``GIT_COMMON_DIR``), as it does inside a hook.

    Raises:
        GitError: When *root* is in no repository.
    """
    if not os.environ.keys() & {"GIT_DIR", "GIT_COMMON_DIR"}:
        _stamp, own, common = _git_control_and_common_dirs(os.path.abspath(root))
        if own and os.path.isfile(os.path.join(own, "HEAD")):
            return GitDirs(Path(own), Path(common))
    answer = run(root, "rev-parse", "--git-dir", "--git-common-dir").splitlines()
    own, common = (os.path.normpath(os.path.join(root, line)) for line in answer)
    return GitDirs(Path(own), Path(common))


def _sparse_checkout_stamp(abs_root: str) -> tuple[object, ...]:
    """Cheap file-stat stamp for memoizing `is_sparse_checkout`."""
    dot_stamp, controldir, commondir = _git_control_and_common_dirs(abs_root)
    if not controldir:
        return (dot_stamp, _stat_stamp(os.path.join(abs_root, "HEAD")))
    return (
        dot_stamp,
        controldir,
        commondir,
        _stat_stamp(os.path.join(controldir, "config.worktree")),
        _stat_stamp(os.path.join(controldir, "config")),
        _stat_stamp(os.path.join(commondir, "config"))
        if commondir != controldir
        else None,
        _stat_stamp(os.path.join(controldir, "info", "sparse-checkout")),
        os.environ.get("GIT_CONFIG_GLOBAL", ""),
        os.environ.get("GIT_CONFIG_NOSYSTEM", ""),
    )


def _clear_sparse_checkout_cache() -> None:
    """Clear the process-wide `is_sparse_checkout` memo table."""
    _SPARSE_CHECKOUT_CACHE.clear()


def is_sparse_checkout(root: Path) -> bool:
    """Return whether *root* is a git checkout with an active sparse checkout.

    Reads repository config (checking per-worktree ``config.worktree`` ahead of
    repository config) and ``info/sparse-checkout`` in-process without starting
    git. Results are memoized per root path and invalidated automatically when
    git config or sparse-checkout file metadata changes. Returns ``False`` when
    *root* is not a git repository, when sparse checkout is disabled, or when
    no non-empty sparse-checkout pattern file is present.
    """
    abs_root = os.path.abspath(str(root))
    stamp = _sparse_checkout_stamp(abs_root)
    cached = _SPARSE_CHECKOUT_CACHE.get(abs_root)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        with _objects.opened(root) as repo:
            result = _objects.is_sparse_checkout(repo)
    except (_objects.NotGitRepository, ValueError):
        result = False
    if len(_SPARSE_CHECKOUT_CACHE) >= _SPARSE_CACHE_MAX and (
        abs_root not in _SPARSE_CHECKOUT_CACHE
    ):
        _SPARSE_CHECKOUT_CACHE.pop(next(iter(_SPARSE_CHECKOUT_CACHE)))
    _SPARSE_CHECKOUT_CACHE[abs_root] = (stamp, result)
    return result


def tree_glob_blobs(
    root: Path,
    ref: str = "HEAD",
    *,
    roots: Sequence[str] = (),
    filenames: Collection[str] = ("workshop.toml", "pyproject.toml"),
) -> dict[str, bytes]:
    """Read matching blobs from *ref*'s git tree in-process.

    Args:
        root: The repository's working directory.
        ref: Revision to inspect, ``HEAD`` by default.
        roots: Optional repository-relative directory prefixes to walk instead
            of the full tree; missing or non-directory entries are skipped.
        filenames: Basenames to decompress and read; pass an empty collection
            to read every blob under the walked tree.

    Returns:
        Mapping of POSIX repository-relative paths to raw blob bytes, or ``{}``
        when *root* is not a git repository or *ref* cannot be resolved.
    """
    try:
        with _objects.opened(root) as repo:
            sha = _objects.name_of(repo, ref)
            return _objects.tree_glob_blobs(repo, sha, roots=roots, filenames=filenames)
    except (_objects.NotGitRepository, _objects.Unresolved, KeyError):
        return {}


def index_paths(root: Path) -> frozenset[str]:
    """Return every tracked or staged file path currently in *root*'s git index.

    Reads the checkout's index file in-process without starting git, supporting
    regular repositories, linked worktrees, and sparse-index directory entries.
    Returns an empty frozenset when *root* is not a git repository or has no
    index file yet.
    """
    try:
        with _objects.opened(root) as repo:
            return _objects.index_paths(repo)
    except _objects.NotGitRepository:
        return frozenset()


def _common_git_dir(root: Path) -> Path | None:
    """The repository's resolved common git directory, or ``None`` outside git.

    Main checkouts and every linked worktree resolve to the same canonical
    directory path, so per-repository leases and object accounting share one
    key across worktrees.
    """
    try:
        with _objects.opened(root) as repo:
            return Path(os.path.realpath(repo.commondir()))
    except _objects.NotGitRepository:
        return None


def _lease_prefix(common_dir: Path) -> str:
    """Stable 16-hex-character filename prefix for *common_dir*'s active leases."""
    return hashlib.sha256(str(common_dir.resolve()).encode("utf-8")).hexdigest()[:16]


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259


def _kernel32() -> Any:
    # Windows only: elsewhere ctypes has no WinDLL and this raises. Looked
    # up by name because type stubs define it on Windows alone.
    import ctypes

    return getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009


def _last_error() -> int:
    import ctypes

    return int(getattr(ctypes, "get_last_error")())  # noqa: B009


def _pid_alive_windows(
    pid: int, *, kernel32: Any = None, last_error: Callable[[], int] = _last_error
) -> bool:
    # Windows os.kill terminates the process or sends CTRL_C_EVENT for signal 0,
    # so probe the kernel handle and exit code instead.
    import ctypes

    dll = kernel32 if kernel32 is not None else _kernel32()
    handle = dll.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return last_error() == _ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_ulong()
        if not dll.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == _STILL_ACTIVE
    finally:
        dll.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    """Whether process *pid* currently exists on this machine."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def acquire_active_lease(
    root: Path, cache_dir: Path, *, pid: int | None = None
) -> Path | None:
    """Create a PID lease file for *root*'s common git dir under *cache_dir*.

    Returns the created lease path, or ``None`` when *root* is not inside a git
    repository or *cache_dir* cannot be written.
    """
    common = _common_git_dir(root)
    if common is None:
        return None
    lease_dir = cache_dir / "git-active"
    who = os.getpid() if pid is None else pid
    lease_path = lease_dir / f"{_lease_prefix(common)}-{who}"
    try:
        lease_dir.mkdir(parents=True, exist_ok=True)
        lease_path.write_text(str(who), encoding="utf-8")
    except OSError:
        return None
    return lease_path


def other_active_leases(
    root: Path,
    cache_dir: Path,
    *,
    self_pid: int | None = None,
    alive: Callable[[int], bool] | None = None,
) -> list[int]:
    """Sorted PIDs of other live processes holding an active lease for *root*.

    Stale lease files belonging to dead processes are unlinked as a side effect.
    Pass *alive* to supply a custom process-liveness probe (such as
    ``livery.footman.alive``); defaults to an OS-appropriate probe that uses
    Win32 ``OpenProcess`` on Windows and ``os.kill(pid, 0)`` on POSIX.
    """
    common = _common_git_dir(root)
    if common is None:
        return []
    lease_dir = cache_dir / "git-active"
    if not lease_dir.is_dir():
        return []
    prefix = f"{_lease_prefix(common)}-"
    me = os.getpid() if self_pid is None else self_pid
    probe = _pid_alive if alive is None else alive
    live: list[int] = []
    for entry in lease_dir.iterdir():
        if not entry.name.startswith(prefix):
            continue
        suffix = entry.name[len(prefix) :]
        if not suffix.isdigit():
            continue
        pid = int(suffix)
        if pid == me:
            continue
        if probe(pid):
            live.append(pid)
        else:
            with suppress(OSError):
                entry.unlink(missing_ok=True)
    return sorted(live)
