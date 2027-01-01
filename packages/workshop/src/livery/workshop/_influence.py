"""Which files a step or CI job reads, and which of them a change touched.

A step or CI job declares its inputs on its record
([livery.workshop._steps.StepRecord][] ``inputs``, or
[livery.workshop._triggers.Job][] ``inputs``): every entry of ``reads`` or
``widens`` names one set of files through ``category``, ``channel``,
one of the base's four named sets (`NAMED_SETS`), or a root-relative
``glob`` pattern, optionally narrowed by ``suffixes`` and, on a category
read, ``ignore`` rule codes.

Two widenings hold for every workspace step. A run that knows nothing of
what changed (the whole gate) judges everything. A step whose own code
changed judges everything, since its rule moved, not the files: the
member package that ships it changed under its sources, or, for a step
installed from an index, the lock moved.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from livery import git
from livery.workshop._categories import category_of, matches
from livery.workshop._packages import Package

#: The lock an installed step's version moves with.
LOCK = "uv.lock"

#: The four named sets the base defines, outside the category and channel axes.
NAMED_SETS = frozenset({"graph", "extension-sources", "declarations", "tasks"})

#: Prose and licences that never belong to ``graph`` or ``extension-sources``.
_PROSE_OR_LICENCE = (
    "**/*.md",
    "LICENSE",
    "**/LICENSE",
    "LICENSE-MIT",
    "**/LICENSE-MIT",
    "LICENSE-APACHE",
    "**/LICENSE-APACHE",
)


@dataclass(frozen=True)
class Changes:
    """What changed since the tree a gate measures from.

    Attributes:
        root: The workspace root.
        paths: The changed paths, root-relative posix, deleted ones
            included.
        before: The commit or tree the paths were taken from; empty
            when the caller named the paths itself.
    """

    root: Path
    paths: tuple[str, ...]
    before: str = ""

    def removed(self) -> tuple[str, ...]:
        """The changed paths the working tree no longer holds: deleted or moved."""
        return tuple(path for path in self.paths if not (self.root / path).exists())

    def text_before(self, path: str) -> str:
        """*path* where the change is measured from; empty if unknown."""
        if not self.before:
            return ""

        return git.file_at(self.root, self.before, path)


@dataclass(frozen=True)
class InputEntry:
    """One set of files a step or CI job reads or widens on.

    Exactly one of *category*, *channel*, *set*, or *glob* is non-empty.

    Attributes:
        category: A category name (``source``, ``test``, ``prose``, ...).
        channel: A channel name (``generated``, ``composed``, ...).
        set: One of `NAMED_SETS` (``graph``, ``extension-sources``,
            ``declarations``, ``tasks``).
        glob: A workspace-relative posix glob pattern (``workshop.toml``,
            ``**/config.json``, ``**/data/**``).
        suffixes: Optional file suffixes (each starting with ``.``) that
            narrow the set; empty reads every file in the set.
        ignore: Rule codes the step withholds in this category (written
            into a tool's per-file ignores); valid on category reads only.
    """

    category: str = ""
    channel: str = ""
    set: str = ""
    glob: str = ""
    suffixes: tuple[str, ...] = ()
    ignore: tuple[str, ...] = ()

    def matches_suffix(self, path: str) -> bool:
        """Whether *path* carries one of *suffixes*, or *suffixes* is empty."""
        return not self.suffixes or any(path.endswith(s) for s in self.suffixes)


@dataclass(frozen=True)
class Inputs:
    """The files a step or CI job reads and widens on, named by sets.

    Attributes:
        reads: The file sets the step judges.
        per_file: Whether a workspace step judges each changed file it
            reads on its own; otherwise a change to any of them runs it
            whole.
        widens: File sets the step does not judge whose change runs it
            over everything it reads.
        on_removal: Whether a deleted or moved file anywhere runs it
            whole: a link checker's, since a link in an unchanged page
            may point at what went away.
        widen: The step's own further reason to run whole, given the
            changes: a link checker's removed heading.
        always: Whether the step always runs whole regardless of changed
            paths (for steps depending on non-file state).
    """

    reads: tuple[InputEntry, ...] = ()
    per_file: bool = True
    widens: tuple[InputEntry, ...] = ()
    on_removal: bool = False
    widen: Callable[[Changes], bool] | None = None
    always: bool = False


@dataclass(frozen=True)
class Selection:
    """What one step judges in a run.

    Attributes:
        whole: Whether it judges everything it reads.
        files: Otherwise, the changed files it judges; with *whole*
            false and no files, the step does not run.
    """

    whole: bool
    files: tuple[str, ...] = ()

    @property
    def runs(self) -> bool:
        """Whether the step runs at all."""
        return self.whole or bool(self.files)


WHOLE = Selection(whole=True)
SKIP = Selection(whole=False)


def _is_prose_or_licence(path: str) -> bool:
    return any(matches(pattern, path) for pattern in _PROSE_OR_LICENCE)


def _has_package_roots(root: Path) -> bool:
    from livery.workshop._packages import is_sparse_checkout, package_roots

    return any(
        (root / pkg_root).is_dir() for pkg_root in package_roots(root)
    ) or is_sparse_checkout(root)


def _package_dirs(root: Path) -> frozenset[str]:
    from livery.workshop._packages import package_directories

    if not _has_package_roots(root):
        return frozenset()
    return frozenset(
        directory.relative_to(root).as_posix()
        for directory in package_directories(root)
    )


def _extension_providers(root: Path, packages: Sequence[Package]) -> tuple[str, ...]:
    from livery.workshop import _extensions

    if not (root / "workshop.toml").is_file() or not packages:
        return ()
    pkg_tuple = tuple(packages)
    if (
        _extensions.extension_provider is _extensions._EXTENSION_PROVIDER  # pyright: ignore[reportPrivateUsage]
    ):
        resolved_packages = tuple(
            (pkg.directory.resolve(), pkg.path) for pkg in pkg_tuple
        )
        return tuple(
            sorted(
                {
                    provider
                    for name in _extensions.extension_names(root)
                    if (
                        provider := provider_of(
                            _extensions.extension_package(name),
                            pkg_tuple,
                            resolved_packages=resolved_packages,
                        )
                    )
                }
            )
        )
    return tuple(
        sorted(
            {
                provider
                for name in _extensions.extension_names(root)
                if (provider := _extensions.extension_provider(name, pkg_tuple))
            }
        )
    )


def sets_of(
    root: Path,
    path: str,
    *,
    packages: Sequence[Package] | None = None,
    package_dirs: frozenset[str] | None = None,
    providers: Sequence[str] | None = None,
) -> frozenset[str]:
    """The named sets of `NAMED_SETS` that contain *path* inside *root*."""
    from livery.workshop._packages import discover_packages, package_roots

    found: set[str] = set()
    not_ignored = not _is_prose_or_licence(path)
    if not_ignored:
        dirs = _package_dirs(root) if package_dirs is None else package_dirs
        parent = path.rpartition("/")[0]
        if path == "workshop.toml" or path.startswith("src/") or parent in dirs:
            found.add("graph")
        if providers is None:
            pkgs: Sequence[Package] = ()
            if packages is not None:
                pkgs = packages
            elif (root / "workshop.toml").is_file() and _has_package_roots(root):
                try:
                    pkgs = discover_packages(root)
                except ValueError:
                    pkgs = ()
            providers = _extension_providers(root, pkgs)
        if any(path.startswith(f"{provider}/src/") for provider in providers):
            found.add("extension-sources")
    if any(
        matches(f"{pkg_root}/**/src/**/extension.toml", path)
        for pkg_root in package_roots(root)
    ):
        found.add("declarations")
    if path == "tasks.py":
        found.add("tasks")
    return frozenset(found)


