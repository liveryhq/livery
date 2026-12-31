"""Publish, probe, tag: the release train's receipt-cutting half.

Runs where the release PR's squash landed, discovery reads the ref
and nothing else: the members and their versions are the release's
member list as committed at the ref. Names and versions come from the
same place on purpose: reading names from the commit and versions
from the working tree would pair this release's members with
whatever a later release left in the tree, and the ``--ref``
recovery runs from exactly such a checkout. The squash title is
presentation, rebuilt from the same list, never parsed.

The wave: a member becomes eligible when every in-set dependency it
floors on has its receipt tag cut, and every eligible member runs
its publish, index probe, tag chain concurrently. A failed member
stops only its dependents; siblings complete and keep their tags,
and a re-run walks past everything already tagged, the
duplicate-tolerant publish making that safe.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import threading
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import livery.footman as footman
from livery import git
from livery.footman import Failed, fail
from livery.workshop import _lifecycle
from livery.workshop._packages import Package, discover_packages

if TYPE_CHECKING:
    from livery.workshop._queries import IsolatedPublisher
    from livery.workshop._registries import RegistryTarget

#: Directory holding per-wave release manifests (``<wave-slug>.json``) so
#: concurrent disjoint release branches never conflict on one root file.
MANIFESTS_DIR = ".release-manifests"

#: Structured trailer embedding the canonical single-line JSON manifest
#: payload in a release PR body and its resulting squash commit message.
MANIFEST_TRAILER = "Release-Manifest"

_MANIFEST_TRAILER_RE = re.compile(r"^Release-Manifest: (\{.*\})\r?$", re.M)


def release_manifest_path(members: Sequence[str]) -> str:
    """Deterministic per-wave manifest path under `MANIFESTS_DIR` for *members*.

    Raises:
        ValueError: when *members* contains no non-empty member names.
    """
    ordered = tuple(sorted(dict.fromkeys(m for m in members if m)))
    if not ordered:
        raise ValueError("release manifest requires at least one member")
    if len(ordered) == 1:
        slug = git.slug(ordered[0])
        if len(slug) > 48:
            digest = hashlib.sha256(ordered[0].encode("utf-8")).hexdigest()[:8]
            slug = f"{slug[:39].rstrip('-')}-{digest}"
    else:
        digest = hashlib.sha256("\0".join(ordered).encode("utf-8")).hexdigest()[:8]
        lead = "-".join(git.slug(m) for m in ordered[:2])[:39].rstrip("-")
        slug = f"{lead}-{digest}" if lead else digest
    return f"{MANIFESTS_DIR}/{slug}.json"


def format_manifest_trailer(payload: dict[str, Any]) -> str:
    """Render *payload* as a canonical single-line ``Release-Manifest`` trailer."""
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return f"{MANIFEST_TRAILER}: {encoded}"


def manifest_from_message(message: str) -> str:
    """Extract the JSON payload from a ``Release-Manifest`` trailer, or ``""``."""
    match = _MANIFEST_TRAILER_RE.search(message)
    return match.group(1) if match else ""


def manifest_paths_in_commit(root: Path, ref: str) -> tuple[str, ...]:
    """Per-wave manifest files under `MANIFESTS_DIR` added or modified at *ref*."""
    try:
        out = git.run(
            root,
            "diff-tree",
            "-m",
            "--first-parent",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--root",
            "--diff-filter=AM",
            ref,
            "--",
            MANIFESTS_DIR,
        )
    except git.GitError:
        return ()
    return tuple(
        sorted(
            line.strip() for line in out.splitlines() if line.strip().endswith(".json")
        )
    )


def manifest_at(root: Path, ref: str) -> tuple[str, str]:
    """Return ``(manifest_json, source)`` committed at *ref*, or ``("", "")``.

    Checks, in order:
    1. An embedded ``Release-Manifest: {...}`` trailer in *ref*'s commit message.
    2. A per-wave ``.release-manifests/<wave>.json`` added or modified by *ref*.
    """
    try:
        message = git.commit_message(root, ref)
    except git.GitError:
        message = ""
    trailer = manifest_from_message(message)
    if trailer and read_manifest(trailer) is not None:
        return trailer, MANIFEST_TRAILER
    touched = manifest_paths_in_commit(root, ref)
    if len(touched) == 1:
        text = git.file_at(root, ref, touched[0])
        if text:
            return text, touched[0]
    elif len(touched) > 1:
        readable = [
            (text, path)
            for path in touched
            if (text := git.file_at(root, ref, path))
            and read_manifest(text) is not None
        ]
        if len(readable) == 1:
            return readable[0]
    return "", ""


def _read_manifest_entries(text: str) -> tuple[tuple[str, str, str], ...] | None:
    """(package dir, name, version) triples from manifest *text*, or None.

    None for unreadable content, which the caller refuses: without
    the list there is no record of what the release contains.
    """
    import json

    try:
        data = json.loads(text)
        members = data["members"]
        entries = tuple(
            (str(m["dir"]), str(m.get("name") or ""), str(m["version"]))
            for m in members
        )
    except (ValueError, KeyError, TypeError):
        return None
    return entries or None


def read_manifest(text: str) -> tuple[tuple[str, str], ...] | None:
    """(package dir, version) pairs from manifest *text*, or None.

    None for unreadable content, which the caller refuses: without
    the list there is no record of what the release contains.
    """
    entries = _read_manifest_entries(text)
    if entries is None:
        return None
    return tuple((member_dir, version) for member_dir, _name, version in entries)


def _resolve_unjudged_member_dir(root: Path, raw_dir: str) -> tuple[Path, str] | None:
    """Locate an unmounted member directory for *raw_dir* under workspace roots."""
    from livery.workshop._packages import PACKAGES_DIR, package_roots

    cleaned = raw_dir.strip("/")
    if not cleaned:
        return None
    roots = package_roots(root)
    candidates: list[tuple[Path, str]] = []
    if not cleaned.startswith(f"{PACKAGES_DIR}/") and PACKAGES_DIR in roots:
        candidates.append((root / PACKAGES_DIR / cleaned, f"{PACKAGES_DIR}/{cleaned}"))
    for base in roots:
        if base == "." or cleaned == base or cleaned.startswith(f"{base}/"):
            candidates.append((root / cleaned, cleaned))
            break
    for cand_dir, cand_path in candidates:
        if cand_dir != root and cand_dir.is_dir():
            return cand_dir, cand_path
    return None


#: How long a member waits for the index to serve its version.
PROBE_TIMEOUT = 300.0
PROBE_POLL = 5.0


class Registry(Protocol):
    """The one probe the wave needs; livery.forge.SimpleRegistry fits."""

    def versions(self, name: str) -> tuple[str, ...]:
        """The published versions of *name*."""
        ...


@dataclass(frozen=True)
class Receipt:
    """One member's publish outcome."""

    package: Package
    version: str
    tag: str
    published: bool  # False when the duplicate tolerance skipped it


