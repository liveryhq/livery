"""The wheels job's runners, the members it builds, and what each of its legs builds.

A package that holds nanobind names the runner labels that build its
platform wheels under ``[nanobind] wheel-platforms`` in its own
``workshop.toml``. The wheels job nanobind's declaration adds to the
release trigger names `wheel_runners` as its ``labels``: one leg per
label in the union over those packages. A workspace whose packages
hold no nanobind names no label, and its release renders no wheels
job.

Each leg builds the members `job_built_members` names: every package
that holds nanobind, and every package that releases a conan package.
It is nanobind's answer to the workspace's ``job-built-members``
query, which the release train reads to publish what the run
collected for those members, and the entry reads to install the ones
uv installs after the tools. `host_build` is what each leg builds; the
verb that runs it is in this extension's ``_tasks`` module.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from livery.footman import fail
from livery.workshop import (
    DISTRIBUTIONS,
    Package,
    answer,
    discover_packages,
    effective_package_contract,
    extension_set,
    read_package_contract,
)

if TYPE_CHECKING:
    from livery.workshop import ManifestIdentity

#: The extension whose packages build platform wheels.
EXTENSION = "nanobind"

#: The package contract key naming the runner labels that build its wheels.
WHEEL_PLATFORMS_KEY = "wheel-platforms"

#: The package contract key selecting cibuildwheel vs host wheel building.
WHEEL_BUILDER_KEY = "wheel-builder"

#: Supported wheel builder strategies.
WheelBuilder = Literal["cibuildwheel", "host"]
WHEEL_BUILDERS: tuple[WheelBuilder, ...] = ("cibuildwheel", "host")

#: The release trigger's job that builds the members before the wave: the
#: name this extension's declaration gives it under ``[ci.jobs.release]``.
JOB = "wheels"

#: The ecosystem of a conan package, as the ``distributions`` query names it.
CONAN = "conan"


def _build_system_requires(root: Path, directory: Path) -> frozenset[str]:
    """Normalized package names listed in ``[build-system] requires``."""
    import re

    from livery.workshop import (
        TOMLDecodeError,
        package_file_bytes,
        parse_toml_text,
        read_toml_section,
    )

    manifest = directory / "pyproject.toml"
    if manifest.is_file():
        try:
            reqs = read_toml_section(manifest, "build-system.requires")
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            return frozenset()
    else:
        raw = package_file_bytes(root, directory, "pyproject.toml")
        if raw is None:
            return frozenset()
        try:
            data = parse_toml_text(raw.decode("utf-8", errors="replace"))
        except TOMLDecodeError:
            return frozenset()
        build_sys = data.get("build-system")
        reqs = build_sys.get("requires") if isinstance(build_sys, dict) else None
    if not isinstance(reqs, list):
        return frozenset()
    names: set[str] = set()
    for req in reqs:
        if not isinstance(req, str):
            continue
        head = re.split(r"[<>=!~;\[@\s]", req.strip(), maxsplit=1)[0]
        if head:
            names.add(re.sub(r"[-_.]+", "-", head).lower())
    return frozenset(names)


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for ``pyproject.toml`` requiring ``nanobind``."""
    return lambda directory: EXTENSION in _build_system_requires(root, directory)


def package_identity(package: Package) -> ManifestIdentity | None:
    """Delegate ``package.identity`` to ``livery.extensions.python``."""
    import livery.extensions.python as python

    return python.pyproject_identity(package)


def holds_nanobind(package: Package) -> bool:
    """Whether *package*'s set holds nanobind: its list, or what the list requires."""
    return EXTENSION in extension_set(package)


def releases_a_conan_package(package: Package) -> bool:
    """Whether *package* releases a conan package, which each leg creates for its host.

    Its extensions answer the ``distributions`` query, which names a
    conan package for a recipe that names a reference and nothing for
    a consumer's recipe.
    """
    released = answer(package, DISTRIBUTIONS)
    return any(ecosystem == CONAN for ecosystem, _name in released)


