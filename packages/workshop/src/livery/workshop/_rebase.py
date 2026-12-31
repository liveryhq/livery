"""``fm rebase``: rebase the current feature branch with generated-file auto-heal.

Rebases the current feature branch onto ``origin/<base>`` (default ``main``).
When any commit hits conflicts, every conflicted path is classified as
generated (``.workshop-rendered`` manifests, kept files managed by any
``.workshop-rendered``, emitted workshop artifacts such as CI workflows,
``CODEOWNERS``, and ``.workshop-governance.toml``, plus ``uv.lock``) or
authored (everything else). Generated conflicts are regenerated offline and
staged even when authored conflicts exist alongside them. When zero conflicts
remain, the rebase continues automatically (with ``GIT_EDITOR=true``); when
any authored or unregenerable conflict remains, the rebase pauses cleanly with
the auto-resolved generated files already staged and lists only the remaining
conflicts. Never auto-pushes or auto-arms.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, Literal

import livery.footman as footman
from livery import git
from livery.footman import Failed, doc, fail, task
from livery.workshop._contract import CONTRACT
from livery.workshop._extensions import workspace_root
from livery.workshop._shipped_files import PROJECT_FILE
from livery.workshop._toml import TOMLDecodeError, open_toml

if TYPE_CHECKING:
    from livery.workshop._queries import WorkspaceLock


@dataclass(frozen=True)
class ConflictStep:
    """Result of resolving generated conflicts for one stopped rebase commit.

    Attributes:
        resolved: Generated paths that were auto-resolved and staged.
        skipped: Pairs of ``(path, reason)`` for generated paths that could
            not be regenerated (for example because ``workshop.toml`` or
            ``pyproject.toml`` has an unresolved conflict).
        authored: Conflicted paths owned by the author, untouched.
    """

    resolved: tuple[str, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()
    authored: tuple[str, ...] = ()


@dataclass(frozen=True)
class RebaseResult:
    """Outcome of a ``rebase_branch`` run.

    Attributes:
        status: ``"up_to_date"`` when already current, ``"completed"`` when
            the rebase finished cleanly, or ``"stopped"`` when paused on
            remaining conflicts.
        branch: The feature branch being rebased.
        onto: The target ref (``origin/<base>``).
        auto_resolved: Unique generated paths auto-resolved across the rebase.
        remaining_conflicts: Unmerged paths still waiting on the user when
            ``status == "stopped"``.
        skipped_generated: Pairs of ``(path, reason)`` for generated paths
            skipped during conflict resolution.
    """

    status: Literal["up_to_date", "completed", "stopped"]
    branch: str
    onto: str
    auto_resolved: tuple[str, ...] = ()
    remaining_conflicts: tuple[str, ...] = ()
    skipped_generated: tuple[tuple[str, str], ...] = ()


def _git_path(root: Path, name: str) -> Path:
    """Resolve a git metadata path (worktree-safe via ``rev-parse --git-path``)."""
    raw = git.run(root, "rev-parse", "--git-path", name).strip()
    path = Path(raw)
    return path if path.is_absolute() else root / path


def _rebase_in_progress(root: Path) -> bool:
    """Whether *root* (including a linked worktree) has a rebase in progress."""
    return (
        _git_path(root, "rebase-merge").exists()
        or _git_path(root, "rebase-apply").exists()
    )


def merge_in_progress(root: Path) -> bool:
    """Whether *root* (including a linked worktree) has a merge in progress."""
    return _git_path(root, "MERGE_HEAD").is_file()


_merge_in_progress = merge_in_progress


def _in_progress_rebase_branch(root: Path) -> str:
    """The branch name recorded for an in-progress rebase, or '(rebase)'."""
    for state_dir in ("rebase-merge", "rebase-apply"):
        head_name = _git_path(root, f"{state_dir}/head-name")
        if head_name.is_file():
            raw = head_name.read_text(encoding="utf-8").strip()
            return raw.removeprefix("refs/heads/") or "(rebase)"
    return "(rebase)"


def _in_progress_rebase_onto(root: Path) -> str:
    """The target commit recorded for an in-progress rebase, or 'base'."""
    for state_dir in ("rebase-merge", "rebase-apply"):
        onto = _git_path(root, f"{state_dir}/onto")
        if onto.is_file():
            raw = onto.read_text(encoding="utf-8").strip()
            if raw:
                return raw[:12]
    return "base"


def _manifest_paths(root: Path, unmerged: Sequence[str]) -> list[str]:
    """Every ``.workshop-rendered`` path tracked in *root* or listed in *unmerged*."""
    from livery.workshop._fragment_engine import RENDERED_MANIFEST

    found: set[str] = set()
    tracked = git.run(root, "ls-files")
    for line in tracked.splitlines():
        if line and PurePosixPath(line).name == RENDERED_MANIFEST:
            found.add(line)
    for path in unmerged:
        if PurePosixPath(path).name == RENDERED_MANIFEST:
            found.add(path)
    if (root / RENDERED_MANIFEST).is_file():
        found.add(RENDERED_MANIFEST)
    return sorted(found)


def _managed_rendered_paths(
    root: Path, unmerged: Sequence[str]
) -> tuple[set[str], dict[str, str]]:
    """Every kept rendered path across all ``.workshop-rendered`` manifests.

    Written-once ``$once`` entries are excluded because they are author-owned
    after creation. For a conflicted manifest, stages 1, 2, and 3 are unioned
    so paths added on either side are still recognised as generated.

    Returns:
        ``(managed_paths, manifest_of)`` mapping each managed repo-relative
        path to the repo-relative ``.workshop-rendered`` manifest that tracks it.
    """
    from livery.workshop._fragment_engine import read_receipts, receipts_book_from

    unmerged_set = set(unmerged)
    managed: set[str] = set()
    manifest_of: dict[str, str] = {}
    for mpath in _manifest_paths(root, unmerged):
        parent = PurePosixPath(mpath).parent.as_posix()
        prefix = "" if parent in ("", ".") else f"{parent}/"
        keys: set[str] = set()
        if mpath in unmerged_set:
            for stage in (1, 2, 3):
                book = receipts_book_from(git.staged_text(root, mpath, stage))
                keys.update(book.rendered.keys())
        else:
            keys.update(read_receipts((root / mpath).parent).rendered.keys())
        for name in keys:
            rel = f"{prefix}{name}"
            managed.add(rel)
            manifest_of[rel] = mpath
    return managed, manifest_of


def _contract_conflicts(root: Path, unmerged: Sequence[str]) -> list[str]:
    """Conflicted or unparseable ``workshop.toml`` files in *root*."""
    broken: set[str] = {p for p in unmerged if PurePosixPath(p).name == CONTRACT}
    tracked = git.run(root, "ls-files")
    candidates = {
        line for line in tracked.splitlines() if PurePosixPath(line).name == CONTRACT
    }
    if (root / CONTRACT).is_file():
        candidates.add(CONTRACT)
    for rel in sorted(candidates):
        if rel in broken:
            continue
        target = root / rel
        if not target.is_file():
            continue
        try:
            open_toml(target).to_dict()
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            broken.add(rel)
    return sorted(broken)


def _toml_manifest_conflicts(
    root: Path, filename: str, remaining_unmerged: Sequence[str]
) -> list[str]:
    """Conflicted or unparseable TOML manifests named *filename* in *root*."""
    broken: set[str] = {
        p for p in remaining_unmerged if PurePosixPath(p).name == filename
    }
    tracked = git.run(root, "ls-files")
    candidates = {
        line for line in tracked.splitlines() if PurePosixPath(line).name == filename
    }
    if (root / filename).is_file():
        candidates.add(filename)
    for rel in sorted(candidates):
        if rel in broken:
            continue
        target = root / rel
        if not target.is_file():
            continue
        try:
            open_toml(target).to_dict()
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            broken.add(rel)
    return sorted(broken)


def _pyproject_conflicts(root: Path, remaining_unmerged: Sequence[str]) -> list[str]:
    """Conflicted or unparseable project manifests in *root*."""
    return _toml_manifest_conflicts(root, PROJECT_FILE, remaining_unmerged)


def _extension_locks(root: Path, *, contract_ok: bool) -> tuple[WorkspaceLock, ...]:
    """Registered `WorkspaceLock` handlers active for *root*."""
    if not contract_ok or not (root / CONTRACT).is_file():
        return ()
    from livery.workshop._queries import WORKSPACE_LOCKS, answer

    try:
        return answer(root, WORKSPACE_LOCKS)
    except Exception:
        return ()


def _emitted_generated_paths(
    root: Path, unmerged: Sequence[str], *, contract_ok: bool
) -> set[str]:
    """Emitted workshop paths (CI workflows, CODEOWNERS, governance manifest)."""
    from livery.workshop._ci_generate import GENERATED_MARK, retired_files
    from livery.workshop._governance import GOVERNANCE_MANIFEST
    from livery.workshop._provenance import emitted_paths

    found: set[str] = set()
    if contract_ok:
        try:
            found.update(emitted_paths(root))
            found.update(p.relative_to(root).as_posix() for p in retired_files(root))
            return found
        except Exception:
            pass
    for path in unmerged:
        if path == GOVERNANCE_MANIFEST:
            found.add(path)
            continue
        for stage in (2, 3):
            text = git.staged_text(root, path, stage)
            if text.startswith(GENERATED_MARK):
                found.add(path)
                break
    return found


def _merge_file_regions(root: Path, path: str) -> tuple[bool, dict[str, str]]:
    """Three-way merge user-owned ``workshop:region`` blocks in *path*.

    Returns:
        ``(ok, merged_regions)``. ``ok`` is False when both sides edited the
        same user-owned region differently, signalling an authored conflict.
    """
    from livery.workshop._regions import regions_in

    base_r = {r.name: r.content for r in regions_in(git.staged_text(root, path, 1))}
    ours_r = {r.name: r.content for r in regions_in(git.staged_text(root, path, 2))}
    theirs_r = {r.name: r.content for r in regions_in(git.staged_text(root, path, 3))}
    names = sorted({*ours_r, *theirs_r})
    if not names:
        return True, {}
    merged: dict[str, str] = {}
    for name in names:
        was = base_r.get(name, "")
        mine = ours_r.get(name, "")
        yours = theirs_r.get(name, "")
        if mine == yours or yours == was:
            merged[name] = mine
        elif mine == was:
            merged[name] = yours
        else:
            return False, {}
    return True, merged


def _splice_region_contents(text: str, kept: Mapping[str, str]) -> str:
    """Replace each region's body in *text* with its value from *kept*."""
    from livery.workshop._regions import regions_in

    if not kept:
        return text
    lines = text.split("\n")
    out: list[str] = []
    cursor = 0
    for region in regions_in(text):
        out.extend(lines[cursor : region.first])
        body = kept.get(region.name, region.content)
        out.extend(body.split("\n")[:-1] if body else [])
        cursor = region.last - 1
    out.extend(lines[cursor:])
    return "\n".join(out)


