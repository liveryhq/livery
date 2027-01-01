"""The package contracts: discovery, the graph, and the layering lint.

A directory under ``packages/`` is a package exactly when it carries a
``workshop.toml``; everything the workshop knows about a package it
learns there. livery.workshop._packages.verify_workspace is the layering lint:
contracts present, declared edges agreeing with the native manifests
in both directions, the graph acyclic, the base importing no
extension, and each reference to a sibling declared as an edge.

`holds_runtime_language` says whether a package holds the language the
workshop runs on, `RUNTIME_LANGUAGE`; a member that does is a
distribution of that language, and discovery requires its
``pyproject.toml``.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import (
    Callable,
    Collection,
    Generator,
    Iterable,
    Mapping,
    Sequence,
)
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import takewhile
from pathlib import Path, PurePosixPath
from typing import Any, cast

from livery.workshop import _roots
from livery.workshop._contract import CONTRACT, load_contract
from livery.workshop._roots import (
    PACKAGE_TREES as PACKAGE_TREES,
)
from livery.workshop._roots import (
    PACKAGES_DIR as PACKAGES_DIR,
)
from livery.workshop._roots import (
    SKIP_DIRS as SKIP_DIRS,
)
from livery.workshop._roots import (
    package_directories as package_directories,
)
from livery.workshop._roots import (
    raw_package_roots as raw_package_roots,
)


@dataclass(frozen=True)
class Edge:
    """One declared dependency edge of a package.

    Attributes:
        path: The dependency's identity: its directory path from the
            workspace root, as the tags spell it.
        kind: ``runtime``, ``build``, ``test``, or ``tool``. It
            decides one thing: a ``runtime`` or ``build`` edge must
            appear in the native manifest with a constraint carrying
            its floor, and the other two have no native home. Every
            edge counts everywhere else, whatever its kind: the
            acyclicity check, the dependents' closure the gate
            narrows by, the order the release wave publishes in, and
            the floor bump.
        floor: The released version the native manifest must require.
    """

    path: str
    kind: str
    floor: str


@dataclass(frozen=True)
class TestRoute:
    """One per-test-file runner routing rule declared under ``[[ci.test-routes]]``.

    Attributes:
        paths: Package-relative POSIX glob patterns matching test files.
        runners: Logical runner names matching test files run on.
    """

    __test__ = False

    paths: tuple[str, ...]
    runners: tuple[str, ...]


@dataclass(frozen=True)
class Package:
    """One package, as its contract declares it.

    Attributes:
        directory: The package directory.
        path: The identity path from the workspace root
            (``packages/forge``, or ``packages/extensions/widgets`` for a
            package in a group directory).
        name: The distribution name (``livery-forge``).
        depends: The declared edges, in contract order.
        step_options: The options the package sets on its steps, by
            the table that sets them: ``phases.<phase>`` (every step of
            the phase) and ``phases.<phase>.<step>`` (one step), each to
            its ``(option, value)`` pairs; the step registry validates
            them against what the steps they reach declare.
        categories: The package's own reassignments of its paths
            among the categories, ``[categories] vendored =
            ["docs/assets/vendor/**"]``: a fact about the package in
            the narrow shape a coverage floor has, on the category
            axis alone, winning over every extension's rule.
        publish: Whether the release train uploads the package's
            artifact to its registry. ``[release] publish = false``
            keeps an internal tool versioned, tagged and built by the
            train and never uploaded; the default is true.
        extensions: The extensions the package lists, in its contract's
            order: its canonical list, which the extensions it requires
            complete into its set.
        test_reads: Extra paths or globs declared under ``[tests] reads``
            that tests read outside the Python observer hook (package-relative,
            or workspace-root-relative when prefixed with ``//``).
        test_env: Declared environment variable names under ``[tests] env``
            opted into passing into per-item test subprocesses.
        test_selection: Per-item test selection mode declared under
            ``[tests] selection`` (``off``, ``shadow``, or ``on``; default
            ``shadow``).
        platform_neutral: Optional explicit ``[ci] platform-neutral``
            override from the package's contract; ``None`` defers to the
            package's extensions.
        runners: Optional explicit ``[ci] runners`` logical runner list
            from the package's contract; empty inherits root ``[ci] runners``.
        test_routes: Per-test-file runner routing overrides declared under
            ``[[ci.test-routes]]``; empty when absent.
    """

    directory: Path
    path: str
    name: str
    depends: tuple[Edge, ...]
    description: str = ""
    publish: bool = True
    categories: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Left out of the hash, so a package stays a set member and a key:
    # an option's value may be a list, a strs option's, or anything a
    # contract holds before the registry judges it.
    step_options: tuple[tuple[str, tuple[tuple[str, object], ...]], ...] = field(
        default=(), hash=False
    )
    extensions: tuple[str, ...] = ()
    test_reads: tuple[str, ...] = ()
    test_env: tuple[str, ...] = ()
    test_selection: str = "shadow"
    platform_neutral: bool | None = None
    runners: tuple[str, ...] = ()
    test_routes: tuple[TestRoute, ...] = ()
    contract_depends: tuple[Edge, ...] = ()

    @property
    def member(self) -> str:
        """The package's member address: ``forge``, ``extensions/widgets``, or path.

        Strips the leading ``packages/`` prefix for packages under the
        default ``packages`` root and keeps the full root-relative path
        for packages under any other root.
        """
        if self.path.startswith(f"{PACKAGES_DIR}/"):
            return self.path.removeprefix(f"{PACKAGES_DIR}/")
        return self.path

    @property
    def root(self) -> Path:
        """The root of the workspace the package is a member of.

        The package's directory with its path's parts taken off, read
        from the two fields alone, without touching the disk: the root
        is two directories above ``packages/forge``, three above
        ``packages/extensions/widgets``, and one above the workspace's
        own tests ([livery.workshop.workspace_suite][]). A package whose
        path is ``.`` is at the root, so its directory is the root.

        Raises:
            ValueError: when the directory does not end with the path,
                naming both.
        """
        parts = PurePosixPath(self.path).parts
        if not parts:
            return self.directory
        if self.directory.parts[-len(parts) :] != parts:
            raise ValueError(
                f"{self.directory} does not end with the package's path"
                f" {self.path}, so it names no workspace root: a package's"
                " directory is its path under the root"
            )
        return self.directory.parents[len(parts) - 1]


#: How git sees a directory under ``packages/`` that has no contract.
RESIDUE = "residue"
TRACKED = "tracked"
UNTRACKED = "untracked"
SECRET = "secret"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Leftover:
    """A directory under ``packages/`` with no ``workshop.toml``, as git sees it.

    Git removes a package's tracked files when a checkout moves past
    the package's removal and keeps the files it ignores (bytecode,
    built wheels, coverage pages), so the directory stays behind
    without its contract.

    Attributes:
        directory: The directory.
        state: ``residue`` when git tracks nothing under it and every
            file it holds is one git ignores, none of them a machine
            secret: what a removed package leaves behind, which can go.
            ``tracked`` when git tracks a file there: a package
            missing its contract. ``untracked`` when it holds a file
            git neither tracks nor ignores: work nobody committed yet.
            ``secret`` when an ignored file is a machine secret, which
            no checkout can restore. ``unknown`` when git could not
            answer.
        paths: The files that decide the state, relative to the root:
            the ignored files of residue, else the tracked, untracked
            or secret ones.
        reason: git's own words, when it could not answer.
    """

    directory: Path
    state: str
    paths: tuple[str, ...] = ()
    reason: str = ""


def _ls_files(root: Path, relative: str, *args: str) -> tuple[tuple[str, ...], str]:
    """The files ``git ls-files`` lists under *relative*; git's words if it fails."""
    from livery import git

    result = git.call(root, "ls-files", "-z", *args, "--", relative)
    if result.code != 0:
        said = (result.stderr or result.stdout).strip()
        return (), said or f"git ls-files exited {result.code}"
    return tuple(sorted(entry for entry in result.stdout.split("\0") if entry)), ""


def leftover(root: Path, directory: Path) -> Leftover:
    """How git sees *directory*, a directory under ``packages/`` with no contract."""
    from livery.workshop._clean import protected_within

    # A pathspec in posix form: git reads a backslash as an escape.
    relative = directory.relative_to(root).as_posix()
    tracked, failed = _ls_files(root, relative)
    if failed:
        return Leftover(directory, UNKNOWN, reason=failed)
    if tracked:
        return Leftover(directory, TRACKED, tracked)
    untracked, failed = _ls_files(root, relative, "--others", "--exclude-standard")
    if failed:
        return Leftover(directory, UNKNOWN, reason=failed)
    if untracked:
        return Leftover(directory, UNTRACKED, untracked)
    secrets = protected_within(root, relative)
    if secrets:
        return Leftover(directory, SECRET, secrets)
    ignored, failed = _ls_files(
        root, relative, "--others", "--ignored", "--exclude-standard"
    )
    if failed:
        return Leftover(directory, UNKNOWN, reason=failed)
    return Leftover(directory, RESIDUE, ignored)


def _no_contract(root: Path, directory: Path) -> str:
    """Discovery's problem for *directory*, which has no contract.

    The classification asks git, which costs a process or three, and
    runs only here, on the way to a refusal.
    """
    pkg_path = directory.relative_to(root).as_posix()
    member = (
        pkg_path.removeprefix(f"{PACKAGES_DIR}/")
        if pkg_path.startswith(f"{PACKAGES_DIR}/")
        else pkg_path
    )
    if leftover(root, directory).state != RESIDUE:
        return f"{member}: no workshop.toml"
    import livery.footman as footman

    return (
        f"{member}: no workshop.toml, and git tracks nothing under"
        f" {pkg_path}: it holds only ignored files, what a removed"
        f" package leaves behind. `{footman.prog()} sync` removes the directory"
    )


_RELEASE_TAG = re.compile(r"([^/]+(?:/[^/]+)+)/v(\d+\.\d+\.\d+)")


def release_tag(tag: str) -> tuple[str, str] | None:
    """The package path and version a release *tag* names; None for another tag.

    A release tag is ``<package.path>/v<major>.<minor>.<patch>``, where
    ``<package.path>`` carries at least a root and package name:
    ``packages/extensions/widgets/v1.2.0`` names
    ``("packages/extensions/widgets", "1.2.0")`` and
    ``apps/billing/invoices/api/v1.2.3`` names
    ``("apps/billing/invoices/api", "1.2.3")``. Every reader of release
    tags parses them here, so a package at any depth under any
    configured root releases like any other.
    """
    match = _RELEASE_TAG.fullmatch(tag)
    return (match.group(1), match.group(2)) if match else None


def receipt_member(tag: str) -> str:
    """The member a release receipt *tag* names, or ``""`` for another tag.

    ``packages/extensions/widgets/v1.2.0`` names ``extensions/widgets``,
    and ``apps/billing/invoices/api/v1.2.3`` names
    ``apps/billing/invoices/api``.
    """
    found = release_tag(tag)
    if not found:
        return ""
    path = found[0]
    return (
        path.removeprefix(f"{PACKAGES_DIR}/")
        if path.startswith(f"{PACKAGES_DIR}/")
        else path
    )


def member_depth(root: Path, relative: Path) -> int:
    """How many leading parts of *relative* name a package's directory.

    2 for ``packages/forge/...``, 3 for ``packages/<group>/<name>/...``,
    4 for ``apps/billing/invoices/api/...``, 0 for a path outside every
    configured package root or one that is the package directory itself
    or above it.
    """
    parts = relative.parts
    if not parts:
        return 0
    matched_len = 0
    for pkg_root in raw_package_roots(root):
        rparts = PurePosixPath(pkg_root).parts
        if (
            rparts
            and len(rparts) > matched_len
            and len(parts) >= len(rparts)
            and parts[: len(rparts)] == rparts
        ):
            matched_len = len(rparts)
    if not matched_len or len(parts) <= matched_len + 1:
        return 0
    for depth in range(matched_len + 1, len(parts)):
        candidate = root.joinpath(*parts[:depth])
        if (candidate / CONTRACT).is_file():
            return depth
        if candidate.is_dir() and is_group(candidate, root=root):
            continue
        return depth
    return 0


def member_of(relative: str, members: Iterable[str]) -> str:
    """The member of *members* whose directory holds *relative*, or ``""``.

    *relative* is a posix path from the workspace root
    (``packages/extensions/widgets/src/x.py`` or
    ``apps/billing/invoices/api/src/x.py``); *members* are package
    members as [livery.workshop.Package][] names them. The longest match
    wins.
    """
    found = ""
    for member in members:
        if (
            relative.startswith(f"{PACKAGES_DIR}/{member}/")
            or relative.startswith(f"{member}/")
        ) and len(member) > len(found):
            found = member
    return found


#: The workspace's own test directory, a unit of the gate like a
#: package's suite. It holds the root's set. Its tests reach any
#: package, so every run of a test step that judges them runs them, and
#: a change under it affects that unit alone.
WORKSPACE_TESTS = "tests"


def _root_tests_table(root: Path) -> Mapping[str, object]:
    """Return the root ``workshop.toml`` ``[tests]`` table, or empty when absent."""
    from livery.workshop._contract import (
        _root_tables,  # pyright: ignore[reportPrivateUsage]
    )

    contract_file = root / CONTRACT
    if not contract_file.is_file():
        return {}
    tests_table = _root_tables(contract_file).get("tests") or {}
    return tests_table if isinstance(tests_table, Mapping) else {}


def workspace_suite(root: Path) -> Package | None:
    """The workspace's own tests, the ``tests`` directory at its root, as a unit.

    ``None`` when the workspace has none. The unit lists no extension
    and holds the root's set. A test step whose extensions that set
    holds runs it beside the members it judges
    ([livery.workshop.scoped_suite][]). It is no member, so no package
    step judges it, and the workspace's category table answers for its
    files (`is_workspace_unit`).
    """
    directory = root / WORKSPACE_TESTS
    if not directory.is_dir():
        return None
    tests_table = _root_tests_table(root)
    test_reads = _validate_test_reads(WORKSPACE_TESTS, tests_table.get("reads"))
    test_env = _validate_test_env(WORKSPACE_TESTS, tests_table.get("env"))
    test_selection = _validate_test_selection(
        WORKSPACE_TESTS, tests_table.get("selection")
    )
    return Package(
        directory=directory,
        path=WORKSPACE_TESTS,
        name="workspace-tests",
        depends=(),
        test_reads=test_reads,
        test_env=test_env,
        test_selection=test_selection,
    )


def is_workspace_unit(package: Package) -> bool:
    """Whether *package* is the workspace's own unit rather than a member.

    The workspace's tests (`workspace_suite`) are its unit, and a root
    without them is its own unit, for the files under no package. A
    member's path lies under one of the workspace's configured package
    roots, and a unit's does not.
    """
    if package.path in (".", WORKSPACE_TESTS):
        return True
    roots: tuple[str, ...] = (PACKAGES_DIR,)
    try:
        ws_root = package.root
    except ValueError:
        ws_root = None
    if ws_root is not None and (ws_root / CONTRACT).is_file():
        roots = raw_package_roots(ws_root)
    return not any(package.path == r or package.path.startswith(f"{r}/") for r in roots)


