"""The python extension's answers: about a package, and about the workspace.

About a package, from its manifest and sources: its version, the files
a version is written into, its requirements, the names its code is
referenced by, its public modules and what each source references.
About the workspace, while pytest is listed: the functions that run
the python packages' suites and a package's documentation examples,
and the function that widens a change to a module pytest loads as a
plugin to every member pytest runs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from livery.extensions.python import _backend

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from livery.forge import Registry
    from livery.workshop import (
        Changes,
        ManifestEdge,
        ManifestIdentity,
        Package,
        PartRule,
        PieceDigester,
        RequirementWriter,
        SourceReferences,
        SubTarget,
    )


def current_version(package: Package) -> str:
    """The version the package's ``pyproject.toml`` declares."""
    return _backend.current_version(package)


def version_files(package: Package) -> tuple[Path, ...]:
    """``pyproject.toml``, the native manifest carrying the package's version."""
    return tuple(_backend.stamp_version(package).homes())


def requirements(package: Package) -> Mapping[str, str]:
    """The package's ``[project.dependencies]``, each name to its constraint."""
    return _backend.declared_requirements(package)


def requirement_writers(package: Package) -> tuple[RequirementWriter, ...]:
    """The pyproject's writer of a requirement on a sibling that holds python."""
    del package
    return (_backend.declare_requirement,)


def test_requirements(package: Package) -> Mapping[str, str]:
    """The package's ``test`` extra and ``[dependency-groups]`` entries."""
    return _backend.declared_test_requirements(package)


def test_requirement_writers(package: Package) -> tuple[RequirementWriter, ...]:
    """The pyproject's writer of a test requirement on a sibling that holds python."""
    del package
    return (_backend.declare_test_requirement,)


def module_roots(package: Package) -> tuple[str, ...]:
    """The import prefixes the package's code is referenced by."""
    return tuple(_backend.module_roots(package))


def public_modules(package: Package) -> tuple[str, ...]:
    """The modules that declare the package's public API."""
    return tuple(_backend.public_modules(package))


def references(package: Package) -> tuple[SourceReferences, ...]:
    """What each python source under ``src`` and ``tests`` references, one per file."""
    return _backend.references(package)


#: The ecosystem a python package is released to, as the ``distributions``
#: query names it, and the registry kind its target resolves by.
ECOSYSTEM = "python"


def distributions(package: Package) -> tuple[tuple[str, str], ...]:
    """The distribution the package releases, as its ecosystem and its name."""
    return ((ECOSYSTEM, package.name),)


def executables(package: Package) -> tuple[str, ...]:
    """The scripts the package's ``pyproject.toml`` names in ``[project.scripts]``."""
    return _backend.scripts(package)


def _sparse_workspace_root(directory: Path) -> tuple[Path, str] | None:
    """Return ``(root, rel_posix)`` when *directory* lies inside a sparse cone."""
    from livery import workshop

    cur = directory.parent
    while cur != cur.parent:
        if (cur / "workshop.toml").is_file():
            if workshop.is_sparse_checkout(cur):
                return cur, directory.relative_to(cur).as_posix()
            return None
        cur = cur.parent
    return None


_PYPROJECT_CACHE: dict[tuple[str, int, int, int, int], dict[str, object]] = {}


def _parse_pyproject_text(raw_text: str) -> dict[str, object]:
    import tomllib

    try:
        return tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError:
        return {}


