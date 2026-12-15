"""What the workshop leaves in the runner's directories, and the sweep that bounds it.

This module is the base workshop's sweeper, registered under footman's
``footman.sweepers`` entry point and run by ``fm janitor`` and the daily
collector child. It bounds every declared series of the state store
([livery.workshop._series][]) in the run's scope (the checkout's local
series on a machine, the remote series too inside CI) and reports any
unexpected files in the runner's config directory. Merged worktree and
branch cleanup belongs to the ``workflow`` extension's sweeper; the e2e
loop workspace report belongs to ``livery-workshop-e2e``.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from livery import git

#: What the config directory is for; anything else is reported.
CONFIG_OWN = ("config.toml", ".repo.shared.env", "__pycache__")

_MIB = 1024 * 1024

#: Minimum on-disk ``.git/objects`` bytes before unreachable-cruft inspection runs.
CRUFT_MIN_OBJECTS_BYTES = 512 * _MIB

#: Minimum unreachable object bytes required before idle cruft pruning runs.
CRUFT_MIN_UNREACHABLE_BYTES = 512 * _MIB

#: Unreachable bytes must also exceed this multiple of reachable on-disk bytes.
CRUFT_REACHABLE_MULTIPLIER = 4

_WORKTREE_BUSY_MARKERS = (
    "MERGE_HEAD",
    "REBASE_HEAD",
    "CHERRY_PICK_HEAD",
    "rebase-merge",
    "rebase-apply",
)


def _common_git_dir(root: Path) -> Path | None:
    """Resolved common git directory for *root*, or ``None`` outside git."""
    res = git.call(root, "rev-parse", "--git-common-dir")
    if res.code != 0 or not res.stdout.strip():
        return None
    raw = Path(res.stdout.strip())
    return (raw if raw.is_absolute() else (root / raw)).resolve()


def _lease_prefix(common_dir: Path) -> str:
    """Stable 16-hex-character filename prefix for *common_dir*'s active leases."""
    return hashlib.sha256(str(common_dir.resolve()).encode("utf-8")).hexdigest()[:16]


