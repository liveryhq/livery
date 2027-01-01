"""``workflow.release``: the release train's driver on the engine.

One release shape for a set of N >= 1 packages: derive each member's
version from its commits and its entry through the release notes'
provider, bump floors within the set only, stamp, commit per member in
dependency order, and hand the branch to the shared engine. The branch
decides the act: main-family (``main`` and the engine's ``workflow/``
namespace) runs the real train, any other branch is the dev act, a wheel
straight from the branch. ``--local`` is everything that stays on this
machine: derive, build, validate, report, then roll the stamps back like
a failed prepare, leaving ``dist/`` and the report.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import livery.footman as footman
import livery.workshop as workshop
from livery import git
from livery.extensions.workflow._release import prepare_release
from livery.extensions.workflow._workflow_engine import Submission, run_workflow
from livery.extensions.workflow._workflow_state import (
    WorkflowKind,
    member_path,
    workspace_package_roots,
)
from livery.extensions.workflow._workflow_tasks import workflow
from livery.footman import Failed, doc, fail
from livery.forge import ForgeError, Repository, Run
from livery.workshop import (
    FollowTimedOut,
    ForgeUnreachable,
    Package,
    Pending,
    Transient,
    current_version,
    derive_version,
    discover_packages,
    follow,
    order_topologically,
    receipt_member,
    release_pathspecs,
    version_files,
)


def _moved_paths(root: Path, span: str, pathspecs: tuple[str, ...]) -> tuple[str, ...]:
    """Commit subjects in *span* touching *pathspecs*, honoring ``:(exclude)``."""
    if not any(spec.startswith(":(exclude)") for spec in pathspecs):
        return git.log_paths(root, span, pathspecs)
    out = git.run(root, "log", "--format=%s", span, "--", *pathspecs)
    return tuple(line for line in out.splitlines() if line)


#: The base gate's patience and cadence.
BASE_TIMEOUT = 30 * 60
BASE_POLL = 15
#: A tip with zero reported contexts this long gets one nudge: run
#: creation itself failed, and patience cannot fix that.
SILENT_NUDGE_AFTER = 3 * 60


@dataclass(frozen=True)
class MemberPlan:
    """One member's derived release: the package and its next version."""

    package: Package
    version: str


#: The longest the members' joined directories may run in a release's
#: name. The name is a branch, and a checkout keeps a branch as a file
#: under ``.git/refs/remotes/origin/``: past Windows' path limit there,
#: a CI checkout fails before anything runs.
NAME_LIMIT = 64


def release_name(members: tuple[str, ...]) -> str:
    """The workflow name a set earns: its directories, sorted and ``+``-joined.

    A set whose joined directories run past `NAME_LIMIT` is named by
    its size and a digest of them instead, so the branch stays short
    and the same set always earns the same name.
    """
    joined = "+".join(sorted(members))
    if len(joined) <= NAME_LIMIT:
        return f"release/{joined}"
    import hashlib

    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]
    return f"release/{len(members)}-packages-{digest}"


def resolve_set(root: Path, paths: tuple[str, ...]) -> tuple[Package, ...]:
    """The named packages or subtrees, in dependency order; every entry must match."""
    discovered = discover_packages(root)
    packages = {p.path: p for p in discovered}
    roots = workspace_package_roots(root)
    chosen: list[Package] = []
    seen_paths: set[str] = set()

    def _add(pkg: Package) -> None:
        if pkg.path not in seen_paths:
            seen_paths.add(pkg.path)
            chosen.append(pkg)

    for raw in paths:
        norm = raw.strip().replace("\\", "/").strip("/")
        package = packages.get(norm) or packages.get(f"packages/{norm}")
        if package is not None:
            _add(package)
            continue
        root_matches = [
            packages[f"{pkg_root}/{norm}"]
            for pkg_root in roots
            if f"{pkg_root}/{norm}" in packages
        ]
        if len(root_matches) == 1:
            _add(root_matches[0])
            continue
        if len(root_matches) > 1:
            ambiguous = ", ".join(p.path for p in root_matches)
            fail(
                f"{raw} matches multiple workspace packages ({ambiguous});"
                " pass the full package path"
            )
        prefix_matches = (
            [p for p in discovered if p.path.startswith(f"{norm}/")] if norm else []
        )
        if not prefix_matches and norm:
            prefix_matches = [
                p
                for pkg_root in roots
                for p in discovered
                if p.path.startswith(f"{pkg_root}/{norm}/")
            ]
        if prefix_matches:
            for pkg in prefix_matches:
                _add(pkg)
            continue
        known = ", ".join(sorted(packages))
        fail(f"{raw} is not a workspace package or subtree; members: {known}")
    return order_topologically(tuple(chosen))


def _is_releasable(package: Package) -> bool:
    """Whether *package* is a publishable member carrying a versioned manifest."""
    if not package.publish:
        return False
    return bool(workshop.answer(package, workshop.CURRENT_VERSION))


def releasable_members(root: Path) -> tuple[Package, ...]:
    """Every publishable, versioned workspace member, in dependency order."""
    chosen = tuple(pkg for pkg in discover_packages(root) if _is_releasable(pkg))
    return order_topologically(chosen)


def _within_semver_caret(version: str, floor: str) -> bool:
    """Whether *version* satisfies the SemVer caret range ``^floor``."""
    checker = getattr(workshop, "within_semver_caret", None)
    if callable(checker):
        return bool(checker(version, floor))
    v_parts = version.strip().split(".")
    f_parts = floor.strip().split(".")
    if (
        len(v_parts) != 3
        or len(f_parts) != 3
        or not all(p.isdigit() for p in (*v_parts, *f_parts))
    ):
        return False
    ver = (int(v_parts[0]), int(v_parts[1]), int(v_parts[2]))
    fl = (int(f_parts[0]), int(f_parts[1]), int(f_parts[2]))
    if fl[0] >= 1:
        ceil = (fl[0] + 1, 0, 0)
    elif fl[1] >= 1:
        ceil = (0, fl[1] + 1, 0)
    else:
        ceil = (0, 0, fl[2] + 1)
    return fl <= ver < ceil


def _patch_bump(version: str) -> str:
    """Increment the patch component of bare ``major.minor.patch`` *version*."""
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


class _Earned:
    """What each package last released and the version its commits earn, read once.

    One act asks for the same package several times: to pick the members,
    to widen them, and to plan them. Hand one of these through the act
    while the tags and ``HEAD`` stand still.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._of: dict[str, tuple[str, str]] = {}

    def of(self, package: Package) -> tuple[str, str]:
        """*package*'s newest released version, or empty, and its derived one."""
        from livery.extensions.workflow._release import _last_released

        if package.path not in self._of:
            released = _last_released(self._root, package)
            derived = derive_version(self._root, package, released=released)
            self._of[package.path] = (released, derived)
        return self._of[package.path]


def _unreleased_publish_false_siblings(
    root: Path, members: tuple[Package, ...], earned: _Earned
) -> tuple[Package, ...]:
    """Return transitive ``publish = false`` deps of *members* with unreleased work."""
    if not members or not hasattr(members[0], "path"):
        return ()
    by_path = {pkg.path: pkg for pkg in discover_packages(root)}
    seen: set[str] = {pkg.path for pkg in members}
    added: list[Package] = []
    queue = list(members)
    while queue:
        current = queue.pop()
        for edge in current.depends:
            if edge.kind == "tool" or edge.path in seen:
                continue
            dep = by_path.get(edge.path)
            if dep is None:
                continue
            seen.add(dep.path)
            if not dep.publish and workshop.answer(dep, workshop.CURRENT_VERSION):
                released, derived = earned.of(dep)
                if not released or (derived and derived != released):
                    added.append(dep)
            queue.append(dep)
    return tuple(added)


def widen_breaking_members(
    root: Path, members: tuple[Package, ...], *, earned: _Earned | None = None
) -> tuple[Package, ...]:
    """Widen *members* for caret crossings and unreleased ``publish = false`` deps.

    Whenever a member in *members* earns a breaking version bump that crosses
    the SemVer caret ceiling of a published workspace dependent's ``[[depends]]``
    floor, that dependent joins the wave automatically (transitively, in
    topological order) so co-released siblings raise their caret bounds and
    latest-to-latest across all published packages remains solvable. Any
    bundled ``publish = false`` sibling dependency with unreleased commits also
    joins so it is co-tagged and covered by receipt tags and ``movement_check``.
    """
    if not members or not hasattr(members[0], "path"):
        return members
    earned = earned or _Earned(root)
    all_releasable = releasable_members(root)
    planned: dict[str, str] = {}
    for pkg in members:
        released, derived = earned.of(pkg)
        if derived and derived != released:
            planned[pkg.path] = derived

    changed = True
    while changed:
        changed = False
        for candidate in all_releasable:
            if candidate.path in planned:
                continue
            released, derived = earned.of(candidate)
            if not released:
                continue
            crossed = any(
                edge.kind in ("runtime", "build")
                and bool(edge.floor)
                and edge.path in planned
                and not _within_semver_caret(planned[edge.path], edge.floor)
                for edge in candidate.depends
            )
            if not crossed:
                continue
            if derived and derived != released:
                planned[candidate.path] = derived
            else:
                planned[candidate.path] = _patch_bump(released)
            changed = True

    chosen = list(members)
    seen = {p.path for p in chosen}
    for candidate in all_releasable:
        if candidate.path in planned and candidate.path not in seen:
            chosen.append(candidate)
            seen.add(candidate.path)
    for dep in _unreleased_publish_false_siblings(root, tuple(chosen), earned):
        if dep.path not in seen:
            chosen.append(dep)
            seen.add(dep.path)
    return order_topologically(tuple(chosen))


def unreleased_members(
    root: Path, *, earned: _Earned | None = None
) -> tuple[Package, ...]:
    """Releasable workspace members with unreleased commits, in dependency order.

    Fetches origin's tags first so every receipt a wave cut is visible,
    then inspects every publishable, versioned member and keeps those
    whose derived version differs from their newest receipt tag (or whose
    bundled ``publish = false`` sibling dependency has unreleased commits,
    widened with any published dependents whose SemVer caret ceiling is crossed).
    """
    fresh_receipts(root)
    earned = earned or _Earned(root)
    all_pkgs = discover_packages(root)
    unreleased_bundled: set[str] = set()
    for pkg in all_pkgs:
        if not pkg.publish and workshop.answer(pkg, workshop.CURRENT_VERSION):
            rel_ver, drv_ver = earned.of(pkg)
            if not rel_ver or (drv_ver and drv_ver != rel_ver):
                unreleased_bundled.add(pkg.path)

    unreleased: list[Package] = []
    for package in releasable_members(root):
        released, derived = earned.of(package)
        bundled_moved = any(
            edge.kind != "tool" and edge.path in unreleased_bundled
            for edge in package.depends
        )
        if (derived and derived != released) or bundled_moved:
            unreleased.append(package)
    return widen_breaking_members(root, tuple(unreleased), earned=earned)


