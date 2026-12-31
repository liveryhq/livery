"""Release wheel runners, job-built members, and contract readers for scikit-build-core.

A package that holds ``scikit-build-core`` declares the runner labels that build
its platform wheels under ``[scikit-build-core] wheel-platforms`` in its
``workshop.toml``, with optional ``wheel-builder`` (``"cibuildwheel"`` or
``"host"``) and ``allow-pure-fallback`` (``bool``) knobs. Unlike ``nanobind``,
no Conan recipe, Conan cache, or ``nanobind`` dependency is required.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from livery.footman import fail
from livery.workshop import (
    Package,
    answer,
    discover_packages,
    effective_package_contract,
    extension_set,
    read_package_contract,
)

if TYPE_CHECKING:
    from livery.workshop import ManifestIdentity

#: The extension name as listed in ``workshop.toml``.
EXTENSION = "scikit-build-core"

#: Package contract keys under ``[scikit-build-core]``.
KIND_KEY = "kind"
WHEEL_PLATFORMS_KEY = "wheel-platforms"
WHEEL_BUILDER_KEY = "wheel-builder"
ALLOW_PURE_FALLBACK_KEY = "allow-pure-fallback"

#: Supported package kinds under ``[scikit-build-core] kind``.
PackageKind = Literal["module", "library"]
PACKAGE_KINDS: tuple[PackageKind, ...] = ("module", "library")

#: Supported wheel builder strategies.
WheelBuilder = Literal["cibuildwheel", "host"]
WHEEL_BUILDERS: tuple[WheelBuilder, ...] = ("cibuildwheel", "host")

#: Release job name declared under ``[ci.jobs.release]``.
JOB = "scikit-build-wheels"


def _is_scikit_build_project(root: Path, directory: Path) -> bool:
    """Whether *directory* is a ``scikit-build-core`` module or library package."""
    import re

    from livery.workshop import (
        TOMLDecodeError,
        package_file_bytes,
        parse_toml_text,
        read_toml_section,
    )

    manifest = directory / "pyproject.toml"
    contract_file = directory / "workshop.toml"
    if (
        not manifest.is_file()
        and package_file_bytes(root, directory, "pyproject.toml") is None
    ):
        return False
    if contract_file.is_file():
        try:
            if read_toml_section(contract_file, f"{EXTENSION}.{KIND_KEY}") == "library":
                return True
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            pass
    else:
        raw_contract = package_file_bytes(root, directory, "workshop.toml")
        if raw_contract is not None:
            try:
                contract = parse_toml_text(
                    raw_contract.decode("utf-8", errors="replace")
                )
            except TOMLDecodeError:
                contract = {}
            sbc = contract.get(EXTENSION)
            if isinstance(sbc, dict) and sbc.get(KIND_KEY) == "library":
                return True
    if manifest.is_file():
        try:
            build_sys = read_toml_section(manifest, "build-system")
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            return False
    else:
        raw = package_file_bytes(root, directory, "pyproject.toml")
        if raw is None:
            return False
        try:
            data = parse_toml_text(raw.decode("utf-8", errors="replace"))
        except TOMLDecodeError:
            return False
        build_sys = data.get("build-system")
    if not isinstance(build_sys, dict):
        return False
    reqs = build_sys.get("requires")
    names: set[str] = set()
    if isinstance(reqs, list):
        for req in reqs:
            if not isinstance(req, str):
                continue
            head = re.split(r"[<>=!~;\[@\s]", req.strip(), maxsplit=1)[0]
            if head:
                names.add(re.sub(r"[-_.]+", "-", head).lower())
    if "nanobind" in names:
        return False
    if EXTENSION in names:
        return True
    backend = build_sys.get("build-backend")
    return isinstance(backend, str) and backend.startswith("scikit_build_core")


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for ``scikit-build-core`` ``pyproject.toml`` files."""
    return lambda directory: _is_scikit_build_project(root, directory)


def package_identity(package: Package) -> ManifestIdentity | None:
    """Delegate ``package.identity`` to ``livery.extensions.python``."""
    import livery.extensions.python as python

    return python.pyproject_identity(package)


def holds_scikit_build_core(package: Package) -> bool:
    """Whether *package*'s extension set holds ``scikit-build-core``."""
    return EXTENSION in extension_set(package)


def _contract_table(package: Package) -> dict[str, Any]:
    """The ``[scikit-build-core]`` table of *package*'s own contract, or empty."""
    contract = read_package_contract(package)
    table = contract.get(EXTENSION)
    return dict(table) if isinstance(table, dict) else {}


