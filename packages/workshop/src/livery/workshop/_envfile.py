r"""The one dotenv implementation: parsing, substitution, the cascade.

Every ``.repo.env`` in the wild is written against these rules:

- **Precedence** (highest first, kind-major): the pre-existing
  process environment, ``.repo.env.local`` files (nearest to
  farthest), ``.repo.shared.env`` in the runner's config directory,
  committed ``.repo.env`` files (nearest to farthest).
- **Values**: ``~`` expands at the start of a raw value; double
  quotes strip and allow substitution; single quotes strip and are
  literal; an unquoted value loses inline ``#`` comments and
  trailing whitespace.
- **Substitution**: ``$VAR`` and ``${VAR}`` resolve from the stack
  first, then the pre-existing environment, else empty; ``\$``
  stays a literal dollar; iterated until stable.
- **Provenance** is tracked per key (which extension supplied the
  value); the display and the agent emission select on it.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from collections.abc import Collection
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path

#: Name suffixes whose values are masked in display output.
SECRET_SUFFIXES = ("_TOKEN", "_SECRET", "_PASSWORD", "_KEY", "_API_KEY")

#: The prefix under which the emitted entry step carries each declared
#: key's non-secret CI variable; the emission strips it when it writes
#: the shared slot.
RUNG_PREFIX = "RUNG_"

#: Matches a ``KEY=value`` assignment line in an env file.
KEY_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)")

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_LITERAL = "\x00literal\x00"
_ESCAPED_DOLLAR = "\x00dollar\x00"


class Source(IntEnum):
    """Where a stack value came from (lower is higher precedence)."""

    environment = 0
    """The pre-existing process environment: always wins."""
    local = 1
    """``.repo.env.local`` (per machine, gitignored)."""
    shared = 2
    """``.repo.shared.env`` in the runner's config directory."""
    repo = 3
    """``.repo.env`` (committed repo config)."""


def is_secret_name(key: str, *, extra_secrets: Collection[str] = ()) -> bool:
    """Whether *key* names a secret by suffix convention or declared credentials."""
    base = key.split("__", 1)[0]
    if any(key.endswith(suffix) or base.endswith(suffix) for suffix in SECRET_SUFFIXES):
        return True
    return bool(extra_secrets and (key in extra_secrets or base in extra_secrets))


def _expand_tilde(value: str) -> str:
    if value.startswith("~"):
        return os.path.expanduser("~") + value[1:]
    return value


def _parse_raw(raw: str) -> str:
    """Quote and comment handling for one raw value."""
    double = re.match(r'^"(.*)"\s*(#.*)?$', raw)
    if double:
        return double.group(1)
    single = re.match(r"^'(.*)'\s*(#.*)?$", raw)
    if single:
        return _LITERAL + single.group(1)
    value = raw.split("#", 1)[0]
    return value.rstrip()


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse an env file into ``key -> raw value`` pairs.

    Comments and blank lines are skipped, surrounding quotes
    stripped, ``${VAR}`` left raw. The membership-only readers use
    this; full resolution goes through
    ``livery.workshop._envfile.load_cascade``. A missing file
    answers an empty dict.
    """
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = KEY_RE.match(line)
        if match:
            key = match.group(1)
            value = match.group(2).strip()
            if (value.startswith('"') and value.endswith('"')) or (
                value.startswith("'") and value.endswith("'")
            ):
                value = value[1:-1]
            result[key] = value
    return result


@dataclass
class EnvStack:
    """The resolved env-file stack: values plus per-key provenance."""

    values: dict[str, str] = field(default_factory=dict)
    sources: dict[str, Source] = field(default_factory=dict)

    def managed(self) -> dict[str, str]:
        """The keys the files supplied (everything not pre-existing)."""
        return {
            key: value
            for key, value in self.values.items()
            if self.sources[key] is not Source.environment
        }


def _substitute(value: str, lookup: dict[str, str], environ: dict[str, str]) -> str:
    """One substitution pass over *value* (``$VAR`` and ``${VAR}``)."""
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value) and value[i + 1] == "$":
            out.append(_ESCAPED_DOLLAR)
            i += 2
            continue
        if ch != "$":
            out.append(ch)
            i += 1
            continue
        rest = value[i + 1 :]
        if rest.startswith("{"):
            match = _NAME_RE.match(rest, 1)
            if match and rest[match.end() : match.end() + 1] == "}":
                name = match.group(0)
                out.append(lookup.get(name, environ.get(name, "")))
                i += 2 + len(name) + 1
                continue
            out.append("${")
            i += 2
            continue
        match = _NAME_RE.match(rest)
        if match:
            name = match.group(0)
            out.append(lookup.get(name, environ.get(name, "")))
            i += 1 + len(name)
            continue
        out.append("$")
        i += 1
    return "".join(out)


def load_extension(
    path: Path,
    source: Source,
    stack: EnvStack,
    environ: dict[str, str],
) -> None:
    """Fold one file into *stack*; pre-existing environment wins."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = KEY_RE.match(stripped)
        if match is None:
            continue
        key, raw = match.group(1), match.group(2)
        env_value = environ.get(key, "")
        if env_value:
            stack.values[key] = _expand_tilde(env_value)
            stack.sources[key] = Source.environment
            continue
        # Later loads override earlier ones; the caller feeds files
        # from lowest precedence (repo) to highest (local).
        stack.values[key] = _parse_raw(_expand_tilde(raw))
        stack.sources[key] = source