def derive_plans(
    root: Path, members: tuple[Package, ...], *, earned: _Earned | None = None
) -> tuple[MemberPlan, ...]:
    """Each member's next version, every member refused when unchanged.

    Runs before the branch is cut, from read-only state: a refusal
    here has nothing to undo. A member whose bump equals its newest
    released tag has nothing unreleased (unless widened into the wave
    because an upstream member crossed its SemVer caret ceiling, or a
    co-tagged ``publish = false`` sibling moved, in which case it earns
    a patch bump for its raised dependency bound), and minting a number
    the index already has is refused with the options. The tag is the
    judge, never the stamped version: a stamp can land without its
    release cutting, and judging by it would strand that release (the
    same rule livery.extensions.workflow._release.prepare_release keeps).
    """
    earned = earned or _Earned(root)
    widened = widen_breaking_members(root, members, earned=earned)
    by_path = {pkg.path: pkg for pkg in widened}
    plans: list[MemberPlan] = []
    planned: dict[str, str] = {}
    unchanged: list[str] = []
    for package in widened:
        released, derived = earned.of(package)
        if derived and derived != released:
            planned[package.path] = derived
            plans.append(MemberPlan(package=package, version=derived))
            continue
        crossed = bool(released) and any(
            edge.kind in ("runtime", "build")
            and bool(edge.floor)
            and edge.path in planned
            and not _within_semver_caret(planned[edge.path], edge.floor)
            for edge in package.depends
        )
        bundled_moved = bool(released) and any(
            edge.kind != "tool"
            and edge.path in planned
            and (edge.path in by_path and not by_path[edge.path].publish)
            for edge in package.depends
        )
        if crossed or bundled_moved:
            bumped = _patch_bump(released)
            planned[package.path] = bumped
            plans.append(MemberPlan(package=package, version=bumped))
            continue
        unchanged.append(package.member)
    if unchanged:
        names = ", ".join(unchanged)
        fail(
            f"nothing unreleased touches: {names}. Options: drop them from"
            " the set (release the rest now), or land a commit touching them"
            f" before running `{footman.prog()} workflow.release`."
        )
    return tuple(plans)


def _manifest_payload(
    plans: tuple[MemberPlan, ...], *, mined_at: str
) -> dict[str, Any]:
    """Canonical JSON payload for a release wave's manifest."""
    return {
        "schema": 1,
        "mined-at": mined_at,
        "members": [
            {
                "dir": plan.package.member,
                "name": plan.package.name,
                "version": plan.version,
            }
            for plan in plans
        ],
    }


def _newest_commit(root: Path, candidates: Sequence[str]) -> str:
    """Return the most recent commit among *candidates* on one linear history."""
    valid = [sha for sha in candidates if sha]
    if not valid:
        return ""
    best = valid[0]
    for sha in valid[1:]:
        if sha == best:
            continue
        try:
            if git.is_ancestor(root, best, sha):
                best = sha
        except git.GitError:
            continue
    return best


def _manifest_at(
    root: Path,
    ref: str,
    *,
    include_history: bool = False,
    members: Sequence[str] = (),
) -> tuple[str, str]:
    """Return ``(manifest_json, source)`` for *ref*, or ``("", "")``.

    Checks an explicit per-wave path for *members* when provided, then the
    ``Release-Manifest`` trailer on *ref* and any ``.release-manifests/*.json``
    touched by *ref* via ``livery.workshop.manifest_at``, and finally (when
    *include_history* is true) the newest commit touching ``.release-manifests``.
    """
    from livery.workshop import (
        MANIFESTS_DIR,
        manifest_at,
        manifest_paths_in_commit,
        read_manifest,
        release_manifest_path,
    )

    if members:
        expected = release_manifest_path(members)
        text = git.file_at(root, ref, expected)
        if text and read_manifest(text) is not None:
            return text, expected
    text, source = manifest_at(root, ref)
    if text:
        return text, source
    if include_history:
        wave_sha = git.last_commit_touching(root, MANIFESTS_DIR, ref=ref)
        if wave_sha:
            wave_paths = manifest_paths_in_commit(root, wave_sha)
            if len(wave_paths) == 1:
                text = git.file_at(root, ref, wave_paths[0]) or git.file_at(
                    root, wave_sha, wave_paths[0]
                )
                if text:
                    return text, wave_paths[0]
    return "", ""


def _write_manifest(
    root: Path, plans: tuple[MemberPlan, ...], *, mined_at: str
) -> dict[str, Any]:
    """Write the release set's per-wave record for the squash's discovery.

    Each wave writes to its own ``.release-manifests/<wave-slug>.json`` file so
    concurrent disjoint release branches never conflict on one root file. The
    record carries *mined_at*, which differs for every prepare, so every
    release squash touches the file. Returns the canonical JSON payload so the
    caller can also embed it in the PR body's ``Release-Manifest`` trailer.
    """
    import json

    from livery.workshop import release_manifest_path

    payload = _manifest_payload(plans, mined_at=mined_at)
    target = root / release_manifest_path([plan.package.member for plan in plans])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    return payload


def member_pairs_at(root: Path, ref: str) -> list[tuple[str, str]] | None:
    """(distribution, version) for each member in the member list at *ref*.

    Each name is read from the member's contract (or native manifest when
    contractless) as committed at *ref*, so the answer describes that commit
    alone. None when *ref* carries no readable list.
    """
    import json

    from livery.workshop import (
        TOMLDecodeError,
        discover_packages,
        parse_toml_text,
        read_manifest,
    )

    text, _source = _manifest_at(root, ref, include_history=True)
    recorded = read_manifest(text) if text else None
    if recorded is None:
        return None
    by_path: dict[str, str] = {}
    with contextlib.suppress(ValueError, OSError):
        by_path = {pkg.path: pkg.name for pkg in discover_packages(root) if pkg.name}
    pairs: list[tuple[str, str]] = []
    for directory, version in recorded:
        pkg_path = member_path(root, directory)
        name = ""
        try:
            raw_contract = git.file_at(root, ref, f"{pkg_path}/workshop.toml")
            if not raw_contract and pkg_path != directory:
                raw_contract = git.file_at(root, ref, f"{directory}/workshop.toml")
            if raw_contract:
                contract = parse_toml_text(raw_contract)
                name = str(contract.get("name") or "")
        except TOMLDecodeError:
            name = ""
        if not name:
            for manifest_name in ("pyproject.toml", "Cargo.toml", "package.json"):
                raw_manifest = git.file_at(root, ref, f"{pkg_path}/{manifest_name}")
                if not raw_manifest and pkg_path != directory:
                    raw_manifest = git.file_at(
                        root, ref, f"{directory}/{manifest_name}"
                    )
                if not raw_manifest:
                    continue
                if manifest_name.endswith(".toml"):
                    with contextlib.suppress(TOMLDecodeError):
                        data = parse_toml_text(raw_manifest)
                        for section in ("project", "package"):
                            tbl = data.get(section)
                            if isinstance(tbl, dict) and tbl.get("name"):
                                name = str(tbl["name"])
                                break
                else:
                    with contextlib.suppress(json.JSONDecodeError):
                        data = json.loads(raw_manifest)
                        if isinstance(data, dict) and data.get("name"):
                            name = str(data["name"])
                if name:
                    break
        if not name:
            name = by_path.get(pkg_path) or directory
        pairs.append((name, version))
    return pairs


def bump_set_floors(root: Path, plans: tuple[MemberPlan, ...]) -> list[str]:
    """Raise floors between co-released members through the stamp phase; the files.

    Within the set only (contract: a solo release never moves a
    floor): each member's stamp phase runs at the version it declares
    now, with every other member's version as its floors, so the
    version stays for `prepare_release` to stamp. Each step raises the
    floors in its own manifests, and the base those of the member's
    ``[[depends]]`` edges, as `livery.workshop._lifecycle.stamp` says.
    The files are the ones the phase reported, relative to *root*.
    """
    from livery.extensions.workflow._release import stamp_if_served

    changed: list[str] = []
    plan_versions = {plan.package.path: plan.version for plan in plans}
    if len(plans) >= 2:
        for plan in plans:
            package = plan.package
            floors = {
                other.package.path: other.version
                for other in plans
                if other.package.path != package.path
            }
            current = current_version(package)
            stamped = stamp_if_served(package, root, current, floors=floors)
            changed += [
                (package.directory / name).relative_to(root).as_posix()
                for name in stamped
            ]
    if plan_versions:
        for pkg in discover_packages(root):
            if pkg.path in plan_versions or pkg.publish:
                continue
            crossed_floors = {
                edge.path: plan_versions[edge.path]
                for edge in pkg.depends
                if edge.kind in ("runtime", "build")
                and edge.floor
                and edge.path in plan_versions
                and not _within_semver_caret(plan_versions[edge.path], edge.floor)
            }
            if not crossed_floors:
                continue
            with contextlib.suppress(Exception):
                current = current_version(pkg)
                stamped = workshop.stamp_package(
                    pkg, root, current, floors=crossed_floors
                )
                changed += [
                    (pkg.directory / name).relative_to(root).as_posix()
                    for name in stamped
                ]
    return changed


def rollback_prepare(
    root: Path, members: tuple[Package, ...], reported: Sequence[str] = ()
) -> None:
    """Restore exactly the files prepare writes; never raises.

    The error being unwound is the one worth seeing, so this raises
    nothing of its own: each member's changelog, contract and version
    files return to HEAD, and so do the files the stamp phase
    *reported* raising floors in (relative to *root*), the set's
    manifest and the workspace lock the stamp refreshed. One of these
    files on disk that HEAD lacks is one prepare created, as a first
    release's changelog and manifest are, and it is removed, so the
    switch back to the base does not carry it along. Each restore reads
    HEAD, never the index: a commit that failed (a signing agent that
    refused) has already staged every change, and a restore from the
    index would keep them. Each path the rollback could not put back is
    printed with the reason, and the other paths are put back all the
    same.
    """
    for path, reason in _put_back(root, _prepare_paths(root, members, reported)):
        print(f"  the rollback could not restore {path}: {reason}")


def _prepare_paths(
    root: Path, members: tuple[Package, ...], reported: Sequence[str] = ()
) -> tuple[str, ...]:
    """The paths prepare may write for *members*, each once, from *root*.

    The files the stamp phase *reported* raising floors in, then each
    member's changelog, its contract and the files its set's stamp
    writes a version into, then the workspace lock and the set's
    manifest, with forward slashes. The rollback puts back exactly
    these, and the local act refuses while one of them has changes of
    its own, so the two read the same list.
    """
    from livery.workshop import CONTRACT, WORKSPACE_LOCKS, answer, release_manifest_path

    paths = [Path(name).as_posix() for name in reported]
    for package in members:
        base = package.directory.relative_to(root)
        paths.extend((base / name).as_posix() for name in ("CHANGELOG.md", CONTRACT))
        # Every file the set's stamp writes a version into. A set that
        # cannot name them restores the rest regardless.
        with contextlib.suppress(Exception):
            paths.extend(
                home.relative_to(root).as_posix() for home in version_files(package)
            )
    paths.append("uv.lock")
    if (root / "workshop.toml").is_file():
        with contextlib.suppress(Exception):
            for lock in answer(root, WORKSPACE_LOCKS):
                paths.append(lock.lock_file)
    if members:
        paths.append(release_manifest_path([p.member for p in members]))
    return tuple(dict.fromkeys(paths))


def _require_unchanged(root: Path, members: tuple[Package, ...]) -> None:
    """Refuse while a path prepare may write has changes of its own, naming each.

    The rollback returns each of those paths to HEAD and deletes one
    HEAD lacks, so an uncommitted edit there, or a file a person made
    there by hand, would be lost. A change anywhere else in the tree
    does not refuse.

    Raises:
        Failed: naming each such path, modified, staged, deleted or
            untracked, and saying to commit or stash it first.
    """
    out = git.run(
        root,
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
        "--",
        *_prepare_paths(root, members),
    )
    fields = out.split("\0")
    changed: list[str] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        changed.append(record[3:])
        if record[0] in "RC":
            # A rename or a copy names the path it came from next.
            index += 1
    if changed:
        listed = "".join(f"\n  {path}" for path in sorted(set(changed)))
        fail(
            "the local act writes these files and then restores them from"
            f" HEAD, so the changes they have now would be lost:{listed}\n"
            "Commit or stash them first, then run it again."
        )