def _package_primary_runner(package: Package) -> str:
    """Primary logical runner from *package*'s root ``workshop.toml``, or empty."""
    try:
        ws_root = package.root
    except ValueError:
        return ""
    contract_path = ws_root / CONTRACT
    if not contract_path.is_file():
        return ""
    from livery.workshop._runners import root_runners

    ci = load_contract(contract_path).get("ci") or {}
    base = root_runners(ci)
    return base[0] if base else ""


def is_platform_neutral(package: Package, *, ignore_test_routes: bool = False) -> bool:
    """Whether *package*'s CI checks are platform-neutral (single-runner safe).

    The workspace's own unit (such as ``tests/``) and packages declaring
    explicit ``[ci] runners`` are never platform-neutral. Otherwise an
    explicit ``[ci] platform-neutral`` boolean on the package's contract
    wins; when absent, returns ``True`` when the package holds at least
    one extension and every extension in its closure declares
    ``[ci] platform-neutral = true``.

    Unless *ignore_test_routes* is True, packages declaring
    ``[[ci.test-routes]]`` targeting any runner beyond the workspace's
    primary runner return ``False`` so PR narrowing never drops routed
    runners while main-suite leg scoping still runs unrouted checks on
    the primary runner alone.
    """
    if is_workspace_unit(package):
        return False
    if package.runners:
        return False
    if package.platform_neutral is not None:
        neutral = package.platform_neutral
    else:
        from livery.workshop._composition import extension_set
        from livery.workshop._extensions import (
            _installed_meta,  # pyright: ignore[reportPrivateUsage]
        )

        exts = extension_set(package)
        if not exts:
            return False
        neutral = True
        for name in exts:
            decl = _installed_meta(name)
            if decl is None or not decl.platform_neutral:
                neutral = False
                break
    if not neutral:
        return False
    if not ignore_test_routes and package.test_routes:
        primary = _package_primary_runner(package)
        if not primary or any(
            runner != primary
            for route in package.test_routes
            for runner in route.runners
        ):
            return False
    return True


#: The extension of the language the workshop runs on. A member
#: holding it is a distribution of that language: discovery requires its
#: project file, and it joins the uv workspace the venv is made from.
RUNTIME_LANGUAGE = "python"

#: The manifest file carried by a member holding `RUNTIME_LANGUAGE`.
_RUNTIME_MANIFEST = "pyproject.toml"


def holds_runtime_language(package: Package) -> bool:
    """Say whether *package* holds the extension of the workshop's own language.

    That extension is ``python``. A member holds it when it lists it,
    or when an extension it lists requires it. The workspace's own
    tests hold it when the root's set does. Discovery asks this of
    every member, so a member that lists it is answered without
    reading any extension's declaration.
    """
    if RUNTIME_LANGUAGE in package.extensions:
        return True
    from livery.workshop._composition import extension_set

    return RUNTIME_LANGUAGE in extension_set(package)


def runtime_manifest_version(package: Package) -> str:
    """Read ``[project] version`` from *package*'s runtime manifest, or empty.

    Used by Tier-1 isolated release verification where no workspace
    extensions are installed in the publish runner. Falls back to the
    committed manifest in ``HEAD`` when the package is unmaterialized in
    a sparse checkout.
    """
    from livery.workshop._toml import (
        TOMLDecodeError,
        parse_toml_text,
        read_toml_section,
    )

    manifest = package.directory / _RUNTIME_MANIFEST
    if manifest.is_file():
        version = read_toml_section(manifest, "project.version")
        return version.strip() if isinstance(version, str) else ""
    text: str | None = None
    try:
        ws_root = package.root
    except ValueError:
        ws_root = None
    if ws_root is not None and is_sparse_checkout(ws_root):
        raw = sparse_file_bytes(ws_root, f"{package.path}/{_RUNTIME_MANIFEST}")
        if raw is not None:
            text = raw.decode("utf-8")
    if text is None:
        return ""
    try:
        data = parse_toml_text(text)
    except TOMLDecodeError:
        return ""
    project = data.get("project")
    if isinstance(project, dict):
        version = project.get("version")
        if isinstance(version, str):
            return version.strip()
    return ""


#: Environment directory name kept in sync without loading the tool store.
_DEFAULT_ENV_DIR = ".toolroom"

#: Reserved top-level directory names refused in ``[workspace] package-roots``.
RESERVED_PACKAGE_ROOTS: frozenset[str] = frozenset(
    {
        ".git",
        ".workshop",
        ".github",
        ".gitea",
        ".claude",
        ".agents",
        ".venv",
        _DEFAULT_ENV_DIR,
        "tests",
        "docs",
        "notes",
        "typings",
        "src",
        "build",
        "dist",
    }
)


def validate_package_roots(raw: object) -> tuple[str, ...]:
    """Validate and normalize ``[workspace] package-roots`` entries.

    Refuses empty lists, non-string or empty entries, absolute or drive
    paths, leading or trailing slashes, ``.`` or ``..`` segments, hidden
    segments, reserved top-level workspace directories, duplicate roots,
    and overlapping roots where one root is an ancestor prefix of
    another.
    """
    if raw is None:
        return (PACKAGES_DIR,)
    if not isinstance(raw, list) or not raw:
        raise ValueError(
            "[workspace] package-roots must be a non-empty list of"
            " relative directory paths"
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(
                "[workspace] package-roots contains an empty or non-string entry"
            )
        norm = entry.strip().replace("\\", "/")
        if (
            norm.startswith("/")
            or norm.endswith("/")
            or (len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha())
        ):
            raise ValueError(
                f"[workspace] package-roots entry {entry!r} must be a clean"
                " root-relative path with no leading or trailing '/'"
            )
        if "//" in norm:
            raise ValueError(
                f"[workspace] package-roots entry {entry!r} must not contain"
                " empty path segments"
            )
        parts = norm.split("/")
        if not parts or any(part in ("", ".", "..") for part in parts):
            raise ValueError(
                f"[workspace] package-roots entry {entry!r} must not contain"
                " '.' or '..' segments"
            )
        if any(part.startswith(".") for part in parts):
            raise ValueError(
                f"[workspace] package-roots entry {entry!r} uses a hidden"
                " directory segment"
            )
        if parts[0] in RESERVED_PACKAGE_ROOTS:
            raise ValueError(
                f"[workspace] package-roots entry {entry!r} uses reserved workspace"
                f" directory {parts[0]!r}"
            )
        if norm in seen:
            raise ValueError(f"[workspace] package-roots lists {norm!r} more than once")
        seen.add(norm)
        cleaned.append(norm)
    for idx, left in enumerate(cleaned):
        for right in cleaned[idx + 1 :]:
            if left.startswith(f"{right}/") or right.startswith(f"{left}/"):
                raise ValueError(
                    f"[workspace] package-roots entries {left!r} and {right!r}"
                    " overlap: one package root cannot sit inside another"
                )
    return tuple(cleaned)


def package_roots(root: Path) -> tuple[str, ...]:
    """The root-relative directories holding workspace packages.

    Reads ``[workspace] package-roots`` from *root*'s ``workshop.toml``
    and validates it; defaults to ``("packages",)`` when omitted or when
    *root* carries no root contract.
    """
    from livery.workshop._contract import (
        _root_tables,  # pyright: ignore[reportPrivateUsage]
    )

    contract_file = root / CONTRACT
    if not contract_file.is_file():
        return (PACKAGES_DIR,)
    data = _root_tables(contract_file)
    workspace = data.get("workspace")
    if not isinstance(workspace, Mapping) or "package-roots" not in workspace:
        return (PACKAGES_DIR,)
    return validate_package_roots(workspace["package-roots"])


@dataclass(frozen=True)
class SubtreeConfig:
    """Validated settings from one ``[subtrees."<prefix>"]`` table.

    Attributes:
        prefix: Normalized root-relative POSIX prefix (no leading or
            trailing ``/``).
        owners: ``(users, teams, approvals)`` parsed from ``owners`` when
            declared; ``((), (), 0)`` when absent.
        has_owners: Whether ``owners`` declares at least one user or team.
        runners: Default logical runners inherited by packages under *prefix*.
        platform_runners: Logical-to-forge runner label mapping declared under
            *prefix*.
        forbid_imports_from: Root-relative POSIX globs forbidden as
            dependencies or imports for packages under *prefix*.
    """

    prefix: str
    owners: tuple[tuple[str, ...], tuple[str, ...], int] = ((), (), 0)
    has_owners: bool = False
    runners: tuple[str, ...] = ()
    platform_neutral: bool | None = None
    platform_runners: dict[str, tuple[str, ...]] = field(
        default_factory=dict, hash=False
    )
    forbid_imports_from: tuple[str, ...] = ()


def match_posix_glob(rel_posix: str, pattern: str) -> bool:
    """Whether POSIX path *rel_posix* matches glob *pattern*.

    Supports ``**`` across zero or more path segments, ``*`` within a single
    segment, and ``?`` for one non-separator character.
    """
    norm_path = rel_posix.strip().replace("\\", "/")
    while norm_path.startswith("./"):
        norm_path = norm_path[2:]
    norm_path = norm_path.strip("/")
    norm_pattern = pattern.strip().replace("\\", "/")
    while norm_pattern.startswith("./"):
        norm_pattern = norm_pattern[2:]
    norm_pattern = norm_pattern.strip("/")
    if not norm_path or not norm_pattern:
        return False
    if norm_pattern == "**":
        return True
    segments = norm_pattern.split("/")
    parts: list[str] = []
    for idx, segment in enumerate(segments):
        is_last = idx == len(segments) - 1
        if segment == "**":
            parts.append(".*" if is_last else "(?:.*/)?")
        else:
            escaped = re.escape(segment).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
            parts.append(escaped if is_last else escaped + "/")
    return re.match("^" + "".join(parts) + "$", norm_path) is not None


def _validate_subtree_prefix(raw_prefix: object, roots: tuple[str, ...]) -> str:
    """Validate and normalize one ``[subtrees."<prefix>"]`` key."""
    if not isinstance(raw_prefix, str) or not raw_prefix.strip():
        raise ValueError("[subtrees] prefix key must be a non-empty relative path")
    stripped = raw_prefix.strip().replace("\\", "/")
    if stripped.startswith("/") or (
        len(stripped) >= 2 and stripped[1] == ":" and stripped[0].isalpha()
    ):
        raise ValueError(
            f"[subtrees] prefix {raw_prefix!r} must be a relative path"
            " (no leading '/' or drive prefix)"
        )
    norm = stripped.strip("/")
    if not norm:
        raise ValueError(f"[subtrees] prefix {raw_prefix!r} must not be empty")
    if "//" in norm:
        raise ValueError(
            f"[subtrees] prefix {raw_prefix!r} must not contain empty path segments"
        )
    if "*" in norm or "?" in norm:
        raise ValueError(
            f"[subtrees] prefix {raw_prefix!r} must not contain wildcards ('*' or '?')"
        )
    parts = norm.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(
            f"[subtrees] prefix {raw_prefix!r} must not contain '.' or '..' segments"
        )
    if not any(
        norm == pkg_root or norm.startswith(f"{pkg_root}/") for pkg_root in roots
    ):
        listed = ", ".join(roots)
        raise ValueError(
            f'[subtrees."{norm}"] must equal or lie beneath one of'
            f" [workspace] package-roots ({listed})"
        )
    return norm


def _validate_subtree_owners(
    where: str, raw: object
) -> tuple[tuple[tuple[str, ...], tuple[str, ...], int], bool]:
    """Validate optional ``owners`` table under a ``[subtrees."<prefix>"]`` entry."""
    if raw is None:
        return ((), (), 0), False
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where}.owners must be a table")
    table = cast("Mapping[str, Any]", raw)

    def _str_list(key: str) -> tuple[str, ...]:
        val = table.get(key)
        if val is None:
            return ()
        if not isinstance(val, list):
            raise ValueError(f"{where}.owners.{key} must be a list of strings")
        cleaned: list[str] = []
        for item in val:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"{where}.owners.{key} contains an empty or non-string entry"
                )
            cleaned.append(item.strip())
        return tuple(dict.fromkeys(cleaned))

    users = _str_list("users")
    teams = _str_list("teams")
    raw_approvals = table.get("approvals", 0)
    if isinstance(raw_approvals, bool) or not isinstance(raw_approvals, int):
        raise ValueError(f"{where}.owners.approvals must be a non-negative integer")
    if raw_approvals < 0:
        raise ValueError(f"{where}.owners.approvals must be a non-negative integer")
    return (users, teams, raw_approvals), bool(users or teams)


def _validate_subtree_label(value: object, *, where: str) -> str:
    """Validate one runner label inside a subtree table."""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ValueError(
            f"{where}: invalid runner label {value!r}; labels must be non-empty"
            " without whitespace or control characters"
        )
    return value


def _validate_subtree_platform_runners(
    where: str, raw: object
) -> dict[str, tuple[str, ...]]:
    """Validate optional ``platform-runners`` on a ``[subtrees."<prefix>"]`` table."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where}.platform-runners must be a table")
    resolved: dict[str, tuple[str, ...]] = {}
    for key, val in cast("Mapping[str, Any]", raw).items():
        logical = _validate_subtree_label(key, where=f"{where}.platform-runners")
        entry_where = f"{where}.platform-runners.{logical}"
        if isinstance(val, str):
            resolved[logical] = (_validate_subtree_label(val, where=entry_where),)
        elif isinstance(val, list) and val:
            resolved[logical] = tuple(
                _validate_subtree_label(item, where=entry_where) for item in val
            )
        else:
            raise ValueError(
                f"{entry_where}: value {val!r} must be a non-empty string or"
                " non-empty list of strings"
            )
    return resolved


def _validate_forbid_imports_from(where: str, raw: object) -> tuple[str, ...]:
    """Validate optional ``forbid-imports-from`` glob list on a subtree."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{where}.forbid-imports-from must be a list of path globs")
    cleaned: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(
                f"{where}.forbid-imports-from contains an empty or non-string pattern"
            )
        norm = entry.strip().replace("\\", "/")
        if norm.startswith("/") or (
            len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()
        ):
            raise ValueError(
                f"{where}.forbid-imports-from pattern {entry!r} must be root-relative"
                " (no leading '/' or drive prefix)"
            )
        norm = norm.strip("/")
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or ".." in norm.split("/"):
            raise ValueError(
                f"{where}.forbid-imports-from pattern {entry!r} must not be empty"
                " or traverse with '..'"
            )
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return tuple(cleaned)