def _effective_table(package: Package) -> dict[str, Any]:
    """The effective ``[scikit-build-core]`` table after subtree inheritance."""
    try:
        ws_root: Path | None = package.root
    except ValueError:
        ws_root = None
    contract = effective_package_contract(ws_root, package)
    table = contract.get(EXTENSION)
    return dict(table) if isinstance(table, dict) else {}


def declared_kind(package: Package) -> PackageKind:
    """Whether *package* is a compiled ``"module"`` (default) or ``"library"``."""
    raw = _contract_table(package).get(KIND_KEY, "module")
    return "library" if raw == "library" else "module"


def is_native_module(package: Package) -> bool:
    """Whether *package* compiles a native extension module (``kind == "module"``)."""
    return holds_scikit_build_core(package) and declared_kind(package) == "module"


def declared_wheel_platforms(package: Package) -> list[str]:
    """Runner labels declared under ``[scikit-build-core] wheel-platforms``.

    Returns an empty list for a package that is not a compiled
    ``scikit-build-core`` module (including ``kind = "library"`` header
    packages) and does not declare the key.

    Raises:
        Failed: When a compiled ``scikit-build-core`` module omits
            ``wheel-platforms``, declares an empty list or blank label, or when
            a non-module declares ``wheel-platforms``.
    """
    where = f"{package.path}: [{EXTENSION}] {WHEEL_PLATFORMS_KEY}"
    if not is_native_module(package):
        own_declared: Any = _contract_table(package).get(WHEEL_PLATFORMS_KEY)
        if own_declared is not None:
            fail(
                f"{where} is declared on a package that builds no {EXTENSION}"
                " module, and no wheels job builds its wheel; remove the key"
            )
        return []
    table = _effective_table(package)
    declared: Any = table.get(WHEEL_PLATFORMS_KEY)
    if declared is None:
        fail(
            f"{where} is missing: a package that holds {EXTENSION} names the"
            ' runner labels that build its wheels, like ["ubuntu-latest",'
            ' "macos-latest", "windows-latest"]'
        )
    if not declared:
        fail(
            f'{where} must be a non-empty list of runner labels, like ["ubuntu-latest"]'
        )
    labels: list[str] = []
    for label in declared:
        if not str(label).strip():
            fail(f"{where} entry {label!r} is not a runner label")
        labels.append(str(label))
    return labels


def declared_wheel_builder(package: Package) -> WheelBuilder:
    """The wheel builder declared for *package* (default ``"cibuildwheel"``)."""
    raw = _effective_table(package).get(WHEEL_BUILDER_KEY, "cibuildwheel")
    return "host" if raw == "host" else "cibuildwheel"


def declared_allow_pure_fallback(package: Package) -> bool:
    """Whether *package* accepts a ``none-any`` pure fallback wheel."""
    table = _effective_table(package)
    return bool(table.get(ALLOW_PURE_FALLBACK_KEY, False))


def job_built_members(root: Path) -> dict[str, str]:
    """Every compiled ``scikit-build-core`` module in *root*, mapped to its job."""
    packages = discover_packages(root)
    return {package.path: JOB for package in packages if is_native_module(package)}


def wheel_runners(root: Path) -> list[str]:
    """Deduplicated runner labels across all ``scikit-build-core`` packages."""
    labels: list[str] = []
    for package in discover_packages(root):
        for label in declared_wheel_platforms(package):
            if label not in labels:
                labels.append(label)
    return labels


def has_wheel_runners(root: Path) -> bool:
    """Whether *root* has any ``scikit-build-core`` wheel runner labels."""
    return bool(wheel_runners(root))


def host_build(root: Path) -> None:
    """Build this runner's ``scikit-build-core`` release artifacts at HEAD.

    Runs inside each leg of ``release.scikit-build-wheels`` before the publish
    wave. Releases with no ``scikit-build-core`` members print a notice and
    exit green so pure releases stay fast.
    """
    from livery import git
    from livery.workshop import JOB_BUILT_MEMBERS, build_release, discover_release

    resolved_ref = git.head_sha(root)
    epoch = int(git.run(root, "log", "-1", "--format=%ct", resolved_ref).strip() or "0")
    members = discover_release(root, resolved_ref)
    built = answer(root, JOB_BUILT_MEMBERS)
    native = [
        package
        for package, _version in members
        if built.get(package.path) == JOB and is_native_module(package)
    ]
    if not native:
        print("  no scikit-build-core members in this release; nothing to build")
        return
    for package in native:
        dist = build_release(package, root, epoch=epoch)
        wheels = ", ".join(sorted(w.name for w in dist.glob("*.whl")))
        print(f"  {package.name}: {wheels}")