def _checkout_clean_base(root: Path, path: str) -> None:
    """Place stage 2 (ours) on disk for *path*, falling back to stage 3."""
    if git.call(root, "cat-file", "-e", f":2:{path}").code == 0:
        git.run(root, "checkout", "--ours", "--", path)
    elif git.call(root, "cat-file", "-e", f":3:{path}").code == 0:
        git.run(root, "checkout", "--theirs", "--", path)
    else:
        (root / path).unlink(missing_ok=True)


def _restore_conflict(root: Path, path: str) -> None:
    """Recreate git's conflict markers on disk for an unstaged unmerged *path*."""
    git.call(root, "checkout", "--merge", "--", path)


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _compute_emitted(root: Path) -> tuple[dict[str, bytes], set[str]]:
    """Compute emitted artifact bytes and retired paths without writing to disk."""
    from livery.workshop._ci_generate import generated_files, retired_files
    from livery.workshop._governance import (
        GOVERNANCE_MANIFEST,
        codeowners_file,
        governance_manifest_file,
    )
    from livery.workshop._provenance import generated_header

    emitted: dict[str, bytes] = {
        path.relative_to(root).as_posix(): _lf(content.encode())
        for path, content in generated_files(root).items()
    }
    retired: set[str] = {p.relative_to(root).as_posix() for p in retired_files(root)}
    rendered_owners = codeowners_file(root)
    if rendered_owners is not None:
        emitted[rendered_owners.path] = _lf(
            (generated_header("#") + rendered_owners.content).encode()
        )
    rendered_manifest = governance_manifest_file(root)
    if rendered_manifest is not None:
        emitted[GOVERNANCE_MANIFEST] = _lf(
            (generated_header("#") + rendered_manifest).encode()
        )
    elif (root / GOVERNANCE_MANIFEST).is_file():
        retired.add(GOVERNANCE_MANIFEST)
    return emitted, retired