def load_subtrees(
    root: Path, *, contract: Mapping[str, Any] | None = None
) -> dict[str, SubtreeConfig]:
    """Parse and validate ``[subtrees."<prefix>"]`` tables from *root*'s contract.

    Each ``<prefix>`` must be a clean relative POSIX path without wildcards or
    ``..`` segments and must equal or lie beneath one of ``[workspace]
    package-roots``.
    """
    if contract is None:
        contract_file = root / CONTRACT
        if not contract_file.is_file():
            return {}
        data: Mapping[str, Any] = load_contract(contract_file)
    else:
        data = contract
    raw_subtrees = data.get("subtrees")
    if raw_subtrees is None:
        return {}
    if not isinstance(raw_subtrees, Mapping):
        raise ValueError("[subtrees] must be a table keyed by subtree prefix")
    workspace = data.get("workspace")
    if isinstance(workspace, Mapping) and "package-roots" in workspace:
        roots = validate_package_roots(workspace["package-roots"])
    else:
        roots = package_roots(root)
    configs: dict[str, SubtreeConfig] = {}
    for raw_prefix, raw_table in cast("Mapping[str, Any]", raw_subtrees).items():
        prefix = _validate_subtree_prefix(raw_prefix, roots)
        if prefix in configs:
            raise ValueError(f'[subtrees] defines prefix "{prefix}" more than once')
        where = f'[subtrees."{prefix}"]'
        if not isinstance(raw_table, Mapping):
            raise ValueError(f"{where} must be a table")
        table = cast("Mapping[str, Any]", raw_table)
        owners, has_owners = _validate_subtree_owners(where, table.get("owners"))
        raw_ci = table.get("ci")
        if raw_ci is not None and not isinstance(raw_ci, Mapping):
            raise ValueError(f"{where}.ci must be a table")
        ci_table = cast("Mapping[str, Any]", raw_ci) if raw_ci is not None else {}
        raw_runners = ci_table.get("runners")
        runners = (
            _validate_runner_names(f"{where}.ci runners", raw_runners)
            if raw_runners is not None
            else ()
        )
        raw_neutral = ci_table.get("platform-neutral")
        if raw_neutral is not None and not isinstance(raw_neutral, bool):
            raise ValueError(f"{where}.ci.platform-neutral must be a boolean")
        pr_map = _validate_subtree_platform_runners(
            where, table.get("platform-runners")
        )
        forbidden = _validate_forbid_imports_from(
            where, table.get("forbid-imports-from")
        )
        configs[prefix] = SubtreeConfig(
            prefix=prefix,
            owners=owners,
            has_owners=has_owners,
            runners=runners,
            platform_neutral=raw_neutral,
            platform_runners=pr_map,
            forbid_imports_from=forbidden,
        )
    return configs


def enclosing_subtrees(
    pkg_path: str, subtrees: Mapping[str, SubtreeConfig]
) -> tuple[SubtreeConfig, ...]:
    """All subtree configs enclosing *pkg_path*, ordered shallowest to deepest."""
    matched = [
        cfg
        for cfg in subtrees.values()
        if pkg_path == cfg.prefix or pkg_path.startswith(f"{cfg.prefix}/")
    ]
    matched.sort(key=lambda cfg: (cfg.prefix.count("/"), len(cfg.prefix), cfg.prefix))
    return tuple(matched)


def forbidden_import_match(
    pkg_path: str,
    target_path: str,
    subtrees: Mapping[str, SubtreeConfig],
) -> tuple[str, str] | None:
    """First ``(subtree_prefix, pattern)`` forbidding *pkg_path* from *target_path*."""
    for cfg in enclosing_subtrees(pkg_path, subtrees):
        for pattern in cfg.forbid_imports_from:
            if match_posix_glob(target_path, pattern):
                return cfg.prefix, pattern
    return None


def _worktree_gitdir(root: Path) -> Path | None:
    """Resolve the git directory for *root*, handling linked worktrees."""
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text("utf-8").strip()
        except OSError:
            return None
        if text.startswith("gitdir:"):
            target = text.removeprefix("gitdir:").strip()
            resolved = Path(target)
            if not resolved.is_absolute():
                resolved = (root / resolved).resolve()
            return resolved if resolved.is_dir() else None
    return None


def _common_gitdir(worktree_gitdir: Path) -> Path:
    """Resolve the shared common git directory for *worktree_gitdir*."""
    commondir = worktree_gitdir / "commondir"
    if commondir.is_file():
        try:
            rel = commondir.read_text("utf-8").strip()
        except OSError:
            return worktree_gitdir
        if rel:
            candidate = Path(rel)
            if not candidate.is_absolute():
                candidate = (worktree_gitdir / candidate).resolve()
            if candidate.is_dir():
                return candidate
    return worktree_gitdir


def _parse_git_bool(raw: bytes | str) -> bool | None:
    """Parse a git config boolean value."""
    text = (
        raw.decode("utf-8", "replace").strip().lower()
        if isinstance(raw, bytes)
        else raw.strip().lower()
    )
    if text in ("true", "yes", "on", "1"):
        return True
    if text in ("false", "no", "off", "0", ""):
        return False
    return None


def _read_sparse_config_flag(config_path: Path) -> bool | None:
    """Read ``core.sparseCheckout`` from one git config file, or ``None``."""
    if not config_path.is_file():
        return None
    try:
        lines = config_path.read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    in_core = False
    found: bool | None = None
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip().lower()
            in_core = header == "core"
            continue
        if not in_core or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip().lower() == "sparsecheckout":
            val = value.split("#", 1)[0].split(";", 1)[0].strip().strip('"')
            parsed = _parse_git_bool(val)
            if parsed is not None:
                found = parsed
    return found


def is_sparse_checkout(root: Path) -> bool:
    """Whether *root* is a git checkout with an active sparse checkout."""
    from livery import git

    reader = getattr(git, "is_sparse_checkout", None)
    if callable(reader):
        return bool(reader(root))
    wt_gitdir = _worktree_gitdir(root)
    if wt_gitdir is None:
        return False
    flag = _read_sparse_config_flag(wt_gitdir / "config.worktree")
    if flag is None:
        flag = _read_sparse_config_flag(_common_gitdir(wt_gitdir) / "config")
    if not flag:
        return False
    sparse_file = wt_gitdir / "info" / "sparse-checkout"
    if not sparse_file.is_file():
        sparse_file = _common_gitdir(wt_gitdir) / "info" / "sparse-checkout"
    try:
        return sparse_file.is_file() and sparse_file.stat().st_size > 0
    except OSError:
        return False


def sparse_state_stamp(root: Path) -> tuple[object, ...]:
    """Cheap stamp identifying sparse git state for in-process cache keys."""
    if not is_sparse_checkout(root):
        return ()
    wt_gitdir = _worktree_gitdir(root)
    if wt_gitdir is None:
        return ()

    def _fstamp(path: Path) -> tuple[int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    head_path = wt_gitdir / "HEAD"
    head_text = ""
    with contextlib.suppress(OSError):
        head_text = head_path.read_text("utf-8").strip()
    ref_stamp: tuple[int, int] | None = None
    if head_text.startswith("ref:"):
        ref_name = head_text.removeprefix("ref:").strip()
        common = _common_gitdir(wt_gitdir)
        ref_stamp = _fstamp(common / ref_name) or _fstamp(common / "packed-refs")
    return (
        head_text,
        ref_stamp,
        _fstamp(wt_gitdir / "index"),
        _fstamp(wt_gitdir / "info" / "sparse-checkout"),
    )


def sparse_index_paths(root: Path) -> frozenset[str]:
    """All file and sparse-directory paths currently present in *root*'s git index."""
    from livery import git

    reader = getattr(git, "index_paths", None)
    if callable(reader):
        return frozenset(cast("Iterable[str]", reader(root)))
    result = git.call(root, "ls-files", "--cached", "--sparse", "-z")
    if result.code != 0:
        return frozenset()
    return frozenset(entry for entry in result.stdout.split("\0") if entry)


def _path_in_index(rel: str, idx_paths: frozenset[str]) -> bool:
    """Whether *rel* is tracked in *idx_paths* (supporting sparse-index dir entries)."""
    if rel in idx_paths:
        return True
    prefix = rel
    while "/" in prefix:
        prefix = prefix.rsplit("/", 1)[0]
        if f"{prefix}/" in idx_paths:
            return True
    return False


def sparse_head_blobs(
    root: Path,
    *,
    roots: Sequence[str],
    filenames: Collection[str],
) -> dict[str, bytes]:
    """Read matching blob bytes from ``HEAD``'s git tree under *roots*."""
    from livery import git

    reader = getattr(git, "tree_glob_blobs", None)
    if callable(reader):
        raw_map = cast(
            "Mapping[str, bytes]",
            reader(root, "HEAD", roots=roots, filenames=filenames),
        )
        return dict(raw_map)
    cmd = ["ls-tree", "-r", "--name-only", "-z", "HEAD"]
    if roots:
        cmd.append("--")
        cmd.extend(pkg_root.strip("/") for pkg_root in roots if pkg_root.strip("/"))
    listed = git.call(root, *cmd)
    if listed.code != 0:
        return {}
    want = set(filenames)
    out: dict[str, bytes] = {}
    for rel in listed.stdout.split("\0"):
        if not rel:
            continue
        if want and PurePosixPath(rel).name not in want:
            continue
        blob = git.file_at(root, "HEAD", rel)
        out[rel] = blob.encode("utf-8")
    return out


_ACTIVE_SPARSE_BLOBS: ContextVar[Mapping[str, bytes] | None] = ContextVar(
    "_ACTIVE_SPARSE_BLOBS", default=None
)
_ACTIVE_SPARSE_INDEX: ContextVar[frozenset[str] | None] = ContextVar(
    "_ACTIVE_SPARSE_INDEX", default=None
)


@contextlib.contextmanager
def _sparse_index_cache(root: Path) -> Generator[None]:
    """Read *root*'s git index once for the duration of this scope.

    Inside a sparse checkout each unmaterialized package file is looked up
    in the index, so without this a check over every package reads the whole
    index once per package. Outside a sparse checkout nothing is read.
    """
    if _ACTIVE_SPARSE_INDEX.get() is not None or not is_sparse_checkout(root):
        yield
        return
    token = _ACTIVE_SPARSE_INDEX.set(sparse_index_paths(root))
    try:
        yield
    finally:
        _ACTIVE_SPARSE_INDEX.reset(token)


def _active_detector_extensions(root: Path) -> tuple[str, ...]:
    """Active root extensions, plus installed Tier-1 extensions when unjudged."""
    from livery.workshop._contract import _UNJUDGED  # pyright: ignore[reportPrivateUsage]
    from livery.workshop._extensions import (
        installed_extensions,
        root_set,
        ships_declaration,
    )

    listed = root_set(root)
    if not _UNJUDGED[0] or all(ships_declaration(ext) for ext in listed):
        return listed
    return tuple(dict.fromkeys((*listed, *installed_extensions())))


def _root_declared_manifests(root: Path) -> tuple[str, ...]:
    """Deduplicated ``[extension] manifests`` declared by *root*'s active set."""
    if not (root / CONTRACT).is_file():
        return ()
    from livery.workshop._extensions import (
        _installed_meta,  # pyright: ignore[reportPrivateUsage]
    )

    found: list[str] = []
    seen: set[str] = set()
    for ext in _active_detector_extensions(root):
        meta = _installed_meta(ext)
        if meta is None:
            continue
        for name in getattr(meta, "manifests", ()):
            if name not in seen:
                seen.add(name)
                found.append(name)
    return tuple(found)


_DetectorEntry = tuple[str, frozenset[str], Callable[[Path], bool]]


def _runtime_manifest_identity(root: Path, directory: Path) -> tuple[str, str] | None:
    """Read ``(name, description)`` from ``_RUNTIME_MANIFEST``, or ``None``."""
    from livery.workshop._toml import TOMLDecodeError, open_toml, parse_toml_text

    manifest = directory / _RUNTIME_MANIFEST
    data: Mapping[str, Any]
    if manifest.is_file():
        try:
            data = open_toml(manifest)
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            return None
    else:
        raw = package_file_bytes(root, directory, _RUNTIME_MANIFEST)
        if raw is None:
            return None
        try:
            data = parse_toml_text(raw.decode("utf-8"))
        except (TOMLDecodeError, UnicodeDecodeError):
            return None
    project = data.get("project")
    if not isinstance(project, Mapping):
        return None
    name = project.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    raw_desc = project.get("description")
    desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
    return name.strip(), desc


def _root_detector_entries(root: Path) -> tuple[_DetectorEntry, ...]:
    """Active root extensions answering ``package.detect`` with manifest hints."""
    if not (root / CONTRACT).is_file():
        return ()
    from livery.workshop._contract import _UNJUDGED  # pyright: ignore[reportPrivateUsage]
    from livery.workshop._extensions import (
        _installed_meta,  # pyright: ignore[reportPrivateUsage]
        _installed_query_answers,  # pyright: ignore[reportPrivateUsage]
        ships_declaration,
    )
    from livery.workshop._queries import (
        PACKAGE_DETECT,
        _one_answer,  # pyright: ignore[reportPrivateUsage]
        answered_at,
        base_queries,
    )

    spec = base_queries().get(PACKAGE_DETECT.name)
    if spec is None:
        return ()
    entries: list[_DetectorEntry] = []
    for ext in _active_detector_extensions(root):
        declared = _installed_query_answers(ext, PACKAGE_DETECT.name, spec)
        if declared is None:
            continue
        held = answered_at(root, ext, declared, PACKAGE_DETECT.name)
        if not held:
            continue
        pred = _one_answer(ext, held, root, spec)
        if callable(pred):
            meta = _installed_meta(ext)
            manifests = frozenset(getattr(meta, "manifests", ()) or ())
            entries.append((ext, manifests, cast("Callable[[Path], bool]", pred)))
    if (
        _UNJUDGED[0]
        and not ships_declaration(RUNTIME_LANGUAGE)
        and not any(ext == RUNTIME_LANGUAGE for ext, _m, _p in entries)
    ):
        entries.append(
            (
                RUNTIME_LANGUAGE,
                frozenset({_RUNTIME_MANIFEST}),
                lambda d: _runtime_manifest_identity(root, d) is not None,
            )
        )
    return tuple(entries)


def _root_package_detectors(root: Path) -> dict[str, Callable[[Path], bool]]:
    """Map each active root extension to its ``package.detect`` predicate."""
    return {ext: pred for ext, _manifests, pred in _root_detector_entries(root)}


def _has_manifest_candidate(
    directory: Path, present: frozenset[str], manifests: frozenset[str]
) -> bool:
    """Whether *directory* or an immediate ``PACKAGE_TREES`` child holds a manifest."""
    if not manifests or (manifests & present):
        return True
    for tree in present & PACKAGE_TREES:
        try:
            with os.scandir(directory / tree) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False) and any(
                        os.path.isfile(os.path.join(entry.path, name))
                        for name in manifests
                    ):
                        return True
        except OSError:
            continue
    return False


def _make_is_package_entries(
    entries: Sequence[_DetectorEntry], *, sparse: bool = False
) -> Callable[[Path], bool] | None:
    """Build a directory predicate from *entries*, prefiltering on disk manifests."""
    if not entries:
        return None
    det_entries = tuple(entries)

    def _is_pkg(directory: Path) -> bool:
        if sparse or _ACTIVE_SPARSE_BLOBS.get() is not None:
            return any(pred(directory) for _ext, _manifests, pred in det_entries)
        try:
            present = frozenset(os.listdir(directory))
        except OSError:
            present = frozenset()
        return any(
            pred(directory)
            for _ext, manifests, pred in det_entries
            if _has_manifest_candidate(directory, present, manifests)
        )

    return _is_pkg