def _read_pyproject(directory: Path, *, root: Path | None = None) -> dict[str, object]:
    """Read *directory*'s ``pyproject.toml`` as a dict, or empty when absent/invalid."""
    import os

    manifest = directory / "pyproject.toml"
    if manifest.is_file():
        abs_manifest = os.path.abspath(str(manifest))
        st = os.stat(abs_manifest)
        stamp = (abs_manifest, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        if (cached := _PYPROJECT_CACHE.get(stamp)) is not None:
            return cached
        parsed = _parse_pyproject_text(manifest.read_text("utf-8"))
        _PYPROJECT_CACHE[stamp] = parsed
        return parsed
    if root is not None:
        from livery.workshop import package_file_bytes

        raw = package_file_bytes(root, directory, "pyproject.toml")
        if raw is not None:
            return _parse_pyproject_text(raw.decode("utf-8", errors="replace"))
        return {}
    if (sparse_loc := _sparse_workspace_root(directory)) is not None:
        from livery import workshop

        ws_root, rel = sparse_loc
        blobs = workshop.sparse_head_blobs(
            ws_root, roots=(rel,), filenames=("pyproject.toml",)
        )
        blob = blobs.get(f"{rel}/pyproject.toml")
        if blob is not None:
            return _parse_pyproject_text(blob.decode("utf-8", errors="replace"))
    return {}


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for directories carrying ``pyproject.toml``."""
    from livery.workshop import package_file_bytes

    return lambda directory: (
        package_file_bytes(root, directory, "pyproject.toml") is not None
    )


def pyproject_identity(package: Package) -> ManifestIdentity | None:
    """Read ``ManifestIdentity`` from *package*'s ``pyproject.toml``."""
    from livery.workshop import ManifestIdentity

    if (package.directory / "pyproject.toml").is_file():
        ws_root: Path | None = None
    else:
        try:
            ws_root = package.root
        except ValueError:
            ws_root = None
    data = _read_pyproject(package.directory, root=ws_root)
    project = data.get("project")
    if not isinstance(project, dict):
        return None
    raw_name = project.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return None
    raw_desc = project.get("description")
    description = raw_desc.strip() if isinstance(raw_desc, str) else ""
    classifiers = project.get("classifiers")
    private = isinstance(classifiers, list) and any(
        isinstance(item, str) and item.strip().startswith("Private :: Do Not Upload")
        for item in classifiers
    )
    return ManifestIdentity(
        name=raw_name.strip(),
        description=description,
        publish=not private,
    )


package_identity = pyproject_identity


def command_option(directory: Path) -> str:
    """Read the ``command`` birth option back from ``pyproject.toml``'s scripts."""
    project = _read_pyproject(directory).get("project")
    scripts = project.get("scripts") if isinstance(project, dict) else None
    if not isinstance(scripts, dict):
        return ""
    for name, target in scripts.items():
        if isinstance(target, str) and target.endswith(".__main__:main"):
            return str(name)
    return ""


def module_option(directory: Path) -> str:
    """Read the ``module`` birth option back from ``pyproject.toml`` or ``src/``."""
    from pathlib import PurePosixPath

    data = _read_pyproject(directory)
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    backend = uv.get("build-backend") if isinstance(uv, dict) else None
    if isinstance(backend, dict) and isinstance(mod := backend.get("module-name"), str):
        return mod
    src = directory / "src"
    if src.is_dir():
        marks = sorted(
            (
                path
                for marker in ("py.typed", "__init__.py")
                for path in src.rglob(marker)
            ),
            key=lambda p: (len(p.parts), p.as_posix()),
        )
        if marks:
            return ".".join(marks[0].parent.relative_to(src).parts)
    elif (sparse_loc := _sparse_workspace_root(directory)) is not None:
        from livery import workshop

        ws_root, rel = sparse_loc
        src_prefix = f"{rel}/src"
        blobs = workshop.sparse_head_blobs(
            ws_root, roots=(src_prefix,), filenames=("py.typed", "__init__.py")
        )
        if blobs:
            chosen = min(blobs, key=lambda p: (len(PurePosixPath(p).parts), p))
            rel_parts = PurePosixPath(chosen).parent.relative_to(src_prefix).parts
            if rel_parts:
                return ".".join(rel_parts)
    return ""


def dist_name_option(directory: Path) -> str:
    """Read the ``dist-name`` birth option back from ``pyproject.toml``."""
    project = _read_pyproject(directory).get("project")
    if isinstance(project, dict) and isinstance(name := project.get("name"), str):
        return name
    return ""


def registry(package: Package) -> Registry:
    """The probe covering every writable python target *package* releases to.

    Resolves all python targets through the registry ladder
    ([livery.workshop.resolve_registries][]): HTTP targets use
    [livery.forge.SimpleRegistry][] with their resolved credential, release
    stores use [livery.workshop.ReleaseRegistry][], and multiple writable
    targets compose through [livery.workshop.CompositeRegistry][] so every
    target must serve the version before a receipt completes.
    """
    from livery.forge import SimpleRegistry
    from livery.workshop import (
        CompositeRegistry,
        ReleaseRegistry,
        resolve_registries,
    )

    targets = resolve_registries(package.root, ECOSYSTEM)
    writable = tuple(target for target in targets if not target.read_only)
    chosen = writable or (targets[0],)
    probes: list[Registry] = [
        ReleaseRegistry(package.root, target=target)
        if target.releases
        else SimpleRegistry(target.url, token=target.token)
        for target in chosen
    ]
    return probes[0] if len(probes) == 1 else CompositeRegistry(probes)


def suite_runner(root: Path) -> Callable[..., None]:
    """Answer ``python.test.runner`` with the function that runs the suites.

    pytest's test step asks with the workspace root, which the answer
    does not depend on, and calls the answer with the words for pytest,
    the packages whose suites run in one call, the root, the test files
    that stand for each package's suite, the CI point and whether the
    run is measured.
    """
    del root
    return _backend.run_test


def examples_runner(
    root: Path,
) -> Callable[[Package, Path, tuple[str, ...], tuple[str, ...]], None]:
    """Answer ``python.examples.runner`` with the function that runs examples.

    pytest's examples step asks with the workspace root, which the
    answer does not depend on, and calls the answer once per package
    with the package, the root, the example files the run names (empty
    for all of them) and the words for pytest.
    """
    del root
    return _backend.run_examples


def manifest_edges(package: Package) -> tuple[ManifestEdge, ...]:
    """Sibling edges extracted from *package*'s ``pyproject.toml``."""
    return _backend.manifest_edges(package)


def part_rules(package: Package) -> tuple[PartRule, ...]:
    """Precedence-ordered ``test-harness`` ownership rules from ``pytest11``."""
    return _backend.part_rules(package)


def subtargets(package: Package) -> tuple[SubTarget, ...]:
    """Plugin sub-targets autodetected from ``[project.entry-points]``."""
    return _backend.subtargets(package)


def piece_digesters(root: Path) -> Mapping[str, PieceDigester]:
    """Answer ``graph.piece-digesters`` for Python manifests, locks, and sources."""
    from livery.extensions.python import _pieces

    return _pieces.piece_digesters(root)


def plugin_reaches(
    root: Path,
) -> tuple[Callable[[Changes], Mapping[str, tuple[str, tuple[str, ...]]]], ...]:
    """Answer ``reaches`` with the function that follows pytest's plugins.

    The affected engine asks with the workspace root, which the answer
    does not depend on, and calls the function with the run's change.
    pytest loads a module a member names under ``pytest11`` into every
    session, so a change to one reaches every member pytest runs over
    ([livery.extensions.python._backend.plugin_reaches][]).
    """
    del root
    return (_backend.plugin_reaches,)