def _write_and_record_generated(
    root: Path,
    targets: Sequence[str],
    manifest_of: Mapping[str, str],
) -> tuple[list[str], list[tuple[str, str]], set[str]]:
    """Regenerate only *targets* in *root*, returning resolved/skipped/manifests."""
    from livery.workshop._fragment_engine import (
        _owned,  # pyright: ignore[reportPrivateUsage]
        read_receipts,
        receipt_of,
        write_receipts,
    )
    from livery.workshop._shipped_files import outputs

    resolved: list[str] = []
    skipped: list[tuple[str, str]] = []
    dirty_manifests: set[str] = set()
    try:
        emitted, retired = _compute_emitted(root)
        planned = {
            output.path: output
            for output in outputs(root)
            if not output.local and not output.once
        }
    except Exception as error:
        reason = f"workshop render failed ({error})"
        for path in targets:
            _restore_conflict(root, path)
            skipped.append((path, reason))
        return resolved, skipped, dirty_manifests

    written_any = False
    for pass_index in range(2):
        if pass_index == 1:
            if not written_any:
                break
            try:
                emitted, retired = _compute_emitted(root)
                planned = {
                    output.path: output
                    for output in outputs(root)
                    if not output.local and not output.once
                }
            except Exception:
                break
        written_any = False
        for path in targets:
            target = root / path
            if path in emitted:
                body = emitted[path]
                if not target.is_file() or _lf(target.read_bytes()) != body:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(body)
                    written_any = True
                if pass_index == 0:
                    resolved.append(path)
            elif path in planned:
                body = _lf(planned[path].body)
                if not target.is_file() or _lf(target.read_bytes()) != body:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(body)
                    written_any = True
                if pass_index == 0:
                    resolved.append(path)
            elif path in retired:
                if target.is_file():
                    target.unlink()
                    written_any = True
                if pass_index == 0:
                    resolved.append(path)
            elif pass_index == 0:
                _restore_conflict(root, path)
                skipped.append((path, "no current workshop renderer owns this path"))

    for path in resolved:
        git.add(root, path)
        mpath = manifest_of.get(path)
        if mpath is None:
            continue
        manifest_dir = (root / mpath).parent
        prefix = PurePosixPath(mpath).parent.as_posix()
        key = path if prefix in ("", ".") else path.removeprefix(f"{prefix}/")
        book = read_receipts(manifest_dir)
        target = root / path
        if target.is_file():
            digest = (
                _owned(_lf(planned[path].body))
                if path in planned
                else receipt_of(target)
            )
            if digest is not None and book.rendered.get(key) != digest:
                book.rendered[key] = digest
                write_receipts(manifest_dir, book)
                dirty_manifests.add(mpath)
        elif key in book.rendered:
            del book.rendered[key]
            write_receipts(manifest_dir, book)
            dirty_manifests.add(mpath)
    return resolved, skipped, dirty_manifests


def _is_manifest_path(path: str) -> bool:
    """Whether *path* is a root or member ``pyproject.toml`` manifest."""
    return PurePosixPath(path).name == PROJECT_FILE


def _is_manifest_or_lock(path: str) -> bool:
    """Whether *path* is ``uv.lock`` or any ``pyproject.toml`` manifest."""
    return path == "uv.lock" or _is_manifest_path(path)


def _staged_manifests_changed(root: Path, filename: str = PROJECT_FILE) -> bool:
    """Whether any manifest named *filename* has staged changes in the index."""
    res = git.call(root, "diff", "--cached", "--name-only")
    if res.code != 0:
        return False
    return any(
        PurePosixPath(line).name == filename for line in res.stdout.splitlines() if line
    )


def _both_sides_touched_lock_or_manifest(
    root: Path,
    merge_base: str,
    ours: str,
    theirs: str,
    *,
    lock_file: str = "uv.lock",
    manifest_name: str = PROJECT_FILE,
) -> bool:
    """Whether both sides changed *manifest_name* or *lock_file* since *merge_base*."""
    if not merge_base or merge_base in (ours, theirs):
        return False
    ours_res = git.call(root, "diff", "--name-only", merge_base, ours)
    theirs_res = git.call(root, "diff", "--name-only", merge_base, theirs)
    if ours_res.code != 0 or theirs_res.code != 0:
        return False
    ours_hit = any(
        line == lock_file or PurePosixPath(line).name == manifest_name
        for line in ours_res.stdout.splitlines()
        if line
    )
    if not ours_hit:
        return False
    return any(
        line == lock_file or PurePosixPath(line).name == manifest_name
        for line in theirs_res.stdout.splitlines()
        if line
    )


def _both_sides_touched_manifests(
    root: Path, merge_base: str, ours: str, theirs: str
) -> bool:
    """Whether both sides changed manifests or ``uv.lock`` since *merge_base*."""
    return _both_sides_touched_lock_or_manifest(root, merge_base, ours, theirs)


def _is_generated_trigger(path: str) -> bool:
    """Whether editing *path* can affect workshop-emitted CI or governance files."""
    name = PurePosixPath(path).name
    if name in (
        "workshop.toml",
        PROJECT_FILE,
        "uv.lock",
        ".repo.shared.env",
        "governance.toml",
        "CODEOWNERS",
        ".workshop-rendered",
        "setup.sh",
        ".gitlab-ci.yml",
        "extension.toml",
    ):
        return True
    if path.startswith((".github/workflows/", ".gitea/workflows/", ".workshop-pins/")):
        return True
    return path.startswith(
        (
            "packages/workshop/",
            "packages/forge/",
            "packages/toolroom/",
            "packages/extensions/",
        )
    )