def _root_is_package_predicate(root: Path) -> Callable[[Path], bool] | None:
    """Return the manifest-prefiltered ``is_package`` predicate for *root*."""
    entries = _root_detector_entries(root)
    if not entries:
        return None
    sparse = (root / CONTRACT).is_file() and is_sparse_checkout(root)
    return _make_is_package_entries(entries, sparse=sparse)


def _make_is_package(
    detectors: Mapping[str, Callable[[Path], bool]],
) -> Callable[[Path], bool] | None:
    """Build a directory predicate from *detectors*, or ``None`` when empty."""
    if not detectors:
        return None
    preds = tuple(detectors.values())
    return lambda directory: any(pred(directory) for pred in preds)


def is_group(directory: Path, *, root: Path | None = None) -> bool:
    """Whether *directory* groups packages under a package root."""
    from livery.workshop._extensions import workspace_root

    ws_root = root if root is not None else workspace_root(directory)
    is_pkg = _root_is_package_predicate(ws_root) if ws_root is not None else None
    return _roots.is_group(directory, is_package=is_pkg)


def sparse_file_bytes(root: Path, rel_path: str) -> bytes | None:
    """Read one committed file's bytes from ``HEAD`` when tracked in the index."""
    active_blobs = _ACTIVE_SPARSE_BLOBS.get()
    active_index = _ACTIVE_SPARSE_INDEX.get()
    if active_blobs is not None and rel_path in active_blobs:
        if active_index is None or _path_in_index(rel_path, active_index):
            return active_blobs[rel_path]
        return None
    idx_paths = active_index if active_index is not None else sparse_index_paths(root)
    if not _path_in_index(rel_path, idx_paths):
        return None
    filename = PurePosixPath(rel_path).name
    parent = PurePosixPath(rel_path).parent.as_posix()
    blobs = sparse_head_blobs(
        root,
        roots=() if parent in ("", ".") else (parent,),
        filenames=(filename,),
    )
    return blobs.get(rel_path)


def package_file_bytes(root: Path, directory: Path, filename: str) -> bytes | None:
    """Read *filename* inside *directory* from disk or sparse ``HEAD``."""
    path = directory / filename
    if path.is_file():
        try:
            return path.read_bytes()
        except OSError:
            return None
    if _ACTIVE_SPARSE_BLOBS.get() is not None or (
        (root / CONTRACT).is_file() and is_sparse_checkout(root)
    ):
        try:
            rel = f"{directory.relative_to(root).as_posix()}/{filename}"
        except ValueError:
            return None
        return sparse_file_bytes(root, rel)
    return None


def _candidate_pkg_path(rel: str, roots: tuple[str, ...]) -> str:
    """Map a matched blob path under *roots* to its outermost package candidate."""
    parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
    if not parent:
        return ""
    matched_len = 0
    for pkg_root in roots:
        rparts = PurePosixPath(pkg_root).parts
        parts = PurePosixPath(parent).parts
        if (
            rparts
            and len(rparts) > matched_len
            and len(parts) > len(rparts)
            and parts[: len(rparts)] == rparts
        ):
            matched_len = len(rparts)
    if not matched_len:
        return ""
    parts = PurePosixPath(parent).parts
    if any(part.startswith(".") or part in SKIP_DIRS for part in parts):
        return ""
    # Do not propose directories inside PACKAGE_TREES (e.g. crates/* sub-crates)
    # as standalone package roots when a manifest sits beneath one.
    if not rel.endswith(f"/{CONTRACT}"):
        for idx in range(matched_len + 1, len(parts)):
            if parts[idx] in PACKAGE_TREES:
                return "/".join(parts[:idx])
    return parent


def sparse_head_packages(
    root: Path,
    roots: tuple[str, ...],
    *,
    detectors: Mapping[str, Callable[[Path], bool]] | None = None,
) -> tuple[
    tuple[str, ...],
    dict[str, bytes],
    dict[str, bytes],
    tuple[tuple[str, str], ...],
]:
    """Discover stop-at-outermost package paths and blobs from ``HEAD``.

    Returns ``(accepted_paths, contracts_by_pkg_path, manifests_by_pkg_path,
    nested_pairs)`` where ``contracts_by_pkg_path`` contains only packages
    that actually carry a ``workshop.toml`` blob.
    """
    active_detectors = _root_package_detectors(root) if detectors is None else detectors
    declared_manifests = _root_declared_manifests(root)
    filenames = tuple(dict.fromkeys((CONTRACT, _RUNTIME_MANIFEST, *declared_manifests)))
    raw_blobs = sparse_head_blobs(root, roots=roots, filenames=filenames)
    if not raw_blobs:
        return (), {}, {}, ()
    idx_paths = sparse_index_paths(root)
    contract_suffix = f"/{CONTRACT}"
    candidate_set: set[str] = set()
    for rel in raw_blobs:
        if not _path_in_index(rel, idx_paths):
            continue
        pkg_path = _candidate_pkg_path(rel, roots)
        if pkg_path:
            candidate_set.add(pkg_path)
    candidates = sorted(candidate_set, key=lambda path: (path.count("/"), path))
    accepted: list[str] = []
    accepted_set: set[str] = set()
    contracts: dict[str, bytes] = {}
    manifests: dict[str, bytes] = {}
    nested: list[tuple[str, str]] = []
    is_pkg = _make_is_package(active_detectors)
    token_blobs = _ACTIVE_SPARSE_BLOBS.set(raw_blobs)
    token_index = _ACTIVE_SPARSE_INDEX.set(idx_paths)
    try:
        for pkg_path in candidates:
            enclosing = ""
            probe = pkg_path
            while "/" in probe:
                probe = probe.rsplit("/", 1)[0]
                if probe in accepted_set or (
                    (root / probe).is_dir()
                    and _roots._is_package_root(root / probe, is_pkg)
                ):
                    enclosing = probe
                    break
            contract_rel = f"{pkg_path}{contract_suffix}"
            has_contract = contract_rel in raw_blobs and _path_in_index(
                contract_rel, idx_paths
            )
            if enclosing:
                if has_contract:
                    tail = pkg_path[len(enclosing) + 1 :]
                    first_seg = tail.split("/", 1)[0]
                    if first_seg not in PACKAGE_TREES:
                        nested.append((enclosing, pkg_path))
                continue
            claimed = has_contract or (is_pkg is not None and is_pkg(root / pkg_path))
            if not claimed:
                continue
            accepted.append(pkg_path)
            accepted_set.add(pkg_path)
            if has_contract:
                contracts[pkg_path] = raw_blobs[contract_rel]
            manifest_rel = f"{pkg_path}/{_RUNTIME_MANIFEST}"
            if manifest_rel in raw_blobs and _path_in_index(manifest_rel, idx_paths):
                manifests[pkg_path] = raw_blobs[manifest_rel]
    finally:
        _ACTIVE_SPARSE_BLOBS.reset(token_blobs)
        _ACTIVE_SPARSE_INDEX.reset(token_index)
    return tuple(accepted), contracts, manifests, tuple(sorted(nested))


def sparse_head_snapshot(
    root: Path,
    roots: tuple[str, ...],
) -> tuple[dict[str, bytes], dict[str, bytes], tuple[tuple[str, str], ...]]:
    """Discover stop-at-outermost package blobs from ``HEAD`` and the index.

    Returns ``(contracts_by_pkg_path, manifests_by_pkg_path, nested_pairs)``
    where ``nested_pairs`` holds ``(enclosing_pkg_path, nested_pkg_path)``
    for any nested ``workshop.toml`` outside ``PACKAGE_TREES``.
    """
    _accepted, contracts, manifests, nested = sparse_head_packages(root, roots)
    return contracts, manifests, nested


def sparse_head_py_dirs(root: Path, pkg_paths: Sequence[str]) -> frozenset[str]:
    """Return ``<pkg_path>/<area>`` entries holding ``.py``/``.pyi`` in ``HEAD``."""
    if not pkg_paths:
        return frozenset()
    from livery import git

    idx_paths = sparse_index_paths(root)
    areas = [
        f"{pkg_path}/{area}" for pkg_path in pkg_paths for area in ("src", "tests")
    ]
    listed = git.call(root, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *areas)
    if listed.code != 0:
        return frozenset()
    area_set = set(areas)
    found: set[str] = set()
    for rel in listed.stdout.split("\0"):
        if not rel or not rel.endswith((".py", ".pyi")):
            continue
        if not _path_in_index(rel, idx_paths):
            continue
        for area_rel in area_set:
            if area_rel not in found and rel.startswith(f"{area_rel}/"):
                found.add(area_rel)
                break
    return frozenset(found)


def package_paths(
    packages: tuple[Package, ...],
    *,
    include_source: bool = True,
    include_tests: bool | Callable[[Package], bool] = True,
) -> tuple[str, ...]:
    """The ``src`` and ``tests`` directories the *packages* own, as they exist.

    *include_source* controls whether ``src`` directories are included.
    *include_tests* (a boolean or per-package predicate) controls whether
    each package's ``tests`` directory and the workspace's own ``tests``
    unit are included.
    """
    paths: list[str] = []
    for package in packages:
        wants_tests = (
            include_tests(package) if callable(include_tests) else include_tests
        )
        if package.path == WORKSPACE_TESTS:
            if wants_tests and package.directory.is_dir():
                paths.append(package.path)
            continue
        if include_source and (package.directory / "src").is_dir():
            paths.append(f"{package.path}/src")
        if wants_tests and (package.directory / "tests").is_dir():
            paths.append(f"{package.path}/tests")
    return tuple(paths)


#: Valid values for ``[tests] selection`` in a package contract.
TEST_SELECTION_MODES: tuple[str, ...] = ("off", "shadow", "on")


def _validate_test_selection(
    member: str, value: object, *, default: str = "shadow"
) -> str:
    """Validate ``[tests] selection`` for *member*; defaults to *default*."""
    if value is None:
        return default
    if not isinstance(value, str) or value not in TEST_SELECTION_MODES:
        allowed = ", ".join(TEST_SELECTION_MODES)
        raise ValueError(
            f"{member}: [tests] selection {value!r} must be one of {allowed}"
        )
    return value


def _validate_test_reads(member: str, entries: object) -> tuple[str, ...]:
    """Validate and normalize ``[tests] reads`` patterns for *member*."""
    if entries is None:
        return ()
    if not isinstance(entries, list):
        raise ValueError(
            f"{member}: [tests] reads must be a list of relative path patterns"
        )
    cleaned: list[str] = []
    for raw in entries:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(
                f"{member}: [tests] reads contains an empty or non-string pattern"
            )
        norm = raw.strip().replace("\\", "/")
        body = norm[2:] if norm.startswith("//") else norm
        if (
            not body
            or body.startswith("/")
            or (len(body) >= 2 and body[1] == ":" and body[0].isalpha())
        ):
            raise ValueError(
                f"{member}: [tests] reads pattern {raw!r} must be relative to the"
                " package (or prefixed with // for workspace-root-relative)"
            )
        parts = PurePosixPath(body).parts
        if ".." in parts:
            raise ValueError(
                f"{member}: [tests] reads pattern {raw!r} must not traverse with '..'"
            )
        cleaned.append(norm)
    return tuple(cleaned)


def _validate_test_env(member: str, entries: object) -> tuple[str, ...]:
    """Validate and deduplicate ``[tests] env`` variable names for *member*."""
    if entries is None:
        return ()
    if not isinstance(entries, list):
        raise ValueError(
            f"{member}: [tests] env must be a list of environment variable names"
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in entries:
        if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", raw):
            raise ValueError(
                f"{member}: [tests] env contains invalid variable name {raw!r}"
            )
        if raw not in seen:
            seen.add(raw)
            cleaned.append(raw)
    return tuple(cleaned)


def _validate_runner_names(where: str, value: object) -> tuple[str, ...]:
    """Validate a non-empty deduplicated list of logical runner names."""
    if not isinstance(value, list) or not value:
        raise ValueError(f"{where} must be a non-empty list of runner names")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if (
            not isinstance(raw, str)
            or not raw
            or raw != raw.strip()
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw)
        ):
            raise ValueError(f"{where} contains invalid runner name {raw!r}")
        if raw in seen:
            raise ValueError(f"{where} lists {raw!r} more than once")
        seen.add(raw)
        cleaned.append(raw)
    return tuple(cleaned)


def _validate_package_runners(member: str, value: object) -> tuple[str, ...]:
    """Validate optional ``[ci] runners`` logical runner names for *member*."""
    if value is None:
        return ()
    return _validate_runner_names(f"{member}: [ci] runners", value)