MAX_SUBSTITUTION_PASSES = 16
"""How many times one value may be re-substituted before it is given up.

Each pass resolves one level of reference, so a legitimate chain
settles in a handful. Two keys referring to each other (``A=$B``
beside ``B=$A``) never settle: the value alternates, so it never
equals its own one-step predecessor and an unbounded loop runs
forever. That loop is inside the cascade every ``fm`` command loads,
so the bound is what keeps a mistyped pair from hanging the whole
toolchain.
"""


def resolve_all(stack: EnvStack, environ: dict[str, str]) -> None:
    """Substitute every value until stable; honour literals and escapes.

    A value that has not settled within
    ``livery.workshop._envfile.MAX_SUBSTITUTION_PASSES`` keeps
    its raw text, unexpanded: showing ``$B`` is the answer a reader
    can act on, and half an expansion would look like a resolved
    value.
    """
    for key, value in list(stack.values.items()):
        if value.startswith(_LITERAL):
            stack.values[key] = value[len(_LITERAL) :]
            continue
        raw = value
        previous = None
        for _ in range(MAX_SUBSTITUTION_PASSES):
            if value == previous:
                break
            previous = value
            value = _substitute(value, stack.values, environ)
        else:
            value = raw.replace("\\$", "$")
        stack.values[key] = value.replace(_ESCAPED_DOLLAR, "$")


def cascade_dirs(repo_root: Path, cwd: Path) -> list[Path]:
    """Directories from the repo ceiling down to *cwd*, farthest first.

    Farthest first, so folding with later-wins gives the nearest
    file precedence within its kind.
    """
    root = repo_root.resolve()
    cur = cwd.resolve()
    if root != cur and root not in cur.parents:
        return [root]
    dirs: list[Path] = []
    while True:
        dirs.append(cur)
        if cur == root:
            break
        cur = cur.parent
    dirs.reverse()
    return dirs


def _resolve_relative(base: Path, target: str) -> Path:
    path = Path(target)
    return path.resolve() if path.is_absolute() else (base / path).resolve()


def _main_checkout_root(repo_root: Path) -> Path | None:
    """The main checkout root when *repo_root* is a linked git worktree.

    A linked worktree's ``.git`` is a file pointing at
    ``<main>/.git/worktrees/<name>`` whose ``commondir`` points back to
    ``<main>/.git``. Inheriting ``<main>/.repo.env.local`` keeps
    machine-local credentials (such as a local lodge's host token)
    available inside worktrees created by ``fm start`` while still
    letting a worktree-local ``.repo.env.local`` override them.
    """
    dot_git = repo_root / ".git"
    if not dot_git.is_file():
        return None
    header = dot_git.read_text(encoding="utf-8").strip()
    if not header.startswith("gitdir:"):
        return None
    gitdir = _resolve_relative(repo_root, header.removeprefix("gitdir:").strip())
    commondir = gitdir / "commondir"
    if not commondir.is_file():
        return None
    common = _resolve_relative(gitdir, commondir.read_text(encoding="utf-8").strip())
    if common.name != ".git" or common.parent == repo_root:
        return None
    return common.parent


def _local_files(repo_root: Path, cwd: Path) -> list[Path]:
    dirs = cascade_dirs(repo_root, cwd)
    files = [d / ".repo.env.local" for d in dirs]
    main_root = _main_checkout_root(repo_root.resolve())
    if main_root is not None:
        files.insert(0, main_root / ".repo.env.local")
    return files


