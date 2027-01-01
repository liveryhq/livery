"""The workspace: its packages, their contracts, their files and its graph."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from livery.workshop_sdk._asking import ask_workspace, paths, strings
from livery.workshop_sdk._packages import Neighbours, Package
from livery.workshop_sdk._records import value_record


def discover_packages(root: Path) -> tuple[Package, ...]:
    """Every package of the workspace at *root*, with manifest and contract edges.

    A bound host discovers a workspace's packages once and answers every
    later question from them.

    Raises:
        ValueError: When a directory under a package root is not a whole
            package, with every finding listed.
    """
    return tuple(ask_workspace("package-records", root))


def raw_packages(root: Path) -> tuple[Package, ...]:
    """Every package of the workspace at *root*, with the edges its contract lists.

    The edges its manifests list are left out, so an extension reads this
    while it answers what those edges are.
    """
    return tuple(ask_workspace("package-records", root, manifests=False))


def package_directories(root: Path) -> tuple[Path, ...]:
    """The directory of every package under the package roots of *root*."""
    return paths(ask_workspace("package-directories", root))


def package_roots(root: Path) -> tuple[str, ...]:
    """The directories of *root* that hold packages, as its contract names them."""
    return strings(ask_workspace("package-roots", root))


def workspace_suite(root: Path) -> Package | None:
    """The workspace's own tests as a package; ``None`` when it has none."""
    found = ask_workspace("own-suite", root)
    return found if isinstance(found, Package) else None


def extension_set(package: Package) -> tuple[str, ...]:
    """The extensions *package* holds, each one it requires before it."""
    return strings(ask_workspace("extension-set", _root_of(package), package=package))


def platform_neutral_extensions(names: Collection[str]) -> frozenset[str]:
    """Those of *names* whose declaration says their packages suit every platform."""
    return frozenset(
        ask_workspace("platform-neutral-extensions", Path("."), names=sorted(names))
    )


def extension_tools(names: Collection[str]) -> frozenset[str]:
    """Every tool requirement the extensions *names*, and what they require, declare."""
    return frozenset(ask_workspace("extension-tools", Path("."), names=sorted(names)))


def contributions_for(target: str, root: Path) -> dict[str, dict[str, Any]]:
    """What each installed extension contributes to the extension *target*, by name."""
    return dict(ask_workspace("contributions", root, target=target))


def holds_runtime_language(package: Package) -> bool:
    """Whether *package* is written in the language the workshop itself runs on."""
    return bool(
        ask_workspace("holds-runtime-language", _root_of(package), package=package)
    )


def is_platform_neutral(package: Package) -> bool:
    """Whether one platform's run of *package*'s tests speaks for every platform."""
    return bool(
        ask_workspace("is-platform-neutral", _root_of(package), package=package)
    )


def file_category(package: Package, path: str) -> str:
    """The category of *path*, a file of *package*: ``source``, ``test``, ``prose``."""
    return str(
        ask_workspace("file-category", _root_of(package), package=package, path=path)
    )


def neighbours(packages: tuple[Package, ...]) -> Neighbours:
    """Which module roots each of *packages* owns, and how its edges reach the others.

    Args:
        packages: The packages a caller works with, usually every one of
            the workspace.

    Returns:
        A [livery.workshop_sdk.Neighbours][], which finds the package
        that owns a dotted name.
    """
    root = _root_of(packages[0]) if packages else Path(".")
    found = ask_workspace("neighbours", root, packages=packages)
    if not isinstance(found, Neighbours):
        raise TypeError(f"the host answered neighbours with {type(found).__name__}")
    return found


def read_contract(directory: Path) -> dict[str, Any]:
    """The judged ``workshop.toml`` of *directory*; empty when it holds none."""
    return dict(ask_workspace("directory-contract", directory))


def load_contract_unjudged(path: Path) -> dict[str, Any]:
    """The contract file *path* as written, before any of its values is judged."""
    return dict(ask_workspace("unjudged-contract", path.parent, file=path.name))


def read_package_contract(package: Package) -> dict[str, Any]:
    """What *package*'s own contract says; empty when it has none."""
    return dict(ask_workspace("package-contract", _root_of(package), package=package))