class _PathIndex:
    """Lazy per-call classification cache over a batch of paths in *root*."""

    def __init__(
        self,
        root: Path,
        paths: tuple[str, ...],
        packages: Sequence[Package] | None = None,
    ) -> None:
        self.root = root
        self.paths = paths
        self._packages: tuple[Package, ...] | None = (
            tuple(packages) if packages is not None else None
        )
        self._pkg_dirs: frozenset[str] | None = (
            frozenset(p.path for p in packages) if packages is not None else None
        )
        self._providers: tuple[str, ...] | None = None
        self._categories: dict[str, str] | None = None
        self._channels: dict[str, str] | None = None
        self._sets: dict[str, frozenset[str]] | None = None

    def _get_packages(self) -> tuple[Package, ...]:
        if self._packages is None:
            from livery.workshop._packages import discover_packages

            if (self.root / "workshop.toml").is_file() and _has_package_roots(
                self.root
            ):
                try:
                    self._packages = discover_packages(self.root)
                except ValueError:
                    self._packages = ()
            else:
                self._packages = ()
        return self._packages

    def category(self, path: str) -> str:
        if self._categories is None:
            from livery.workshop._provenance import unit_of

            packages = self._get_packages()
            cats: dict[str, str] = {}
            for candidate in self.paths:
                unit, inside = unit_of(self.root, packages, candidate)
                cats[candidate] = (
                    category_of(unit, inside).name if unit is not None else ""
                )
            self._categories = cats
        return self._categories.get(path, "")

    def channel(self, path: str) -> str:
        if self._channels is None:
            from livery.workshop._provenance import classify_channels

            self._channels = classify_channels(self.root, self.paths)
        return self._channels.get(path, "")

    def sets(self, path: str) -> frozenset[str]:
        if self._sets is None:
            if self._pkg_dirs is None:
                self._pkg_dirs = _package_dirs(self.root)
            if self._providers is None:
                self._providers = _extension_providers(self.root, self._get_packages())
            self._sets = {
                candidate: sets_of(
                    self.root,
                    candidate,
                    package_dirs=self._pkg_dirs,
                    providers=self._providers,
                )
                for candidate in self.paths
            }
        return self._sets.get(path, frozenset())

    def matches_entry(self, entry: InputEntry, path: str) -> bool:
        if not entry.matches_suffix(path):
            return False
        if entry.category:
            return self.category(path) == entry.category
        if entry.channel:
            return self.channel(path) == entry.channel
        if entry.set:
            return entry.set in self.sets(path)
        if entry.glob:
            return matches(entry.glob, path)
        return False

    def matched(self, entries: tuple[InputEntry, ...]) -> tuple[str, ...]:
        if not entries:
            return ()
        return tuple(
            path
            for path in self.paths
            if any(self.matches_entry(entry, path) for entry in entries)
        )


