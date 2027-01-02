"""The workspace's identity and its members, as the contracts state them.

The root `workshop.toml`'s `[workspace]` table names the project, its
description, its namespace, its authors and its copyright year; each
package's `workshop.toml` names the package, its kind, its description
and the extras its dev-group entry installs, and discovery gives the
extensions its set holds. The renders read these facts under
the names the templates spell (`project_name`, `package_name`, the
`packages` roster), so a template reads the same data whatever stores
it.

Reach for [livery.workshop._identity.project_facts][] for the project's
render data and [livery.workshop._identity.package_facts][] for one
member's.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from livery.footman import Failed
from livery.workshop._contract import load_contract
from livery.workshop_sdk import TOMLDecodeError, parse_toml_text

if TYPE_CHECKING:
    from livery.workshop._packages import Package


def _workspace(root: Path) -> dict[str, Any]:
    path = root / "workshop.toml"
    if not path.is_file():
        return {}
    return cast("dict[str, Any]", load_contract(path).get("workspace") or {})


def is_born(root: Path) -> bool:
    """Whether the workspace at *root* has an identity: its contract names it."""
    return bool(_workspace(root).get("name"))


def project_facts(
    root: Path, *, packages: tuple[Package, ...] | None = None
) -> dict[str, Any]:
    """The project's identity and roster, under the names the templates spell.

    A fact the contract leaves out takes the default a birth would have
    written: the directory's name, a description and an author derived
    from it, the namespace spelled from the name.
    """
    return {**identity(root), "packages": roster(root, packages=packages)}


def identity(root: Path) -> dict[str, Any]:
    """The project's identity alone, without the roster discovery builds.

    A package's render reads this while a member is still being born,
    before its contract exists for discovery to find.
    """
    from livery.workshop._license import DEFAULT_LICENSE, license_files_for

    workspace = _workspace(root)
    name = str(workspace.get("name") or root.resolve().name)
    authors = cast("list[dict[str, str]]", workspace.get("authors") or [])
    first = authors[0] if authors else {}
    raw_license = workspace.get("license")
    lic = (
        raw_license.strip()
        if isinstance(raw_license, str) and raw_license.strip()
        else DEFAULT_LICENSE
    )
    return {
        "project_name": name,
        "project_description": str(
            workspace.get("description") or f"The {name} monorepo (virtual root)."
        ),
        "author_name": first.get("name") or f"{name} authors",
        "author_email": first.get("email") or "",
        "copyright_year": str(workspace.get("copyright-year") or ""),
        "license": lic,
        "license_files": list(license_files_for(lic)),
        "namespace_package": str(
            workspace.get("namespace")
            or name.lower().replace("-", "_").replace(" ", "_")
        ),
    }


def _default_dev_extras(root: Path, package: Package) -> list[str]:
    """Standard ``test`` / ``dev`` optional-dependency extras from the manifest."""
    from livery.workshop._packages import package_file_bytes
    from livery.workshop._shipped_files import PROJECT_FILE

    raw = package_file_bytes(root, package.directory, PROJECT_FILE)
    if raw is None:
        return []
    try:
        data = parse_toml_text(raw.decode("utf-8"))
    except (UnicodeDecodeError, TOMLDecodeError):
        return []
    project = data.get("project")
    if not isinstance(project, Mapping):
        return []
    opt_deps = project.get("optional-dependencies")
    if not isinstance(opt_deps, Mapping):
        return []
    return [extra for extra in ("test", "dev") if extra in opt_deps]


def roster(
    root: Path, *, packages: tuple[Package, ...] | None = None
) -> list[dict[str, Any]]:
    """Each member as the project file lists it, in path order.

    Each carries `extensions`, the extensions its set holds, in
    composition order. A member holding the runtime's language carries
    `dev`, the dev-group entry with its `dev-extras` (defaulting to
    standard ``test`` / ``dev`` optional-dependency extras when unset);
    any other carries none and stays out of the uv workspace. One with
    ``use-release = true`` carries `released` and stays out too: uv
    refuses a registry requirement that names a member of its workspace.
    """
    from livery.workshop._composition import extension_set
    from livery.workshop._packages import discover_packages, holds_runtime_language

    discovered = packages if packages is not None else discover_packages(root)
    entries: list[dict[str, Any]] = []
    for package in discovered:
        entry: dict[str, Any] = {
            "dir": package.member,
            "name": package.name,
            "extensions": list(extension_set(package)),
        }
        if holds_runtime_language(package):
            contract = load_contract(package.directory / "workshop.toml")
            if "dev-extras" in contract:
                extras = [
                    str(extra)
                    for extra in cast("list[Any]", contract.get("dev-extras") or [])
                ]
            else:
                extras = _default_dev_extras(root, package)
            entry["dev"] = (
                f"{package.name}[{','.join(extras)}]" if extras else package.name
            )
        if package.use_release:
            entry["released"] = True
        entries.append(entry)
    return entries


def python_dirs(
    root: Path, *, packages: tuple[Package, ...] | None = None
) -> list[str]:
    """The ``src`` and ``tests`` directories that hold a python file.

    Those of each member holding the runtime's language, as
    root-relative posix paths in path order. An extension's ``src`` may
    hold data alone, and a checker refuses a named directory with no
    ``.py`` or ``.pyi`` file in it. Inside a sparse checkout,
    unmaterialized packages are checked against ``HEAD``'s git tree so
    generated root configs match a full checkout.
    """
    from livery.workshop._packages import (
        discover_packages,
        holds_runtime_language,
        is_sparse_checkout,
        sparse_head_py_dirs,
    )

    discovered = packages if packages is not None else discover_packages(root)
    py_packages = [package for package in discovered if holds_runtime_language(package)]
    unmaterialized = [
        package.path for package in py_packages if not package.directory.is_dir()
    ]
    sparse_dirs: frozenset[str] = (
        sparse_head_py_dirs(root, unmaterialized)
        if unmaterialized and is_sparse_checkout(root)
        else frozenset()
    )
    found: list[str] = []
    for package in py_packages:
        for name in ("src", "tests"):
            rel = f"{package.path}/{name}"
            if package.directory.is_dir():
                directory = package.directory / name
                if directory.is_dir() and any(
                    next(directory.rglob(f"*{suffix}"), None)
                    for suffix in (".py", ".pyi")
                ):
                    found.append(rel)
            elif rel in sparse_dirs:
                found.append(rel)
    return found


def default_description(name: str, project: str) -> str:
    """The one-line description of the package *name* whose contract names none."""
    return f"{name}: a package of the {project} workspace."


def package_facts(
    root: Path,
    directory: Path,
    *,
    project: Mapping[str, Any] | None = None,
    contract: Mapping[str, Any] | None = None,
    package: Package | None = None,
) -> dict[str, Any]:
    """One member's identity, under the names the package templates spell."""
    from livery.workshop._packages import PACKAGES_DIR, discover_packages

    proj = project if project is not None else identity(root)
    pkg_contract: Mapping[str, Any]
    if contract is not None:
        pkg_contract = contract
    else:
        pkg_contract = load_contract(directory / "workshop.toml")
    pkg_path = directory.relative_to(root).as_posix()
    resolved = package
    if resolved is None and (root / "workshop.toml").is_file():
        try:
            resolved = next(
                (item for item in discover_packages(root) if item.path == pkg_path),
                None,
            )
        except (Failed, ValueError, OSError):
            resolved = None
    name = str(
        pkg_contract.get("name")
        or (resolved.name if resolved is not None else "")
        or directory.name
    )
    from livery.workshop._contract import effective_package_contract
    from livery.workshop._license import DEFAULT_LICENSE, license_files_for
    from livery.workshop._packages import Package

    pkg_dir = (
        pkg_path.removeprefix(f"{PACKAGES_DIR}/")
        if pkg_path.startswith(f"{PACKAGES_DIR}/")
        else pkg_path
    )
    raw_lic = pkg_contract.get("license")
    probe_pkg = resolved or Package(
        directory=directory, path=pkg_path, name="", depends=()
    )
    eff: Mapping[str, Any] = {}
    if (root / "workshop.toml").is_file():
        eff = effective_package_contract(root, probe_pkg, package_contract=pkg_contract)
    lic = (
        raw_lic.strip()
        if isinstance(raw_lic, str) and raw_lic.strip()
        else str(eff.get("license") or proj.get("license") or DEFAULT_LICENSE).strip()
        or DEFAULT_LICENSE
    )
    facts: dict[str, Any] = {
        "package_name": name,
        "package_description": str(
            pkg_contract.get("description")
            or (resolved.description if resolved is not None else "")
            or default_description(name, str(proj["project_name"]))
        ),
        "package_dir": pkg_dir,
        "package_path": pkg_path,
        "namespace_package": proj["namespace_package"],
        "author_name": proj["author_name"],
        "author_email": proj["author_email"],
        "copyright_year": proj["copyright_year"],
        "license": lic,
        "license_files": list(license_files_for(lic)),
    }
    for ext_key, ext_val in eff.items():
        if not isinstance(ext_val, Mapping):
            continue
        for sub_key, sub_val in ext_val.items():
            if not isinstance(sub_val, str) or not sub_val.strip():
                continue
            fact_name = (
                sub_key.replace("-", "_")
                if sub_key.startswith(f"{ext_key}-")
                else f"{ext_key}_{sub_key.replace('-', '_')}"
            )
            facts.setdefault(fact_name, sub_val.strip())
    return facts