def job_built_members(root: Path) -> dict[str, str]:
    """The members the wheels job builds before the wave, each path to the job.

    Every package that holds nanobind, whose platform wheels each leg
    builds, and every package that releases a conan package, which
    each leg creates for its host and saves beside the wheels, in
    discovery order. A workspace whose packages hold no nanobind has no
    wheels job, and names no member.
    """
    packages = discover_packages(root)
    if not any(holds_nanobind(package) for package in packages):
        return {}
    return {
        package.path: JOB
        for package in packages
        if holds_nanobind(package) or releases_a_conan_package(package)
    }


def declared_wheel_platforms(package: Package) -> list[str]:
    """The runner labels *package* declares under ``[nanobind] wheel-platforms``.

    Empty for a package that holds no nanobind and names no label.

    Raises:
        Failed: naming the package and the key, when a package that
            holds nanobind declares no labels, an empty list or a blank
            label, since the forge cannot schedule a leg on any of
            those; and when a package that holds no nanobind declares
            the key, since no leg builds its wheel. The labels are the
            package's own fact, never guessed from the check runners.
    """
    where = f"{package.path}: [{EXTENSION}] {WHEEL_PLATFORMS_KEY}"
    if not holds_nanobind(package):
        own_table = read_package_contract(package).get(EXTENSION) or {}
        own_declared: Any = (
            own_table.get(WHEEL_PLATFORMS_KEY) if isinstance(own_table, dict) else None
        )
        if own_declared is not None:
            fail(
                f"{where} is declared on a package that holds no {EXTENSION},"
                " and no wheels job builds its wheel; remove the key"
            )
        return []
    try:
        ws_root: Path | None = package.root
    except ValueError:
        ws_root = None
    contract = effective_package_contract(ws_root, package)
    table = contract.get(EXTENSION) or {}
    declared: Any = table.get(WHEEL_PLATFORMS_KEY) if isinstance(table, dict) else None
    if declared is None:
        fail(
            f"{where} is missing: a package that holds {EXTENSION} names the"
            ' runner labels that build its wheels, like ["ubuntu-latest",'
            ' "macos-latest", "windows-latest"]'
        )
    # The contract's judge holds it to a list of strings.
    if not declared:
        fail(
            f'{where} must be a non-empty list of runner labels, like ["ubuntu-latest"]'
        )
    for label in declared:
        if not label.strip():
            fail(f"{where} entry {label!r} is not a runner label")
    return [str(label) for label in declared]


def declared_wheel_builder(package: Package) -> WheelBuilder:
    """Wheel builder from ``[nanobind] wheel-builder`` (default ``"cibuildwheel"``)."""
    try:
        ws_root: Path | None = package.root
    except ValueError:
        ws_root = None
    contract = effective_package_contract(ws_root, package)
    table = contract.get(EXTENSION) or {}
    raw = (
        table.get(WHEEL_BUILDER_KEY, "cibuildwheel")
        if isinstance(table, dict)
        else "cibuildwheel"
    )
    return "host" if raw == "host" else "cibuildwheel"


def wheel_runners(root: Path) -> list[str]:
    """The wheels job's legs: every label the packages declare, once, in order.

    The packages are read in discovery order, and each package's labels
    in its own order. Empty when no package holds nanobind, so the
    release renders no wheels job.
    """
    labels: list[str] = []
    for package in discover_packages(root):
        for label in declared_wheel_platforms(package):
            if label not in labels:
                labels.append(label)
    return labels