def load_cascade(
    repo_root: Path,
    cwd: Path,
    *,
    shared_dir: Path | None = None,
    environ: dict[str, str] | None = None,
) -> EnvStack:
    """Load the multi-level env-file cascade, the one config mechanism.

    ``.repo.env`` (committed) and ``.repo.env.local`` (machine,
    secrets, gitignored) at every level from the repo ceiling down
    to *cwd*. Precedence is kind-major: real environment, then
    ``.local`` files nearest to farthest (with a linked git worktree
    inheriting its main checkout's ``.repo.env.local`` underneath its
    own), then the shared file, then committed files nearest to
    farthest, so a machine override beats committed config at any depth.

    *shared_dir* is where ``.repo.shared.env`` lives; None means the
    runner's own config directory, asked of footman. Under CI the
    entry's emission points ``WORKSHOP_SHARED_ENV_FILE`` at a
    runner-local file it wrote from the job's secrets, and that file
    IS the shared slot: same precedence, same masking, gone with the
    runner. *environ*
    defaults to ``os.environ`` and is injectable for tests.
    """
    env = dict(os.environ) if environ is None else environ
    dirs = cascade_dirs(repo_root, cwd)
    committed = [d / ".repo.env" for d in dirs]
    local = _local_files(repo_root, cwd)

    stack = EnvStack()
    for path in committed:
        load_extension(path, Source.repo, stack, env)
    load_extension(shared_file(shared_dir, env), Source.shared, stack, env)
    for path in local:
        load_extension(path, Source.local, stack, env)
    resolve_all(stack, env)
    return stack


def quote_value(value: str) -> str:
    """*value* spelled so the parser reads it back unchanged.

    An unquoted value loses everything from its first ``#`` onward
    and all trailing whitespace, so a value carrying either is
    written inside double quotes, which the parser strips again. A
    line break cannot be spelled on one line at all, the value would
    read back as several lines with the second silently discarded,
    so it is refused rather than written.

    Raises:
        ValueError: *value* contains a line break.
    """
    if "\n" in value or "\r" in value:
        raise ValueError("a line break cannot be stored in an env file")
    if "#" in value or value != value.strip():
        return f'"{value}"'
    return value


def atomic_write_text(path: Path, content: str, *, private: bool = False) -> None:
    """Atomically write UTF-8 *content* to *path* via temp file + ``os.replace``.

    When *private* is True, creates the temporary file with owner-only
    permissions (``0o600`` on POSIX via ``tempfile.mkstemp``) before writing
    any bytes so secrets are never briefly world-readable on disk.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        if os.name != "nt":
            if private:
                os.chmod(tmp_path, 0o600)
            else:
                os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def write_private_text(path: Path, content: str) -> None:
    """Atomically write *content* to *path* with owner-only (``0o600``) mode."""
    atomic_write_text(path, content, private=True)


def set_value(path: Path, key: str, value: str) -> None:
    """Set ``key=value`` in *path*, preserving the file's other content.

    The stack's one write primitive: creates the file and parents
    when missing, replaces the key's line in place when present,
    appends with a blank separator otherwise. The value is spelled
    by ``livery.workshop._envfile.quote_value``, so what is read
    back is what was set. Non-committed env files (everything except
    committed ``.repo.env``) are written atomically with ``0o600`` mode
    on POSIX.
    """
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    new_line = f"{key}={quote_value(value)}"
    for index, line in enumerate(lines):
        match = KEY_RE.match(line)
        if match and match.group(1) == key:
            lines[index] = new_line
            break
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(new_line)
    atomic_write_text(
        path,
        "\n".join(lines) + "\n",
        private=(path.name != ".repo.env"),
    )


def shared_file(shared_dir: Path | None, environ: dict[str, str]) -> Path:
    """The shared rung's file: the CI rung when the runner set one.

    ``WORKSHOP_SHARED_ENV_FILE`` names a runner-local file the
    entry's emission materialised from the repository's secrets; when
    it is unset the rung is ``.repo.shared.env`` in *shared_dir*
    (the runner's config directory when None).
    """
    override = environ.get("WORKSHOP_SHARED_ENV_FILE", "")
    if override:
        return Path(override)
    if shared_dir is None:
        import livery.footman as footman

        shared_dir = footman.config_dir()
    return shared_dir / ".repo.shared.env"


def member_keys(repo_root: Path, cwd: Path, shared_dir: Path) -> set[str]:
    """Every key the cascade's files define (membership, no values).

    The one definition of which files make up the stack, for the
    membership consumers (the agent emission, ``env.show``): the
    same files ``livery.workshop._envfile.load_cascade`` folds
    for a run from *cwd*.
    """
    keys: set[str] = set()
    for directory in cascade_dirs(repo_root, cwd):
        keys |= set(parse_env_file(directory / ".repo.env"))
    for path in _local_files(repo_root, cwd):
        keys |= set(parse_env_file(path))
    keys |= set(parse_env_file(shared_file(shared_dir, dict(os.environ))))
    return keys