def effective_package_contract(
    root: Path | None,
    package: Package,
    *,
    include_package: bool = True,
    root_contract: Mapping[str, Any] | None = None,
    package_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """*package*'s contract over the defaults it inherits.

    Args:
        root: The workspace whose contract holds the defaults, or ``None``
            for a package outside a workspace.
        package: The package.
        include_package: Whether the package's own contract counts; without
            it, the answer is what the package inherits.
        root_contract: The contract of *root* when the caller has read it
            already, which a pass over many packages does once; read for
            this package when absent.
        package_contract: The package's own contract when the caller has
            read it already; read when absent.
    """
    given = {"root_contract": root_contract, "package_contract": package_contract}
    return dict(
        ask_workspace(
            "effective-package-contract",
            _root_of(package) if root is None else root,
            package=package,
            include_package=include_package,
            inherits=root is not None,
            **{name: read for name, read in given.items() if read is not None},
        )
    )


def package_file_bytes(root: Path, directory: Path, filename: str) -> bytes | None:
    """The file *filename* of *directory*, from disk or a sparse checkout's commit."""
    found = ask_workspace(
        "package-file", root, directory=str(directory), filename=filename
    )
    return None if found is None else bytes(found)


def is_sparse_checkout(root: Path) -> bool:
    """Whether the checkout at *root* leaves some tracked files off the disk."""
    return bool(ask_workspace("is-sparse-checkout", root))


def sparse_file_bytes(root: Path, path: str) -> bytes | None:
    """The file *path* of a sparse checkout's commit; ``None`` when it has none."""
    found = ask_workspace("sparse-file", root, path=path)
    return None if found is None else bytes(found)


def sparse_head_blobs(
    root: Path, *, roots: Sequence[str], filenames: Collection[str]
) -> dict[str, bytes]:
    """The files named in *filenames* under *roots* of a sparse checkout's commit."""
    return dict(
        ask_workspace(
            "sparse-files", root, roots=list(roots), filenames=sorted(filenames)
        )
    )


def tracked_repo_paths(root: Path) -> tuple[frozenset[str], frozenset[str]]:
    """Every tracked file of *root*, and every directory that holds one."""
    files, directories = ask_workspace("tracked-paths", root)
    return frozenset(files), frozenset(directories)


def dir_listing_digest(root: Path, relative: str) -> str:
    """The digest of the names the directory *relative* of *root* lists."""
    return str(ask_workspace("listing-digest", root, directory=relative))


def piece_digests(
    root: Path, pieces: Collection[tuple[str, str]]
) -> dict[tuple[str, str], str]:
    """The digest of each ``(path, piece)`` of *pieces*.

    Each piece is digested by the extension that answers for its kind, and
    a piece of none by the workshop's own rule for the file.
    """
    wanted = sorted(set(pieces))
    found = ask_workspace("piece-digests", root, pieces=wanted)
    return dict(zip(wanted, strings(found), strict=True))


def rewrite_package_scalar(
    path: Path, section: str, key: str, value: str | None
) -> bool:
    """Write one value of the package contract at *path*, or take it out.

    A contract that is not there is made, and one left empty is deleted.

    Args:
        path: The package's ``workshop.toml``.
        section: The table the key is in, without its brackets.
        key: The key.
        value: The value as TOML spells it; None takes the key out.

    Returns:
        Whether the contract is there afterwards.
    """
    return bool(
        ask_workspace(
            "rewrite-package-scalar",
            path.parent,
            file=str(path),
            section=section,
            key=key,
            value=value,
        )
    )


def graph_changed(root: Path, changed: Collection[str]) -> bool:
    """Whether *changed* holds a contract, a native manifest or a root source.

    Those files decide which package owns which module, so a step that
    resolves names judges every source again when one of them changes.
    """
    return bool(ask_workspace("graph-changed", root, changed=sorted(changed)))


def shipped_content(root: Path) -> tuple[tuple[str, Path], ...]:
    """Each installed extension's content directory for the workspace at *root*."""
    return tuple(
        (str(name), Path(directory))
        for name, directory in ask_workspace("content-directories", root)
    )


def _root_of(package: Package) -> Path:
    try:
        return package.root
    except ValueError:
        return package.directory


@value_record
@dataclass(frozen=True)
class Guidance:
    """One piece of the prose the workspace and its extensions ship.

    Attributes:
        name: Its name.
        extension: The extension that ships it; empty for the
            repository's own.
        section: The section it belongs to.
        text: The markdown its audience reads.
    """

    name: str
    extension: str
    section: str
    text: str


def human_guidance(root: Path) -> tuple[Guidance, ...]:
    """The prose *root* and its extensions ship for a person, in section order."""
    return tuple(ask_workspace("human-guidance", root))