def _put_back(root: Path, paths: tuple[str, ...]) -> list[tuple[str, str]]:
    """Return each of *paths* to HEAD; each path that failed, with the reason.

    A path HEAD has is checked out from HEAD. A path HEAD lacks that
    is on disk is taken out of the index and deleted. A path in
    neither is left alone. The paths HEAD has are checked out in one
    call, and only when git refuses that call is each checked out
    alone: git refuses the whole call for one bad path, so the one
    path git refuses never stops the rest.
    """
    tracked: list[str] = []
    failed: list[tuple[str, str]] = []
    for path in paths:
        try:
            if git.tracks(root, f"HEAD:{path}"):
                tracked.append(path)
            elif (root / path).is_file():
                git.unstage(root, path)
                (root / path).unlink()
        except (git.GitError, OSError) as error:
            failed.append((path, str(error)))
    if tracked and git.restore(root, *tracked):
        for path in tracked:
            refused = git.restore(root, path)
            if refused:
                failed.append((path, refused))
    from livery.workshop import MANIFESTS_DIR

    manifests_dir = root / MANIFESTS_DIR
    if manifests_dir.is_dir():
        with contextlib.suppress(OSError):
            manifests_dir.rmdir()
    return failed


def verify_set(root: Path, plans: tuple[MemberPlan, ...]) -> None:
    """Run the publish job's own checks over the stamped set, before any leg.

    The wave refuses a member whose version homes disagree with its tag,
    whose release notes are unsound, or whose floor names an unreleased
    version, and it refuses only after the release has merged. The same
    checks on the stamped tree refuse before a release pull request
    exists. The set's own tags count as released, as the wave counts them.

    Raises:
        Failed: as the publish job's check refuses, naming the member and
            each problem.
    """
    from livery.workshop import verify_release

    coreleased = frozenset(f"{plan.package.path}/v{plan.version}" for plan in plans)
    for plan in plans:
        verify_release(
            root, f"{plan.package.path}/v{plan.version}", coreleased=coreleased
        )


def _rehearsal_receipt_path(root: Path) -> Path:
    """Per-worktree git-dir path for the local release rehearsal receipt."""
    return git.git_dirs(root).own / "workshop" / "release-rehearsal.json"


def _artifact_digests(root: Path, plans: tuple[MemberPlan, ...]) -> dict[str, str]:
    """Map relative POSIX paths of built files in each member's ``dist/`` to SHA-256."""
    import hashlib

    digests: dict[str, str] = {}
    for plan in plans:
        dist = plan.package.directory / "dist"
        if not dist.is_dir():
            continue
        for item in sorted(dist.iterdir()):
            if item.is_file():
                rel = item.relative_to(root).as_posix()
                digests[rel] = hashlib.sha256(item.read_bytes()).hexdigest()
    return digests


def _plan_signature(root: Path, plans: tuple[MemberPlan, ...]) -> list[list[object]]:
    """Canonical sorted signature of *(path, member, version, resolutions)*."""
    rows: list[list[object]] = [
        [
            plan.package.path,
            plan.package.member,
            plan.version,
            list(proved_resolutions(root, plan.package)[0]),
        ]
        for plan in plans
    ]
    rows.sort(key=lambda row: str(row[0]))
    return rows


def _write_rehearsal_receipt(
    root: Path, head_sha: str, plans: tuple[MemberPlan, ...]
) -> None:
    """Write the rehearsal receipt for a clean passing ``local_release()``."""
    import json

    receipt_path = _rehearsal_receipt_path(root)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "head_sha": head_sha,
        "plans": _plan_signature(root, plans),
        "artifacts": _artifact_digests(root, plans),
    }
    receipt_path.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")


def _rehearsed_members(
    root: Path, head_sha: str, plans: tuple[MemberPlan, ...]
) -> set[str]:
    """Return members whose wheels and legs match the local rehearsal receipt."""
    import json

    receipt_path = _rehearsal_receipt_path(root)
    if not head_sha or not receipt_path.is_file():
        return set()
    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        return set()
    if payload.get("head_sha") != head_sha:
        return set()
    if payload.get("plans") != _plan_signature(root, plans):
        return set()
    if payload.get("artifacts") != _artifact_digests(root, plans):
        return set()
    return {plan.package.member for plan in plans}


def _wheel_dists(plans: tuple[MemberPlan, ...]) -> tuple[Path, ...]:
    """The find-links dirs: each member's ``dist/`` that exists, in set order.

    Read after the set's builds. A build that writes nothing there, a
    conan member's, leaves no directory to name, and a find-links path
    that does not exist fails the sibling legs outright.
    """
    dists = (plan.package.directory / "dist" for plan in plans)
    return tuple(dist for dist in dists if dist.is_dir())


#: The key of `[release]` listing the resolutions a release tests at.
PROVE = "prove"

#: The resolutions a release may test a member at, in the order the legs
#: run: the floor first, since a floor lying about compatibility fails
#: before anything else is spent, then the newest, then the lock's.
RESOLUTIONS = ("floor", "latest", "head")

#: The resolutions a release tests at when no contract lists any.
DEFAULT_RESOLUTIONS = ("floor", "latest")


def proved_resolutions(root: Path, package: Package) -> tuple[tuple[str, ...], str]:
    """The resolutions *package*'s release tests at, and the file that listed them.

    The package's own `[release] prove` wins; the workspace's is the
    default; without either the release tests at
    [livery.extensions.workflow._release_driver.DEFAULT_RESOLUTIONS][], and the
    file is empty. The contract's judge refuses a word other than the
    three and a word listed twice, so the list holds each at most
    once, in the order the legs run.
    """
    from livery.workshop import effective_package_contract, read_package_contract

    pkg_release = read_package_contract(package).get("release") or {}
    if PROVE in pkg_release:
        listed = {str(word) for word in pkg_release[PROVE]}
        where = (package.directory / "workshop.toml").relative_to(root).as_posix()
        return tuple(word for word in RESOLUTIONS if word in listed), where
    eff_release = (
        effective_package_contract(root, package, include_package=False).get("release")
        or {}
    )
    if PROVE in eff_release:
        listed = {str(word) for word in eff_release[PROVE]}
        return tuple(word for word in RESOLUTIONS if word in listed), "workshop.toml"
    return DEFAULT_RESOLUTIONS, ""


def validate_member(
    root: Path, plan: MemberPlan, release_dirs: tuple[Path, ...]
) -> None:
    """Run the member's test phase isolated once per resolution it proves; report each.

    One leg per resolution
    (`livery.extensions.workflow._release_driver.proved_resolutions`), in the
    order of `livery.extensions.workflow._release_driver.RESOLUTIONS`, so the
    floor leg runs before the latest leg; a list from a contract is
    named with its file. The report names what each leg resolved per
    co-member and sibling: every workspace member but the one under
    test. The caller builds every set member's wheel first: the legs'
    find-links name each sibling's ``dist/``, so a later member's
    wheel must exist before an earlier member's floor leg resolves.

    A member whose extensions add no isolated test, as a conan
    package's do, has no venv to isolate: its own gate already built
    and ran ctest, so the legs skip saying why.
    """
    if not workshop.has_isolated_test(plan.package):
        print(
            f"  {plan.package.name}: isolated legs skip (its extensions add no"
            " isolated test, since it publishes no wheel; its own gate builds"
            " and tests)"
        )
        return
    legs, where = proved_resolutions(root, plan.package)
    if where:
        listed = ", ".join(legs) or "nothing, so no leg runs"
        print(f"  {plan.package.name}: [release] {PROVE} in {where} lists {listed}")
    members = {_normalised(package.name) for package in discover_packages(root)}
    own = _normalised(plan.package.name)
    for leg in legs:
        resolved = workshop.isolated_test(
            plan.package, root, resolution=leg, release_dirs=release_dirs
        )
        siblings = {
            name: version
            for name, version in sorted(resolved.items())
            if _normalised(name) in members and _normalised(name) != own
        }
        listed = ", ".join(f"{n} {v}" for n, v in siblings.items()) or "no siblings"
        print(f"  {plan.package.name} {leg} leg: {listed}")


def _normalised(name: str) -> str:
    """A distribution's name as an index compares it: lower case, hyphens."""
    return name.lower().replace("_", "-").replace(".", "-")


def _base_tree_verified(root: Path, base: str) -> bool:
    """Whether the proved record already vouches for *base*'s tip on every check leg."""
    from livery.workshop import base_proved

    try:
        git.fetch(root)
        proved, why = base_proved(root, base)
    except Exception as error:
        print(
            f"  {base}: its tip cannot be read for the proved record: {error};"
            " waiting for the tip's own run"
        )
        return False
    if why:
        print(f"  {base}: {why}; waiting for the tip's own run")
        return False
    if proved:
        print(f"  {base} verified: proved green on every leg; the release starts now")
        return True
    return False


def require_verified_base(
    repo: Repository,
    root: Path,
    base: str,
    *,
    force: bool = False,
    timeout: float = BASE_TIMEOUT,
    poll: float = BASE_POLL,
) -> None:
    """Wait for the base's own push CI to be green; stop on red or skip.

    Branch protection only ever judged PR heads, and a release
    publishes the base's tree, so the base's push run is the only
    vouching there is. Green, not merely not-red; red is a verdict
    waiting cannot improve; a skip-ci tip will never get a run; an
    unreachable forge fails open, the engine's UNKNOWN story says it
    better.

    Zero reported contexts after minutes means run creation itself
    failed, and every forge can do it: Gitea's actions queue could
    wedge before 1.27.3, GitHub silently drops a push's workflow-run
    creation under load, and GitLab can never mint the pipeline (a
    job-queue backlog, or workflow rules evaluating to nothing). The
    combined-status read
    reports all three identically, so detection is uniform; the safe
    remedy is not (whether a tool may push to the base varies per
    forge and protection), so the silent tip gets a printed teaching
    naming the fresh-push-event remedy, never an automatic push. The
    timeout tells the two conditions apart: a run that reported and
    hung sends the reader to the runners, a tip that never got a run
    names run creation.
    """
    if force:
        print("  base verification skipped (--force-unverified-base)")
        return
    if _base_tree_verified(root, base):
        return
    announced = False
    silent_since: float | None = None
    nudged = False
    ever_reported = False

    def read() -> bool | Pending:
        nonlocal announced, silent_since, nudged, ever_reported
        try:
            git.fetch(root)
            sha = git.remote_head(root, base)
            status = repo.checks.status(sha) if sha else None
        except ForgeError:
            raise
        except Exception as error:
            # The base gate fails open: a tree nobody can vouch for
            # releases, and the reason is said rather than swallowed.
            print(f"  {base}'s CI could not be read ({error}); releasing unverified")
            return True
        if status is None or status.state == "success":
            return True
        if status.state == "failure":
            fail(
                f"{base}'s own CI is red, and a release publishes that tree."
                f" Fix {base} first (`{footman.prog()} ci.logs` on it names"
                " the job), or"
                " release with --force-unverified-base if you accept an"
                " unvouched tree."
            )
        if "[skip ci]" in git.commit_message(root, sha):
            fail(
                f"{base}'s tip carries a skip-ci marker, so CI will never"
                " report on it. Push a commit CI can run, or"
                " --force-unverified-base to accept it unverified."
            )
        now = time.monotonic()
        if status.contexts:
            ever_reported = True
            silent_since = None
        elif silent_since is None:
            silent_since = now
        elif not nudged and now - silent_since >= SILENT_NUDGE_AFTER:
            nudged = True
            print(
                f"  {base}'s tip has had no CI run for"
                f" {SILENT_NUDGE_AFTER // 60} min; a fresh push event may be"
                " needed (an empty commit mints one)."
            )
        if not announced:
            announced = True
            print(
                f"  waiting for {base}'s own CI before releasing (up to"
                f" {BASE_TIMEOUT // 60} min)"
            )
        return Pending()

    try:
        follow(
            repo,
            read,
            subject=f"{base}'s own CI",
            interval=poll,
            timeout=timeout,
            quiet=None,
        )
    except ForgeUnreachable as exc:
        print(exc.line)
        print(f"  releasing unverified: {base}'s CI could not be read")
    except FollowTimedOut:
        # Not started and hanging are different problems with
        # different remedies, so the timeout names the one that
        # actually happened.
        if ever_reported:
            fail(
                f"{base} reported a run but never went green within"
                f" {timeout / 60:.0f} minutes. Check the runners"
                f" (`{footman.prog()} status --watch` on a branch follows"
                " a run), or"
                " --force-unverified-base."
            )
        fail(
            f"{base}'s tip never got a CI run in {timeout / 60:.0f}"
            " minutes: run creation itself failed, and waiting cannot"
            " fix that. A fresh push event mints a run (an empty"
            " commit, or its PR merged), or --force-unverified-base."
        )