def _both_sides_touched_generated_triggers(
    root: Path, merge_base: str, ours: str, theirs: str
) -> bool:
    """Whether both sides changed generated inputs, outputs, or generators."""
    if not merge_base or merge_base in (ours, theirs):
        return False
    ours_res = git.call(root, "diff", "--name-only", merge_base, ours)
    theirs_res = git.call(root, "diff", "--name-only", merge_base, theirs)
    if ours_res.code != 0 or theirs_res.code != 0:
        return False
    ours_hit = any(
        _is_generated_trigger(line) for line in ours_res.stdout.splitlines() if line
    )
    if not ours_hit:
        return False
    return any(
        _is_generated_trigger(line) for line in theirs_res.stdout.splitlines() if line
    )


def _refresh_generated_after_clean_merge(
    root: Path,
    *,
    merge_base: str,
    ours: str,
    theirs: str,
    auto_resolved: Sequence[str],
) -> tuple[str, ...]:
    """Refresh and amend drifted emitted CI/governance files after a clean merge."""
    if not (root / "workshop.toml").is_file():
        return tuple(auto_resolved)
    if not _both_sides_touched_generated_triggers(root, merge_base, ours, theirs):
        return tuple(auto_resolved)
    try:
        emitted, retired = _compute_emitted(root)
    except Exception:
        return tuple(auto_resolved)
    if not any((root / path).is_file() for path in emitted):
        return tuple(auto_resolved)
    refreshed: list[str] = []
    for path, body in sorted(emitted.items()):
        target = root / path
        if not target.is_file() or _lf(target.read_bytes()) != body:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            git.add(root, path)
            refreshed.append(path)
    for path in sorted(retired):
        target = root / path
        if target.is_file():
            target.unlink()
            git.run(root, "rm", "--cached", "--ignore-unmatch", path)
            refreshed.append(path)
    if refreshed:
        git.run(
            root,
            "commit",
            "--amend",
            "--no-edit",
            env={**os.environ, "GIT_EDITOR": "true"},
        )
        print(f"  refreshed generated file(s) after merge: {', '.join(refreshed)}")
        return tuple(dict.fromkeys((*auto_resolved, *refreshed)))
    return tuple(auto_resolved)


def _refresh_lock_after_clean_merge(
    root: Path,
    *,
    merge_base: str,
    ours: str,
    theirs: str,
    offline: bool,
    auto_resolved: Sequence[str],
) -> tuple[str, ...]:
    """Refresh and amend ``uv.lock`` when a clean merge combined both sides."""
    from livery.workshop._uv import run_uv

    resolved_list = list(auto_resolved)
    if (
        "uv.lock" not in resolved_list
        and (root / "uv.lock").is_file()
        and _both_sides_touched_manifests(root, merge_base, ours, theirs)
    ):
        bad_pyprojects = _pyproject_conflicts(root, ())
        if bad_pyprojects:
            listed = ", ".join(bad_pyprojects)
            fail(f"cannot refresh uv.lock: {listed} is not valid TOML")
        lock_path = root / "uv.lock"
        before_lock = lock_path.read_bytes()
        uv_args = ("lock", "--offline") if offline else ("lock",)
        try:
            run_uv(*uv_args, root=root)
        except Failed:
            lock_path.write_bytes(before_lock)
            raise
        if lock_path.read_bytes() != before_lock:
            git.add(root, "uv.lock")
            git.run(
                root,
                "commit",
                "--amend",
                "--no-edit",
                env={**os.environ, "GIT_EDITOR": "true"},
            )
            print("  refreshed uv.lock to match merged pyproject.toml")
            resolved_list.append("uv.lock")

    for handler in _extension_locks(root, contract_ok=True):
        lf = handler.lock_file
        mf = handler.manifest_name
        if lf in resolved_list or not (root / lf).is_file():
            continue
        if not _both_sides_touched_lock_or_manifest(
            root, merge_base, ours, theirs, lock_file=lf, manifest_name=mf
        ):
            continue
        bad_manifests = _toml_manifest_conflicts(root, mf, ())
        if bad_manifests:
            fail(f"cannot refresh {lf}: {', '.join(bad_manifests)} is not valid TOML")
        ext_lock_path = root / lf
        before_ext = ext_lock_path.read_bytes()
        try:
            handler.write(root, offline=offline)
        except Failed:
            ext_lock_path.write_bytes(before_ext)
            raise
        if ext_lock_path.read_bytes() != before_ext:
            git.add(root, lf)
            git.run(
                root,
                "commit",
                "--amend",
                "--no-edit",
                env={**os.environ, "GIT_EDITOR": "true"},
            )
            print(f"  refreshed {lf} to match merged {mf}")
            resolved_list.append(lf)

    return tuple(dict.fromkeys(resolved_list))


