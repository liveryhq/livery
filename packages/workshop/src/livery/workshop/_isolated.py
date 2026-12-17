"""Isolated Tier 1 bootstrapper for pinned ``uv run --isolated`` jobs.

Tier 1 jobs (``govern`` holding ``FORGE_ADMIN_TOKEN``, ``publish``
holding ``PYPI_TOKEN`` / OIDC, and extension isolated jobs such as the
merge queue) never run ``setup.sh``, never install unguarded workspace
packages from ``packages/*/``, never import ``tasks.py``, and never fold
``.repo.env``. Instead ``fm sync`` emits a static single-line
``uv run --isolated --no-project --with ... -- python3 -I -m <module>``
command carrying either the pinned external ``<package>==<version>``
from ``uv.lock`` (consumer repositories) or the ``CODEOWNERS``-guarded
transitive editable closure of that package (self-hosting repositories).
"""

from __future__ import annotations

import re
import shlex
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

#: The default distribution driving builtin isolated Tier 1 jobs.
DRIVER_DIST = "livery-workshop"

#: The default PyPI simple index; omitted when it is the locked source.
_PYPI_SIMPLE = "https://pypi.org/simple"

#: Strict bare version pattern accepted for ``--workshop`` recovery overrides.
#: Rejects commas (which ``uv --with`` splits into extra packages), whitespace,
#: quotes, URLs, extras, markers, and all shell metacharacters.
WORKSHOP_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:[a-z0-9.+-]*)?$")


def validate_workshop_version(version: str) -> str:
    """Validate *version* as a single bare release version and return it.

    Raises `ValueError` on any non-version payload (commas, whitespace,
    URLs, extras, or shell metacharacters).
    """
    cleaned = version.strip()
    if not cleaned or not WORKSHOP_VERSION_RE.fullmatch(cleaned):
        raise ValueError(
            f"invalid workshop driver version {version!r}; expected a bare"
            " release version such as 0.12.5"
        )
    return cleaned