def _previous_from_ref(
    root: Path, ref: str, members: tuple[str, ...], *, merged_squash: bool = False
) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """Extract ``(span_start, (member, version) pairs)`` from *ref*'s manifest.

    For an unmerged discarded branch, ``span_start`` is ``mined-at`` (the base
    it was cut from). For an abandoned merged squash, ``span_start`` is *ref*
    itself so the squash's own stamp commits do not mark every member moved.
    """
    from livery.workshop import read_manifest

    text, _source = _manifest_at(root, ref, include_history=True, members=members)
    pairs = read_manifest(text) if text else None
    if not pairs:
        return None
    if merged_squash:
        return (ref, pairs)
    mined = ""
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        mined = str(json.loads(text).get("mined-at") or "")
    return (mined, pairs) if mined else None


class ReleaseDriver:
    """The release kind's driver for the shared engine."""

    kind = WorkflowKind.RELEASE
    urgent = True

    def __init__(
        self,
        root: Path,
        repo: Repository,
        members: tuple[Package, ...],
        *,
        armed: bool,
        force_unverified_base: bool = False,
        wave_timeout: float = 1800.0,
        abandoned_ref: str = "",
        prove: bool = True,
    ) -> None:
        self._root = root
        self._repo = repo
        self._members = members
        self.members = tuple(p.member for p in members)
        self.name = release_name(self.members)
        self.armed = armed
        self._force = force_unverified_base
        self._wave_timeout = wave_timeout
        self._prove = prove
        # An armed release follows its pull request for as long as it
        # would wait for the wave; the engine's own tests pass zero.
        self.watch = wave_timeout
        # Set by `discard`: the next prepare starts from the base, and
        # the given-up branch's manifest says which members' legs
        # still hold. When `--abandon` supersedes a merged squash, seed
        # `_previous` from that squash so unchanged members skip both
        # `git-cliff` and `prove`.
        self._fresh = False
        self._abandoned = bool(abandoned_ref)
        self._previous: tuple[str, tuple[tuple[str, str], ...]] | None = (
            _previous_from_ref(root, abandoned_ref, self.members, merged_squash=True)
            if abandoned_ref
            else None
        )

    @property
    def branch(self) -> str:
        return f"workflow/{self.name}"

    @property
    def base(self) -> str:
        return "main"

    def discard(self) -> None:
        """Give up the prepared branch: the base moved in the set's paths.

        The next prepare derives the set again from the base and
        force-pushes the branch, so the open pull request carries the
        new stamps, entries and ``Changelog-At``. The given-up branch's
        manifest is kept: a member whose directory the base did not
        move since that prepare, at the same versions for the whole
        set, keeps its legs' verdict instead of running them again.
        """
        root = self._root
        git.fetch(root)
        self._previous = _previous_from_ref(root, f"origin/{self.branch}", self.members)
        self._abandoned = False
        if git.current_branch(root) == self.branch:
            git.switch(root, self.base)
        if git.local_branch_exists(root, self.branch):
            git.delete_branch(root, self.branch)
        self._fresh = True

    def legs_kept(self, plans: tuple[MemberPlan, ...], mined_at: str) -> set[str]:
        """The members whose legs from the discarded prepare still hold.

        Only when the whole set keeps its versions (a co-member's new
        version moves the floors every other member is tested at), and
        then each member the base did not touch between the two mining
        points.
        """
        if self._previous is None:
            return set()
        previous_mined, previous_pairs = self._previous
        now = tuple((plan.package.member, plan.version) for plan in plans)
        if tuple(sorted(previous_pairs)) != tuple(sorted(now)):
            return set()
        kept: set[str] = set()
        for plan in plans:
            try:
                moved = _moved_paths(
                    self._root,
                    f"{previous_mined}..{mined_at}",
                    release_pathspecs(plan.package),
                )
            except git.GitError:
                continue  # an unreadable span proves nothing: run the legs
            if not moved:
                kept.add(plan.package.member)
        return kept

    def prepare(self) -> Submission | None:
        """Derive, stamp, and commit the set; recover an existing branch.

        A branch already alive locally or on the remote is recovery:
        nothing is rebuilt, the engine re-submits what the branch
        holds, and titles come from the ref, never the working tree.
        """
        root = self._root
        if not self._fresh and (
            git.local_branch_exists(root, self.branch)
            or self._repo.branch_exists(self.branch)
        ):
            if git.current_branch(root) != self.branch:
                if not git.local_branch_exists(root, self.branch):
                    git.fetch(root)
                    git.run(
                        root, "checkout", "-b", self.branch, f"origin/{self.branch}"
                    )
                else:
                    git.switch(root, self.branch)
            print(f"  recovering the prepared {self.name} from its branch")
            self._require_fresh_base()
            return self._submission_from_ref()

        from livery.extensions.workflow._release import build_if_served

        require_verified_base(self._repo, root, self.base, force=self._force)
        plans = derive_plans(self._root, self._members)
        mined_at = git.head_sha(root)
        kept = self.legs_kept(plans, mined_at)
        rehearsed = (
            _rehearsed_members(self._root, mined_at, plans)
            if git.is_clean(root)
            else set()
        )
        git.create_branch(root, self.branch)
        prepared = False
        floor_changes: list[str] = []
        try:
            floor_changes = bump_set_floors(self._root, plans)
            if floor_changes:
                print(f"  floors raised within the set: {', '.join(floor_changes)}")
            manifest_payload = _write_manifest(self._root, plans, mined_at=mined_at)
            for plan in plans:
                pkg_prefix = plan.package.path + "/"
                if (
                    self._abandoned
                    and not any(ch.startswith(pkg_prefix) for ch in floor_changes)
                    and plan.package.member in kept
                ):
                    if self._prove and plan.package.member not in rehearsed:
                        build_if_served(plan.package, self._root)
                    print(
                        f"  {plan.package.name} v{plan.version}:"
                        " kept from abandoned wave; nothing to commit"
                    )
                    continue
                prepare_release(self._root, plan.package.path, plan.version)
                if self._prove and plan.package.member not in rehearsed:
                    build_if_served(plan.package, self._root)
                if git.is_clean(root):
                    # Already stamped: a release squash-merged but never
                    # published leaves main carrying exactly these
                    # entries and versions, and re-preparing is the
                    # recovery. A clean tree is that state, not a fault.
                    print(
                        f"  {plan.package.name} v{plan.version}:"
                        " already stamped on the base; nothing to commit"
                    )
                    continue
                git.commit_all(
                    root, f"chore(release): {plan.package.name} v{plan.version}"
                )
            if not git.is_clean(root):
                # Only the manifest changed: every member was already
                # stamped on the base (a merged release whose publish
                # failed), and the manifest alone is what lets the
                # squash's discovery still name the whole set.
                git.commit_all(root, "chore(release): the set manifest")
            verify_set(self._root, plans)
            # Every member's wheel exists before any leg runs; a
            # failed leg still tears the whole branch down, commits
            # included, so nothing unvalidated survives.
            if not self._prove:
                print("  local prove skipped (--no-prove)")
            else:
                release_dirs = _wheel_dists(plans)
                for plan in plans:
                    if plan.package.member in rehearsed:
                        print(
                            f"  {plan.package.name} v{plan.version}: wheel and legs"
                            f" kept from local rehearsal at {mined_at[:12]}"
                        )
                        continue
                    if plan.package.member in kept:
                        print(
                            f"  {plan.package.name} v{plan.version}: legs kept from the"
                            " discarded prepare; the base did not move its directory"
                        )
                        continue
                    validate_member(self._root, plan, release_dirs)
            prepared = True
        finally:
            if not prepared:
                rollback_prepare(self._root, self._members, floor_changes)
                git.switch(root, self.base)
                git.delete_branch(root, self.branch)
        from livery.workshop import format_manifest_trailer

        title = release_title([(plan.package.name, plan.version) for plan in plans])
        body = (
            "## Release summary\n"
            + "\n".join(f"- **{plan.package.name}** v{plan.version}" for plan in plans)
            + f"\n\nChangelog-At: {mined_at}\n"
            + format_manifest_trailer(manifest_payload)
        )
        return Submission(title=title, body=body)

    def _require_fresh_base(self) -> None:
        """Refuse a prepared branch whose base moved under it.

        hse merges the default branch into a stale release branch and
        re-verifies; livery's entries carry a mining point instead,
        and commits merged in beneath it would ship under-documented,
        so the stale branch is refused outright: abandon and re-run,
        and the fresh prepare mines everything. Deviation from hse
        ruled 2026-09-04 with issue #161.
        """
        root = self._root
        git.fetch(root)
        base_sha = git.run(root, "rev-parse", f"origin/{self.base}").strip()
        if git.is_ancestor(root, base_sha, "HEAD"):
            return
        fail(
            f"{self.base} has moved past this prepared release: commits"
            " it gained are not mined into the branch's entries, and"
            " releasing them under-documented is worse than re-preparing."
            f"\n  Run `{footman.prog()} abandon` on the branch, then"
            f" `{footman.prog()} workflow.release` again."
        )

    def _submission_from_ref(self) -> Submission:
        """The title and body the branch's member list states.

        Recovery reads the branch's committed member list, never the
        working tree and never commit subjects: a checkout standing
        elsewhere holds a different tree, and a rider commit is not
        part of what was prepared, so the rebuilt title stays
        consistent with the content the squash will carry.
        """
        import json

        root = self._root
        mined_at = git.run(root, "merge-base", "HEAD", f"origin/{self.base}").strip()
        pairs = member_pairs_at(root, "HEAD") or []
        trailer_line = ""
        text, _source = _manifest_at(
            root, "HEAD", include_history=True, members=self.members
        )
        from livery.workshop import format_manifest_trailer

        if text:
            with contextlib.suppress(ValueError, TypeError):
                loaded = json.loads(text)
                if isinstance(loaded, dict):
                    trailer_line = "\n" + format_manifest_trailer(loaded)
        body = (
            "## Release summary\n"
            + "\n".join(f"- **{name}** v{version}" for name, version in pairs)
            + f"\n\nChangelog-At: {mined_at}"
            + trailer_line
        )
        return Submission(title=release_title(pairs), body=body)

    def _merge_sha(self) -> str:
        """The merge commit SHA of this release's merged pull request, or empty."""
        from livery.workshop import pull_request_for

        with contextlib.suppress(ForgeError, git.GitError):
            pr = pull_request_for(self._repo, self._root, self.branch)
            if pr is not None and pr.merged_sha:
                return pr.merged_sha
        with contextlib.suppress(ForgeError):
            sha = self._repo.branch_sha(self.base)
            if sha:
                return sha
        return git.sha_of(self._root, f"origin/{self.base}")

    def on_merged(self) -> None:
        """The merge trigger dispatches the wave; follow it to its verdict.

        The wave's run is awaited by its id, then followed the way
        ``ci.status --trigger=release --wait`` follows it, so the act
        ends with the wave's own verdict and exit; the receipt tags
        say when each member is done. A wave timeout of zero reports
        the merge and names the dispatch verb as the confirmation
        instead of waiting: the engine's own tests run against a
        forge with no merge trigger.
        """
        if self._wave_timeout <= 0:
            print(
                "  merged; the merge trigger dispatches the wave, confirm it with"
                f" `{footman.prog()} workflow.release.dispatch`"
            )
            return
        transient = Transient(interval=_WAVE_POLL)
        merge_sha = self._merge_sha()
        before = {
            run.id
            for run in _wave_runs_answered(self._repo, transient)
            if not (merge_sha and getattr(run, "head_sha", "") == merge_sha)
        }
        run_id = await_wave(
            self._repo,
            before=before,
            merge_sha=merge_sha,
            timeout=self._wave_timeout,
            transient=transient,
        )
        if run_id is None:
            fail(
                "merged, but no release wave appeared within"
                f" {self._wave_timeout:.0f}s: the merge trigger's dispatch job"
                " runs after main's own verdict, so a red main or a slow"
                " queue is the usual cause. The recovery is"
                f" `{footman.prog()} workflow.release.dispatch` from any"
                " checkout, which answers green once the wave is up."
            )
        print(
            f"  merged; the merge trigger dispatched the wave, run {run_id}; the"
            " receipt tags say when each member is done"
        )
        run = next(
            (r for r in _wave_runs_answered(self._repo, transient) if r.id == run_id),
            None,
        )
        if run is None:
            return
        from livery.workshop import follow_run

        code = follow_run(self._repo, "release", run, timeout=self._wave_timeout)
        self._trace_the_chain()
        if code:
            raise SystemExit(code)

    def _trace_the_chain(self) -> None:
        """Fold everything this release caused into the command's own trace.

        A release is two commits and one hop. The branch commit carries
        the pull request's run, and the commit its merge made carries
        the base's own run and the wave dispatched at it. One walk from
        the branch holds the whole story, and a red wave's is the one
        most worth having, so this runs before the exit code does.

        The branch is already gone from a checkout that recovered a
        release it did not prepare, and then the release squash on the
        base is where the walk starts instead.
        """
        from livery.workshop import drop_chain

        root = self._root
        at = git.sha_of(root, self.branch)
        if not at:
            at, _subject = newest_release_squash(root, self.base)
        if line := drop_chain(self._repo, root, commit=at):
            print(f"  {line}")