def resolve_generated_conflicts(
    root: Path, unmerged: Sequence[str], *, offline: bool = False
) -> ConflictStep:
    """Classify *unmerged* paths and auto-resolve every generated conflict.

    Authored conflicts are never modified or staged. When ``workshop.toml``
    itself has an unresolved conflict, files that depend on parsing it are
    skipped with an explanation rather than crashing. When ``uv.lock``
    conflicts, ``uv lock`` runs only if every ``pyproject.toml`` is clean
    and parseable.
    """
    from livery.workshop._fragment_engine import (
        RENDERED_MANIFEST,
        Receipts,
        merge_receipt_books,
        receipts_book_from,
        write_receipts,
    )
    from livery.workshop._uv import run_uv

    unmerged_set = set(unmerged)
    contract_bad = _contract_conflicts(root, unmerged)
    managed_rendered, manifest_of = _managed_rendered_paths(root, unmerged)
    emitted_set = _emitted_generated_paths(root, unmerged, contract_ok=not contract_bad)

    receipt_conflicts = [
        path for path in unmerged if PurePosixPath(path).name == RENDERED_MANIFEST
    ]
    lock_conflict = "uv.lock" in unmerged_set
    ext_locks = _extension_locks(root, contract_ok=not contract_bad)
    ext_lock_files = {h.lock_file for h in ext_locks}

    generated_content: list[str] = []
    merged_regions_by_path: dict[str, dict[str, str]] = {}
    authored: list[str] = []
    for path in unmerged:
        if path in receipt_conflicts or path == "uv.lock" or path in ext_lock_files:
            continue
        if path in managed_rendered or path in emitted_set:
            ok, regions = _merge_file_regions(root, path)
            if not ok:
                authored.append(path)
            else:
                generated_content.append(path)
                if regions:
                    merged_regions_by_path[path] = regions
        else:
            authored.append(path)

    resolved: list[str] = []
    skipped: list[tuple[str, str]] = []

    if contract_bad:
        reason = f"{', '.join(contract_bad)} has an unresolved conflict"
        for path in generated_content:
            skipped.append((path, reason))
        skipped_set = {path for path, _ in skipped}
        for mpath in receipt_conflicts:
            has_skipped_entry = any(
                manifest_of.get(path) == mpath for path in skipped_set
            )
            if has_skipped_entry:
                skipped.append((mpath, reason))
                continue
            directory = (root / mpath).parent
            merged = merge_receipt_books(
                *(
                    receipts_book_from(git.staged_text(root, mpath, stage))
                    for stage in (1, 2, 3)
                ),
                beside=directory,
            )
            write_receipts(directory, merged)
            git.add(root, mpath)
            resolved.append(mpath)
    else:
        # Read all conflicted receipt stages before staging any files.
        receipt_stages: dict[str, tuple[Receipts, Receipts, Receipts]] = {
            mpath: (
                receipts_book_from(git.staged_text(root, mpath, 1)),
                receipts_book_from(git.staged_text(root, mpath, 2)),
                receipts_book_from(git.staged_text(root, mpath, 3)),
            )
            for mpath in receipt_conflicts
        }
        for path in generated_content:
            _checkout_clean_base(root, path)
            path_regions = merged_regions_by_path.get(path)
            if path_regions and (root / path).is_file():
                current_text = (root / path).read_text(encoding="utf-8")
                (root / path).write_text(
                    _splice_region_contents(current_text, path_regions),
                    encoding="utf-8",
                    newline="\n",
                )
        for mpath, books in receipt_stages.items():
            directory = (root / mpath).parent
            merged = merge_receipt_books(*books, beside=directory)
            write_receipts(directory, merged)

        gen_resolved, gen_skipped, dirty_manifests = (
            _write_and_record_generated(root, generated_content, manifest_of)
            if generated_content
            else ([], [], set())
        )
        resolved.extend(gen_resolved)
        skipped.extend(gen_skipped)
        skipped_set = {path for path, _ in gen_skipped}

        for mpath in receipt_conflicts:
            if any(manifest_of.get(path) == mpath for path in skipped_set):
                _restore_conflict(root, mpath)
                skipped.append(
                    (mpath, "depends on a generated file that could not be regenerated")
                )
                continue
            git.add(root, mpath)
            resolved.append(mpath)
        for mpath in sorted(dirty_manifests):
            if mpath not in receipt_conflicts:
                git.add(root, mpath)

    manifest_regenerated = any(_is_manifest_path(path) for path in resolved)
    manifest_staged = _staged_manifests_changed(root)
    manifest_skipped = any(_is_manifest_path(path) for path, _ in skipped)
    refresh_non_conflict_lock = (
        not lock_conflict
        and (root / "uv.lock").is_file()
        and not contract_bad
        and not manifest_skipped
        and (manifest_regenerated or manifest_staged)
    )

    if lock_conflict:
        bad_pyprojects = _pyproject_conflicts(root, git.unmerged_paths(root))
        if bad_pyprojects:
            skipped.append(
                (
                    "uv.lock",
                    f"{', '.join(bad_pyprojects)} has an unresolved conflict",
                )
            )
        else:
            _checkout_clean_base(root, "uv.lock")
            uv_args = ("lock", "--offline") if offline else ("lock",)
            try:
                run_uv(*uv_args, root=root)
            except Failed as error:
                _restore_conflict(root, "uv.lock")
                first_line = (
                    str(error).splitlines()[0] if str(error) else "uv lock failed"
                )
                skipped.append(("uv.lock", first_line))
            else:
                git.add(root, "uv.lock")
                resolved.append("uv.lock")
    elif refresh_non_conflict_lock:
        bad_pyprojects = _pyproject_conflicts(root, git.unmerged_paths(root))
        if bad_pyprojects:
            skipped.append(
                (
                    "uv.lock",
                    f"{', '.join(bad_pyprojects)} has an unresolved conflict",
                )
            )
        else:
            lock_path = root / "uv.lock"
            before_lock = lock_path.read_bytes()
            uv_args = ("lock", "--offline") if offline else ("lock",)
            try:
                run_uv(*uv_args, root=root)
            except Failed as error:
                lock_path.write_bytes(before_lock)
                first_line = (
                    str(error).splitlines()[0] if str(error) else "uv lock failed"
                )
                skipped.append(("uv.lock", first_line))
            else:
                if lock_path.read_bytes() != before_lock:
                    git.add(root, "uv.lock")
                    resolved.append("uv.lock")

    for handler in ext_locks:
        lf = handler.lock_file
        mf = handler.manifest_name
        ext_conflict = lf in unmerged_set
        mf_regenerated = any(PurePosixPath(p).name == mf for p in resolved)
        mf_staged = _staged_manifests_changed(root, mf)
        mf_skipped = any(PurePosixPath(p).name == mf for p, _ in skipped)
        refresh_ext = (
            not ext_conflict
            and (root / lf).is_file()
            and not contract_bad
            and not mf_skipped
            and (mf_regenerated or mf_staged)
        )
        if ext_conflict:
            bad_mf = _toml_manifest_conflicts(root, mf, git.unmerged_paths(root))
            if bad_mf:
                skipped.append((lf, f"{', '.join(bad_mf)} has an unresolved conflict"))
            else:
                _checkout_clean_base(root, lf)
                try:
                    handler.write(root, offline=offline)
                except Failed as error:
                    _restore_conflict(root, lf)
                    first_line = (
                        str(error).splitlines()[0]
                        if str(error)
                        else f"{lf} lock failed"
                    )
                    skipped.append((lf, first_line))
                else:
                    git.add(root, lf)
                    resolved.append(lf)
        elif refresh_ext:
            bad_mf = _toml_manifest_conflicts(root, mf, git.unmerged_paths(root))
            if bad_mf:
                skipped.append((lf, f"{', '.join(bad_mf)} has an unresolved conflict"))
            else:
                ext_path = root / lf
                before_ext = ext_path.read_bytes()
                try:
                    handler.write(root, offline=offline)
                except Failed as error:
                    ext_path.write_bytes(before_ext)
                    first_line = (
                        str(error).splitlines()[0]
                        if str(error)
                        else f"{lf} lock failed"
                    )
                    skipped.append((lf, first_line))
                else:
                    if ext_path.read_bytes() != before_ext:
                        git.add(root, lf)
                        resolved.append(lf)

    return ConflictStep(
        resolved=tuple(dict.fromkeys(resolved)),
        skipped=tuple(skipped),
        authored=tuple(authored),
    )