def discover_release(root: Path, ref: str) -> tuple[tuple[Package, str], ...]:
    """The members the release squash at *ref* releases, each with its version.

    The members and their versions are the release's member list,
    committed at *ref* as a per-wave ``.release-manifests/<wave>.json``
    file or embedded in the ``Release-Manifest`` commit trailer: the
    record the release branch writes when it prepares the set. They come in
    release order, every dependency before its dependents
    ([livery.workshop.order_topologically][]). A rider file in the
    squash changes nothing here, which is what makes hand-editing a
    release branch safe.

    Args:
        root: The workspace root.
        ref: The commit whose member list is read, as git names it.

    Returns:
        Each released member and the version the list states for it.

    Raises:
        Failed: when the commit carries no readable member list, since
            it is then no release squash, naming the flag that points
            the publish at the squash; and when the list names a member
            the workspace does not hold.
    """
    from dataclasses import replace

    from livery.workshop._contract import _UNJUDGED  # pyright: ignore[reportPrivateUsage]
    from livery.workshop._graph import order_topologically

    text, _source = manifest_at(root, ref)
    entries = _read_manifest_entries(text) if text else None
    if entries is None:
        fail(
            f"this commit is not a release squash: it carries no readable"
            f" {MANIFESTS_DIR}/<wave>.json manifest or"
            f" {MANIFEST_TRAILER} trailer, the member list a release branch"
            " commits. Publish runs on the merge commit of a workflow.release"
            " PR; pass --ref=<squash sha> when HEAD has moved past it."
        )
    discovered = discover_packages(root)
    listed = {p.member: p for p in discovered}
    by_path = {p.path: p for p in discovered}
    chosen: list[Package] = []
    stated: dict[str, str] = {}
    for raw_dir, stated_name, version in entries:
        member = listed.get(raw_dir) or by_path.get(raw_dir)
        if member is not None:
            if not member.name and stated_name:
                member = replace(member, name=stated_name)
        elif _UNJUDGED[0]:
            resolved_dir = _resolve_unjudged_member_dir(root, raw_dir)
            if resolved_dir is not None:
                cand_dir, cand_path = resolved_dir
                fallback_name = stated_name or cand_path.rsplit("/", 1)[-1]
                member = Package(
                    directory=cand_dir,
                    path=cand_path,
                    name=fallback_name,
                    depends=(),
                )
        if member is None:
            display = raw_dir if "/" in raw_dir else f"packages/{raw_dir}"
            fail(
                f"the release manifest at {ref[:10]} names"
                f" {display}, which is not a workspace package"
            )
        chosen.append(member)
        stated[member.path] = version
    in_order = order_topologically(tuple(chosen))
    return tuple((member, stated[member.path]) for member in in_order)


_CHANGELOG_AT_RE = re.compile(r"^Changelog-At: ([0-9a-f]{7,40})\r?$", re.M)
# Temporary, replaced by: removed once every active repository has cut a
# release carrying `Changelog-At:` (notes/20261207-queue-operations-and-loop-plan.md).
_LEGACY_MINED_AT_RE = re.compile(r"^Mined-At: ([0-9a-f]{7,40})\r?$", re.M)


def changelog_at(message: str) -> str:
    """The changelog point a release squash's *message* records, or ``""``.

    The driver writes ``Changelog-At: <sha>`` into the pull request body,
    which becomes the squash's message at the merge. Historical release
    squashes already on ``main`` may carry legacy ``Mined-At: <sha>``;
    ``Changelog-At`` wins when both appear. A commit without either line
    is not a release squash: a branch's own stamp commit, or a squash
    whose body was rewritten. The wave and the dispatch judge a commit by
    this one rule.
    """
    match = _CHANGELOG_AT_RE.search(message) or _LEGACY_MINED_AT_RE.search(message)
    return match.group(1) if match else ""


# Temporary, replaced by: kept alongside legacy `Mined-At:` read support so
# callers importing `livery.workshop._publish.mined_at` keep working until legacy
# `Mined-At:` support is retired (notes/20261207-queue-operations-and-loop-plan.md).
mined_at = changelog_at


def movement_check(root: Path, package: Package, ref: str) -> None:
    """Refuse when commits the entry never saw ride in this squash.

    The movement analysis's backstop. The driver records the changelog
    point in the squash body (``Changelog-At: <sha>``; historical squashes
    may carry legacy ``Mined-At: <sha>``), so the moved range is exact:
    commits between that point and the squash's parent touching this
    member's paths are code the stamped entry does not cover. A squash
    without the line is not the driver's, and publishing it is refused
    for the same reason.
    """
    point = changelog_at(git.commit_message(root, ref))
    if not point:
        fail(
            f"{package.name}: the squash at {ref[:10]} carries no Changelog-At"
            " line, so the movement backstop cannot run. Releases publish"
            " only from workflow.release squashes; re-run the release to"
            " produce one."
        )
    # The squash's first parent, spelled without a caret, which cmd.exe
    # drops on its way to a git run through a `.cmd` launcher on Windows.
    span = f"{point}..{ref}~1"
    moved = git.log_paths(root, span, (package.path,))
    if moved:
        listed = "\n".join(f"    {s}" for s in moved)
        fail(
            f"{package.name}: commits the stamped entry never saw are in"
            f" this squash:\n{listed}\n  the release went stale after"
            f" prepare. Re-run `{footman.prog()} workflow.release` to re-derive on the"
            " moved base; publishing this squash would ship code the"
            " changelog does not cover."
        )


#: The python registry kind name, kept in one constant so the base
#: does not scatter registry-kind literals across functions.
_PYTHON_REGISTRY = "python"


def index_target(index_url: str, token: str) -> RegistryTarget:
    """Make the python registry target an upload index names, *token* its credential.

    The release train's wave hands it to each member that releases
    python distributions, and the dev act to each member whose
    distributions are all python's: both read and publish at the one
    address the caller resolved.
    """
    from livery.workshop._registries import RegistryTarget

    return RegistryTarget(
        kind=_PYTHON_REGISTRY, url=index_url, publish_url=index_url, token=token
    )


def _dist_files(package: Package) -> list[Path]:
    """Non-hidden distribution files under *package*'s ``dist/`` directory.

    Skips dotfiles such as ``uv build``'s generated ``dist/.gitignore``
    so only real distribution artifacts are hashed, verified, or uploaded.
    """
    dist = package.directory / "dist"
    if not dist.is_dir():
        return []
    return sorted(
        path
        for path in dist.iterdir()
        if path.is_file() and not path.name.startswith(".")
    )


def collected(package: Package) -> bool:
    """Whether *package*'s ``dist/`` holds a file.

    Inside CI a runner's checkout starts with no ``dist/``, so a file
    there was collected from the artifact of a job that built the
    member before the wave.
    """
    return bool(_dist_files(package))


def probe_until_served(
    registry: Registry,
    name: str,
    version: str,
    *,
    timeout: float = PROBE_TIMEOUT,
    poll: float = PROBE_POLL,
) -> None:
    """Wait until the index serves *version*; the receipt's condition.

    An accepted upload is not a served wheel, and the tag is a
    receipt, so it waits on the probe, not the exit code.
    """
    from livery.workshop._verdict import FollowTimedOut, Pending, follow

    def served() -> bool | Pending:
        return True if version in registry.versions(name) else Pending()

    try:
        follow(
            None,
            served,
            subject=f"{name} {version} on the index",
            interval=poll,
            timeout=timeout,
            quiet=None,
            retried=(),
        )
    except FollowTimedOut:
        fail(
            f"{name} {version} was uploaded but the index never served"
            f" it within {timeout:.0f}s; re-run the publish once the"
            " index settles, everything already tagged is walked past"
        )