#: The longest release title. GitHub's auto-merge refuses a squash
#: headline it judges too long, and its refusal names 80 characters.
TITLE_LIMIT = 80


def release_title(pairs: Sequence[tuple[str, str]]) -> str:
    """The release pull request's title: each member with its version, or a count.

    The title is the squash commit's headline, and arming hands it to
    GitHub's auto-merge, which refuses a long one. A set whose title
    would pass `TITLE_LIMIT` characters is counted instead; the pull
    request's body and the commit's body list every member.
    """
    listed = ", ".join(f"{name} v{version}" for name, version in pairs)
    title = f"chore(release): released {listed}"
    if len(title) <= TITLE_LIMIT:
        return title
    counted = "1 package" if len(pairs) == 1 else f"{len(pairs)} packages"
    return f"chore(release): released {counted}"


def runs_the_train(branch: str) -> bool:
    """Whether `workflow.release` on *branch* is the release train, not the dev act.

    ``main`` and the engine's reserved ``workflow/`` branches release;
    any other branch builds a dev wheel straight from its commit.
    """
    return branch == "main" or branch.startswith("workflow/")


def fresh_receipts(root: Path) -> None:
    """Fetch origin's tags, so a derivation reads every receipt a wave cut.

    A release wave tags its receipts on the remote, and this checkout
    holds them only after a fetch: a derivation from stale tags names
    versions the index already has. A checkout with no origin has only
    its own tags to read; one that cannot reach origin derives from its
    own and says so.
    """
    if not git.has_remote(root, "origin"):
        return
    try:
        git.fetch_tags(root)
    except git.GitError as error:
        print(
            "  origin could not be fetched, so the versions come from this"
            f" checkout's own tags: {error}"
        )


def _validate_plans(
    root: Path,
    plans: tuple[MemberPlan, ...],
    release_dirs: tuple[Path, ...],
    *,
    keep_going: bool,
) -> None:
    """Validate every member in *plans*; stop on first failure unless *keep_going*."""
    if not keep_going:
        for plan in plans:
            validate_member(root, plan, release_dirs)
        return
    passed = 0
    failures: list[tuple[MemberPlan, str]] = []
    for plan in plans:
        try:
            validate_member(root, plan, release_dirs)
        except (footman.Failed, SystemExit) as error:
            detail = str(error).strip() or "validation failed"
            failures.append((plan, detail))
            print(f"  FAILED {plan.package.name} v{plan.version}: {detail}")
        else:
            passed += 1
    total = len(plans)
    if failures:
        summary = "\n".join(
            f"    {plan.package.name} v{plan.version}: {reason}"
            for plan, reason in failures
        )
        print(f"  validated {passed}/{total} member(s); {len(failures)} failed")
        fail(
            f"validated {passed}/{total} member(s); {len(failures)} failed:\n{summary}"
        )
    print(f"  validated {passed}/{total} member(s); 0 failed")


def local_release(
    root: Path, members: tuple[Package, ...], *, keep_going: bool = False
) -> None:
    """Everything that stays on this machine, then the stamps roll back.

    Derive, stamp (so the built wheels carry the would-be versions),
    build, run the isolated legs, print the would-be release, restore
    the tree; ``dist/`` and the report remain. Publishing consent is
    never asked because nothing leaves the machine. When *keep_going*
    is True, validates every member in the set instead of stopping on
    the first failure and reports every failing member together. The
    derivation reads origin's receipts, fetched first, so it names the
    versions the armed act would
    (`livery.extensions.workflow._release_driver.fresh_receipts`).
    Before any of it, the act refuses while a file it would write has
    changes of its own, since the restore would discard them; a change
    anywhere else in the tree is left alone.
    """
    from livery.extensions.workflow._release import build_if_served

    fresh_receipts(root)
    earned = _Earned(root)
    widened = widen_breaking_members(root, members, earned=earned)
    if len(widened) > len(members):
        added = [p.member for p in widened if p not in members]
        print(f"  widened for breaking bump: {', '.join(added)}")
        members = widened
    _require_unchanged(root, members)
    clean_before = git.is_clean(root)
    head_sha = git.head_sha(root)
    plans = derive_plans(root, members, earned=earned)
    print("  act: local; nothing leaves this machine")
    floor_changes: list[str] = []
    try:
        floor_changes = bump_set_floors(root, plans)
        for plan in plans:
            prepare_release(root, plan.package.path, plan.version)
            build_if_served(plan.package, root)
        verify_set(root, plans)
        release_dirs = _wheel_dists(plans)
        _validate_plans(root, plans, release_dirs, keep_going=keep_going)
        if clean_before and head_sha:
            _write_rehearsal_receipt(root, head_sha, plans)
        listed = ", ".join(f"{plan.package.name} v{plan.version}" for plan in plans)
        print(f"  would release: {listed}")
        print("  wheels in each member's dist/; the tree is restored")
    finally:
        rollback_prepare(root, members, floor_changes)


def rehearse_flow(root: Path, members: tuple[Package, ...]) -> None:
    """Rehearse isolated wheel builds and tests across *members*, then roll back.

    Each member with unreleased commits is stamped at its derived version;
    already-released members with no unreleased commits are built and
    validated at their current version. Every member is validated with
    ``keep_going=True`` so one broken package never hides others, and the
    working tree is always restored in ``finally``.
    """
    import livery.tools as tools
    from livery.extensions.workflow._release import (
        _last_released,
        build_if_served,
        stamp_if_served,
    )

    if not members:
        print("  nothing to rehearse: no matching packages")
        return
    _require_unchanged(root, members)
    fresh_receipts(root)
    plan_list: list[MemberPlan] = []
    for package in members:
        released = _last_released(root, package)
        derived = derive_version(root, package, released=released)
        version = (
            derived if derived and derived != released else current_version(package)
        )
        plan_list.append(MemberPlan(package=package, version=version))
    plans = tuple(plan_list)
    print(f"  rehearsing {len(plans)} package(s); nothing leaves this machine")
    floor_changes: list[str] = []
    try:
        floor_changes = bump_set_floors(root, plans)
        stamped_any = bool(floor_changes)
        for plan in plans:
            if current_version(plan.package) != plan.version:
                stamp_if_served(plan.package, root, plan.version)
                stamped_any = True
        lock = root / "uv.lock"
        if stamped_any and lock.is_file():
            result = tools.uv.opts(cwd=root, nofail=True, recorded=False)("lock")
            if result.code != 0:
                fail(
                    "uv lock during release rehearsal failed:\n"
                    f"{result.stdout}{result.stderr}"
                )
        for plan in plans:
            build_if_served(plan.package, root)
        release_dirs = _wheel_dists(plans)
        _validate_plans(root, plans, release_dirs, keep_going=True)
        print("  rehearsal passed; the tree is restored")
    finally:
        rollback_prepare(root, members, floor_changes)


#: The release workflow, as the forges address one for a dispatch and
#: name one on a run (GitHub lists the path, Gitea the file; the
#: basename is the comparison).
RELEASE_WORKFLOW = "release.yml"

#: Events that can legitimately trigger a release wave: direct push on
#: ``.release-manifests/**`` and explicit ``workflow_dispatch``.
_RELEASE_WAVE_EVENTS: frozenset[str] = frozenset({"push", "workflow_dispatch"})


def _wave_runs(repo: Repository) -> tuple[Run, ...]:
    """The release workflow's newest wave runs (``push`` or ``workflow_dispatch``).

    Asked of the workflow's own listing, so every poll of a wave reads
    one page whatever else ran. Matches both direct ``push`` waves
    triggered by ``.release-manifests/**`` and ``workflow_dispatch`` waves.
    """
    from livery.workshop import RECENT_RUNS

    return tuple(
        run
        for run in repo.checks.runs(workflow=RELEASE_WORKFLOW, limit=RECENT_RUNS)
        if run.workflow.rsplit("/", 1)[-1] == RELEASE_WORKFLOW
        and (not run.event or run.event in _RELEASE_WAVE_EVENTS)
    )


#: Seconds between the train's polls of the wave's runs.
_WAVE_POLL = 5.0


def _wave_runs_answered(
    repo: Repository, transient: Transient, *, interval: float = _WAVE_POLL
) -> tuple[Run, ...]:
    """The wave's runs, asked again while the forge does not answer.

    An unreadable poll is a retry, as ``fm ci.status --wait`` treats it:
    *transient* counts the run of them, and a spent budget ends the train
    with the forge's words and the command that follows the wave, which
    runs on in CI whatever happens here.
    """
    try:
        return follow(
            repo,
            lambda: _wave_runs(repo),
            subject=_WAVE_SUBJECT,
            interval=interval,
            timeout=None,
            quiet=None,
            transient=transient,
        )
    except ForgeUnreachable as exc:
        fail(exc.line.strip())


def _wave_subject() -> str:
    """What a spent budget names: the wave runs on, and the verb that follows it."""
    return (
        "the wave runs on in CI; follow it with"
        f" `{footman.prog()} ci.status --trigger=release --wait`"
    )