def _drive_rebase_loop(
    root: Path,
    branch: str,
    onto: str,
    stopped: git.GitError | None,
    *,
    offline: bool,
    resuming: bool = False,
) -> RebaseResult:
    """Drive a stopped or resuming rebase to completion or the next authored stop."""
    prog = footman.prog()
    all_resolved: list[str] = []
    pending = resuming or stopped is not None

    while pending:
        if not _rebase_in_progress(root):
            if stopped is not None:
                fail(f"the rebase stopped unexpectedly:\n{stopped}")
            break
        unmerged = git.unmerged_paths(root)
        if unmerged:
            step = resolve_generated_conflicts(root, unmerged, offline=offline)
            if step.resolved:
                print("  auto-resolved generated conflicts:")
                for path in step.resolved:
                    print(f"    {path}")
                all_resolved.extend(step.resolved)
            for path, reason in step.skipped:
                print(f"  skipped regenerating {path}: {reason}")
            remaining = tuple(git.unmerged_paths(root))
            if remaining:
                print(
                    f"  rebase paused on {branch} onto {onto}; resolve the"
                    " remaining conflicts:"
                )
                for path in remaining:
                    print(f"    {path}")
                print(
                    f"  then stage them (`git add <file>`), run"
                    f" `{prog} rebase --continue`"
                    f" (or `{prog} rebase --abort` to cancel), and submit with"
                    f" `{prog} submit --force --armed`."
                )
                return RebaseResult(
                    status="stopped",
                    branch=branch,
                    onto=onto,
                    auto_resolved=tuple(dict.fromkeys(all_resolved)),
                    remaining_conflicts=remaining,
                    skipped_generated=step.skipped,
                )
        elif stopped is not None:
            fail(f"the rebase stopped, and not on a conflict:\n{stopped}")

        # Zero conflicts remain: continue (or skip if the commit became empty).
        empty = git.call(root, "diff", "--cached", "--quiet").code == 0
        if empty:
            print("  commit became empty after regenerating generated files; skipped")
            action = ("rebase", "--skip")
        else:
            action = ("rebase", "--continue")
        try:
            git.run(
                root,
                *action,
                env={**os.environ, "GIT_EDITOR": "true"},
            )
        except git.GitError as error:
            stopped = error
            pending = True
            continue
        stopped = None
        pending = False

    print(f"  rebased {branch} onto {onto}")
    remote_exists = branch in git.remote_branches(root, "")
    if remote_exists:
        print(f"  next: `{prog} submit --force --armed` to update the pull request")
    else:
        print(f"  next: `{prog} submit --armed` when ready to open a pull request")
    return RebaseResult(
        status="completed",
        branch=branch,
        onto=onto,
        auto_resolved=tuple(dict.fromkeys(all_resolved)),
    )


def rebase_branch(
    root: Path, *, base: str = "main", offline: bool = False
) -> RebaseResult:
    """Rebase the current feature branch onto ``origin/<base>`` with auto-heal.

    Refuses cleanly on a detached HEAD, on ``main`` or *base*, on a reserved
    ``workflow/`` branch, on a dirty working tree, or when a rebase is already
    in progress. Never pushes or arms a pull request.
    """
    prog = footman.prog()
    if _rebase_in_progress(root):
        fail(
            f"a rebase is already in progress: finish it with"
            f" `{prog} rebase --continue` or cancel it with `{prog} rebase --abort`."
        )
    if _merge_in_progress(root):
        fail(
            f"a merge is already in progress: finish it with"
            f" `{prog} rebase --continue` (or `{prog} commit`), or"
            f" cancel it with `{prog} rebase --abort`."
        )
    branch = git.current_branch(root)
    if not branch or branch in ("main", base) or branch.startswith("workflow/"):
        fail(
            f"rebase moves a feature branch onto origin/{base}, and"
            f" you are on {branch or '(detached)'!r}."
        )
    if not git.is_clean(root):
        fail(
            "the working tree has uncommitted changes: commit or stash them"
            " before rebasing."
        )
    if not git.has_remote(root, "origin"):
        fail(f"no origin remote: cannot rebase {branch} onto origin/{base}.")
    if not offline:
        git.fetch(root)
    onto = f"origin/{base}"
    if git.call(root, "rev-parse", "--verify", onto).code != 0:
        fail(f"{onto} does not exist: fetch origin or check --base.")
    behind = git.run(root, "rev-list", "--count", f"{branch}..{onto}").strip()
    if behind == "0":
        print(f"  {branch} is already up to date with {onto}")
        return RebaseResult("up_to_date", branch, onto)

    before = git.head_sha(root)
    onto_sha = git.run(root, "rev-parse", onto).strip()
    mb_res = git.call(root, "merge-base", before, onto_sha)
    merge_base = mb_res.stdout.strip() if mb_res.code == 0 else ""

    stopped: git.GitError | None = None
    try:
        git.run(root, "rebase", onto)
    except git.GitError as error:
        stopped = error

    result = _drive_rebase_loop(root, branch, onto, stopped, offline=offline)
    if result.status == "completed":
        updated_resolved = _refresh_lock_after_clean_merge(
            root,
            merge_base=merge_base,
            ours=before,
            theirs=onto_sha,
            offline=offline,
            auto_resolved=result.auto_resolved,
        )
        updated_resolved = _refresh_generated_after_clean_merge(
            root,
            merge_base=merge_base,
            ours=before,
            theirs=onto_sha,
            auto_resolved=updated_resolved,
        )
        if updated_resolved != result.auto_resolved:
            return RebaseResult(
                status=result.status,
                branch=result.branch,
                onto=result.onto,
                auto_resolved=updated_resolved,
                remaining_conflicts=result.remaining_conflicts,
                skipped_generated=result.skipped_generated,
            )
    return result