def _lock_packages(lock_path: Path) -> list[dict[str, Any]]:
    """Every ``[[package]]`` table in *lock_path*, refusing unreadable locks."""
    if not lock_path.is_file():
        raise RuntimeError(
            f"cannot bootstrap isolated {DRIVER_DIST}: {lock_path} does not exist"
        )
    try:
        data = tomllib.loads(lock_path.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise RuntimeError(f"cannot read {lock_path}: {error}") from error
    packages = data.get("package")
    if not isinstance(packages, list):
        raise RuntimeError(f"{lock_path} carries no [[package]] entries")
    return [entry for entry in packages if isinstance(entry, dict)]


def _editable_closure(
    packages: list[dict[str, Any]], root_name: str
) -> tuple[str, ...]:
    """Transitive editable paths of *root_name* in *packages*, deterministic order."""
    by_name = {
        entry["name"]: entry for entry in packages if isinstance(entry.get("name"), str)
    }
    visited: set[str] = set()
    ordered: list[str] = []

    def visit(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        entry = by_name.get(name)
        if entry is None:
            return
        source = entry.get("source")
        if not isinstance(source, dict) or "editable" not in source:
            return
        for dep in entry.get("dependencies") or ():
            if isinstance(dep, dict) and isinstance(dep.get("name"), str):
                visit(dep["name"])
        ordered.append(str(source["editable"]))

    visit(root_name)
    return tuple(ordered)


def resolve_isolated_package(
    root: Path, module: str, explicit_package: str = ""
) -> str:
    """Resolve the distribution name that owns isolated entry *module*.

    Uses *explicit_package* when supplied; maps ``livery.workshop.*`` to
    `DRIVER_DIST`; otherwise checks workspace packages under ``packages/``
    to see which member defines *module*, falling back to `DRIVER_DIST`.
    """
    if explicit_package:
        return explicit_package
    if module == "livery.workshop" or module.startswith("livery.workshop."):
        return DRIVER_DIST
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )

    if any(
        (root / pkg_root).is_dir() for pkg_root in package_roots(root)
    ) or is_sparse_checkout(root):
        parts = module.split(".")
        candidates = (
            Path("src", *parts).with_suffix(".py"),
            Path("src", *parts, "__init__.py"),
            Path(*parts).with_suffix(".py"),
            Path(*parts, "__init__.py"),
        )
        try:
            members = discover_packages(root)
        except ValueError:
            members = ()
        for member in members:
            if any((member.directory / rel).is_file() for rel in candidates):
                return member.name
    if module.startswith("livery.extensions."):
        segments = module.split(".")
        if len(segments) >= 3:
            return f"livery-extensions-{segments[2].replace('_', '-')}"
    return DRIVER_DIST


def isolated_editable_paths(root: Path, package: str = DRIVER_DIST) -> tuple[str, ...]:
    """Transitive editable workspace paths required by isolated *package*.

    When ``uv.lock`` exists and lists *package*:
    - returns its transitive editable closure when *package* is editable;
    - returns ``()`` when *package* is resolved from an external registry.

    When ``uv.lock`` is absent (or does not list *package* yet), falls back
    to the workspace package dependency graph under ``packages/``.
    """
    lock_path = root / "uv.lock"
    if lock_path.is_file():
        try:
            packages = _lock_packages(lock_path)
        except RuntimeError:
            packages = []
        entry = next(
            (item for item in packages if item.get("name") == package),
            None,
        )
        if entry is not None:
            source = entry.get("source")
            if isinstance(source, dict) and "editable" in source:
                return _editable_closure(packages, package)
            return ()

    from livery.workshop._graph import dependencies_closure
    from livery.workshop._packages import (
        discover_packages,
        is_sparse_checkout,
        package_roots,
    )

    if not (
        any((root / pkg_root).is_dir() for pkg_root in package_roots(root))
        or is_sparse_checkout(root)
    ):
        return ()

    try:
        members = discover_packages(root)
    except ValueError:
        return ()
    target = next((pkg for pkg in members if pkg.name == package), None)
    if target is None:
        return ()
    closure = dependencies_closure(members, {target.path})
    return tuple(pkg.path for pkg in closure)


def _with_extras(spec: str, extras: Sequence[str]) -> str:
    """Attach PEP 508 *extras* (for example ``sigstore``) to *spec*."""
    clean = tuple(dict.fromkeys(e.strip() for e in extras if e.strip()))
    if not clean:
        return spec
    suffix = f"[{','.join(clean)}]"
    if "==" in spec:
        name, version = spec.split("==", 1)
        return f"{name}{suffix}=={version}"
    return f"{spec}{suffix}"


def _append_lock_package(
    cmd: list[str],
    packages: list[dict[str, Any]],
    pkg_name: str,
    *,
    module: str,
    seen_with: set[str],
    seen_registries: set[str],
    extras: Sequence[str] = (),
) -> None:
    """Append ``--with`` (and any custom registry) for *pkg_name* from *packages*."""
    driver = next(
        (entry for entry in packages if entry.get("name") == pkg_name),
        None,
    )
    if driver is None:
        raise RuntimeError(
            f"uv.lock names no {pkg_name} entry; cannot run isolated {module}"
        )
    source = driver.get("source")
    if isinstance(source, dict) and "editable" in source:
        closure_paths = _editable_closure(packages, pkg_name)
        target_editable = str(source.get("editable") or "").strip()
        for rel_path in closure_paths:
            spec = f"./{rel_path}"
            if extras and rel_path == target_editable:
                spec = _with_extras(spec, extras)
            if spec not in seen_with:
                seen_with.add(spec)
                cmd.extend(["--with", spec])
    else:
        version = str(driver.get("version") or "").strip()
        if not version:
            raise RuntimeError(f"uv.lock entry for {pkg_name} carries no version")
        registry = (
            str(source.get("registry") or "").strip()
            if isinstance(source, dict)
            else ""
        )
        if (
            registry
            and registry.rstrip("/") != _PYPI_SIMPLE
            and registry not in seen_registries
        ):
            seen_registries.add(registry)
            cmd.extend(["--extra-index-url", registry])
        spec = _with_extras(f"{pkg_name}=={version}", extras)
        if spec not in seen_with:
            seen_with.add(spec)
            cmd.extend(["--with", spec])


def isolated_command(
    root: Path,
    module: str,
    args: Sequence[str] = (),
    *,
    package: str = DRIVER_DIST,
    extra_packages: Sequence[str] = (),
    extras: Sequence[str] = (),
    workshop_version: str = "",
) -> list[str]:
    """Build the ``uv run --isolated --no-project`` argv for Tier 1 *module*.

    Consumer repositories install ``<package>==<locked-version>`` from
    the locked index (never installing ``packages/*/``). Self-hosting
    repositories install only *package* (plus any *extra_packages*) and
    their transitive editable dependencies (all guarded in ``CODEOWNERS``).
    An explicit *workshop_version* overrides ``uv.lock`` (for
    ``release.yml --workshop`` recovery runs).
    """
    cmd = ["uv", "run", "--isolated", "--no-project"]
    if workshop_version:
        safe_version = validate_workshop_version(workshop_version)
        cmd.extend(["--with", _with_extras(f"{package}=={safe_version}", extras)])
    else:
        packages = _lock_packages(root / "uv.lock")
        seen_with: set[str] = set()
        seen_registries: set[str] = set()
        for pkg_name in dict.fromkeys((package, *extra_packages)):
            _append_lock_package(
                cmd,
                packages,
                pkg_name,
                module=module,
                seen_with=seen_with,
                seen_registries=seen_registries,
                extras=extras if pkg_name == package else (),
            )
    cmd.extend(["--", "python", "-I", "-m", module, *args])
    return cmd


def static_isolated_command(
    root: Path,
    module: str,
    args: Sequence[str] = (),
    *,
    package: str = DRIVER_DIST,
    extra_packages: Sequence[str] = (),
    extras: Sequence[str] = (),
    allow_unlocked: bool = False,
) -> list[str]:
    """Build the static ``uv run --isolated --no-project`` argv for CI YAML.

    Reads ``uv.lock`` when present. When *allow_unlocked* is True and
    ``uv.lock`` is absent (for example in a newly seeded or scratch
    workspace before locking), uses editable workspace paths if *package*
    is a local member or an unpinned ``--with <package>`` otherwise.
    """
    lock_path = root / "uv.lock"
    if lock_path.is_file():
        try:
            return isolated_command(
                root,
                module,
                args,
                package=package,
                extra_packages=extra_packages,
                extras=extras,
            )
        except RuntimeError:
            if not allow_unlocked:
                raise
    elif not allow_unlocked:
        return isolated_command(
            root,
            module,
            args,
            package=package,
            extra_packages=extra_packages,
            extras=extras,
        )

    cmd = ["uv", "run", "--isolated", "--no-project"]
    seen_with: set[str] = set()
    for pkg_name in dict.fromkeys((package, *extra_packages)):
        editable = isolated_editable_paths(root, pkg_name)
        pkg_extras = extras if pkg_name == package else ()
        if editable:
            for idx, rel_path in enumerate(editable):
                spec = f"./{rel_path}"
                if pkg_extras and idx == len(editable) - 1:
                    spec = _with_extras(spec, pkg_extras)
                if spec not in seen_with:
                    seen_with.add(spec)
                    cmd.extend(["--with", spec])
        else:
            spec = _with_extras(pkg_name, pkg_extras)
            if spec not in seen_with:
                seen_with.add(spec)
                cmd.extend(["--with", spec])
    cmd.extend(["--", "python", "-I", "-m", module, *args])
    return cmd


def isolated_shell_command(
    root: Path,
    module: str,
    args: Sequence[str] = (),
    *,
    package: str = DRIVER_DIST,
    extra_packages: Sequence[str] = (),
    extras: Sequence[str] = (),
) -> str:
    """Render the single-line static shell command for an isolated Tier 1 job."""
    argv = static_isolated_command(
        root,
        module,
        args,
        package=package,
        extra_packages=extra_packages,
        extras=extras,
        allow_unlocked=True,
    )
    return shlex.join(argv)


def isolated_override_shell_command(
    module: str,
    args: Sequence[str] = (),
    *,
    package: str = DRIVER_DIST,
    extras: Sequence[str] = (),
    version_var: str,
) -> str:
    """Render the single-line version-override command for ``--workshop`` runs."""
    tail = shlex.join(["--", "python", "-I", "-m", module, *args])
    spec = _with_extras(package, extras)
    # Single-quote-free POSIX case guard: safe inside GitLab single-quoted
    # script entries and blocks uv --with comma injection and shell payloads.
    guard = (
        f'case "${{{version_var}}}" in'
        ' ""|[!0-9]*|*[!0-9a-z.+-]*)'
        ' echo "refused invalid workshop version" >&2; exit 1 ;; esac'
    )
    return (
        f"{guard} && uv run --isolated --no-project"
        f' --with "{spec}==${{{version_var}}}" {tail}'
    )