def floor_probe(
    package: Package,
    by_path: dict[str, Package],
    registry_for: Callable[[Package], Registry],
    *,
    coreleased: frozenset[str] = frozenset(),
) -> None:
    """Every declared floor must be servable before anything uploads.

    A floor no index can satisfy strands every consumer at install
    time, and refusing here is cheap where unpublishing is
    impossible.
    """
    for edge in package.depends:
        if edge.kind not in ("runtime", "build"):
            continue
        dependency = by_path.get(edge.path)
        floor = getattr(edge, "floor", "")
        if dependency is None or not floor or not dependency.publish:
            continue
        if f"{edge.path}/v{floor}" in coreleased:
            continue  # the wave itself serves this floor, receipts first
        # The dependency's own registry: a floor across ecosystems (the
        # extension on the library) lives in the conan target, not the
        # python index.
        served = registry_for(dependency).versions(dependency.name)
        floor_key = tuple(int(x) for x in floor.split("."))
        satisfied = any(
            tuple(int(x) for x in v.split(".")) >= floor_key
            for v in served
            if v.replace(".", "").isdigit()
        )
        if not satisfied:
            fail(
                f"{package.name} floors {dependency.name} at {floor}, and"
                " no served version satisfies it. Release"
                f" {dependency.name} first (or in the same set), or the"
                " uploaded wheel strands every consumer at install time."
            )


_TAG_LOCK = threading.Lock()

#: Error fragments GitHub returns when GITHUB_TOKEN tries to push a tag pointing
#: to a commit whose ``.github/workflows/`` tree differs from the default branch.
_WORKFLOW_TAG_REFUSAL_MARKERS: tuple[str, ...] = (
    "without `workflows` permission",
    "without 'workflows' permission",
    "create or update workflow",
)


class _WorkflowTagPushRefused(Exception):
    """GitHub refused a tag push over a ``.github/workflows/`` diff."""

    def __init__(self, tag: str, ref: str, detail: str) -> None:
        super().__init__(detail)
        self.tag = tag
        self.ref = ref
        self.detail = detail


def _is_workflow_tag_refusal(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in _WORKFLOW_TAG_REFUSAL_MARKERS)


def _local_tag_recovery_message(tag: str, ref: str, detail: str) -> str:
    return (
        f"remote refused receipt tag {tag} ({detail}).\n"
        "  GitHub blocks GITHUB_TOKEN from pushing tags on commits whose"
        " .github/workflows/ differs from main.\n"
        f"  Push from a checkout with workflows access:\n"
        f"    git tag -a {tag} {ref} -m {tag} && git push origin {tag}"
    )


def cut_tag(root: Path, tag: str, ref: str) -> None:
    """Cut and push the receipt, annotated, by name, idempotent."""
    with _TAG_LOCK:
        existing = git.tags(root)
        if tag not in existing:
            has_ident = bool(
                (
                    os.environ.get("GIT_COMMITTER_NAME")
                    or git.config_get(root, "user.name")
                )
                and (
                    os.environ.get("GIT_COMMITTER_EMAIL")
                    or git.config_get(root, "user.email")
                )
            )
            if has_ident:
                git.run(root, "tag", "-a", tag, ref, "-m", tag)
            else:
                name, email = git.tool_identity(footman.prog())
                git.run(
                    root,
                    "-c",
                    f"user.name={name}",
                    "-c",
                    f"user.email={email}",
                    "tag",
                    "-a",
                    tag,
                    ref,
                    "-m",
                    tag,
                )
        try:
            git.run(root, "push", "origin", tag)
        except git.GitError as error:
            detail = str(error)
            if _is_workflow_tag_refusal(detail):
                raise _WorkflowTagPushRefused(tag, ref, detail) from error
            raise


#: The words PyPI answers a new project's first upload with once one
#: account has created as many projects as its limit allows for now.
#: uv relays the server's message as text, and neither its exit code nor
#: any structured output tells this refusal apart, so this match is the
#: one place it is read; checked with uv 0.12.5.
NEW_PROJECT_LIMIT = "Too many new projects created"


def _downstream_fanout(ordered: tuple[Package, ...]) -> dict[str, int]:
    """Transitive dependent count within *ordered* for every package path."""
    from livery.workshop._graph import dependents_closure

    return {
        package.path: len(dependents_closure(ordered, {package.path})) - 1
        for package in ordered
    }


def _prioritize_wave(ordered: tuple[Package, ...]) -> tuple[Package, ...]:
    """Topologically valid order placing higher downstream fan-out members first."""
    fanout = _downstream_fanout(ordered)
    index = {package.path: idx for idx, package in enumerate(ordered)}
    depths: dict[str, int] = {}
    for package in ordered:
        depths[package.path] = max(
            (
                depths[edge.path] + 1
                for edge in package.depends
                if edge.kind in ("runtime", "build") and edge.path in depths
            ),
            default=0,
        )
    return tuple(
        sorted(
            ordered,
            key=lambda package: (
                depths[package.path],
                -fanout[package.path],
                index[package.path],
            ),
        )
    )


class _NewProjectGate:
    """Priority-ordered single-slot gate for new projects' first uploads.

    Serializes brand-new projects so a registry's new-project creation
    limit stops at the first refusal, and always grants the slot to the
    highest-priority remaining new project (most transitive dependents
    first, tie-broken by topological order) so hub packages upload ahead
    of leaves. Because dependency edges strictly increase downstream
    fan-out in a DAG, every dependency outranks its dependents and no
    deadlock can occur.
    """

    def __init__(self, order: Sequence[str]) -> None:
        self._rank: dict[str, int] = {path: idx for idx, path in enumerate(order)}
        self._pending: set[str] = set(order)
        self._active = False
        self._cond = threading.Condition()

    @contextlib.contextmanager
    def slot(self, path: str) -> Generator[None]:
        """Wait until *path* is the highest-priority remaining new project."""
        with self._cond:
            my_rank = self._rank[path]
            while self._active or any(
                self._rank[other] < my_rank for other in self._pending
            ):
                self._cond.wait()
            self._active = True
        try:
            yield
        finally:
            with self._cond:
                self._active = False
                self._pending.discard(path)
                self._cond.notify_all()

    def discard(self, path: str) -> None:
        """Remove *path* from pending when it fails or skips before uploading."""
        with self._cond:
            if path in self._pending:
                self._pending.remove(path)
                self._cond.notify_all()


def _order_new_projects(
    ordered: tuple[Package, ...],
    registry_for: Callable[[Package], Registry],
) -> tuple[list[Package], _NewProjectGate]:
    """New projects sorted by descending downstream fan-out, and their gate."""
    fanout = _downstream_fanout(ordered)
    index = {package.path: idx for idx, package in enumerate(ordered)}
    new_packages = sorted(
        (
            package
            for package in ordered
            if package.publish and not registry_for(package).versions(package.name)
        ),
        key=lambda package: (-fanout[package.path], index[package.path]),
    )
    return (
        new_packages,
        _NewProjectGate([package.path for package in new_packages]),
    )