def _has_conflict_markers(path: Path) -> bool:
    """Whether *path* still contains git 3-way conflict marker lines."""
    try:
        raw = path.read_bytes()
    except OSError:
        return True
    return any(
        line.startswith((b"<<<<<<< ", b"=======", b">>>>>>> ", b"||||||| "))
        for line in raw.splitlines()
    )


def _auto_stage_resolved_unmerged(root: Path) -> list[str]:
    """Stage unmerged paths whose working-tree file has no conflict markers."""
    staged: list[str] = []
    for rel in git.unmerged_paths(root):
        candidate = root / rel
        if candidate.is_file() and not _has_conflict_markers(candidate):
            git.add(root, rel)
            staged.append(rel)
    return staged


def _prepare_merge_index(
    root: Path, *, offline: bool = False
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Auto-heal generated conflicts and auto-stage resolved files for a merge.

    Runs a second generated-conflict pass when auto-staging resolved an
    authored contract or manifest that previously blocked regeneration
    (such as ``uv.lock`` or emitted workflow files).
    """
    all_resolved: list[str] = []
    skipped: tuple[tuple[str, str], ...] = ()

    unmerged = git.unmerged_paths(root)
    if unmerged:
        step = resolve_generated_conflicts(root, unmerged, offline=offline)
        if step.resolved:
            print("  auto-resolved generated conflicts:")
            for path in step.resolved:
                print(f"    {path}")
            all_resolved.extend(step.resolved)
        for path, reason in step.skipped:
            print(f"  skipped regenerating {path}: {reason}")
        skipped = step.skipped

    staged = _auto_stage_resolved_unmerged(root)
    if staged:
        unmerged_after = git.unmerged_paths(root)
        if unmerged_after:
            step2 = resolve_generated_conflicts(root, unmerged_after, offline=offline)
            if step2.resolved:
                print("  auto-resolved generated conflicts:")
                for path in step2.resolved:
                    print(f"    {path}")
                all_resolved.extend(step2.resolved)
            for path, reason in step2.skipped:
                print(f"  skipped regenerating {path}: {reason}")
            skipped = step2.skipped

    return (
        tuple(dict.fromkeys(all_resolved)),
        tuple(git.unmerged_paths(root)),
        skipped,
    )


def prepare_merge_commit(
    root: Path, *, offline: bool = False
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Prepare an in-progress merge for commit, returning ``(resolved, remaining)``.

    Auto-heals remaining generated conflicts and auto-stages working-tree files
    that are free of conflict markers; leaves any path still carrying conflict
    markers or unresolved stages in ``remaining``.
    """
    auto_resolved, remaining, _skipped = _prepare_merge_index(root, offline=offline)
    return auto_resolved, remaining


def _continue_merge(root: Path, *, offline: bool = False) -> RebaseResult:
    """Finish an in-progress merge after resolving conflicts."""
    from livery.workshop._sync import match_lock, sweep_residue

    prog = footman.prog()
    branch = git.current_branch(root) or "(merge)"
    before = git.head_sha(root)
    merge_head_file = _git_path(root, "MERGE_HEAD")
    raw_head = merge_head_file.read_text(encoding="utf-8").strip()
    theirs = raw_head.splitlines()[0].strip() if raw_head else ""
    onto = theirs[:12] if theirs else "base"
    mb_res = git.call(root, "merge-base", before, theirs) if theirs else None
    merge_base = (
        mb_res.stdout.strip() if mb_res is not None and mb_res.code == 0 else ""
    )

    auto_resolved, remaining, skipped = _prepare_merge_index(root, offline=offline)
    if remaining:
        print(
            f"  merge paused on {branch} with {onto}; resolve the remaining conflicts:"
        )
        for path in remaining:
            print(f"    {path}")
        print(
            f"  Resolve them and run `{prog} rebase --continue` or `{prog} commit`"
            f" (or `{prog} rebase --abort` to cancel)."
        )
        return RebaseResult(
            status="stopped",
            branch=branch,
            onto=onto,
            auto_resolved=auto_resolved,
            remaining_conflicts=remaining,
            skipped_generated=skipped,
        )

    git.run(
        root,
        "commit",
        "--no-edit",
        env={**os.environ, "GIT_EDITOR": "true"},
    )
    if theirs:
        auto_resolved = _refresh_lock_after_clean_merge(
            root,
            merge_base=merge_base,
            ours=before,
            theirs=theirs,
            offline=offline,
            auto_resolved=auto_resolved,
        )
        auto_resolved = _refresh_generated_after_clean_merge(
            root,
            merge_base=merge_base,
            ours=before,
            theirs=theirs,
            auto_resolved=auto_resolved,
        )
    print(f"  merged {onto} into {branch}")
    for line in sweep_residue(root):
        print(line)
    match_lock(root, since=before)
    return RebaseResult(
        status="completed",
        branch=branch,
        onto=onto,
        auto_resolved=auto_resolved,
    )


def continue_rebase(root: Path, *, offline: bool = False) -> RebaseResult:
    """Continue an in-progress rebase or merge, healing generated conflicts first."""
    if _rebase_in_progress(root):
        _auto_stage_resolved_unmerged(root)
        branch = _in_progress_rebase_branch(root)
        onto = _in_progress_rebase_onto(root)
        return _drive_rebase_loop(
            root, branch, onto, stopped=None, offline=offline, resuming=True
        )
    if _merge_in_progress(root):
        return _continue_merge(root, offline=offline)
    fail("no rebase is in progress (nor any merge)")


def abort_rebase(root: Path) -> None:
    """Abort an in-progress rebase (or paused ``rebase --merge``) cleanly."""
    if _rebase_in_progress(root):
        git.run(root, "rebase", "--abort")
        print("  aborted rebase")
        return
    if _merge_in_progress(root):
        git.run(root, "merge", "--abort")
        print("  aborted merge")
        return
    fail("no rebase or merge is in progress")


def merge_branch(
    root: Path,
    *,
    base: str = "main",
    remote: str = "origin",
    offline: bool = False,
    fetch: bool = True,
) -> RebaseResult:
    """Bring ``<remote>/<base>`` into the current branch by merge with auto-heal.

    The shared-branch spelling: merges without rewriting history so every
    other copy of the branch stays valid, auto-resolving generated-file
    conflicts and matching the venv when the merge moves the lock or
    manifests.
    """
    from livery.workshop._sync import match_lock, sweep_residue

    prog = footman.prog()
    if _rebase_in_progress(root):
        fail(
            f"a rebase is already in progress: finish it with"
            f" `{prog} rebase --continue` or cancel it with `{prog} rebase --abort`."
        )
    if _merge_in_progress(root):
        fail(
            f"a merge is already in progress: finish it with"
            f" `{prog} rebase --continue` (or `{prog} commit`), or"
            f" cancel it with `{prog} rebase --abort`."
        )
    branch = git.current_branch(root)
    if not branch or branch in ("main", base) or branch.startswith("workflow/"):
        fail(
            f"rebase --merge brings {remote}/{base} into a feature branch, and"
            f" you are on {branch or '(detached)'!r}."
        )
    if not git.is_clean(root):
        fail(
            "the working tree has uncommitted changes: commit them first,"
            " so the merge has one parent to speak for you."
        )
    if not git.has_remote(root, remote):
        fail(f"no {remote} remote: cannot merge {remote}/{base} into {branch}.")
    if fetch and not offline:
        if remote != "origin":
            git.fetch(root, remote=remote)
        else:
            git.fetch(root)
    onto = f"{remote}/{base}"
    if git.call(root, "rev-parse", "--verify", onto).code != 0:
        fail(f"{onto} does not exist: fetch {remote} or check --base.")

    before = git.head_sha(root)
    onto_sha = git.run(root, "rev-parse", onto).strip()
    mb_res = git.call(root, "merge-base", before, onto_sha)
    merge_base = mb_res.stdout.strip() if mb_res.code == 0 else ""
    auto_resolved: tuple[str, ...] = ()
    try:
        git.run(
            root,
            "merge",
            "--no-edit",
            onto,
            env={**os.environ, "GIT_EDITOR": "true"},
        )
    except git.GitError as error:
        unmerged = git.unmerged_paths(root)
        if not unmerged:
            fail(f"the merge stopped:\n{error}")
        step = resolve_generated_conflicts(root, unmerged, offline=offline)
        auto_resolved = step.resolved
        if step.resolved:
            print("  auto-resolved generated conflicts:")
            for path in step.resolved:
                print(f"    {path}")
        for path, reason in step.skipped:
            print(f"  skipped regenerating {path}: {reason}")
        remaining = tuple(git.unmerged_paths(root))
        if remaining:
            print(
                f"  merge paused on {branch} with {onto}; resolve the"
                " remaining conflicts:"
            )
            for path in remaining:
                print(f"    {path}")
            print(
                f"  Resolve them and run `{prog} rebase --continue` or `{prog} commit`"
                f" (or `{prog} rebase --abort` to cancel)."
            )
            return RebaseResult(
                status="stopped",
                branch=branch,
                onto=onto,
                auto_resolved=auto_resolved,
                remaining_conflicts=remaining,
                skipped_generated=step.skipped,
            )
        git.run(
            root,
            "commit",
            "--no-edit",
            env={**os.environ, "GIT_EDITOR": "true"},
        )

    if git.head_sha(root) == before:
        print(f"  already current with {onto}")
        return RebaseResult("up_to_date", branch, onto, auto_resolved=auto_resolved)
    auto_resolved = _refresh_lock_after_clean_merge(
        root,
        merge_base=merge_base,
        ours=before,
        theirs=onto_sha,
        offline=offline,
        auto_resolved=auto_resolved,
    )
    auto_resolved = _refresh_generated_after_clean_merge(
        root,
        merge_base=merge_base,
        ours=before,
        theirs=onto_sha,
        auto_resolved=auto_resolved,
    )
    print(f"  merged {onto} into {branch}")
    for line in sweep_residue(root):
        print(line)
    match_lock(root, since=before)
    return RebaseResult("completed", branch, onto, auto_resolved=auto_resolved)


@task
def rebase(
    base: Annotated[str, doc("base branch to rebase or merge onto")] = "main",
    merge: Annotated[
        bool, doc("merge origin/<base> in instead of rebasing (shared branches)")
    ] = False,
    continue_: Annotated[
        bool,
        doc(
            "auto-heal generated conflicts and continue an in-progress rebase or merge"
        ),
    ] = False,
    abort: Annotated[bool, doc("abort an in-progress rebase or merge cleanly")] = False,
    offline: Annotated[
        bool, doc("skip fetching origin and run uv lock offline")
    ] = False,
) -> None:
    """Bring the feature branch current with ``origin/<base>``, healing generated files.

    By default rebases onto ``origin/<base>`` (default ``main``). Pass
    ``--merge`` to bring ``origin/<base>`` in by merge without rewriting
    history (for shared branches). Generated-file conflicts
    (``.workshop-rendered``, files managed by any ``.workshop-rendered``,
    emitted CI/governance artifacts, and ``uv.lock``) are regenerated and
    staged automatically even when authored conflicts exist alongside them.
    Use ``--continue`` after resolving authored conflicts to auto-heal and
    finish a paused rebase, or ``--abort`` to cancel cleanly. Never
    auto-pushes or auto-arms.
    """
    modes = sum((merge, continue_, abort))
    if modes > 1:
        fail("pass at most one of --merge, --continue, or --abort")
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if abort:
        abort_rebase(root)
        return
    if continue_:
        result = continue_rebase(root, offline=offline)
    elif merge:
        result = merge_branch(root, base=base, offline=offline)
    else:
        result = rebase_branch(root, base=base, offline=offline)
    if result.status == "stopped":
        verb = "merge" if (merge or _merge_in_progress(root)) else "rebase"
        listed = ", ".join(result.remaining_conflicts)
        fail(
            f"{verb} paused on unresolved conflicts: {listed}\n"
            f"  Resolve them and run `{footman.prog()} rebase --continue` or"
            f" `{footman.prog()} commit`."
        )