def _validate_test_routes(member: str, value: object) -> tuple[TestRoute, ...]:
    """Validate optional ``[[ci.test-routes]]`` entries for *member*."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(f"{member}: [[ci.test-routes]] must be a list of route tables")
    routes: list[TestRoute] = []
    for idx, entry in enumerate(value):
        where = f"{member}: [[ci.test-routes]][{idx}]"
        if not isinstance(entry, Mapping):
            raise ValueError(f"{where} must be a table")
        raw_paths = entry.get("paths")
        if not isinstance(raw_paths, list) or not raw_paths:
            raise ValueError(
                f"{where}.paths must be a non-empty list of relative glob patterns"
            )
        cleaned_paths: list[str] = []
        seen_paths: set[str] = set()
        for raw_pat in raw_paths:
            if not isinstance(raw_pat, str) or not raw_pat.strip():
                raise ValueError(
                    f"{where}.paths contains an empty or non-string pattern"
                )
            norm = raw_pat.strip().replace("\\", "/")
            if norm.startswith("/") or (
                len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()
            ):
                raise ValueError(
                    f"{where}.paths pattern {raw_pat!r} must be package-relative"
                    " (no leading '/' or drive prefix)"
                )
            parts = PurePosixPath(norm).parts
            if ".." in parts:
                raise ValueError(
                    f"{where}.paths pattern {raw_pat!r} must not traverse with '..'"
                )
            while norm.startswith("./"):
                norm = norm[2:]
            if not norm or norm == ".":
                raise ValueError(f"{where}.paths pattern {raw_pat!r} must not be empty")
            if norm not in seen_paths:
                seen_paths.add(norm)
                cleaned_paths.append(norm)
        cleaned_runners = _validate_runner_names(
            f"{where}.runners", entry.get("runners")
        )
        routes.append(TestRoute(paths=tuple(cleaned_paths), runners=cleaned_runners))
    return tuple(routes)


def _package_from_contract(
    directory: Path,
    pkg_path: str,
    contract: Mapping[str, Any],
    *,
    root_selection: str,
    effective: Mapping[str, Any] | None = None,
) -> Package:
    """Construct a `Package` from its parsed contract mapping."""
    policy = effective if effective is not None else contract
    member = (
        pkg_path.removeprefix(f"{PACKAGES_DIR}/")
        if pkg_path.startswith(f"{PACKAGES_DIR}/")
        else pkg_path
    )
    depends = tuple(
        Edge(
            path=str(edge.get("path", "")),
            kind=str(edge.get("kind", "build")),
            floor=str(edge.get("floor", "")),
        )
        for edge in contract.get("depends", [])
    )
    release = policy.get("release") or {}
    reassigned = [
        (str(category), tuple(patterns))
        for category, patterns in policy.get("categories", {}).items()
    ]
    options: list[tuple[str, tuple[tuple[str, object], ...]]] = []
    for phase, table in policy.get("phases", {}).items():
        own = tuple(
            (str(key), value)
            for key, value in table.items()
            if not isinstance(value, dict)
        )
        if own or not table:
            options.append((f"phases.{phase}", own))
        options.extend(
            (
                f"phases.{phase}.{step}",
                tuple((str(key), value) for key, value in nested.items()),
            )
            for step, nested in table.items()
            if isinstance(nested, dict)
        )
    publish = bool(release.get("publish", True))
    own_tests_table = contract.get("tests") or {}
    eff_tests_table = policy.get("tests") or {}
    test_reads = _validate_test_reads(member, own_tests_table.get("reads"))
    test_env = _validate_test_env(member, eff_tests_table.get("env"))
    test_selection = _validate_test_selection(
        member, eff_tests_table.get("selection"), default=root_selection
    )
    own_ci_table = contract.get("ci") or {}
    eff_ci_table = policy.get("ci") or {}
    raw_neutral = eff_ci_table.get("platform-neutral")
    platform_neutral = raw_neutral if isinstance(raw_neutral, bool) else None
    pkg_runners = _validate_package_runners(member, own_ci_table.get("runners"))
    pkg_test_routes = _validate_test_routes(member, own_ci_table.get("test-routes"))
    return Package(
        directory=directory,
        path=pkg_path,
        name=str(contract.get("name", "")),
        depends=depends,
        description=str(contract.get("description", "")),
        publish=publish,
        categories=tuple(reassigned),
        step_options=tuple(options),
        extensions=tuple(str(name) for name in contract.get("extensions", ())),
        test_reads=test_reads,
        test_env=test_env,
        test_selection=test_selection,
        platform_neutral=platform_neutral,
        runners=pkg_runners,
        test_routes=pkg_test_routes,
        contract_depends=depends,
    )


_EDGE_KIND_PRECEDENCE: Mapping[str, int] = {
    "build": 4,
    "runtime": 3,
    "test": 2,
    "tool": 0,
}


def _edge_rank(kind: str) -> int:
    if kind in _EDGE_KIND_PRECEDENCE:
        return _EDGE_KIND_PRECEDENCE[kind]
    if kind.startswith("extra:"):
        return 1
    return 0


def _merge_effective_depends(
    contract_edges: tuple[Edge, ...], manifest_edges: Sequence[Edge]
) -> tuple[Edge, ...]:
    """Merge native-manifest edges and contract edges, deduplicated by target path."""
    by_target: dict[str, Edge] = {}
    order: list[str] = []
    for edge in (*manifest_edges, *contract_edges):
        prev = by_target.get(edge.path)
        if prev is None:
            by_target[edge.path] = edge
            order.append(edge.path)
            continue
        new_rank = _edge_rank(edge.kind)
        prev_rank = _edge_rank(prev.kind)
        if new_rank > prev_rank:
            chosen_kind = edge.kind
            chosen_floor = edge.floor or prev.floor
        elif new_rank < prev_rank:
            chosen_kind = prev.kind
            chosen_floor = prev.floor or edge.floor
        else:
            chosen_kind = prev.kind
            if prev.floor and edge.floor:
                chosen_floor = max((prev.floor, edge.floor), key=_version_key)
            else:
                chosen_floor = prev.floor or edge.floor
        by_target[edge.path] = Edge(
            path=edge.path, kind=chosen_kind, floor=chosen_floor
        )
    return tuple(by_target[path] for path in order)


def _runtime_manifest_fallback_edges(
    package: Package, by_norm_name: Mapping[str, str]
) -> list[Edge]:
    """Extract sibling edges from `_RUNTIME_MANIFEST` when its extension is absent.

    Used only in Tier-1 isolated environments where workspace extensions are
    not installed.
    """
    from livery.workshop._toml import TOMLDecodeError, open_toml, parse_toml_text

    manifest = package.directory / _RUNTIME_MANIFEST
    data: Mapping[str, Any]
    if manifest.is_file():
        try:
            data = open_toml(manifest)
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            return []
    else:
        text: str | None = None
        try:
            ws_root = package.root
        except ValueError:
            ws_root = None
        if ws_root is not None and is_sparse_checkout(ws_root):
            raw = sparse_file_bytes(ws_root, f"{package.path}/{_RUNTIME_MANIFEST}")
            if raw is not None:
                text = raw.decode("utf-8", errors="replace")
        if not text:
            return []
        try:
            data = parse_toml_text(text)
        except TOMLDecodeError:
            return []
    found: list[Edge] = []

    def _collect(reqs: Iterable[object], kind: str) -> None:
        for raw_req in reqs:
            if not isinstance(raw_req, str):
                continue
            cleaned = raw_req.split(";", 1)[0].strip()
            name = cleaned
            for cut in "[>=<!~; ":
                name = name.partition(cut)[0]
            norm = re.sub(r"[-_.]+", "-", name).lower()
            target_path = by_norm_name.get(norm)
            if not target_path or target_path == package.path:
                continue
            rest = cleaned[len(name) :].strip()
            if rest.startswith("["):
                end_b = rest.find("]")
                rest = rest[end_b + 1 :].strip() if end_b != -1 else ""
            match = re.search(r"(?:>=|==|~=)\s*(\d+(?:\.\d+)*)", rest)
            floor = match.group(1) if match else ""
            found.append(Edge(path=target_path, kind=kind, floor=floor))

    build_sys = data.get("build-system")
    if isinstance(build_sys, Mapping):
        _collect(build_sys.get("requires") or [], "build")
    project = data.get("project")
    if isinstance(project, Mapping):
        _collect(project.get("dependencies") or [], "runtime")
        extras = project.get("optional-dependencies")
        if isinstance(extras, Mapping):
            for extra_name, reqs in extras.items():
                if isinstance(reqs, list):
                    kind = (
                        "test" if str(extra_name) == "test" else f"extra:{extra_name}"
                    )
                    _collect(reqs, kind)
    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, Mapping):
        for reqs in dep_groups.values():
            if isinstance(reqs, list):
                _collect(reqs, "test")
    return found


_PackageCacheKey = tuple[Path, object, object]


def _package_cache_key(root: Path) -> _PackageCacheKey:
    """Build a cache key sensitive to patched extension declaration hooks."""
    from livery.workshop import _extensions

    return (root.resolve(), _extensions.installed_declaration, _extensions.declaration)


class _PackageMemo(dict[_PackageCacheKey, tuple["Package", ...]]):
    """Packages discovered inside one memo scope, answering only while it is open.

    A context copied inside the scope outlives it, and would otherwise keep
    answering with the packages the workspace had then.
    """

    closed: bool = False

    def __init__(self) -> None:
        super().__init__()
        #: The neighbours of each package tuple asked for inside the scope.
        self.neighbours: list[tuple[tuple[Package, ...], Neighbours]] = []


_ACTIVE_RAW_PACKAGES: ContextVar[_PackageMemo | None] = ContextVar(
    "_ACTIVE_RAW_PACKAGES", default=None
)
_ACTIVE_DISCOVERED_PACKAGES: ContextVar[_PackageMemo | None] = ContextVar(
    "_ACTIVE_DISCOVERED_PACKAGES", default=None
)


def _open_memo(active: ContextVar[_PackageMemo | None]) -> _PackageMemo | None:
    """The memo *active* holds, or ``None`` when its scope has ended."""
    memo = active.get()
    return None if memo is None or memo.closed else memo


@contextlib.contextmanager
def _package_memo(active: ContextVar[_PackageMemo | None]) -> Generator[None]:
    """Hold one memo in *active* for this scope, reusing an open one."""
    if _open_memo(active) is not None:
        yield
        return
    memo = _PackageMemo()
    token = active.set(memo)
    try:
        yield
    finally:
        memo.closed = True
        active.reset(token)


@contextlib.contextmanager
def raw_packages_cache() -> Generator[None]:
    """Memoize `raw_packages` per workspace root for the duration of this scope."""
    with _package_memo(_ACTIVE_RAW_PACKAGES):
        yield


@contextlib.contextmanager
def discover_packages_cache() -> Generator[None]:
    """Memoize `discover_packages` and `raw_packages` for the duration of this scope."""
    with _package_memo(_ACTIVE_DISCOVERED_PACKAGES), raw_packages_cache():
        yield


def _derive_package_extensions(
    member: str,
    directory: Path,
    detectors: Mapping[str, Callable[[Path], bool]],
    *,
    detector_entries: Sequence[_DetectorEntry] | None = None,
    sparse: bool = False,
) -> tuple[tuple[str, ...], str]:
    """Derive canonical extensions from *detectors*, refusing ambiguous claims."""
    from livery.workshop._composition import OrderCycle, canonical, closure
    from livery.workshop._extensions import (
        _readable,  # pyright: ignore[reportPrivateUsage]
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
    )
    from livery.workshop._phases import PACKAGE_LEVEL, base_phases

    if (
        detector_entries is not None
        and not sparse
        and _ACTIVE_SPARSE_BLOBS.get() is None
    ):
        try:
            present = frozenset(os.listdir(directory))
        except OSError:
            present = frozenset()
        claimed = [
            ext
            for ext, manifests, pred in detector_entries
            if _has_manifest_candidate(directory, present, manifests)
            and pred(directory)
        ]
    else:
        claimed = [ext for ext, pred in detectors.items() if pred(directory)]
    if not claimed:
        return (), ""
    lookup = _requires_lookup()
    try:
        reduced = canonical(claimed, lookup)
    except OrderCycle as error:
        return (), f"{member}: {error}"
    if len(reduced) <= 1:
        return reduced, ""
    full_set = closure(reduced, lookup)
    scope = frozenset(full_set)
    phases = base_phases()
    providers: dict[tuple[str, bool | None, str], list[str]] = {}
    for ext in full_set:
        decl = _readable(ext, within=scope)
        if decl is None:
            continue
        for phase, records in decl.phases.items():
            pspec = phases.get(phase) or decl.phase_specs.get(phase)
            if (
                pspec is not None
                and pspec.level != PACKAGE_LEVEL
                and not any(record.scope == "package" for record in records)
            ):
                continue
            for record in records:
                if (
                    pspec is not None
                    and pspec.level != PACKAGE_LEVEL
                    and record.scope != "package"
                ):
                    continue
                for key, _kind in record.provides:
                    slot = (phase, record.isolated, key)
                    providers.setdefault(slot, []).append(ext)
    for (phase, _isolated, key), owners in sorted(providers.items()):
        unique = list(dict.fromkeys(owners))
        if len(unique) <= 1:
            continue
        from livery.workshop._composition import nearest_extensions

        nearest = nearest_extensions(unique, lookup)
        if len(nearest) > 1:
            return (
                (),
                f"{member}: ambiguous manifests claimed by {' and '.join(reduced)}"
                f" (both provide {key!r} in {phase}); list the binding extension"
                " in [workspace] extensions or separate the packages",
            )
    return reduced, ""


def _resolve_manifest_identity(package: Package) -> tuple[Package, str]:
    """Populate ``name``, ``description``, and ``publish`` from ``package.identity``."""
    from dataclasses import replace

    from livery.workshop._extensions import ships_declaration
    from livery.workshop._queries import PACKAGE_IDENTITY, QueryError, answer

    if not package.extensions:
        return package, ""
    if not ships_declaration(RUNTIME_LANGUAGE) and (
        holds_runtime_language(package)
        or (package.directory / _RUNTIME_MANIFEST).is_file()
    ):
        try:
            ws_root = package.root
        except ValueError:
            ws_root = package.directory.parent.parent
        fallback = _runtime_manifest_identity(ws_root, package.directory)
        if fallback is not None:
            resolved_name = package.name or fallback[0]
            resolved_desc = package.description or fallback[1]
            if resolved_name == package.name and resolved_desc == package.description:
                return package, ""
            return (
                replace(
                    package,
                    name=resolved_name,
                    description=resolved_desc,
                ),
                "",
            )
    try:
        ident = answer(package, PACKAGE_IDENTITY)
    except QueryError as error:
        return package, str(error)
    if ident is None:
        return package, ""
    resolved_name = package.name or ident.name
    resolved_desc = package.description or ident.description
    resolved_publish = package.publish and ident.publish
    if (
        resolved_name == package.name
        and resolved_desc == package.description
        and resolved_publish == package.publish
    ):
        return package, ""
    return (
        replace(
            package,
            name=resolved_name,
            description=resolved_desc,
            publish=resolved_publish,
        ),
        "",
    )


def raw_packages(root: Path) -> tuple[Package, ...]:
    """Discover workspace packages from contracts and native manifests alone.

    Unlike `discover_packages`, this never queries ``graph.manifest-edges``,
    so language extensions may call it inside their manifest-edge providers
    without recursion.
    """
    from dataclasses import replace

    from livery.workshop._contract import (
        _UNJUDGED,  # pyright: ignore[reportPrivateUsage]
        _root_tables,  # pyright: ignore[reportPrivateUsage]
        effective_package_contract,
        load_contract_text,
    )
    from livery.workshop._extensions import root_set, ships_declaration

    cache_key = _package_cache_key(root)
    active = _open_memo(_ACTIVE_RAW_PACKAGES)
    if active is not None and cache_key in active:
        return active[cache_key]

    roots = package_roots(root)
    root_contract: Mapping[str, Any] = (
        _root_tables(root / CONTRACT) if (root / CONTRACT).is_file() else {}
    )
    root_tests = root_contract.get("tests")
    root_tests_table = root_tests if isinstance(root_tests, Mapping) else {}
    root_selection = _validate_test_selection(".", root_tests_table.get("selection"))
    root_subtrees = root_contract.get("subtrees")
    has_subtrees = isinstance(root_subtrees, Mapping) and bool(root_subtrees)
    sparse = (root / CONTRACT).is_file() and is_sparse_checkout(root)
    detector_entries = _root_detector_entries(root)
    detectors = {ext: pred for ext, _manifests, pred in detector_entries}
    is_pkg = _make_is_package_entries(detector_entries, sparse=sparse)
    has_unmounted_unjudged = bool(_UNJUDGED[0]) and any(
        not ships_declaration(ext) for ext in root_set(root)
    )
    problems: list[str] = []
    packages: list[Package] = []
    disk_paths: set[str] = set()
    for directory in _roots.package_directories(
        root, roots=roots, is_package=is_pkg or (lambda _p: False)
    ):
        pkg_path = directory.relative_to(root).as_posix()
        member = (
            pkg_path.removeprefix(f"{PACKAGES_DIR}/")
            if pkg_path.startswith(f"{PACKAGES_DIR}/")
            else pkg_path
        )
        contract_file = directory / CONTRACT
        has_contract = contract_file.is_file()
        contract: Mapping[str, Any] = (
            load_contract(contract_file) if has_contract else {}
        )
        derived_exts, err = _derive_package_extensions(
            member,
            directory,
            detectors,
            detector_entries=detector_entries,
            sparse=sparse,
        )
        if err:
            problems.append(err)
            continue
        if not derived_exts and not has_contract:
            if has_unmounted_unjudged:
                continue
            problems.append(_no_contract(root, directory))
            continue
        disk_paths.add(pkg_path)
        effective = (
            effective_package_contract(
                root,
                Package(directory=directory, path=pkg_path, name="", depends=()),
                root_contract=root_contract,
                package_contract=contract,
            )
            if has_subtrees
            else None
        )
        package = _package_from_contract(
            directory,
            pkg_path,
            contract,
            root_selection=root_selection,
            effective=effective,
        )
        if derived_exts:
            package = replace(package, extensions=derived_exts)
        if (
            holds_runtime_language(package)
            and not (directory / _RUNTIME_MANIFEST).is_file()
        ):
            problems.append(
                f"{member}: holds {RUNTIME_LANGUAGE} and has no {_RUNTIME_MANIFEST}"
            )
            continue
        package, ident_err = _resolve_manifest_identity(package)
        if ident_err:
            problems.append(ident_err)
            continue
        packages.append(package)

    if sparse:
        sparse_accepted, sparse_contracts, sparse_manifests, _nested = (
            sparse_head_packages(root, roots, detectors=detectors)
        )
        declared_manifests = _root_declared_manifests(root)
        filenames = tuple(
            dict.fromkeys((CONTRACT, _RUNTIME_MANIFEST, *declared_manifests))
        )
        sparse_blobs = (
            sparse_head_blobs(root, roots=roots, filenames=filenames)
            if sparse_accepted
            else {}
        )
        sparse_idx = sparse_index_paths(root) if sparse_accepted else frozenset()
        token_blobs = _ACTIVE_SPARSE_BLOBS.set(sparse_blobs)
        token_index = _ACTIVE_SPARSE_INDEX.set(sparse_idx)
        try:
            for pkg_path in sorted(sparse_accepted):
                if pkg_path in disk_paths:
                    continue
                directory = root / pkg_path
                member = (
                    pkg_path.removeprefix(f"{PACKAGES_DIR}/")
                    if pkg_path.startswith(f"{PACKAGES_DIR}/")
                    else pkg_path
                )
                contract_file = directory / CONTRACT
                has_contract = pkg_path in sparse_contracts
                contract = (
                    load_contract_text(
                        contract_file,
                        sparse_contracts[pkg_path].decode("utf-8"),
                        workspace=root,
                    )
                    if has_contract
                    else {}
                )
                derived_exts, err = _derive_package_extensions(
                    member, directory, detectors
                )
                if err:
                    problems.append(err)
                    continue
                effective = (
                    effective_package_contract(
                        root,
                        Package(
                            directory=directory, path=pkg_path, name="", depends=()
                        ),
                        root_contract=root_contract,
                        package_contract=contract,
                    )
                    if has_subtrees
                    else None
                )
                package = _package_from_contract(
                    directory,
                    pkg_path,
                    contract,
                    root_selection=root_selection,
                    effective=effective,
                )
                if derived_exts is not None:
                    package = replace(package, extensions=derived_exts)
                if holds_runtime_language(package) and pkg_path not in sparse_manifests:
                    problems.append(
                        f"{member}: holds {RUNTIME_LANGUAGE} and has no"
                        f" {_RUNTIME_MANIFEST}"
                    )
                    continue
                package, ident_err = _resolve_manifest_identity(package)
                if ident_err:
                    problems.append(ident_err)
                    continue
                packages.append(package)
        finally:
            _ACTIVE_SPARSE_BLOBS.reset(token_blobs)
            _ACTIVE_SPARSE_INDEX.reset(token_index)

    if problems:
        raise ValueError(
            "packages missing a file they need:\n  " + "\n  ".join(problems)
        )
    packages.sort(key=lambda pkg: pkg.path)
    result = tuple(packages)
    if active is not None:
        active[cache_key] = result
    return result


def package_identity_problems(
    root: Path, packages: tuple[Package, ...] | None = None
) -> list[str]:
    """Refuse retired ``extensions`` and duplicate ``name``/``description`` keys.

    A package's ``workshop.toml`` may not list ``extensions``, and may not
    repeat ``name`` or ``description`` when an active extension answers
    ``package.identity`` from a native manifest. Manifestless packages
    (such as a standalone build-file package with no native identity) may
    keep ``name`` and ``description`` in ``workshop.toml``.
    """
    from livery.workshop._queries import PACKAGE_IDENTITY, answer
    from livery.workshop._toml import TOMLDecodeError, open_toml, parse_toml_text

    discovered = discover_packages(root) if packages is None else packages
    problems: list[str] = []
    for package in discovered:
        contract_file = package.directory / CONTRACT
        data: Mapping[str, Any]
        if contract_file.is_file():
            try:
                data = open_toml(contract_file)
            except (OSError, TOMLDecodeError, UnicodeDecodeError):
                continue
        else:
            raw = package_file_bytes(root, package.directory, CONTRACT)
            if raw is None:
                continue
            try:
                data = parse_toml_text(raw.decode("utf-8"))
            except (TOMLDecodeError, UnicodeDecodeError):
                continue
        if "extensions" in data:
            problems.append(
                f"{package.path}/{CONTRACT}: per-package `extensions` is retired;"
                " declare extensions in root `[workspace] extensions` alone"
            )
        ident = answer(package, PACKAGE_IDENTITY) if package.extensions else None
        if ident is not None:
            for field_name in ("name", "description"):
                if field_name in data:
                    problems.append(
                        f"{package.path}/{CONTRACT}: `{field_name}` must not be set in"
                        f" {CONTRACT} when a native manifest provides package identity"
                    )
    return problems


def discover_packages(root: Path) -> tuple[Package, ...]:
    """Every package the workspace carries, with manifest and contract edges merged.

    Raises ValueError, with every finding listed, when a directory
    under a configured package root lacks its contract, or holds the
    runtime's language (`holds_runtime_language`) and lacks the runtime
    manifest a distribution of that language carries: a half-present
    package is a wrong state, not a lesser one. A directory holding only
    what a removed package left behind is named as such, with the
    ``fm sync`` that removes it. A package that lists no extension holds
    none, and needs no project file. When a sparse checkout is active,
    unmaterialized siblings present in ``HEAD`` and the git index are
    discovered from ``HEAD``'s tree while materialized directories read
    from disk.
    """
    from dataclasses import replace

    from livery.workshop._extensions import ships_declaration
    from livery.workshop._queries import GRAPH_MANIFEST_EDGES, answer

    cache_key = _package_cache_key(root)
    active = _open_memo(_ACTIVE_DISCOVERED_PACKAGES)
    if active is not None and cache_key in active:
        return active[cache_key]

    with raw_packages_cache(), _sparse_index_cache(root):
        raw = raw_packages(root)
        if not raw:
            if active is not None:
                active[cache_key] = ()
            return ()
        runtime_ext_installed = ships_declaration(RUNTIME_LANGUAGE)
        by_norm_name = {
            re.sub(r"[-_.]+", "-", pkg.name).lower(): pkg.path
            for pkg in raw
            if pkg.name and holds_runtime_language(pkg)
        }
        enriched: list[Package] = []
        for package in raw:
            m_edges: list[Edge] = []
            if package.extensions:
                try:
                    answered = answer(package, GRAPH_MANIFEST_EDGES)
                except Exception:
                    answered = ()
                for m_edge in answered:
                    if m_edge.source_subtarget:
                        continue
                    m_edges.append(
                        Edge(path=m_edge.target, kind=m_edge.kind, floor=m_edge.floor)
                    )
            if (
                not m_edges
                and not runtime_ext_installed
                and holds_runtime_language(package)
            ):
                m_edges = _runtime_manifest_fallback_edges(package, by_norm_name)
            merged = (
                _merge_effective_depends(package.contract_depends, m_edges)
                if m_edges
                else package.contract_depends
            )
            enriched.append(
                package
                if merged == package.depends
                else replace(package, depends=merged)
            )
        result = tuple(enriched)
        if active is not None:
            active[cache_key] = result
        return result


def verify_workspace(root: Path) -> tuple[Package, ...]:
    """The layering lint: check every workspace invariant, or raise.

    The graph's invariants (`livery.workshop._packages.verify_graph`) and
    the base's rules over every python source
    (`livery.workshop._packages.import_problems`) together, in one refusal.
    Returns the discovered packages when everything holds. Raises
    ValueError listing every violation verbatim otherwise:

    - every ``build`` edge appears in the native manifest with a
      constraint carrying its floor, and every workspace-internal
      native dependency is a declared edge (agreement both ways);
    - the dependency graph is acyclic, so dependencies only point
      downward;
    - the base imports no extension, and each reference a package's
      sources make to a sibling is a declared edge.
    """
    packages = discover_packages(root)
    problems = graph_problems(root, packages) + import_problems(root, packages)
    if problems:
        raise ValueError(
            "the workspace breaks its layering:\n  " + "\n  ".join(problems)
        )
    return packages


def verify_graph(root: Path) -> tuple[Package, ...]:
    """The graph half of the layering lint: the contracts and the native manifests.

    Each edge agrees with its native manifest, the graph is acyclic,
    the extensions a contract lists close over what they require, each
    contract's step options name what exists, and the root is no
    package. What it reads is the contracts and the manifests, so a run
    whose change touched none of them skips it. Returns the discovered
    packages; raises ValueError listing every violation otherwise.
    """
    packages = discover_packages(root)
    problems = graph_problems(root, packages)
    if problems:
        raise ValueError(
            "the workspace breaks its layering:\n  " + "\n  ".join(problems)
        )
    return packages


@dataclass(frozen=True)
class RuleContext:
    """What a rule of the layering phase judges: the workspace and its sources.

    Attributes:
        root: The workspace root.
        packages: Every package the workspace carries.
        files: The root-relative sources the run judges; None for every
            one. A rule over the sources keeps to these, and a rule over
            a package's references judges each package holding one
            (`packages_in_scope`).
    """

    root: Path
    packages: tuple[Package, ...]
    files: frozenset[str] | None = None

    def packages_in_scope(self) -> tuple[Package, ...]:
        """The packages holding a source this run judges, every one without a scope."""
        if self.files is None:
            return self.packages
        files = self.files
        return tuple(
            package
            for package in self.packages
            if any(path.startswith(f"{package.path}/") for path in files)
        )

    def sources(self) -> tuple[SourceReferences, ...]:
        """What each source this run judges references, one record per source.

        Read from the ``references`` answer of each package in scope,
        in package order.
        """
        from livery.workshop import _lifecycle

        return tuple(
            source
            for package in self.packages_in_scope()
            for source in _lifecycle.references(package)
            if self.files is None or source.path in self.files
        )


#: A rule's judge: the context, to the problems, empty when the rule
#: holds.
Judge = Callable[[RuleContext], list[str]]


def import_problems(
    root: Path, packages: tuple[Package, ...], files: frozenset[str] | None = None
) -> list[str]:
    """Every base rule's findings over the sources in scope, each by its step's name."""
    return [
        f"{step}: {line}"
        for step in RULES
        for line in rule_problems(step, root, packages, files)
    ]


def rule_problems(
    step: str,
    root: Path,
    packages: tuple[Package, ...],
    files: frozenset[str] | None = None,
) -> list[str]:
    """What the base's layering step *step* finds over the sources in scope.

    *files* names the root-relative sources a narrowed run judges;
    None judges every one. A rule over the sources judges the named
    ones, and a rule over a package's references judges each package
    holding one. The workspace is discovered at most once for the whole
    rule: an extension reads every member to answer one package's
    references, and a rule asks about each package.
    """
    with discover_packages_cache():
        return RULES[step](RuleContext(root=root, packages=packages, files=files))


def _parse_manifest_constraints(requirements: Iterable[object]) -> dict[str, str]:
    """Map each PEP 508 requirement string to its constraint suffix."""
    entries: dict[str, str] = {}
    for requirement in requirements:
        text = str(requirement)
        name = text
        for cut in "[>=<!~; ":
            name = name.partition(cut)[0]
        entries[name] = text[len(name) :].split(";")[0].replace("]", "")
    return entries


def _sparse_manifest_requirements(
    raw: bytes,
) -> tuple[dict[str, str], dict[str, str]]:
    """Read runtime and test requirements from a sparse runtime manifest blob."""
    from livery.workshop._toml import TOMLDecodeError, parse_toml_text

    try:
        data = parse_toml_text(raw.decode("utf-8"))
    except (TOMLDecodeError, UnicodeDecodeError):
        return {}, {}
    project = data.get("project")
    runtime = (
        _parse_manifest_constraints(project.get("dependencies") or [])
        if isinstance(project, dict)
        else {}
    )
    test_entries: list[str] = []
    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, dict):
        for reqs in dep_groups.values():
            if isinstance(reqs, list):
                test_entries.extend(item for item in reqs if isinstance(item, str))
    extras = project.get("optional-dependencies") if isinstance(project, dict) else None
    if isinstance(extras, dict):
        opt_test = extras.get("test")
        if isinstance(opt_test, list):
            test_entries.extend(item for item in opt_test if isinstance(item, str))
    test_reqs = _parse_manifest_constraints(test_entries)
    return runtime, test_reqs


def _nested_contract_problems(
    root: Path,
    packages: tuple[Package, ...],
    sparse_nested: tuple[tuple[str, str], ...] = (),
) -> list[str]:
    """Refuse any ``workshop.toml`` nested inside an already-discovered package.

    Top-level ``src/``, ``tests/``, and ``docs/`` subtrees inside a
    package are ignored so test fixtures and documentation examples
    carrying sample contracts are never misread as nested packages.
    """
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for package in packages:
        if not package.directory.is_dir():
            continue
        try:
            with os.scandir(package.directory) as top_entries:
                stack = [
                    entry.path
                    for entry in top_entries
                    if entry.is_dir()
                    and not entry.name.startswith(".")
                    and entry.name not in SKIP_DIRS
                    and entry.name not in PACKAGE_TREES
                ]
        except OSError:
            continue
        while stack:
            current = stack.pop()
            if os.path.isfile(os.path.join(current, CONTRACT)):
                nested_rel = Path(current).relative_to(root).as_posix()
                pair = (package.path, nested_rel)
                if pair not in seen:
                    seen.add(pair)
                    problems.append(
                        f"{nested_rel}: nested {CONTRACT} inside package"
                        f" {package.path}; packages cannot nest inside another"
                        " package directory"
                    )
                continue
            try:
                with os.scandir(current) as children:
                    for child in children:
                        if (
                            child.is_dir()
                            and not child.name.startswith(".")
                            and child.name not in SKIP_DIRS
                        ):
                            stack.append(child.path)
            except OSError:
                continue
    for enclosing, nested_rel in sparse_nested:
        pair = (enclosing, nested_rel)
        if pair not in seen:
            seen.add(pair)
            problems.append(
                f"{nested_rel}: nested {CONTRACT} inside package"
                f" {enclosing}; packages cannot nest inside another"
                " package directory"
            )
    problems.sort()
    return problems


def _matches_caret_floor(constraint: str, floor: str) -> bool:
    """Whether *constraint* declares a SemVer caret range starting at *floor*."""
    from livery.workshop._versions import semver_caret_ceiling

    compact = constraint.replace(" ", "")
    try:
        ceiling = semver_caret_ceiling(floor)
    except ValueError:
        return f">={floor}" in compact
    return compact in (
        f">={floor},<{ceiling}a0",
        f"[^{floor}]",
        floor,
        f"^{floor}",
    )


def graph_problems(root: Path, packages: tuple[Package, ...]) -> list[str]:
    """Every violation of the graph's invariants, verbatim; empty when they hold."""
    from livery.workshop import _lifecycle
    from livery.workshop._composition import extension_set
    from livery.workshop._contract import contract_eval_cache

    with contract_eval_cache(), raw_packages_cache(), _sparse_index_cache(root):
        by_path = {package.path: package for package in packages}
        names_by_path = {package.path: package.name for package in packages}
        problems: list[str] = []
        root_contract_file = root / "workshop.toml"
        try:
            roots = package_roots(root)
        except ValueError as error:
            problems.append(str(error))
            roots = (PACKAGES_DIR,)

        root_contract = (
            load_contract(root_contract_file) if root_contract_file.is_file() else None
        )
        try:
            subtrees = load_subtrees(root, contract=root_contract)
        except ValueError as error:
            problems.append(str(error))
            subtrees = {}

        sparse_manifests: dict[str, bytes] = {}
        sparse_nested: tuple[tuple[str, str], ...] = ()
        if is_sparse_checkout(root):
            _contracts, sparse_manifests, sparse_nested = sparse_head_snapshot(
                root, roots
            )

        problems.extend(_nested_contract_problems(root, packages, sparse_nested))
        problems.extend(package_identity_problems(root, packages))

        from livery.workshop._queries import (
            GRAPH_MANIFEST_EDGES,
            REQUIREMENTS,
            TEST_REQUIREMENTS,
        )
        from livery.workshop._queries import (
            answers as query_answers,
        )

        def _manifest_ecosystems(pkg: Package) -> frozenset[str]:
            """Ecosystem extension names providing manifest edges on *pkg*."""
            if not pkg.extensions:
                return frozenset()
            try:
                provided = set(query_answers(pkg, GRAPH_MANIFEST_EDGES))
            except Exception:
                provided = set()
            if not provided:
                with contextlib.suppress(Exception):
                    provided |= set(query_answers(pkg, REQUIREMENTS))
                with contextlib.suppress(Exception):
                    provided |= set(query_answers(pkg, TEST_REQUIREMENTS))
            return frozenset(provided)

        def _target_ecosystems(pkg: Package) -> frozenset[str]:
            """Ecosystem names matching *pkg*'s native manifests and distributions."""
            ecos = set(pkg_manifest_ecos[pkg.path])
            ecos.update(eco for eco, _name in _lifecycle.distributions(pkg))
            if holds_runtime_language(pkg):
                ecos.add(RUNTIME_LANGUAGE)
            return frozenset(ecos)

        pkg_manifest_ecos = {pkg.path: _manifest_ecosystems(pkg) for pkg in packages}
        pkg_target_ecos = {pkg.path: _target_ecosystems(pkg) for pkg in packages}

        for package in packages:
            # The set's answers say what the package declares natively:
            # each ecosystem's manifest requirements, combined.
            native = dict(_lifecycle.declared_requirements(package))
            tested = _lifecycle.declared_test_requirements(package)
            if (
                not (package.directory / _RUNTIME_MANIFEST).is_file()
                and package.path in sparse_manifests
                and holds_runtime_language(package)
            ):
                sparse_native, sparse_tested = _sparse_manifest_requirements(
                    sparse_manifests[package.path]
                )
                native.update(sparse_native)
                if tested is not None:
                    merged_tested = dict(tested)
                    merged_tested.update(sparse_tested)
                    tested = merged_tested
            contract_edges: tuple[Edge, ...] = package.contract_depends
            # Direct Package(...) constructions in tests pass `depends` without
            # setting `contract_depends`; treat `depends` as contract_depends only
            # when the package carries no manifest ecosystem providers.
            if (
                not contract_edges
                and package.depends
                and not pkg_manifest_ecos[package.path]
            ):
                contract_edges = package.depends
            for edge in contract_edges:
                if edge.path not in by_path:
                    problems.append(
                        f"{package.path}: declares an edge on {edge.path},"
                        " which is not a package here"
                    )
                    continue
                if edge.kind == "tool":
                    continue
                dep = by_path[edge.path]
                own_ecos = pkg_manifest_ecos[package.path]
                dep_ecos = pkg_target_ecos[dep.path]
                shared_ecos = sorted(own_ecos & dep_ecos)
                if shared_ecos:
                    joined = ", ".join(shared_ecos)
                    problems.append(
                        f"{package.path}: redundant [[depends]] {edge.kind} edge on"
                        f" {edge.path}; declare it in the native {joined} manifest"
                        " alone (workshop.toml [[depends]] is only for cross-ecosystem,"
                        " tool, or manifestless edges)"
                    )
                elif not package.extensions and edge.kind in ("build", "runtime"):
                    held = ", ".join(extension_set(dep)) or "no extension"
                    problems.append(
                        f"{package.path}: the {edge.kind} edge on {edge.path} is not"
                        f" declared in the package's manifests ({dep.name} missing;"
                        f" {edge.path} holds {held})"
                    )
            for edge in package.depends:
                if package.path == "packages/workshop-sdk" and edge.kind in (
                    "runtime",
                    "build",
                    "tool",
                ):
                    problems.append(
                        f"{package.path}: declares a {edge.kind} edge on {edge.path};"
                        " livery-workshop-sdk is zero-dependency downward-only and"
                        " cannot depend on workspace siblings"
                    )
                    continue
                if edge.path not in by_path:
                    continue
                violation = forbidden_import_match(package.path, edge.path, subtrees)
                if violation is not None:
                    st_prefix, pattern = violation
                    problems.append(
                        f"{package.path}: declares a {edge.kind} edge on {edge.path},"
                        f' forbidden by [subtrees."{st_prefix}"] forbid-imports-from'
                        f" (matched {pattern!r})"
                    )
            # Check undeclared external path references and SemVer caret floors on
            # native workspace sibling requirements.
            internal_names = set(names_by_path.values())
            for name, constraint in native.items():
                if name.startswith("__undeclared_path__:"):
                    raw_path = name.removeprefix("__undeclared_path__:")
                    problems.append(
                        f"{package.path}: depends on path {raw_path} natively,"
                        " which is not a workspace package"
                    )
                    continue
                if name in internal_names and name != package.name:
                    dep_path = next(
                        path for path, n in names_by_path.items() if n == name
                    )
                    floor_match = re.search(
                        r"(?:>=|==|~=|\^)\s*(\d+(?:\.\d+)*)", constraint
                    )
                    if floor_match and not _matches_caret_floor(
                        constraint, floor_match.group(1)
                    ):
                        problems.append(
                            f"{package.path}: the edge on {dep_path} floors at"
                            f" {floor_match.group(1)}, and the declared requirement"
                            f" says {name}{constraint or ''}"
                        )
            if tested is not None:
                for name, constraint in tested.items():
                    if name in internal_names and name != package.name:
                        dep_path = next(
                            path for path, n in names_by_path.items() if n == name
                        )
                        floor_match = re.search(
                            r"(?:>=|==|~=|\^)\s*(\d+(?:\.\d+)*)", constraint
                        )
                        if floor_match and not _matches_caret_floor(
                            constraint, floor_match.group(1)
                        ):
                            problems.append(
                                f"{package.path}: the test edge on {dep_path} floors"
                                f" at {floor_match.group(1)}, and the declared test"
                                f" requirement says {name}{constraint or ''}"
                            )

        problems.extend(_cycles(packages))
        from livery.workshop._extensions import closure_problems

        problems.extend(closure_problems(root))
        from livery.workshop._steps import option_problems

        problems.extend(option_problems(packages, root=root))
        if root_contract is not None:
            from livery.footman import Failed
            from livery.workshop._runners import (
                _workspace_enforced_extra_runners,  # pyright: ignore[reportPrivateUsage]
                allowed_runners,
                effective_package_runners,
                optional_runners,
                platform_runners,
                validate_package_test_routes,
            )

            root_ci = root_contract.get("ci") or {}
            try:
                platform_runners(root_contract)
            except Failed as error:
                problems.append(str(error))
            try:
                optional_runners(root_ci)
            except Failed as error:
                problems.append(str(error))
            else:
                allowed = set(allowed_runners(root_ci))
                for cfg in subtrees.values():
                    if cfg.runners:
                        unknown = [r for r in cfg.runners if r not in allowed]
                        if unknown:
                            problems.append(
                                f'[subtrees."{cfg.prefix}".ci] runners names'
                                f" {', '.join(unknown)}, which is not declared in"
                                " root [ci] runners or [ci] optional-runners"
                            )
                enforced_extras = _workspace_enforced_extra_runners(root, root_ci)
                for package in packages:
                    try:
                        effective_package_runners(
                            package,
                            root_ci,
                            subtrees=subtrees,
                            enforced_extras=enforced_extras,
                        )
                    except Failed as error:
                        problems.append(str(error))
                    if package.test_routes:
                        try:
                            validate_package_test_routes(
                                package, root_ci, enforced_extras=enforced_extras
                            )
                        except Failed as error:
                            problems.append(str(error))
        if (root / "src").is_dir():
            problems.append(
                "src/ at the workspace root is not a member: the root is never a"
                " package, so nothing claims, formats, lints or tests it; a"
                " package lives under packages/<name>/, one directory per"
                " package, and a project shipping one package has one"
            )
        from livery.workshop._license import license_and_metadata_problems

        problems.extend(license_and_metadata_problems(root, packages))
        return problems