def reads(inputs: Inputs, root: Path, path: str) -> bool:
    """Whether *inputs* read *path*."""
    index = _PathIndex(root, (path,))
    return bool(index.matched(inputs.reads))


def provider_of(
    extension: str,
    packages: tuple[Package, ...],
    *,
    resolved_packages: Sequence[tuple[Path, str]] | None = None,
) -> str:
    """The member package whose sources ship *extension*, by its path; empty if none.

    An extension installed from an index has no member: its code moves
    with the lock instead.
    """
    try:
        spec = importlib.util.find_spec(extension)
    except (ImportError, ValueError):
        return ""
    if spec is None:
        return ""
    places = [*(spec.submodule_search_locations or ())]
    if spec.origin:
        places.append(str(Path(spec.origin).parent))
    if not places:
        return ""
    held = dict(
        resolved_packages
        if resolved_packages is not None
        else ((package.directory.resolve(), package.path) for package in packages)
    )
    for place in places:
        resolved = Path(place).resolve()
        for directory in (resolved, *resolved.parents):
            if directory in held:
                return held[directory]
    return ""


def select(
    inputs: Inputs,
    changes: Changes | None,
    *,
    provider: str = "",
    packages: Sequence[Package] | None = None,
) -> Selection:
    """What a step with *inputs* judges for *changes*.

    Everything when nothing is known of what changed, when the step's
    own code changed (*provider*, the member that ships it, changed
    under ``src/``; for a step with no member, the lock moved), or
    when a widening input changed; else the changed files it reads,
    each on its own, or everything when it does not judge per file;
    nothing when no file it reads changed.
    """
    if changes is None or inputs.always:
        return WHOLE
    paths = changes.paths
    if provider:
        if any(path.startswith(f"{provider}/src/") for path in paths):
            return WHOLE
    elif LOCK in paths:
        return WHOLE
    index = _PathIndex(changes.root, paths, packages=packages)
    if index.matched(inputs.widens):
        return WHOLE
    if inputs.on_removal and changes.removed():
        return WHOLE
    if inputs.widen is not None:
        from livery.workshop._sdk_host import call_reference

        if call_reference(inputs.widen, changes.root, changes):
            return WHOLE
    touched = index.matched(inputs.reads)
    if not touched:
        return SKIP
    return Selection(whole=False, files=touched) if inputs.per_file else WHOLE