_WAVE_SUBJECT = _wave_subject


def _ci_failure_on_merge(repo: Repository, merge_sha: str) -> Run | None:
    """A completed non-green merge ``ci.yml`` push run on *merge_sha*, or None."""
    for run in repo.checks.runs(head_sha=merge_sha):
        wf = run.workflow.rsplit("/", 1)[-1]
        if wf == RELEASE_WORKFLOW:
            continue
        if (wf and wf != "ci.yml") or (not wf and run.event != "push"):
            continue
        if run.status == "completed" and run.conclusion not in (
            "success",
            "skipped",
            "",
        ):
            return run
    return None


def await_wave(
    repo: Repository,
    *,
    before: set[int],
    merge_sha: str = "",
    timeout: float = 1800.0,
    interval: float = _WAVE_POLL,
    transient: Transient | None = None,
) -> int | None:
    """The id of the newest wave run not in *before*, or ``None`` when none appears.

    Any state counts: a wave that already finished by the time the
    poll saw it is still the wave that ran, and a confirmation that
    demanded a live run would miss a fast forge. When *merge_sha* is
    given and no wave run has appeared yet, inspects the merge commit's
    ``ci.yml`` push run and fails fast if it completed red instead of
    waiting out the full timeout. An unreadable poll is retried within
    *transient*'s budget.
    """

    def new_run() -> int | Pending:
        new = [run for run in _wave_runs(repo) if run.id not in before]
        if new:
            return new[0].id
        if merge_sha:
            failed_ci = _ci_failure_on_merge(repo, merge_sha)
            if failed_ci is not None:
                failed_jobs: list[str] = []
                try:
                    failed_jobs = [
                        job.name
                        for job in repo.checks.jobs(failed_ci.id)
                        if job.conclusion not in ("success", "skipped", "")
                    ]
                except ForgeError:
                    failed_jobs = []
                where = f" ({failed_ci.url})" if failed_ci.url else ""
                jobs_note = (
                    f"; failing job(s): {', '.join(failed_jobs)}" if failed_jobs else ""
                )
                fail(
                    f"merged at {merge_sha[:12]}, but its ci.yml run"
                    f" {failed_ci.id}{where} ended {failed_ci.conclusion}"
                    f"{jobs_note}, so the release wave will not dispatch"
                    " automatically. Fix the failure and run"
                    f" `{footman.prog()} workflow.release.dispatch`."
                )
        return Pending()

    try:
        return follow(
            repo,
            new_run,
            subject=_WAVE_SUBJECT,
            interval=interval,
            timeout=timeout,
            quiet=None,
            transient=transient,
        )
    except ForgeUnreachable as exc:
        fail(exc.line.strip())
    except FollowTimedOut:
        return None


def _pending_manifest_waves(
    root: Path, base: str, *, cut: set[str]
) -> list[tuple[str, list[str]]]:
    """Recent release squashes on *base* whose manifest receipts are not all cut.

    Reads each squash's manifest directly without requiring the workspace's
    package contracts to be checked out at *root*, oldest first.
    """
    from livery.workshop import changelog_at, read_manifest

    where = _base_ref(root, base)
    pending: list[tuple[str, list[str]]] = []
    taken: set[str] = set()
    for sha, subject in git.recent_commits(root, 50, ref=where):
        if not subject.startswith("chore(release): released"):
            continue
        if not changelog_at(git.commit_message(root, sha)):
            continue
        text, _source = _manifest_at(root, sha, include_history=False)
        pairs = read_manifest(text) if text else None
        if not pairs:
            continue
        uncut = [
            f"{member_path(root, directory)}/v{version}"
            for directory, version in pairs
            if f"{member_path(root, directory)}/v{version}" not in cut
            and directory not in taken
        ]
        taken.update(directory for directory, _version in pairs)
        if uncut:
            pending.append((sha, uncut))
    pending.reverse()
    return pending


def dispatch_flow(
    root: Path,
    repo: Repository,
    *,
    base: str = "main",
    at: str = "",
    workshop: str = "",
    again: bool = False,
    timeout: float = 60.0,
    interval: float = 2.0,
) -> list[str]:
    """Dispatch the wave for a merged, unpublished release, or say why not.

    Reads the manifest on ``origin/<base>`` after a fetch, whatever
    commit this checkout stands on, or at *at*, an older release squash
    a later release has moved past. A checkout behind the base would
    otherwise send the wave to the squash a later release took over.
    *workshop* names a released driver for the wave instead of the
    squash's own, the recovery for a wave whose workshop was the fault;
    empty runs the squash's. Green when there is none, or when
    every member's receipt tag is already on the remote: the
    manifest is permanent residue of the last release, so presence
    is not the signal, missing receipts are. A wave already in
    flight is reported green with its run id. A wave that already ran
    at the squash with the squash's own driver and ended failure is
    reported green too, with its run and the recoveries, and nothing
    is dispatched: the same wave fails the same way, and every merge
    would otherwise start one more copy of it. *again* dispatches it
    anyway, the gesture by hand once the cause is gone, and a named
    *workshop* is another wave. Otherwise the wave is dispatched on
    *base* with the commit that stamped the manifest as its ``ref``
    input, never this run's own sha, so an unrelated merge landing
    first cannot move the wave onto another tree; the dispatch is
    confirmed by the run id that appears, or refused with the reason.
    Remote state only, receipts by ``ls-remote`` and runs by the
    forge, so any checkout answers the same as CI.
    """
    from livery.workshop import (
        MANIFESTS_DIR,
        manifest_from_message,
        read_manifest,
        validate_workshop_version,
    )

    if workshop:
        try:
            workshop = validate_workshop_version(workshop)
        except ValueError as error:
            fail(str(error))

    where = at or _base_ref(root, base)
    if at:
        stamping = at
        text, source = _manifest_at(root, at, include_history=False)
        recorded = read_manifest(text) if text else None
        if not recorded:
            return [f"  no release manifest at {where}: nothing to dispatch"]
    else:
        wave_sha = git.last_commit_touching(root, MANIFESTS_DIR, ref=where)
        newest_squash, _subject = newest_release_squash(root, base)
        candidates = [sha for sha in (wave_sha,) if sha]
        if newest_squash and manifest_from_message(
            git.commit_message(root, newest_squash)
        ):
            candidates.append(newest_squash)
        stamping = _newest_commit(root, candidates)
        if not stamping:
            text, source = _manifest_at(root, where, include_history=False)
            recorded = read_manifest(text) if text else None
            if not recorded:
                return [f"  no release manifest at {where}: nothing to dispatch"]
            return [
                f"  {source} is at {where} but no commit touches it:"
                " nothing to dispatch"
            ]
        text, source = _manifest_at(root, stamping, include_history=False)
        recorded = read_manifest(text) if text else None
        if not recorded:
            return [f"  no release manifest at {where}: nothing to dispatch"]
    cut = set(git.remote_tags(root))
    receipts = [
        f"{member_path(root, directory)}/v{version}" for directory, version in recorded
    ]
    missing = [tag for tag in receipts if tag not in cut]
    if not missing:
        if not at:
            # A newer concurrent wave may finish before an older disjoint wave
            # has cut its receipts; pick up the oldest still-pending wave if any.
            older = [
                (sha, tags)
                for sha, tags in _pending_manifest_waves(root, base, cut=cut)
                if sha != stamping
            ]
            if older:
                stamping, missing_tags = older[0]
                missing = list(missing_tags)
                receipts = list(missing_tags)
        if not missing and not (again or workshop):
            return [
                f"  every receipt is cut ({', '.join(receipts)}): nothing to dispatch"
            ]
    missing_label = ", ".join(missing) or "none"
    live = [run for run in _wave_runs(repo) if run.status != "completed"]
    if live:
        return [
            f"  the wave is already in flight: run {live[0].id};"
            f" uncut so far: {missing_label}"
        ]
    _require_release_squash(root, stamping, base)
    if not workshop and not again:
        failed = _failed_wave_at(root, repo, stamping)
        if failed is not None:
            prog = footman.prog()
            return [
                f"  a wave already ran at {stamping[:12]} and ended failure: run"
                f" {failed.id} ({repo.web_url()}/actions/runs/{failed.id}); the same"
                f" wave fails the same way, so none is dispatched. Uncut:"
                f" {', '.join(missing)}",
                f"  to run it again once the cause is gone: `{prog}"
                " workflow.release.dispatch --again`; with a released driver:"
                f" `--workshop=<version>`; to give the release up: `{prog}"
                " workflow.release --abandon`",
            ]
    seen = {run.id for run in _wave_runs(repo)}
    inputs = {"ref": stamping}
    if workshop:
        inputs["workshop"] = workshop
    try:
        repo.checks.dispatch(RELEASE_WORKFLOW, ref=base, inputs=inputs)
    except ForgeError as error:
        # Red, never a printed line: the merge trigger's verdict is the
        # exit code, and a wave that did not start leaves the release
        # uncut until someone reads the log.
        fail(
            f"the forge refused the dispatch: {error}; uncut:"
            f" {missing_label}. Nothing started; on GitHub the job"
            " needs the actions: write grant, and the recovery by hand"
            f" is `{footman.prog()} workflow.release.dispatch`"
        )
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        new = [run for run in _wave_runs(repo) if run.id not in seen]
        if new:
            driver = f" driven by {workshop}" if workshop else ""
            return [
                f"  dispatched the wave at {stamping[:12]}{driver}: run {new[0].id};"
                f" uncut: {missing_label}"
            ]
        time.sleep(interval)
    return [
        "  the dispatch was accepted but no wave run appeared within"
        f" {timeout:.0f}s; re-run `{footman.prog()} workflow.release.dispatch`,"
        " which reports a wave that has since appeared"
    ]


def _failed_wave_at(root: Path, repo: Repository, squash: str) -> Run | None:
    """The newest wave about *squash* that ended failure, or None.

    Matches both direct ``push`` waves on *squash* and ``workflow_dispatch``
    waves recorded via ``runs_about``. The runs about the squash are the
    forge's listing for it and the runs that recorded themselves as its
    (`runs_about`), since a wave the forge filed under a tip that moved on
    is still the squash's. A cancelled wave, or one that never ran, is not
    a failure here: the next check dispatches again for those.
    """
    from livery.workshop import runs_about

    caused, _lines = runs_about(root, repo, squash)
    ids = {
        item.run_id
        for item in caused
        if not item.event or item.event in _RELEASE_WAVE_EVENTS
    }
    failed = [
        run
        for run in _wave_runs(repo)
        if (str(run.id) in ids or run.head_sha == squash)
        and run.status == "completed"
        and run.conclusion == "failure"
    ]
    return max(failed, key=lambda run: run.id) if failed else None


def _require_release_squash(root: Path, stamping: str, base: str) -> None:
    """Refuse to send the wave to a commit the wave itself would refuse.

    The wave publishes only from a release squash, recognised by the
    ``Changelog-At`` line (or legacy ``Mined-At`` on historical squashes)
    the pull request body becomes at the merge. The last commit touching
    the manifest on a release branch is the branch's own stamp commit,
    which carries no such line, so a dispatch from a checkout left on
    that branch would send a wave that refuses. The refusal names the
    squash on the base instead.
    """
    from livery.workshop import changelog_at

    if changelog_at(git.commit_message(root, stamping)):
        return
    squash, subject = newest_release_squash(root, base)
    prog = footman.prog()
    if squash:
        where = (
            f"the newest release squash on origin/{base} is {squash[:12]}"
            f" ({subject}); run `{prog} workflow.release.dispatch` from {base},"
            f" or `{prog} workflow.release.dispatch --at={squash[:12]}` here"
        )
    else:
        where = f"origin/{base} holds no release squash in its recent history"
    fail(
        f"{stamping[:12]} carries no Changelog-At line: it is a branch's stamp"
        " commit, not a release squash, and the wave would refuse it."
        f" {where}"
    )