@dataclass(frozen=True)
class ReferencedName:
    """One name a source references, and how the source makes the reference.

    A record of [livery.workshop.SourceReferences][]: an extension that
    answers the ``references`` query makes one for each name a source
    references, once for each way the source makes the reference.

    Attributes:
        name: The dotted name, as the source spells it.
        lazy: Whether only a function or a method body makes the
            reference, so importing the source does not.
        type_checking: Whether only a type checker makes it, so no run
            of the source does.
        optional: Whether the source handles the name being absent, so
            it runs without it.
    """

    name: str
    lazy: bool = False
    type_checking: bool = False
    optional: bool = False


@dataclass(frozen=True)
class SourceReferences:
    """What one source references: one record of a package's ``references`` answer.

    An extension that reads a language's sources answers the
    ``references`` query with one record for each source file of the
    package, and the layering steps resolve each name to the member
    that owns it with [livery.workshop.neighbours][].

    Attributes:
        path: The source, relative to the workspace root, posix: a file
            inside the package the answer is about.
        module: The name other code references the source by; empty for
            a source nothing references by name, such as a test.
        references: Every name the source references, in source order,
            once for each way the source makes the reference.
        accounted: The names among them that the conventions of the
            source's language account for, so they need no dependency
            edge.
    """

    path: str
    module: str = ""
    references: tuple[ReferencedName, ...] = ()
    accounted: tuple[str, ...] = ()