def _run_first_upload(
    package_name: str,
    upload: Callable[[], bool],
    *,
    refused_new: list[str],
    new_projects: Sequence[Package],
    receipts_paths: Callable[[], set[str]],
) -> bool:
    """Upload a new project's first version, or name the limit that stops it."""
    if refused_new:
        raise SystemExit(
            f"{package_name}: not uploaded: the registry already refused a"
            f" new project in this wave ({refused_new[0]})"
        )
    try:
        return upload()
    except BaseException as exc:
        if NEW_PROJECT_LIMIT not in str(exc):
            raise
        refused_new.append(package_name)
        done_paths = receipts_paths()
        waiting = [pkg.name for pkg in new_projects if pkg.path not in done_paths]
        raise SystemExit(
            f"{package_name}: the registry refuses more new projects for now"
            f" ({NEW_PROJECT_LIMIT}): it limits how many one account creates"
            f" in a period. New projects still to create: {', '.join(waiting)}."
            f" Re-dispatch later with `{footman.prog()} workflow.release.dispatch`;"
            " the wave walks past what it already published."
        ) from exc


def _run_wave(
    ordered: tuple[Package, ...],
    run_member: Callable[[Package], None],
    receipts: dict[str, Receipt],
    failures: dict[str, BaseException],
) -> tuple[Receipt, ...]:
    """Run *run_member* over *ordered* in priority order and summarize failures."""
    submit_order = _prioritize_wave(ordered)
    with ThreadPoolExecutor(max_workers=max(len(ordered), 1)) as pool:
        futures = [pool.submit(run_member, p) for p in submit_order]
        for future in futures:
            exc = future.exception()
            if exc is not None and not isinstance(exc, (Failed, SystemExit)):
                raise exc
    if failures:
        detail = "; ".join(f"{path}: {failures[path]}" for path in sorted(failures))
        tagged = ", ".join(sorted(receipts)) or "none"
        fail(
            f"the wave stopped: {detail}\n  receipts already cut: {tagged}."
            " Fix the cause and re-run the publish; everything tagged is"
            " walked past."
        )
    return tuple(receipts[p.path] for p in ordered)


def publish_release(
    root: Path,
    registry_for: Callable[[Package], Registry],
    *,
    ref: str = "",
    index_url: str = "",
    token: str = "",
    probe_timeout: float = PROBE_TIMEOUT,
    probe_poll: float = PROBE_POLL,
    prebuilt: bool = False,
) -> tuple[Receipt, ...]:
    """The wave: verify, then publish, probe, tag per member.

    Eligibility is dependency tags: a member starts when every in-set
    dependency's receipt exists, independent members run abreast, a
    failure stops only its dependents. Every read is *ref*-scoped.
    Each member builds through its lifecycle's build, which judges the
    tags of the wheels it writes, and publishes to the target of the
    ecosystem its extensions release it to: the python target the
    caller resolved, *index_url* with *token*, or the one the registry
    ladder resolves for any other ecosystem. A member whose extensions
    answer no registry, or more than one, refuses the wave before
    anything uploads. With *prebuilt*, a member a job of the run builds
    before the wave (the workspace's ``job-built-members`` answer) is
    not built here: the wave publishes what the run collected into its
    ``dist/``, and refuses one whose ``dist/`` holds nothing, naming
    the job. Such a member's publish phase gets ``prebuilt`` true.
    """
    from livery.workshop._queries import JOB_BUILT_MEMBERS, answer

    resolved_ref = ref or git.head_sha(root)
    discovered = discover_release(root, resolved_ref)
    ordered = tuple(package for package, _version in discovered)
    versions = {package.path: version for package, version in discovered}
    epoch = int(git.run(root, "log", "-1", "--format=%ct", resolved_ref).strip() or "0")
    # Each member a job of the run builds before the wave, to the job.
    built = answer(root, JOB_BUILT_MEMBERS) if prebuilt else {}

    by_path = {p.path: p for p in discover_packages(root)}
    coreleased = frozenset(f"{p.path}/v{versions[p.path]}" for p in ordered)
    from livery.workshop._registries import resolve_registries

    # Each member goes to the writable target(s) of the ecosystem its
    # extensions release it to, and each target list is resolved once
    # before anything uploads. Read-only entries (such as a foreign
    # repository's release store) are skipped on publish.
    targets: dict[str, tuple[RegistryTarget, ...]] = {}
    if index_url:
        python_target = index_target(index_url, token)
        targets[python_target.kind] = (python_target,)
    releases_to = {p.path: _lifecycle.ecosystem(p) for p in ordered if p.publish}
    for ecosystem in releases_to.values():
        if ecosystem not in targets:
            if ecosystem == _PYTHON_REGISTRY:
                try:
                    all_entries = resolve_registries(root, ecosystem)
                except (Failed, SystemExit):
                    targets[ecosystem] = (index_target("", token),)
                    continue
                resolved = tuple(t for t in all_entries if not t.read_only)
            else:
                resolved = tuple(
                    t for t in resolve_registries(root, ecosystem) if not t.read_only
                )
            if not resolved:
                fail(
                    f"no writable {ecosystem} registry target resolved:"
                    " every declared entry is read-only"
                )
            targets[ecosystem] = resolved
    for package in ordered:
        tag = f"{package.path}/v{versions[package.path]}"
        verify_release(root, tag, coreleased=coreleased)
        movement_check(root, package, resolved_ref)
        floor_probe(package, by_path, registry_for, coreleased=coreleased)

    chosen = {p.path for p in ordered}
    done: dict[str, threading.Event] = {p.path: threading.Event() for p in ordered}
    receipts: dict[str, Receipt] = {}
    failures: dict[str, BaseException] = {}
    lock = threading.Lock()
    # A registry may limit how many new projects one account creates in
    # a period, as PyPI does. The members whose project the registry
    # does not know yet upload one at a time in descending downstream
    # fan-out order, so hubs go ahead of leaves and a refusal stops at
    # the first of them.
    new_projects, first_upload = _order_new_projects(ordered, registry_for)
    new_project_paths = {p.path for p in new_projects}
    refused_new: list[str] = []

    def _build_member(package: Package) -> None:
        """Build the member, or trust what the job that builds it collected."""
        job = built.get(package.path)
        if job is None:
            _lifecycle.build_release(package, root, epoch=epoch)
            return
        # The job built this member on each of its legs and the run
        # collected what every leg made; a build here would replace
        # that with what this runner's host alone can make.
        if not collected(package):
            fail(
                f"{package.name}: --prebuilt, and dist/ holds nothing the {job}"
                " job collected; re-run the release so that job builds it before"
                " the wave"
            )

    def receipts_paths() -> set[str]:
        with lock:
            return set(receipts)

    def _run_member(package: Package) -> None:
        version = versions[package.path]
        tag = f"{package.path}/v{version}"
        try:
            for edge in package.depends:
                if edge.kind in ("runtime", "build") and edge.path in chosen:
                    done[edge.path].wait()
                    if edge.path in failures:
                        raise SystemExit(
                            f"{package.name}: its dependency"
                            f" {edge.path} failed, so this member never"
                            " started"
                        )
            # A package that opts out of publishing is versioned,
            # built and tagged by the train and never uploaded: the
            # registry is neither probed nor written for it, and a
            # re-run walks past its tag the way it walks past a
            # served version. Its publish phase never runs.
            if not package.publish:
                if tag in git.tags(root):
                    print(
                        f"  {package.name} v{version}: already tagged;"
                        " publish = false, done"
                    )
                else:
                    _build_member(package)
                    cut_tag(root, tag, resolved_ref)
                    print(
                        f"  {package.name} v{version}: publish = false; the"
                        " registry upload skips, the tag and the changelog stand"
                    )
                with lock:
                    receipts[package.path] = Receipt(
                        package, version, tag, published=False
                    )
                return
            # A version the target already serves is walked past
            # before any build or upload: a re-run after a died
            # receipt, from CI or from a machine without a publish
            # credential, must reach the tag. The duplicate rejection
            # at the upload stays as the second net for two waves
            # racing.
            served = version in registry_for(package).versions(package.name)
            if tag in git.tags(root) and served:
                print(f"  {package.name} v{version}: already tagged and served; done")
                with lock:
                    receipts[package.path] = Receipt(
                        package, version, tag, published=False
                    )
                return
            _build_member(package)
            # The member's publish phase owns the upload; the wave hands it
            # each writable target of the ecosystem it releases to.
            member_targets = targets[releases_to[package.path]]
            if served:
                print(
                    f"  {package.name} v{version}: already served; walking"
                    " past the upload"
                )
                published = False
            else:
                if any(t.releases for t in member_targets) and tag not in git.tags(
                    root
                ):
                    # A release is addressed by its tag, so the tag
                    # exists before the assets do. The receipt is
                    # complete only once the probe sees them, which
                    # is why a tag alone no longer ends the member:
                    # a re-run finishes the upload.
                    cut_tag(root, tag, resolved_ref)

                def _publish_all() -> bool:
                    did_publish = False
                    for target in member_targets:
                        uploaded = _lifecycle.publish(
                            package,
                            root,
                            version=version,
                            target=target,
                            prebuilt=package.path in built,
                        )
                        did_publish = did_publish or uploaded
                    return did_publish

                if package.path in new_project_paths:
                    with first_upload.slot(package.path):
                        published = _run_first_upload(
                            package.name,
                            _publish_all,
                            refused_new=refused_new,
                            new_projects=new_projects,
                            receipts_paths=receipts_paths,
                        )
                else:
                    published = _publish_all()
            probe_until_served(
                registry_for(package),
                package.name,
                version,
                timeout=probe_timeout,
                poll=probe_poll,
            )
            cut_tag(root, tag, resolved_ref)
            with lock:
                receipts[package.path] = Receipt(
                    package, version, tag, published=published
                )
            print(f"  {package.name} v{version}: published, served, tagged")
        except BaseException as exc:
            with lock:
                failures[package.path] = exc
            raise
        finally:
            first_upload.discard(package.path)
            done[package.path].set()

    from livery.workshop._sdk_host import bind_workshop_host

    def _run_member_bound(package: Package) -> None:
        with bind_workshop_host(root):
            _run_member(package)

    return _run_wave(ordered, _run_member_bound, receipts, failures)