def _pid_alive(pid: int) -> bool:
    """Whether process *pid* currently exists on this machine."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _other_live_leases(common_dir: Path, cache_dir: Path) -> bool:
    """Whether another live process holds an active lease for *common_dir*.

    Stale lease files for dead processes are unlinked as a side effect.
    """
    lease_dir = cache_dir / "git-active"
    if not lease_dir.is_dir():
        return False
    prefix = f"{_lease_prefix(common_dir)}-"
    me = os.getpid()
    found_live = False
    for entry in lease_dir.iterdir():
        if not entry.name.startswith(prefix):
            continue
        suffix = entry.name[len(prefix) :]
        if not suffix.isdigit():
            continue
        pid = int(suffix)
        if pid == me:
            continue
        if _pid_alive(pid):
            found_live = True
        else:
            with suppress(OSError):
                entry.unlink(missing_ok=True)
    return found_live


def _objects_disk_bytes(objects_dir: Path) -> int:
    """Total on-disk bytes of pack files and loose objects in *objects_dir*."""
    if not objects_dir.is_dir():
        return 0
    total = 0
    pack_dir = objects_dir / "pack"
    if pack_dir.is_dir():
        try:
            with os.scandir(pack_dir) as entries:
                for entry in entries:
                    if entry.name.endswith(".pack") and entry.is_file():
                        total += entry.stat().st_size
        except OSError:
            pass
    try:
        with os.scandir(objects_dir) as entries:
            for entry in entries:
                name = entry.name
                if (
                    len(name) == 2
                    and all(c in "0123456789abcdef" for c in name)
                    and entry.is_dir()
                ):
                    try:
                        with os.scandir(entry.path) as loose:
                            for item in loose:
                                if item.is_file():
                                    total += item.stat().st_size
                    except OSError:
                        pass
    except OSError:
        pass
    return total


def _reachable_disk_bytes(root: Path) -> int | None:
    """On-disk bytes of all objects reachable from ``--all``, or ``None`` on error."""
    rev = git.call(root, "rev-list", "--objects", "--all")
    if rev.code != 0:
        return None
    oids = "\n".join(
        line.split()[0] for line in rev.stdout.splitlines() if line.strip()
    )
    if not oids:
        return 0
    cat = git.call(
        root, "cat-file", "--batch-check=%(objectsize:disk)", input=oids + "\n"
    )
    if cat.code != 0:
        return None
    total = 0
    for line in cat.stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        if not text.isdigit():
            return None
        total += int(text)
    return total


def _worktree_gitdirs(root: Path, common_dir: Path) -> list[Path] | None:
    """Every gitdir of *root* and its linked worktrees, or ``None`` on error."""
    listed = git.call(root, "worktree", "list", "--porcelain")
    if listed.code != 0:
        return None
    dirs: set[Path] = {common_dir}
    worktrees_dir = common_dir / "worktrees"
    if worktrees_dir.is_dir():
        try:
            for entry in worktrees_dir.iterdir():
                if entry.is_dir():
                    dirs.add(entry.resolve())
        except OSError:
            return None
    for line in listed.stdout.splitlines():
        if not line.startswith("worktree "):
            continue
        wt_path = Path(line.removeprefix("worktree ").strip())
        dot_git = wt_path / ".git"
        if dot_git.is_file():
            try:
                content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if content.startswith("gitdir:"):
                raw = Path(content.removeprefix("gitdir:").strip())
                resolved = (raw if raw.is_absolute() else (wt_path / raw)).resolve()
                dirs.add(resolved)
        elif dot_git.is_dir():
            dirs.add(dot_git.resolve())
    return sorted(dirs)


def _dir_has_lock(directory: Path) -> bool:
    """Whether *directory* directly contains any ``*.lock`` file."""
    if not directory.is_dir():
        return False
    try:
        with os.scandir(directory) as entries:
            return any(entry.name.endswith(".lock") for entry in entries)
    except OSError:
        return True


def _has_any_lock(common_dir: Path, gitdirs: list[Path]) -> bool:
    """Whether ``gc.pid`` or any ``*.lock`` file indicates active git work."""
    if (common_dir / "gc.pid").exists():
        return True
    if _dir_has_lock(common_dir / "objects" / "pack"):
        return True
    refs_dir = common_dir / "refs"
    if refs_dir.is_dir():
        try:
            for _dirpath, _dirnames, filenames in os.walk(refs_dir):
                if any(name.endswith(".lock") for name in filenames):
                    return True
        except OSError:
            return True
    return any(_dir_has_lock(gitdir) for gitdir in gitdirs)


def _is_checkout_idle(root: Path, common_dir: Path, cache_dir: Path) -> bool:
    """Whether *root* and every linked worktree are completely idle for repacking."""
    if _other_live_leases(common_dir, cache_dir):
        return False
    gitdirs = _worktree_gitdirs(root, common_dir)
    if gitdirs is None:
        return False
    if _has_any_lock(common_dir, gitdirs):
        return False
    for gitdir in gitdirs:
        if any((gitdir / marker).exists() for marker in _WORKTREE_BUSY_MARKERS):
            return False
    return True


def prune_unreachable_objects(
    root: Path, *, dry_run: bool, cache_dir: Path | None = None
) -> list[str]:
    """Prune stale unreachable ``.git/objects`` cruft when the repository is idle.

    Skips immediately without running ``rev-list`` whenever total on-disk
    object storage is below `CRUFT_MIN_OBJECTS_BYTES`. Defers silently whenever
    another live process holds an active lease, a git lock or ``gc.pid`` exists,
    or any linked worktree is mid-merge, rebase, or cherry-pick. Never expires
    reflogs and preserves unreachable objects newer than 24 hours.
    """
    common_dir = _common_git_dir(root)
    if common_dir is None:
        return []
    objects_dir = common_dir / "objects"
    total_bytes = _objects_disk_bytes(objects_dir)
    if total_bytes < CRUFT_MIN_OBJECTS_BYTES:
        return []
    reachable_bytes = _reachable_disk_bytes(root)
    if reachable_bytes is None:
        return []
    unreachable_bytes = max(0, total_bytes - reachable_bytes)
    threshold = max(
        CRUFT_MIN_UNREACHABLE_BYTES, CRUFT_REACHABLE_MULTIPLIER * reachable_bytes
    )
    if unreachable_bytes <= threshold:
        return []
    if cache_dir is None:
        from livery.footman import cache_dir as footman_cache_dir

        cache_dir = footman_cache_dir()
    if not _is_checkout_idle(root, common_dir, cache_dir):
        return []
    if dry_run:
        return [
            f"git objects: would prune ~{unreachable_bytes / _MIB:.1f} MiB"
            " of unreachable cruft"
        ]
    repacked = git.call(
        root, "repack", "--cruft", "--cruft-expiration=24.hours.ago", "-d", "-q"
    )
    if repacked.code != 0:
        return []
    git.call(root, "prune", "--expire=24.hours.ago")
    after_bytes = _objects_disk_bytes(objects_dir)
    reclaimed = max(0, total_bytes - after_bytes)
    return [f"git objects: pruned {reclaimed / _MIB:.1f} MiB of unreachable cruft"]


def sweep(
    *, data_dir: Path, config_dir: Path, dry_run: bool, now: datetime, **facts: Any
) -> list[str]:
    """The base workshop's sweep, footman's sweeper contract; the lines to print.

    The state store's series are the checkout's: the one above the
    working directory, or the ``root`` among *facts* when one is
    given, ``None`` for no checkout at all.
    """
    del data_dir
    from livery.workshop._extensions import workspace_root

    root = facts["root"] if "root" in facts else workspace_root()
    cache_dir = facts.get("cache_dir")
    lines = sweep_store(root, dry_run=dry_run, now=now, cache_dir=cache_dir)
    lines += report_config(config_dir)
    return lines


def sweep_store(
    root: Path | None,
    *,
    dry_run: bool,
    now: datetime,
    cache_dir: Path | None = None,
) -> list[str]:
    """Bound every declared series of the state store in the run's scope; the lines."""
    from contextlib import nullcontext

    from livery.git import remote_snapshot
    from livery.git import sweep as sweep_series
    from livery.workshop._ci_context import run_context, state_store
    from livery.workshop._proved import sweep_proved_store
    from livery.workshop._series import declared
    from livery.workshop._traces import LEGACY_ABOUT

    if root is None:
        return ["state store: no checkout here; nothing swept"]
    remote = run_context() is not None
    target_store = state_store(root)
    # One listing of the remote namespace; each sweep fetches only the refs it
    # actually inspects instead of pulling every proved-parts blob upfront.
    scope = remote_snapshot(target_store) if remote else nullcontext()
    with scope:
        lines = sweep_series(
            target_store, declared(root), remote=remote, dry_run=dry_run, now=now
        )
        if remote and LEGACY_ABOUT.listed(target_store):
            lines += sweep_series(
                target_store,
                (LEGACY_ABOUT,),
                remote=True,
                dry_run=dry_run,
                now=now,
            )
        if remote:
            from livery.workshop._metrics import SERIES as METRICS_SERIES
            from livery.workshop._metrics import compact_legacy_metrics

            remote_refs = git.list_refs(target_store, git.NAMESPACE)
            if remote_refs and METRICS_SERIES.ref in remote_refs:
                lines += compact_legacy_metrics(
                    root, dry_run=dry_run, store=target_store
                )
        lines += sweep_proved_store(root, remote=remote, dry_run=dry_run, now=now)
    result = [f"state store: {line.strip()}" for line in lines]
    if not remote:
        result += prune_unreachable_objects(root, dry_run=dry_run, cache_dir=cache_dir)
    return result


def report_config(config_dir: Path) -> list[str]:
    """Name what sits in the config directory beside the user's own files."""
    from livery.footman import tasks_file_name

    if not config_dir.is_dir():
        return []
    own = {*CONFIG_OWN, tasks_file_name()}
    foreign = sorted(p.name for p in config_dir.iterdir() if p.name not in own)
    if not foreign:
        return []
    return [
        f"config: {name} is not the config, the tasks file, or the shared env;"
        " yours to remove"
        for name in foreign
    ]