@dataclass(frozen=True)
class Neighbours:
    """Who owns each name the workspace's members reference each other by.

    [livery.workshop.neighbours][] makes it from the members; a rule
    over the sources asks it which member a referenced name belongs to.

    Attributes:
        owners: Each module root a member ships, to the member's path.
            Each member's extensions answer its roots
            ([livery.workshop.MODULE_ROOTS][]), so a reference resolves
            the same way whichever extension made it.
        by_path: Every member by its path.
    """

    owners: Mapping[str, str]
    by_path: Mapping[str, Package]

    def owner_of(self, reference: str) -> str:
        """The package path owning *reference*, longest prefix winning.

        Empty when no package owns it: a third-party name, or the
        standard library. Longest prefix, because three distributions
        share the ``livery.toolroom`` namespace and the shortest match
        would attribute two of them to the third.
        """
        prefix = reference
        while prefix:
            owner = self.owners.get(prefix)
            if owner is not None:
                return owner
            prefix = prefix.rpartition(".")[0]
        return ""


def neighbours(packages: tuple[Package, ...]) -> Neighbours:
    """Map each module root *packages* ship to the member that ships it.

    Each member's set answers the roots it ships
    ([livery.workshop.MODULE_ROOTS][]), so the map names no language.
    A member whose set answers no root owns no name. Inside one
    `discover_packages_cache` scope the members are asked once: every
    package whose references are read needs the whole map.

    Args:
        packages: The workspace's members, as
            [livery.workshop.discover_packages][] reads them.

    Returns:
        The roots by owner and the members by path.
    """
    from livery.workshop import _lifecycle

    active = _open_memo(_ACTIVE_DISCOVERED_PACKAGES)
    for known, mapped in active.neighbours if active is not None else ():
        if known is packages:
            return mapped
    owners: dict[str, str] = {}
    for package in packages:
        for prefix in _lifecycle.module_roots(package):
            owners[prefix] = package.path
    found = Neighbours(owners=owners, by_path={p.path: p for p in packages})
    if active is not None:
        active.neighbours.append((packages, found))
    return found


def _reachable(by_path: Mapping[str, Package], start: str) -> set[str]:
    """Every package path *start* reaches through source/build/tool edges."""
    seen: set[str] = set()
    queue = [
        edge.path
        for edge in by_path[start].depends
        if edge.kind in ("runtime", "build", "tool")
    ]
    while queue:
        path = queue.pop()
        if path in seen or path not in by_path:
            continue
        seen.add(path)
        queue += [
            edge.path
            for edge in by_path[path].depends
            if edge.kind in ("runtime", "build", "tool")
        ]
    return seen


def inherited_floor(by_path: Mapping[str, Package], reach: set[str], dep: str) -> str:
    """The floor *dep* already carries within *reach*; the highest declared.

    Every declaration inside the reachable set is installed, so the
    highest of them is what resolution already guarantees. That floor
    claims nothing new: raising one is a decision, and the release's
    lowest-direct leg is what proves a floor is high enough.
    """
    floors = [
        edge.floor
        for path in reach
        for edge in by_path[path].depends
        if edge.path == dep and edge.floor
    ]
    if not floors:
        return "0.1.0"
    return max(floors, key=_version_key)