def newest_release_squash(root: Path, base: str = "main") -> tuple[str, str]:
    """The newest release squash on the base, as (sha, subject); ("", "") when none."""
    from livery.workshop import changelog_at

    for sha, subject in git.recent_commits(root, 50, ref=_base_ref(root, base)):
        if subject.startswith("chore(release): released") and changelog_at(
            git.commit_message(root, sha)
        ):
            return sha, subject
    return "", ""


def _base_ref(root: Path, base: str) -> str:
    """``origin/<base>`` after a fetch when the clone knows it, else HEAD.

    The release squashes live on the base. HEAD equals the base on the
    merge trigger and on a person's main, and differs on a release
    branch, whose history lacks the squash it was merged as; a clone
    without the remote (a rig) has only HEAD.
    """
    with contextlib.suppress(git.GitError):
        git.fetch(root)
    try:
        git.object_id(root, f"origin/{base}")
    except git.GitError:
        return "HEAD"
    return f"origin/{base}"


def pending_release_waves(
    root: Path, base: str = "main"
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Every recent release squash whose receipts are not all cut, oldest first.

    A merged release whose wave died leaves the squash on the base
    with the stamps and changelogs landed and receipt tags missing.
    Re-preparing from that state derives an empty release (measured:
    an empty pull request the forge never agrees to merge), so the
    recovery is the wave at the squash, never a new pull request.
    Every release squash in the base's recent history is consulted, so
    a later release never strands an earlier died wave, and a checkout
    standing on a release branch still finds the squash it was merged
    as. A later release squash naming a package takes over that
    package's uncut receipt, so a squash abandoned for a new release
    (`fm workflow.release --abandon`) is never offered again. Each
    entry is the squash sha and its missing receipt tags.
    """
    from livery.workshop import discover_release

    cut = set(git.remote_tags(root))
    pending: list[tuple[str, tuple[str, ...]]] = []
    # Newest first: the packages a later release squash names.
    taken: set[str] = set()
    for sha, subject in git.recent_commits(root, 50, ref=_base_ref(root, base)):
        if not subject.startswith("chore(release): released"):
            continue
        try:
            released = discover_release(root, sha)
        except Failed:
            # Historical pre-migration release squashes (or non-manifest
            # commits sharing the subject prefix) have no per-wave manifest
            # or Release-Manifest trailer; skip them rather than stalling
            # every subsequent release train run.
            continue
        missing = tuple(
            f"{package.path}/v{version}"
            for package, version in released
            if f"{package.path}/v{version}" not in cut and package.path not in taken
        )
        taken.update(package.path for package, _version in released)
        if missing:
            pending.append((sha, missing))
    pending.reverse()
    return tuple(pending)


def pending_release_wave(root: Path) -> tuple[str, tuple[str, ...]] | None:
    """The oldest release squash with an uncut receipt, or None.

    The set-blind selection, for a dispatch with no set named:
    recoveries run in order, oldest first.
    """
    waves = pending_release_waves(root)
    return waves[0] if waves else None


def pending_release_wave_for(
    root: Path, members: tuple[Package, ...]
) -> tuple[str, tuple[str, ...]] | None:
    """The oldest uncut squash whose receipts touch *members*, or None.

    A release of one set must find its own died wave even when an
    older squash of another set is uncut too: that squash is the
    other set's recovery, named by the caller, never a reason to
    prepare this set again from a tree already stamped.
    """
    for sha, missing in pending_release_waves(root):
        if uncut_in_set(missing, members):
            return (sha, missing)
    return None


def uncut_in_set(
    missing: tuple[str, ...], members: tuple[Package, ...]
) -> tuple[str, ...]:
    """The uncut receipts, `packages/<member>/v<x>`, that belong to *members*."""
    names = {member.member for member in members}
    return tuple(tag for tag in missing if receipt_member(tag) in names)


release_group = workflow.group("release", help="The release train")


@release_group.default(interactive=True)
def workflow_release(
    *paths: str,
    armed: Annotated[bool, doc("arm the release PR to merge on green")] = False,
    wait: Annotated[
        bool,
        doc(
            "with --armed, follow the PR to merge and watch the publish wave"
            " (pass --no-wait to return as soon as the PR is armed)"
        ),
    ] = True,
    local: Annotated[
        bool, doc("derive, build, validate, report; nothing leaves the machine")
    ] = False,
    all_unreleased: Annotated[
        bool,
        doc("select every releasable workspace package with unreleased commits"),
    ] = False,
    force_unverified_base: Annotated[
        bool, doc("release without waiting for the base's own CI")
    ] = False,
    workshop: Annotated[
        str, doc("a released livery-workshop version to drive a re-dispatched wave")
    ] = "",
    abandon: Annotated[
        bool,
        doc(
            "prepare a new release over a died wave of this set instead of"
            " re-dispatching it"
        ),
    ] = False,
    prove: Annotated[
        bool, doc("run local isolated-wheel prove legs before submitting")
    ] = True,
) -> None:
    """Release a set of packages: the branch decides the act.

    Names the set positionally (``packages/forge`` or just ``forge``),
    or passes ``--all-unreleased`` to select every releasable workspace
    member with unreleased commits.
    On a main-family branch this is the release train: one PR,
    receipts per member, re-running the recovery at every step;
    ``--armed`` follows the pull request to its squash and the wave
    to its verdict, from main, the way ``submit --armed`` follows a
    feature pull request, and an unarmed run returns at once. On
    any other branch it is the dev act: a wheel straight from the
    branch at a dev version, published only to the configured custom
    index after a confirmation, no reserved branch, no PR, no tags.
    ``--local`` is everything that stays on this machine, on either
    branch mode; global ``-k`` / ``--keep-going`` (with ``--local``) validates
    every member in the set instead of stopping on the first failure.
    ``--workshop`` applies only to the recovery of a
    died wave: the named release drives the wave in place of the
    squash's own workshop. ``--abandon`` gives up that recovery: when
    no released workshop can drive the died wave, a new release of
    the set takes its uncut receipts over.
    """
    from livery.extensions.workflow._dev_release import dev_release
    from livery.workshop import this_repository, workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if git.is_sparse_checkout(root):
        fail(
            "sparse cone active: cannot run workflow.release from a partial"
            f" checkout; run '{footman.prog()} sparse.reset' first"
        )
    if all_unreleased and paths:
        fail("pass either package names or --all-unreleased, not both")
    if not all_unreleased and not paths:
        fail(
            f"name the set: `{footman.prog()} workflow.release forge` (one package) or"
            f" `{footman.prog()} workflow.release forge workshop` (an atomic set)"
        )
    if all_unreleased:
        members = unreleased_members(root)
        if not members:
            print("  nothing to release: no package has unreleased commits")
            return
    else:
        members = resolve_set(root, tuple(paths))
    branch = git.current_branch(root)
    if not branch:
        fail(
            "HEAD is detached, and the branch decides the act. Check out a"
            " branch (main for the release train, any feature branch for a"
            " dev build), then run this again."
        )
    if not runs_the_train(branch):
        dev_release(root, members, local=local)
        return
    if not all_unreleased:
        fresh_receipts(root)
        widened = widen_breaking_members(root, members)
        if len(widened) > len(members):
            added = [p.member for p in widened if p not in members]
            print(f"  widened for breaking bump: {', '.join(added)}")
            members = widened
    if local:
        local_release(root, members, keep_going=footman.keep_going())
        return
    print(f"  act: release train, from '{branch}'")
    pending = pending_release_wave_for(root, members)
    repo = this_repository(root)
    abandoned_squash = ""
    if abandon:
        if pending is None:
            fail(
                "--abandon gives up a died wave of this set, and no release"
                " squash has an uncut receipt in it; drop the flag to prepare"
                " a release"
            )
        squash, missing = pending
        abandoned_squash = squash
        print(
            f"  release squash {squash[:12]} abandoned; this release takes over"
            f" its uncut receipts: {', '.join(uncut_in_set(missing, members))}"
        )
        pending = None
    if pending is not None:
        squash, missing = pending
        print(f"  release squash {squash[:12]} has uncut receipts:")
        for name in missing:
            print(f"    {name}")
        # CI publishes, never this machine: the wave is dispatched
        # at the squash, the duplicate-tolerant wave walks past what
        # an earlier attempt already did, and nothing new prepares.
        print("  dispatching the wave at the squash; nothing new prepares")
        for line in dispatch_flow(root, repo, at=squash, workshop=workshop):
            print(line)
        print("  re-run to release work newer than the squash")
        return
    for squash, missing in pending_release_waves(root):
        # An uncut receipt outside this set is that set's recovery,
        # named so a person can run it; this release goes ahead.
        inside = uncut_in_set(missing, members)
        missing = tuple(tag for tag in missing if tag not in inside)
        if not missing:
            continue
        others = " ".join(sorted({receipt_member(tag) for tag in missing}))
        print(
            f"  release squash {squash[:12]} has uncut receipts outside this"
            f" set: {', '.join(missing)}; `{footman.prog()} workflow.release"
            f" {others}` re-dispatches its wave"
        )
    if workshop:
        fail(
            "--workshop pins the driver of a re-dispatched wave, and no"
            " release squash has an uncut receipt; drop the flag to prepare"
            " a release"
        )
    run_release(
        partial(
            ReleaseDriver,
            root,
            repo,
            members,
            armed=armed,
            force_unverified_base=force_unverified_base,
            wave_timeout=1800.0 if wait else 0.0,
            abandoned_ref=abandoned_squash,
            prove=prove,
        ),
        repo,
        root,
        armed=armed,
    )


def run_release(
    make_driver: Callable[[], ReleaseDriver],
    repo: Repository,
    root: Path,
    *,
    armed: bool,
) -> None:
    """Drive a release through the engine; an armed one re-derives a stale set.

    An armed release whose follow ends red because the base moved
    under its set prepares again on the moved base and follows again,
    up to [livery.workshop._release_driver.REDERIVE_LIMIT] prepares
    in all; any other red is the release's verdict and exits with it.
    """
    for attempt in range(1, REDERIVE_LIMIT + 1):
        driver = make_driver()
        try:
            run_workflow(driver, repo, root)
            return
        except SystemExit:
            if (
                not armed
                or attempt == REDERIVE_LIMIT
                or not set_moved(repo, root, driver.name)
            ):
                raise
            print(
                f"  {driver.branch}: the base moved under the set while its pull"
                f" request waited; re-deriving ({attempt} of"
                f" {REDERIVE_LIMIT - 1} re-derives)"
            )


#: How many times an armed release prepares in all: the first prepare
#: and its re-derives on a base that keeps moving under the set. A
#: base that moves faster than a release can prepare is a repository
#: where releases need merges held, and saying so beats looping.
REDERIVE_LIMIT = 3


def set_moved(repo: Repository, root: Path, name: str) -> bool:
    """Whether release *name*'s open pull request is stale in its set's paths."""
    from livery.extensions.workflow._workflow_state import workflow_states

    git.fetch(root)
    return any(
        wf.name == name and wf.blocker.name == "STALE_SET"
        for wf in workflow_states(repo, root)
    )


@release_group.task(name="rehearse")
def workflow_release_rehearse(
    *paths: str,
    unreleased_only: Annotated[
        bool, doc("rehearse only packages with unreleased commits")
    ] = False,
) -> None:
    """Rehearse isolated wheel validation across workspace packages and roll back.

    Builds and validates isolated wheels for every releasable workspace
    member (or the named *paths*, or only members with unreleased commits
    when ``--unreleased-only`` is set) with ``keep_going=True``, printing
    a pass/fail summary and restoring the working tree afterwards.
    """
    from livery.workshop import workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if git.is_sparse_checkout(root):
        fail(
            "sparse cone active: cannot run workflow.release from a partial"
            f" checkout; run '{footman.prog()} sparse.reset' first"
        )
    if paths and unreleased_only:
        fail("pass either package names or --unreleased-only, not both")
    if paths:
        members = resolve_set(root, tuple(paths))
    elif unreleased_only:
        members = unreleased_members(root)
        if not members:
            print("  nothing to rehearse: no package has unreleased commits")
            return
    else:
        members = releasable_members(root)
    rehearse_flow(root, members)


@release_group.task(name="dispatch")
def workflow_release_dispatch(
    at: Annotated[
        str, doc("an older release squash to dispatch instead of HEAD's")
    ] = "",
    workshop: Annotated[
        str, doc("a released livery-workshop version to drive the wave")
    ] = "",
    again: Annotated[
        bool, doc("dispatch although a wave already failed at the squash")
    ] = False,
) -> None:
    """Dispatch the release wave for a merged, unpublished release; green otherwise.

    The merge trigger's last task, and the recovery gesture by hand:
    it reads the manifest at HEAD and the receipts on the remote, so
    on a normal day it prints green, after a died merge run it
    dispatches, a wave in flight is reported with its run id, and a
    wave that already failed at the squash is reported with its run
    and dispatched again only on ``--again``. ``--at`` names an older
    release squash a later release has moved past; ``--workshop``
    names a released driver for a wave whose own workshop was the
    fault.
    """
    from livery.workshop import this_repository, workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if git.is_sparse_checkout(root):
        fail(
            "sparse cone active: cannot run workflow.release from a partial"
            f" checkout; run '{footman.prog()} sparse.reset' first"
        )
    for line in dispatch_flow(
        root, this_repository(root), at=at, workshop=workshop, again=again
    ):
        print(line)


@release_group.task(name="check-title", hidden=True)
def workflow_release_check_title(
    title: Annotated[str, doc("the PR title CI observed")] = "",
) -> None:
    """Verify a release PR's title against the release's member list.

    The publish wave discovers a release from the squash's member
    list; the title is presentation. This job keeps the two
    consistent: the gate job runs this first, so a title that no
    longer names what the list prepared is refused before the
    union and the verdict, and the merge waits for a person to fix
    the title. Without ``--title`` the title
    comes from the runner's event payload; a run that is not a pull
    request, or a pull request off a release branch, is green here
    and says so.
    """
    from livery.workshop import workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if git.is_sparse_checkout(root):
        fail(
            "sparse cone active: cannot run workflow.release from a partial"
            f" checkout; run '{footman.prog()} sparse.reset' first"
        )
    if not title:
        # The shell passes no title: the event payload names it, and
        # names the head branch too. An explicit --title is always
        # checked, whatever branch the runner is on.
        from livery.workshop import event_payload

        pull = (event_payload() or {}).get("pull_request") or {}
        title = str(pull.get("title") or "")
        if not title:
            print("  not a pull request: no title to check")
            return
        head_ref = str((pull.get("head") or {}).get("ref") or "")
        if head_ref and not head_ref.startswith("workflow/release/"):
            print(f"  {head_ref} is not a release branch: nothing to check")
            return
    branch = git.current_branch(root)
    recorded = member_pairs_at(root, "HEAD")
    if not recorded:
        print(f"  {branch}: no release member list; nothing to check")
        return
    expected = release_title(recorded)
    if title and title != expected:
        fail(
            f"the PR title does not match what the member list prepared:\n"
            f"    title:    {title}\n    prepared: {expected}\n"
            "  The title is presentation rebuilt from the branch's"
            " member list; restore it or re-run workflow.release."
        )
    print(f"  title matches the prepared release: {expected}")


@release_group.task(name="check-fresh", hidden=True)
def workflow_release_check_fresh(
    head: Annotated[str, doc("the pull request's head branch")] = "",
    base: Annotated[str, doc("the branch it merges into")] = "",
) -> None:
    """Refuse a release pull request whose base moved in its set's paths.

    The gate job runs this last, so the time between the check and
    the merge it allows is as short as the forge makes it. The
    release's manifest names its members and the commit the prepare
    mined at; a commit the base gained since then under a member's
    directory is code the stamped changelog does not cover, and the
    squash's publish would refuse it after the merge, where nothing
    can fix the squash. Refused here, the pull request waits while
    `workflow.release` re-derives it in place. Without ``--head`` the
    branches come from the runner's event payload; a run that is not
    a pull request, or one off a release branch, is green and says so.
    """
    import json

    from livery.workshop import read_manifest, workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if git.is_sparse_checkout(root):
        fail(
            "sparse cone active: cannot run workflow.release from a partial"
            f" checkout; run '{footman.prog()} sparse.reset' first"
        )
    if not head:
        from livery.workshop import event_payload

        pull = (event_payload() or {}).get("pull_request") or {}
        if not pull:
            print("  not a pull request: nothing to check")
            return
        head = str((pull.get("head") or {}).get("ref") or "")
        base = base or str((pull.get("base") or {}).get("ref") or "")
    if not head.startswith("workflow/release/"):
        print(f"  {head or 'this branch'} is not a release branch: nothing to check")
        return
    base = base or "main"
    text, source = _manifest_at(root, "HEAD", include_history=True)
    pairs = read_manifest(text) if text else None
    mined = ""
    if pairs:
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            mined = str(json.loads(text).get("mined-at") or "")
    if not pairs or not mined:
        print(
            f"  {source or 'release manifest'} records no mining point:"
            " nothing to check"
        )
        return
    git.fetch(root)
    by_member = {pkg.member: pkg for pkg in discover_packages(root)}
    pathspecs = tuple(
        spec
        for directory, _ in pairs
        for spec in (
            release_pathspecs(by_member[directory])
            if directory in by_member
            else (member_path(root, directory),)
        )
    )
    paths = tuple(
        by_member[directory].path
        if directory in by_member
        else member_path(root, directory)
        for directory, _ in pairs
    )
    moved = _moved_paths(root, f"{mined}..origin/{base}", pathspecs)
    if moved:
        listed = "\n".join(f"    {subject}" for subject in moved)
        members = " ".join(directory for directory, _ in pairs)
        fail(
            f"{base} moved under this release since its prepare at"
            f" {mined[:12]}:\n{listed}\n  Merged, the squash would ship code"
            " its changelog does not cover. `"
            f"{footman.prog()} workflow.release {members}` re-derives it in"
            " place; an armed release does that itself."
        )
    print(f"  fresh: {base} has not moved under {', '.join(paths)} since {mined[:12]}")


@release_group.task(name="build", hidden=True)
def workflow_release_build(
    ref: Annotated[str, doc("the release squash; empty means HEAD")] = "",
) -> None:
    """Build non-job-built release members and record their SHA-256 digests."""
    from livery.workshop import build_release_dists, workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if git.is_sparse_checkout(root):
        fail(
            "sparse cone active: cannot run workflow.release from a partial"
            f" checkout; run '{footman.prog()} sparse.reset' first"
        )
    manifest = build_release_dists(root, ref=ref)
    print(f"  built release distributions and wrote {manifest.relative_to(root)}")


@release_group.task(name="publish", hidden=True)
def workflow_release_publish(
    ref: Annotated[str, doc("the release squash; empty means HEAD")] = "",
    prebuilt: Annotated[
        bool, doc("trust the dist/ the run collected for each member a job builds")
    ] = False,
) -> None:
    """Publish the squash at --ref: the wave, receipts cut per member.

    The CI entry point after a release PR merges, and the recovery
    entry when a publish died mid-wave: everything already tagged is
    walked past. ``--ref`` exists because HEAD usually moves past the
    squash before a recovery runs. Each member publishes to the
    registry of the ecosystem its extensions release it to, and the
    wave reads what that registry serves through the probe they answer:
    the resolved index for a python package, the resolved conan target
    for a conan recipe that names a reference.
    ``--prebuilt`` says the jobs of the run already built the members
    they build before the wave, the workspace's ``job-built-members``
    answer: a platform-wheel member's dist/ holds the wheels collected
    from every platform, a conan member's the caches saved on every
    host, and the wave publishes them instead of building on this
    runner alone. Inside CI the wave decides that for itself: such a
    member whose dist/ already holds a file was fed by the run, since
    a runner's checkout starts with none.
    """
    import os

    from livery.forge import Registry
    from livery.workshop import (
        discover_packages,
        distributions,
        publish_release,
        resolve_registries,
        workspace_root,
    )

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if git.is_sparse_checkout(root):
        fail(
            "sparse cone active: cannot run workflow.release from a partial"
            f" checkout; run '{footman.prog()} sparse.reset' first"
        )
    ecosystems: set[str] = set()
    for pkg in discover_packages(root):
        if pkg.publish:
            with contextlib.suppress(Failed):
                for eco, _dist_name in distributions(pkg):
                    ecosystems.add(eco)
    publish_index = ""
    publish_token = ""
    if "python" in ecosystems or not ecosystems:
        resolved_targets = resolve_registries(root, "python")
        writable = tuple(item for item in resolved_targets if not item.read_only)
        if not writable or not any(
            item.releases or item.publish_url for item in writable
        ):
            from livery.extensions.workflow._dev_release import INDEX_VAR

            fail(
                "no publish address resolved for python: the declaration"
                " names only a read index, and an upload endpoint is"
                " never defaulted. Declare [[registries.python]] publish or"
                f" store = 'releases' in workshop.toml, or set {INDEX_VAR}."
            )
        single_http = len(writable) == 1 and not writable[0].releases
        publish_index = writable[0].publish_url if single_http else ""
        publish_token = (
            (os.environ.get("UV_PUBLISH_TOKEN", "") or writable[0].token)
            if single_http
            else os.environ.get("UV_PUBLISH_TOKEN", "")
        )
    if not prebuilt:
        prebuilt = collected_wheels(root, ref)
    # Each member's probe is its extensions' answer, asked once and
    # polled through the wave's whole wait.
    probes: dict[str, Registry] = {}

    def registry_for(package: Package) -> Registry:
        probe = probes.get(package.path)
        if probe is None:
            probe = probes[package.path] = workshop.package_registry(package)
        return probe

    receipts = publish_release(
        root,
        registry_for,
        ref=ref,
        index_url=publish_index,
        # UV_PUBLISH_TOKEN is the explicit override; the resolved
        # target's credential is the same seam the probe reads, so a
        # forge registry publishes with the lane token unprompted.
        token=publish_token,
        prebuilt=prebuilt,
    )
    print(f"  wave: {len(receipts)} member(s) published")


def collected_wheels(root: Path, ref: str) -> bool:
    """Whether the run collected what a job built for this wave, judged inside CI alone.

    The members a job builds before the wave are the workspace's
    ``job-built-members`` answer. A runner's checkout starts with no
    dist/, so a file in such a member's dist/ was collected from that
    job's artifact, and the wave trusts the collection; each member it
    trusts is printed with its job. Outside CI a dist/ may hold a stale
    local build, and the wave builds as asked.
    """
    from livery.workshop import JOB_BUILT_MEMBERS, answer, collected, discover_release
    from livery.workshop import ci_run as run_context

    if run_context() is None:
        return False
    built = answer(root, JOB_BUILT_MEMBERS)
    fed = False
    for package, _version in discover_release(root, ref or git.head_sha(root)):
        job = built.get(package.path)
        if job is not None and collected(package):
            print(
                f"  prebuilt: {package.name}: the run collected what the {job} job"
                " built"
            )
            fed = True
    return fed