#: Relative path under the workspace root where the unprivileged release
#: ``build`` job records SHA-256 digests of every distribution it built
#: for the isolated ``publish`` job to verify before uploading (default
#: single-root ``packages/`` layout).
DIST_MANIFEST = "packages/.release-dists.json"


def dist_manifest_path(root: Path) -> str:
    """Workspace-relative path of the release distribution digest manifest."""
    from livery.workshop._packages import PACKAGES_DIR, package_roots

    if package_roots(root) == (PACKAGES_DIR,):
        return DIST_MANIFEST
    return ".workshop/release-dists.json"


#: Duplicate-upload responses tolerated by idempotent ``uv publish``.
_DUPLICATE_PHRASES = (
    "already exists",
    "duplicate",
    "file name has already been taken",
)


def _sha256_file(path: Path) -> str:
    """Lowercase hex SHA-256 digest of *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_release_dists(root: Path, *, ref: str = "") -> Path:
    """Build non-job-built release members and record their SHA-256 digests.

    Runs in the unprivileged ``build`` job (no publishing credentials).
    Members built by another job of the release trigger (such as native
    wheel jobs returned by ``job-built-members``) are skipped so their
    platform artifacts are not overwritten. Writes `DIST_MANIFEST` even
    when every member is built by another job so the ``dists`` artifact
    is always present and rooted at ``packages/``.
    """
    from livery.workshop._queries import JOB_BUILT_MEMBERS, answer

    resolved_ref = ref or git.head_sha(root)
    discovered = discover_release(root, resolved_ref)
    epoch = int(git.run(root, "log", "-1", "--format=%ct", resolved_ref).strip() or "0")
    job_built = answer(root, JOB_BUILT_MEMBERS)
    members_data: dict[str, dict[str, Any]] = {}
    for package, version in discovered:
        if package.path in job_built:
            continue
        _lifecycle.build_release(package, root, epoch=epoch)
        files = {
            artifact.name: _sha256_file(artifact) for artifact in _dist_files(package)
        }
        members_data[package.path] = {
            "name": package.name,
            "version": version,
            "files": files,
        }
    manifest_rel = dist_manifest_path(root)
    manifest_path = root / manifest_rel
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ref": resolved_ref, "members": members_data}
    manifest_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest_path


def verify_release_dists(root: Path, ref: str) -> dict[str, dict[str, Any]]:
    """Verify `DIST_MANIFEST` matches *ref* and every listed file's SHA-256.

    Refuses a missing manifest, unreadable JSON, a ref mismatch, a
    missing distribution file, or any digest mismatch before any
    credential is used to upload.
    """
    manifest_rel = dist_manifest_path(root)
    manifest_path = root / manifest_rel
    if not manifest_path.is_file():
        fail(
            f"missing {manifest_rel}: the unprivileged build job must produce"
            " release distributions and their digest manifest before isolated"
            " publish runs"
        )
    try:
        data = json.loads(manifest_path.read_text("utf-8"))
    except (OSError, ValueError) as error:
        fail(f"unreadable {manifest_rel}: {error}")
    if not isinstance(data, dict) or not isinstance(data.get("members"), dict):
        fail(f"malformed {manifest_rel}: expected object with 'ref' and 'members'")
    expected_ref = str(data.get("ref") or "")
    if expected_ref != ref:
        fail(
            f"{manifest_rel} was built for {expected_ref[:10]!r}, not"
            f" {ref[:10]!r}; refusing mismatched artifacts"
        )
    members = data["members"]
    for rel_path, entry in members.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("files"), dict):
            fail(f"malformed {manifest_rel} entry for {rel_path}")
        dist_dir = root / rel_path / "dist"
        for filename, expected_digest in entry["files"].items():
            file_path = dist_dir / filename
            if not file_path.is_file():
                fail(
                    f"missing built distribution {rel_path}/dist/{filename}"
                    f" listed in {manifest_rel}"
                )
            actual = _sha256_file(file_path)
            if actual != str(expected_digest):
                fail(
                    f"digest mismatch for {rel_path}/dist/{filename}:"
                    f" expected {expected_digest}, got {actual}"
                )
    return dict(members)


def _uv_publish_dists(
    package: Package, *, index_url: str, token: str, oidc: bool = False
) -> bool:
    """Upload prebuilt ``dist/*`` using ``uv publish`` without workspace code."""
    if not index_url:
        fail(
            f"{package.name}: no publish address resolved; declare"
            " [[registries.python]] publish in workshop.toml or set"
            " PYTHON_PUBLISH_INDEX"
        )
    dist_files = _dist_files(package)
    if not dist_files:
        fail(f"{package.name}: dist/ holds no prebuilt distributions to upload")
    command = ["uv", "publish", "--publish-url", index_url]
    if oidc and not token:
        command += ["--trusted-publishing", "always"]
    if token:
        command += ["--token", token]
    command += [str(path) for path in dist_files]
    # Always strip ambient UV_PUBLISH_* vars so each upload subprocess sees only
    # the explicit --token for its target (never leaking UV_PUBLISH_TOKEN onto a
    # secondary registry or an oidc = true target).
    auth_vars = ("UV_PUBLISH_TOKEN", "UV_PUBLISH_USERNAME", "UV_PUBLISH_PASSWORD")
    env = {k: v for k, v in os.environ.items() if k not in auth_vars}
    result = subprocess.run(
        command,
        cwd=package.directory,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return True
    output = f"{result.stdout}{result.stderr}"
    if any(phrase in output.lower() for phrase in _DUPLICATE_PHRASES):
        print(f"  {package.name}: already published; walking past")
        return False
    fail(f"uv publish ({package.name}) exited {result.returncode}:\n{output}")


@dataclass(frozen=True)
class WaveOutcome:
    """Result of one isolated publish or receipts-only run."""

    receipts: tuple[Receipt, ...]
    deferred_receipts: tuple[str, ...] = ()


def isolated_publish_release(
    root: Path,
    *,
    ref: str = "",
    index_url: str = "",
    token: str = "",
    registry_for: Callable[[Package], Registry] | None = None,
    uploader: Callable[[Package, str, str], bool] | None = None,
    probe_timeout: float = PROBE_TIMEOUT,
    probe_poll: float = PROBE_POLL,
) -> tuple[Receipt, ...]:
    """Verify prebuilt distributions and publish the wave in Tier 1 isolation.

    Runs without ``setup.sh``, without mounting workspace extensions,
    without loading ``tasks.py``, and without folding ``.repo.env``.
    Verifies `DIST_MANIFEST` SHA-256 digests, checks release movement
    and dependency floors, uploads prebuilt distributions via
    ``uv publish``, waits until the index serves each version, and cuts
    receipt tags in dependency order.
    """
    return isolated_publish_wave(
        root,
        ref=ref,
        index_url=index_url,
        token=token,
        registry_for=registry_for,
        uploader=uploader,
        probe_timeout=probe_timeout,
        probe_poll=probe_poll,
    ).receipts


def _isolated_publisher(package: Package) -> IsolatedPublisher | None:
    """Return the Tier-1 isolated publisher contributed for *package*, or None."""
    if not package.extensions:
        return None
    from livery.workshop._queries import ISOLATED_PUBLISH, answer

    return answer(package, ISOLATED_PUBLISH)


def isolated_publish_wave(
    root: Path,
    *,
    ref: str = "",
    index_url: str = "",
    token: str = "",
    registry_for: Callable[[Package], Registry] | None = None,
    uploader: Callable[[Package, str, str], bool] | None = None,
    probe_timeout: float = PROBE_TIMEOUT,
    probe_poll: float = PROBE_POLL,
    defer_workflow_tag_refusal: bool = False,
    receipts_only: bool = False,
) -> WaveOutcome:
    """Run an isolated release wave or verify-and-tag deferred receipts."""
    from dataclasses import replace

    from livery.forge import SimpleRegistry
    from livery.workshop._contract import unjudged
    from livery.workshop._packages import runtime_manifest_version
    from livery.workshop._registries import (
        RegistryTarget,
        registry_kind_spec,
        resolve_registries,
    )
    from livery.workshop._release_store import (
        CompositeRegistry,
        ReleaseRegistry,
        upload_release_assets,
    )

    with unjudged(live=True):
        if (root / "workshop.toml").is_file():
            from livery.workshop._contract import load_contract_unjudged
            from livery.workshop._forge_lane import _repo_name_or_empty
            from livery.workshop._tokens import (
                configure_ci_git_push_token,
                identity_config,
                in_ci,
                resolve_role_token,
            )

            if (
                in_ci()
                and identity_config(
                    load_contract_unjudged(root / "workshop.toml"), "automation"
                ).source
                == "app"
            ):
                app_tok, _ = resolve_role_token(
                    root, "automation", repo=_repo_name_or_empty(root)
                )
                if app_tok:
                    configure_ci_git_push_token(root, app_tok)
        resolved_ref = ref or git.head_sha(root)
        discovered = discover_release(root, resolved_ref)
        ordered = tuple(package for package, _version in discovered)
        versions = {package.path: version for package, version in discovered}
        verify_release_dists(root, resolved_ref)

        def _has_runtime_manifest(package: Package) -> bool:
            return bool(runtime_manifest_version(package))

        publishers_by_path: dict[str, IsolatedPublisher] = {}
        is_publishing: dict[str, bool] = {}
        python_paths: set[str] = set()
        eco_packages: dict[str, list[Package]] = {}
        eco_publishers: dict[str, IsolatedPublisher] = {}
        generic_release_paths: set[str] = set()

        for package in ordered:
            publisher = _isolated_publisher(package)
            if publisher is not None:
                eco = publisher.ecosystem
                shared = eco_publishers.setdefault(eco, publisher)
                if not package.publish or not shared.is_publishable(package):
                    if collected(package):
                        is_publishing[package.path] = True
                        generic_release_paths.add(package.path)
                    else:
                        publishers_by_path[package.path] = shared
                        is_publishing[package.path] = False
                    continue
                publishers_by_path[package.path] = shared
                is_publishing[package.path] = True
                eco_packages.setdefault(eco, []).append(package)
            elif _has_runtime_manifest(package):
                is_publishing[package.path] = True
                python_paths.add(package.path)
            else:
                is_publishing[package.path] = True
                generic_release_paths.add(package.path)

        targets_by_eco: dict[str, tuple[RegistryTarget, ...]] = {}
        if (
            python_paths
            or index_url
            or (not eco_packages and not generic_release_paths)
        ):
            if index_url:
                read_url = index_url
                resolved_token = token
                resolved_oidc = False
                if registry_for is None:
                    all_targets = resolve_registries(root, _PYTHON_REGISTRY)
                    first = next(
                        (t for t in all_targets if not t.read_only), all_targets[0]
                    )
                    read_url = first.url or index_url
                    resolved_token = token or first.token
                    resolved_oidc = first.oidc
                targets_by_eco[_PYTHON_REGISTRY] = (
                    RegistryTarget(
                        kind=_PYTHON_REGISTRY,
                        url=read_url,
                        publish_url=index_url,
                        token=resolved_token,
                        oidc=resolved_oidc,
                    ),
                )
            else:
                all_targets = resolve_registries(root, _PYTHON_REGISTRY)
                candidates = tuple(t for t in all_targets if not t.read_only)
                # Apply ambient UV_PUBLISH_TOKEN only to a lone non-OIDC,
                # non-releases target without an explicit token-env, so a fallback
                # token never overwrites a secondary registry or oidc = true target.
                http_targets = [t for t in candidates if not t.releases]
                apply_ambient = (
                    bool(token)
                    and len(http_targets) == 1
                    and not http_targets[0].oidc
                    and not http_targets[0].token_env
                    and not http_targets[0].token
                )
                targets_by_eco[_PYTHON_REGISTRY] = tuple(
                    replace(t, token=token) if (apply_ambient and not t.releases) else t
                    for t in candidates
                )
            if python_paths and not receipts_only:
                py_targets = targets_by_eco[_PYTHON_REGISTRY]
                if not py_targets:
                    fail(
                        "no writable python registry target resolved:"
                        " every declared entry is read-only"
                    )
                if any(not t.releases and not t.publish_url for t in py_targets):
                    fail(
                        "no publish address resolved: declare [[registries.python]]"
                        " publish or store = 'releases' in workshop.toml or set"
                        " PYTHON_PUBLISH_INDEX"
                    )

        for eco in eco_packages:
            if eco == _PYTHON_REGISTRY and eco in targets_by_eco:
                continue
            all_eco_targets = resolve_registries(root, eco)
            candidates = tuple(t for t in all_eco_targets if not t.read_only)
            spec = registry_kind_spec(eco)
            ambient_var = spec.credential_var if spec is not None else ""
            ambient_val = os.environ.get(ambient_var, "") if ambient_var else ""
            http_targets = [t for t in candidates if not t.releases]
            apply_ambient = (
                bool(ambient_val)
                and len(http_targets) == 1
                and not http_targets[0].oidc
                and not http_targets[0].token_env
                and not http_targets[0].token
            )
            eco_targets = tuple(
                replace(t, token=ambient_val)
                if (apply_ambient and not t.releases)
                else t
                for t in candidates
            )
            if not receipts_only:
                if not eco_targets:
                    fail(
                        f"no writable {eco} registry target resolved:"
                        " every declared entry is read-only"
                    )
                if any(not t.releases and not t.publish_url for t in eco_targets):
                    fail(
                        f"no publish address resolved for {eco}: declare"
                        f" [[registries.{eco}]] publish or store = 'releases'"
                        " in workshop.toml"
                    )
            targets_by_eco[eco] = eco_targets

    if registry_for is None:
        python_probe: Registry | None = None
        if _PYTHON_REGISTRY in targets_by_eco:
            py_writable = targets_by_eco[_PYTHON_REGISTRY]
            probe_targets = (
                tuple(t for t in py_writable if not t.releases)
                if receipts_only
                else py_writable
            )
            probes: list[Registry] = [
                ReleaseRegistry(root, target=target)
                if target.releases
                else SimpleRegistry(target.url, token=target.token)
                for target in probe_targets
            ]
            if probes:
                python_probe = (
                    probes[0] if len(probes) == 1 else CompositeRegistry(probes)
                )

        def _default_registry(package: Package) -> Registry:
            pkg_publisher = publishers_by_path.get(package.path)
            if pkg_publisher is None:
                pkg_publisher = _isolated_publisher(package)
                if pkg_publisher is not None:
                    publishers_by_path[package.path] = pkg_publisher
            if pkg_publisher is not None:
                eco = pkg_publisher.ecosystem
                if eco not in targets_by_eco:
                    all_eco = resolve_registries(root, eco)
                    targets_by_eco[eco] = tuple(t for t in all_eco if not t.read_only)
                eco_writable = targets_by_eco[eco]
                probe_targets = (
                    tuple(t for t in eco_writable if not t.releases)
                    if receipts_only
                    else eco_writable
                )
                return pkg_publisher.registry_for(root, package, probe_targets)
            if python_probe is not None:
                return python_probe
            fail(f"{package.name}: no registry configured")

        probe_for: Callable[[Package], Registry] = _default_registry
    else:
        probe_for = registry_for

    def _upload_to_targets(package: Package, version: str) -> bool:
        pkg_publisher = publishers_by_path.get(package.path)
        pkg_targets = (
            targets_by_eco[pkg_publisher.ecosystem]
            if pkg_publisher is not None
            else targets_by_eco[_PYTHON_REGISTRY]
        )
        uploaded_any = False
        for target in pkg_targets:
            if target.releases:
                dists = _dist_files(package)
                did = upload_release_assets(
                    root,
                    package=package,
                    version=version,
                    files=dists,
                    commit=resolved_ref,
                )
            elif uploader is not None:
                did = uploader(package, target.publish_url, target.token)
            elif pkg_publisher is not None:
                did = pkg_publisher.upload(
                    package, root, version=version, target=target
                )
            else:
                did = _uv_publish_dists(
                    package,
                    index_url=target.publish_url,
                    token=target.token,
                    oidc=target.oidc,
                )
            uploaded_any = uploaded_any or did
        return uploaded_any

    with unjudged(live=True):
        by_path = {p.path: p for p in discover_packages(root)}
        coreleased = frozenset(f"{p.path}/v{versions[p.path]}" for p in ordered)
        for package in ordered:
            tag = f"{package.path}/v{versions[package.path]}"
            verify_release(root, tag, coreleased=coreleased, isolated=True)
            movement_check(root, package, resolved_ref)
            if (
                is_publishing[package.path]
                and package.path not in generic_release_paths
                and not receipts_only
            ):
                floor_probe(package, by_path, probe_for, coreleased=coreleased)
        if not receipts_only:
            for eco, eco_pkgs in eco_packages.items():
                eco_manifest = {pkg.name: versions[pkg.path] for pkg in eco_pkgs}
                eco_publishers[eco].validate_wave(
                    root, tuple(eco_pkgs), targets_by_eco[eco], eco_manifest
                )
        publishable_ordered = tuple(
            p
            for p in ordered
            if is_publishing[p.path] and p.path not in generic_release_paths
        )
        new_projects, first_upload = (
            ([], _NewProjectGate(()))
            if receipts_only
            else _order_new_projects(publishable_ordered, probe_for)
        )
        new_project_paths = {p.path for p in new_projects}

    chosen = {p.path for p in ordered}
    done: dict[str, threading.Event] = {p.path: threading.Event() for p in ordered}
    receipts: dict[str, Receipt] = {}
    deferred_receipts: list[str] = []
    failures: dict[str, BaseException] = {}
    lock = threading.Lock()
    refused_new: list[str] = []

    def receipts_paths() -> set[str]:
        with lock:
            return set(receipts)

    def _try_cut_tag(tag: str) -> bool:
        """Push *tag*; return False when deferred to the receipts fallback job."""
        try:
            cut_tag(root, tag, resolved_ref)
        except _WorkflowTagPushRefused as refused:
            if defer_workflow_tag_refusal:
                with lock:
                    if tag not in deferred_receipts:
                        deferred_receipts.append(tag)
                print(
                    f"  {tag}: tag push deferred to receipts job"
                    " (GITHUB_TOKEN blocked on workflow diff)"
                )
                return False
            fail(_local_tag_recovery_message(refused.tag, refused.ref, refused.detail))
        return True

    def _run_member(package: Package) -> None:
        version = versions[package.path]
        tag = f"{package.path}/v{version}"
        try:
            with unjudged(live=True):
                for edge in package.depends:
                    if edge.kind in ("runtime", "build") and edge.path in chosen:
                        done[edge.path].wait()
                        if edge.path in failures:
                            raise SystemExit(
                                f"{package.name}: its dependency {edge.path} failed,"
                                " so this member never started"
                            )
                if not is_publishing[package.path]:
                    if tag not in git.tags(root):
                        _try_cut_tag(tag)
                    with lock:
                        receipts[package.path] = Receipt(
                            package, version, tag, published=False
                        )
                    return
                if package.path in generic_release_paths:
                    tagged = True
                    if tag not in git.tags(root):
                        tagged = _try_cut_tag(tag)
                    if not tagged:
                        with lock:
                            receipts[package.path] = Receipt(
                                package, version, tag, published=False
                            )
                        return
                    published = (
                        upload_release_assets(
                            root,
                            package=package,
                            version=version,
                            files=_dist_files(package),
                            commit=resolved_ref,
                        )
                        if collected(package)
                        else False
                    )
                    with lock:
                        receipts[package.path] = Receipt(
                            package, version, tag, published=published
                        )
                    print(f"  {package.name} v{version}: published, tagged")
                    return
                pkg_publisher = publishers_by_path.get(package.path)
                pkg_targets = (
                    targets_by_eco[pkg_publisher.ecosystem]
                    if pkg_publisher is not None
                    else targets_by_eco[_PYTHON_REGISTRY]
                )
                if receipts_only:
                    if tag in git.tags(root):
                        with lock:
                            receipts[package.path] = Receipt(
                                package, version, tag, published=False
                            )
                        return
                    has_http = any(not t.releases for t in pkg_targets)
                    has_releases = any(t.releases for t in pkg_targets)
                    if has_http:
                        served_versions = probe_for(package).versions(package.name)
                        if version not in served_versions:
                            fail(
                                f"{package.name} v{version}: not served on the"
                                " index yet; refusing to cut receipt tag"
                            )
                    _try_cut_tag(tag)
                    published = False
                    if has_releases and collected(package):
                        published = upload_release_assets(
                            root,
                            package=package,
                            version=version,
                            files=_dist_files(package),
                            commit=resolved_ref,
                        )
                    with lock:
                        receipts[package.path] = Receipt(
                            package, version, tag, published=published
                        )
                    print(f"  {package.name} v{version}: verified, tagged")
                    return
                served = version in probe_for(package).versions(package.name)
                if tag in git.tags(root) and served:
                    with lock:
                        receipts[package.path] = Receipt(
                            package, version, tag, published=False
                        )
                    return
                if not collected(package):
                    fail(
                        f"{package.name}: dist/ holds no prebuilt distributions"
                        " collected from build or wheels jobs"
                    )
                if served:
                    published = False
                else:
                    if (
                        any(t.releases for t in pkg_targets)
                        and tag not in git.tags(root)
                        and not _try_cut_tag(tag)
                    ):
                        # Defer GitHub Release asset upload to receipts job;
                        # still upload any non-releases HTTP index targets.
                        http_only = tuple(t for t in pkg_targets if not t.releases)
                        if not http_only:
                            with lock:
                                receipts[package.path] = Receipt(
                                    package, version, tag, published=False
                                )
                            return
                    if package.path in new_project_paths:
                        with first_upload.slot(package.path):
                            published = _run_first_upload(
                                package.name,
                                lambda: _upload_to_targets(package, version),
                                refused_new=refused_new,
                                new_projects=new_projects,
                                receipts_paths=receipts_paths,
                            )
                    else:
                        published = _upload_to_targets(package, version)
                probe_until_served(
                    probe_for(package),
                    package.name,
                    version,
                    timeout=probe_timeout,
                    poll=probe_poll,
                )
                tagged = _try_cut_tag(tag)
                with lock:
                    receipts[package.path] = Receipt(
                        package, version, tag, published=published
                    )
                status = (
                    "published, served, tagged"
                    if tagged
                    else "published, served, tag deferred"
                )
                print(f"  {package.name} v{version}: {status}")
        except BaseException as exc:
            with lock:
                failures[package.path] = exc
            raise
        finally:
            first_upload.discard(package.path)
            done[package.path].set()

    completed = _run_wave(ordered, _run_member, receipts, failures)
    return WaveOutcome(
        receipts=completed,
        deferred_receipts=tuple(deferred_receipts),
    )


@dataclass(frozen=True)
class ReleasePlan:
    """One verified release: the package and the version the tag names.

    Attributes:
        package: The workspace package being released.
        version: The semver the tag carries.
    """

    package: Package
    version: str


def verify_release(
    root: Path,
    tag: str,
    *,
    coreleased: frozenset[str] = frozenset(),
    isolated: bool = False,
) -> ReleasePlan:
    """Check *tag* against the tree; every finding fails verbatim."""
    from livery.workshop._lifecycle import current_version
    from livery.workshop._packages import (
        release_tag,
        runtime_manifest_version,
    )
    from livery.workshop._queries import CURRENT_VERSION, answer
    from livery.workshop._release_notes import release_notes

    found = release_tag(tag)
    if found is None:
        fail(f"tag {tag!r} does not match <package-path>/v<semver>")
    path, version = found
    packages = {package.path: package for package in discover_packages(root)}
    package = packages.get(path)
    if package is None and isolated:
        resolved_dir = _resolve_unjudged_member_dir(root, path)
        if resolved_dir is not None:
            cand_dir, cand_path = resolved_dir
            package = Package(
                directory=cand_dir,
                path=cand_path,
                name=cand_path.rsplit("/", 1)[-1],
                depends=(),
            )
    if package is None:
        fail(f"tag names {path}, which is not a workspace package")
    problems = []
    if isolated:
        declared = answer(package, CURRENT_VERSION) or runtime_manifest_version(package)
        if declared and declared != version:
            problems.append(f"tag says {version}, the package declares {declared}")
    else:
        declared = current_version(package)
        if declared != version:
            problems.append(f"tag says {version}, the package declares {declared}")
    notes = release_notes(root)
    if notes is not None:
        problems += notes.verify(package, version)
    released = set(git.tags(root))
    for edge in package.depends:
        if edge.kind not in ("runtime", "build") or not edge.floor:
            continue
        wanted = f"{edge.path}/v{edge.floor}"
        if wanted in coreleased:
            continue
        if wanted not in released:
            problems.append(
                f"the floor on {edge.path} is {edge.floor}, and no tag"
                f" {wanted} exists: floors must name released versions"
            )
    if problems:
        fail(f"release {tag} refused:\n  " + "\n  ".join(problems))
    return ReleasePlan(package=package, version=version)