def _version_key(version: str) -> tuple[int, ...]:
    """*version* as comparable integers; a non-numeric part sorts as zero."""
    parts = []
    for piece in version.split("."):
        digits = "".join(takewhile(str.isdigit, piece))
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def undeclared_references(
    packages: tuple[Package, ...], *, only: set[str] | None = None
) -> tuple[list[tuple[Package, Package, str, str]], list[tuple[Package, Package]]]:
    """Sibling references no edge declares, split by what the graph reaches.

    Each package's ``references`` answer says what its sources
    reference and which names its language's conventions account for;
    this resolves each other name to the sibling that owns it and walks
    the graph over them. A reference the declared graph already
    reaches can be declared without changing what the graph reaches,
    so it can introduce neither a cycle nor an upward edge, and it is
    returned as (package, dependency, edge kind, floor). Anything else
    is a new dependency for a person to decide, returned as
    (package, dependency). *only* judges the packages at those paths
    and walks the graph over every one.
    """
    around = neighbours(packages)
    writable: list[tuple[Package, Package, str, str]] = []
    refused: list[tuple[Package, Package]] = []
    for package in packages:
        if only is not None and package.path not in only:
            continue
        referenced = _referenced_siblings(package, around)
        declared = {edge.path for edge in package.depends}
        reach = _reachable(around.by_path, package.path)
        for dep_path, kind in sorted(referenced.items()):
            if dep_path in declared or dep_path not in around.by_path:
                continue
            dependency = around.by_path[dep_path]
            if dep_path in reach:
                floor = inherited_floor(around.by_path, reach, dep_path)
                writable.append((package, dependency, kind, floor))
            else:
                refused.append((package, dependency))
    return writable, refused


def _referenced_siblings(package: Package, around: Neighbours) -> dict[str, str]:
    """The siblings *package*'s sources reference that nothing accounts for.

    Each to the edge it asks for. A name the source runs without, or
    one the conventions of its language account for, needs no edge. A
    sibling that only test and test-support files reference, by their
    category, asks for a ``test`` edge; one that any other file
    references asks for a ``runtime`` edge.
    """
    from livery.workshop import _lifecycle
    from livery.workshop._categories import TEST, TEST_SUPPORT, category_of

    found: dict[str, str] = {}
    for source in _lifecycle.references(package):
        accounted = set(source.accounted)
        owners = {
            owner
            for reference in source.references
            if not reference.optional and reference.name not in accounted
            if (owner := around.owner_of(reference.name)) not in ("", package.path)
        }
        if not owners:
            continue
        relative = source.path.removeprefix(f"{package.path}/")
        tested = category_of(package, relative).name in (TEST, TEST_SUPPORT)
        for owner in owners:
            if found.get(owner) != "runtime":
                found[owner] = "test" if tested else "runtime"
    return found


def declare_edge(
    package: Package, dependency: Package, *, kind: str, floor: str
) -> list[str]:
    """Declare *package*'s *kind* edge on *dependency* at *floor*; the files written.

    For a build, runtime, or test edge on a package whose set provides a
    native manifest writer for *dependency*, writes the requirement into the
    native manifest alone (single source of truth; no duplicate ``[[depends]]``
    entry in ``workshop.toml``). For a ``tool`` edge, or when no native
    manifest writer applies, appends ``[[depends]]`` to ``workshop.toml``.
    """
    from livery.workshop import _lifecycle
    from livery.workshop._contract import write_or_unlink_package_contract

    if kind != "tool":
        required = _lifecycle.declare_requirement(package, dependency, floor, kind=kind)
        return list(required)
    contract = package.directory / "workshop.toml"
    text = contract.read_text("utf-8") if contract.is_file() else ""
    floor_line = f'floor = "{floor}"\n' if floor else ""
    edge = f'[[depends]]\npath = "{dependency.path}"\nkind = "{kind}"\n{floor_line}'
    updated = f"{text.rstrip()}\n\n{edge}" if text.strip() else edge
    write_or_unlink_package_contract(contract, updated)
    return ["workshop.toml"]


def _split_depends_blocks(text: str) -> list[tuple[bool, str]]:
    """Split TOML *text* into ``(is_depends_block, chunk)`` segments."""
    lines = text.splitlines(keepends=True)
    segments: list[tuple[bool, str]] = []
    cur: list[str] = []
    in_depends = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            if cur:
                segments.append((in_depends, "".join(cur)))
                cur = []
            in_depends = stripped == "[[depends]]"
        cur.append(line)
    if cur:
        segments.append((in_depends, "".join(cur)))
    return segments


def _block_matches_edge(block: str, dependency_path: str, kind: str | None) -> bool:
    """Whether a ``[[depends]]`` TOML block matches *dependency_path* and *kind*."""
    from livery.workshop._toml import TOMLDecodeError, parse_toml_text

    try:
        parsed = parse_toml_text(block)
    except TOMLDecodeError:
        return False
    entries = parsed.get("depends")
    if not isinstance(entries, list) or len(entries) != 1:
        return False
    entry = entries[0]
    if not isinstance(entry, Mapping):
        return False
    if str(entry.get("path", "")) != dependency_path:
        return False
    return kind is None or str(entry.get("kind", "build")) == kind


def remove_edge(
    package: Package, dependency_path: str, *, kind: str | None = None
) -> list[str]:
    """Remove matching ``[[depends]]`` block(s) from *package*'s ``workshop.toml``.

    Unlinks ``<package>/workshop.toml`` when removing the last edge leaves the
    file empty. Returns ``["workshop.toml"]`` when modified, else ``[]``.
    """
    from livery.workshop._contract import write_or_unlink_package_contract

    contract = package.directory / "workshop.toml"
    if not contract.is_file():
        return []
    text = contract.read_text("utf-8")
    kept: list[str] = []
    removed = False
    for is_dep, chunk in _split_depends_blocks(text):
        if is_dep and _block_matches_edge(chunk, dependency_path, kind):
            removed = True
            continue
        kept.append(chunk)
    if not removed:
        return []
    updated = "".join(kept).strip()
    if updated:
        updated += "\n"
    write_or_unlink_package_contract(contract, updated)
    return ["workshop.toml"]


def write_edges(root: Path) -> list[str]:
    """Declare every sibling reference the graph already reaches; the lines written.

    The fix of the layering phase's sibling-references step. For each reference
    [livery.workshop._packages.undeclared_references][] can write, the
    writers of the package's set write the native requirement and the
    ``[[depends]]`` edge joins the package's contract, both at the
    floor the graph carries. A reference the graph does not reach is
    left for the judge that follows: it is a new dependency, and a
    decision. Idempotent: a second call writes nothing.
    """
    # One discovery for the judging, whose scope ends before the first write:
    # nothing that follows reads a contract from before it.
    with discover_packages_cache():
        packages = discover_packages(root)
        writable, _refused = undeclared_references(packages)
    try:
        subtrees = load_subtrees(root)
    except ValueError:
        subtrees = {}
    written: list[str] = []
    for package, dependency, kind, floor in writable:
        if forbidden_import_match(package.path, dependency.path, subtrees) is not None:
            continue
        files = declare_edge(package, dependency, kind=kind, floor=floor)
        written.append(
            f"  layering: {package.path} declares the {kind} edge on"
            f" {dependency.path} at floor {floor} ({', '.join(files)})"
        )
    return written


def _test_problems(
    package: Package,
    edge: Edge,
    by_path: Mapping[str, Package],
    tested: Mapping[str, str],
) -> list[str]:
    """How *package*'s test *edge* disagrees with its test requirements *tested*."""
    from livery.workshop._composition import extension_set

    dependency = by_path[edge.path]
    constraint = tested.get(dependency.name)
    if constraint is None:
        held = ", ".join(extension_set(dependency)) or "no extension"
        return [
            f"{package.path}: the test edge on {edge.path} is not declared in the"
            f" package's test requirements ({dependency.name} missing;"
            f" {edge.path} holds {held}); the gate's --fix writes it"
        ]
    if edge.floor and not _matches_caret_floor(constraint, edge.floor):
        return [
            f"{package.path}: the test edge on {edge.path} floors at {edge.floor},"
            " and the declared test requirement says"
            f" {dependency.name}{constraint}; the gate's --fix writes the floor"
        ]
    return []


def write_test_requirements(root: Path) -> list[str]:
    """Write each test requirement a package's manifests lack; the lines written.

    The fix of ``layering.graph`` for the test edges it judges: in each
    package whose set answers ``test-requirements``, a test edge whose
    requirement is missing, or carries another floor, is written at the
    edge's floor by the writers of the set
    (``_lifecycle.declare_requirement``). Idempotent: a second call
    writes nothing.

    Raises:
        Failed: when no writer of a package's set takes a test edge's
            sibling, naming both sets.
    """
    from livery.workshop import _lifecycle

    packages = discover_packages(root)
    by_path = {package.path: package for package in packages}
    written: list[str] = []
    for package in packages:
        if not package.directory.is_dir():
            continue
        tested = _lifecycle.declared_test_requirements(package)
        if tested is None:
            continue
        for edge in package.depends:
            if edge.kind != "test" or edge.path not in by_path:
                continue
            if not _test_problems(package, edge, by_path, tested):
                continue
            dependency = by_path[edge.path]
            files = _lifecycle.declare_requirement(
                package, dependency, edge.floor, kind="test"
            )
            if files:
                written.append(
                    f"  layering: {package.path} requires {dependency.name}"
                    f" at floor {edge.floor or 'none'} for its tests"
                    f" ({', '.join(files)})"
                )
    return written


def _cycles(packages: tuple[Package, ...]) -> list[str]:
    """A cycle report over source/build/tool edges (test/extra leave from tests)."""
    edges = {
        package.path: [
            edge.path
            for edge in package.depends
            if edge.kind in ("runtime", "build", "tool")
        ]
        for package in packages
    }
    seen: set[str] = set()
    stack: list[str] = []

    def walk(node: str) -> list[str]:
        if node in stack:
            loop = [*stack[stack.index(node) :], node]
            return [" -> ".join(loop)]
        if node in seen:
            return []
        seen.add(node)
        stack.append(node)
        found = [cycle for child in edges.get(node, []) for cycle in walk(child)]
        stack.pop()
        return found

    return [
        f"dependency cycle: {cycle}"
        for package in packages
        for cycle in walk(package.path)
    ]


def _forbidden_subtree_imports(
    context: RuleContext, subtrees: Mapping[str, SubtreeConfig]
) -> tuple[list[str], set[tuple[str, str]]]:
    """Forbidden cross-subtree source imports for packages in *context*."""
    from livery.workshop import _lifecycle

    if not subtrees:
        return [], set()
    around = neighbours(context.packages)
    problems: list[str] = []
    forbidden_pairs: set[tuple[str, str]] = set()
    seen: set[tuple[str, str, str]] = set()
    for package in context.packages_in_scope():
        if not enclosing_subtrees(package.path, subtrees):
            continue
        for source in _lifecycle.references(package):
            if context.files is not None and source.path not in context.files:
                continue
            for reference in source.references:
                if reference.optional:
                    continue
                target_path = around.owner_of(reference.name)
                if not target_path or target_path == package.path:
                    continue
                violation = forbidden_import_match(package.path, target_path, subtrees)
                if violation is None:
                    continue
                forbidden_pairs.add((package.path, target_path))
                key = (source.path, reference.name, target_path)
                if key in seen:
                    continue
                seen.add(key)
                st_prefix, pattern = violation
                problems.append(
                    f"{source.path}: imports {reference.name} from {target_path},"
                    f' forbidden by [subtrees."{st_prefix}"] forbid-imports-from'
                    f" (matched {pattern!r})"
                )
    return problems, forbidden_pairs


def _sibling_references(context: RuleContext) -> list[str]:
    """The undeclared sibling references, by what the graph reaches.

    A package's references come from all of its sources, so a package
    holding a source in scope is judged whole, and one holding none
    keeps its verdict.
    """
    try:
        subtrees = load_subtrees(context.root)
    except ValueError:
        subtrees = {}
    problems, forbidden_pairs = _forbidden_subtree_imports(context, subtrees)
    judged = {package.path for package in context.packages_in_scope()}
    writable, refused = undeclared_references(context.packages, only=judged)
    for package, dependency, kind, floor in writable:
        if (package.path, dependency.path) in forbidden_pairs:
            continue
        problems.append(
            f"{package.path}: uses {dependency.name} through a sibling that"
            f" brings it in, with no [[depends]] edge on {dependency.path}."
            f" Declare the {kind} edge at floor {floor}, the one the graph"
            " already carries, and the matching requirement; the gate's"
            " --fix writes both"
        )
    for package, dependency in refused:
        if (package.path, dependency.path) in forbidden_pairs:
            continue
        problems.append(
            f"{package.path}: uses {dependency.name}, and nothing it"
            f" depends on brings that in. Declare the edge on"
            f" {dependency.path} and its requirement deliberately: this"
            " one is a new dependency, not a fact the graph already has"
        )
    return problems


#: The base's own import path, the guest SDK's, and the namespace extensions live under.
BASE_MODULE = "livery.workshop"
SDK_MODULE = "livery.workshop_sdk"
EXTENSIONS_NAMESPACE = "livery.extensions"


def extension_imports_in_the_base(sources: Iterable[SourceReferences]) -> list[str]:
    """Each base or SDK module that violates downward-only layering.

    The base (``livery.workshop``) imports no extension under
    ``livery.extensions``: what an extension needs of the base it takes through
    the base's seams, and the base reaches an extension only through the
    registries the extension fills at mount. The guest SDK
    (``livery.workshop_sdk``) is stdlib-only and downward-only: it imports
    nothing under ``livery.*`` outside ``livery.workshop_sdk``. *sources* are
    records of the ``references`` answers; a module that runs without the name
    it imports is left alone, and one importing it lazily or for a type checker
    is judged.
    """
    problems: list[str] = []
    for source in sources:
        is_sdk = source.module == SDK_MODULE or source.module.startswith(
            SDK_MODULE + "."
        )
        is_base = source.module.startswith(BASE_MODULE + ".")
        if not is_base and not is_sdk:
            continue
        for reference in source.references:
            imported = reference.name
            if reference.optional:
                continue
            if is_sdk and (imported == "livery" or imported.startswith("livery.")):
                if imported != SDK_MODULE and not imported.startswith(SDK_MODULE + "."):
                    problems.append(
                        f"{source.path}: livery.workshop_sdk imports {imported};"
                        " the guest SDK is stdlib-only downward-only and never"
                        " imports livery.workshop, livery.extensions, or sibling"
                        " livery packages"
                    )
                continue
            if is_base and (
                imported == EXTENSIONS_NAMESPACE
                or imported.startswith(EXTENSIONS_NAMESPACE + ".")
            ):
                problems.append(
                    f"{source.path}: the base imports the extension {imported}; the"
                    " base reaches an extension through a registry it fills at mount,"
                    " never by import"
                )
    return problems


def _base_imports_no_extension(context: RuleContext) -> list[str]:
    """The base-imports-no-extension rule, over the ``references`` answers in scope."""
    return extension_imports_in_the_base(context.sources())


#: The base's rules over the sources, each the layering step of its
#: name, which the base registers beside its other steps: the base
#: importing no extension and the sibling references, both over the
#: ``references`` answers. The sibling step's fix writes the edges
#: (``write_edges``).
RULES: dict[str, Judge] = {
    "base-imports-no-extension": _base_imports_no_extension,
    "sibling-references": _sibling_references,
}