def host_build(root: Path) -> None:
    """Build this host's native artifacts for the release at *root*'s HEAD.

    Each leg of the release's wheels job runs this before the wave,
    over the members of the release that `job_built_members` names, in
    three steps. Each of them that releases a conan package is created
    into this leg's cache and saved beside its wheels, one file per
    host, which is how a forge with no conan registry carries the
    package. Then each package that holds nanobind builds through its
    set's build phase, for the interpreters the caller's ``CIBW_BUILD``
    names, resolving each conan member from the cache the first step
    filled. Then every declared floor on a conan member is proved with
    its own build (`floor_legs`). The publish job collects each leg's
    ``dist/``, and the wave publishes the union. A release with no such
    member prints so and builds nothing, so the leg stays green on a
    pure release.
    """
    from livery import git
    from livery.extensions import conan
    from livery.workshop import JOB_BUILT_MEMBERS, build_release, discover_release

    resolved_ref = git.head_sha(root)
    epoch = int(git.run(root, "log", "-1", "--format=%ct", resolved_ref).strip() or "0")
    members = discover_release(root, resolved_ref)
    released = {package.path: version for package, version in members}
    built = answer(root, JOB_BUILT_MEMBERS)
    conan_members: list[tuple[Package, str]] = []
    native: list[Package] = []
    for package, version in members:
        if package.path not in built:
            continue
        if releases_a_conan_package(package):
            conan_members.append((package, version))
        else:
            native.append(package)
    if not native and not conan_members:
        print("  no native members in this release; nothing to build")
        return
    # A release leg builds the packages the release ships, so a sibling
    # resolves to the package this leg created, never to its source
    # tree: the conan workspace is set aside for every build.
    with conan.workspace_aside(root):
        for package, version in conan_members:
            build_release(package, root, epoch=epoch)
            dist = package.directory / "dist"
            archive = conan.save_cache(package, version, dist)
            print(f"  {package.name}: {archive.name}")
        for package in native:
            dist = build_release(package, root, epoch=epoch)
            wheels = ", ".join(sorted(w.name for w in dist.glob("*.whl")))
            print(f"  {package.name}: {wheels}")
        for package in native:
            floor_legs(package, root, released, epoch=epoch)


def floor_legs(
    package: Package, root: Path, released: dict[str, str], *, epoch: int = 0
) -> None:
    """Prove every floor *package* declares on a conan package, one leg each.

    A floor is a claim: the extension module compiles and its tests
    pass against that version of the library, so a consumer who
    resolves the floor gets a working package. The claim is proved
    here. Per dependency that releases a conan package: the floor's
    saved cache is restored from its own release, one wheel is built
    for this machine with the requirement replaced by the floor, and
    the package's tests run against that wheel in a fresh venv. The pin
    is a conan profile holding a `[replace_requires]` line, added to the
    ones the dependency provider already passes, so the range the
    recipe declares resolves to that version alone.

    A floor equal to the version this wave releases is the package
    the main build already linked, so that leg says so and does
    nothing. *released* is the wave's manifest, member path to
    version.

    Raises:
        Failed: when the floor's cache is not on its release, when
            the pinned build fails, or when the tests fail against
            it. A floor whose header lacks a symbol the extension
            module calls fails at the compile.
    """
    import shutil

    # Two distributions ship these entry modules under the one namespace,
    # and basedpyright resolves a from-import that names both in one of
    # them alone, so each is imported by its own path.
    import livery.extensions.conan as conan
    import livery.extensions.python as python
    from livery.extensions.nanobind import _build

    by_path = {member.path: member for member in discover_packages(root)}
    for edge in package.depends:
        dependency = by_path.get(edge.path)
        if dependency is None or not edge.floor:
            continue
        if not releases_a_conan_package(dependency):
            continue
        floor = edge.floor
        if released.get(edge.path) == floor:
            print(
                f"  {package.name}: the floor on {dependency.name} is"
                f" {floor}, the version this wave releases; the build"
                " above already linked it"
            )
            continue
        conan.restore_from_releases(root, dependency.name, floor, cwd=package.directory)
        dist = package.directory / "build" / "floor"
        shutil.rmtree(dist, ignore_errors=True)
        profile = package.directory / "build" / "floor-profile.txt"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(
            f"[replace_requires]\n{dependency.name}/*: {dependency.name}/{floor}\n",
            encoding="utf-8",
        )
        # A posix path: the string rides a CMake list, where a
        # Windows separator would read as an escape.
        pinned = f"{_build.conan_install_args(package)};-pr:h;{profile.as_posix()}"
        _build.build_wheels(
            package,
            root,
            dist,
            epoch=epoch,
            conan_install_args=pinned,
            one_host_wheel=True,
        )
        python.run_isolated_test(package, root, wheels_dir=dist)
        print(f"  {package.name}: floor leg green against {dependency.name} {floor}")
