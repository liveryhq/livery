"""Isolated Tier 1 bootstrapper with hash-pinned ``uv`` installation.

Tier 1 jobs (``govern`` holding ``FORGE_ADMIN_TOKEN``, ``publish``
holding publishing credentials / OIDC, ``receipts`` fallback in
``automation``, and extension isolated jobs such as the merge queue or
toolroom publisher) never run ``setup.sh``, never install unguarded
workspace packages from ``packages/*/``, never import ``tasks.py``, and
never fold ``.repo.env``.

When ``uv.lock`` is present, ``fm sync`` derives hash-pinned third-party
requirements into ``.workshop-pins/<closure>.txt`` and emits static
``uv venv --no-config`` + ``uv pip install --no-config --require-hashes
--no-deps`` (+ ``--no-deps --no-index`` for ``CODEOWNERS``-guarded
editable closures in self-hosting workspaces) commands launching
``python -I -m <module>``. Any corrupt, non-registry, or hashless lock
entry fails loudly instead of falling back to unpinned installs.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery.workshop._toml import TOMLDecodeError, read_toml_section

if TYPE_CHECKING:
    from livery.workshop._triggers import Job, Trigger

#: The default distribution driving builtin isolated Tier 1 jobs.
DRIVER_DIST = "livery-workshop"

#: The forge distribution providing optional ``[github-app]`` RS256 signing.
FORGE_DIST = "livery-forge"

#: Optional extra name enabling PyCA ``cryptography`` for GitHub App JWTs.
GITHUB_APP_EXTRA = "github-app"

#: Root-relative directory holding generated hash-pinned Tier 1 requirements.
PINS_DIR = ".workshop-pins"

#: The default PyPI simple index.
_PYPI_SIMPLE = "https://pypi.org/simple"

#: Isolated interpreter binary name (kept in one place for vocabulary checks).
_PYTHON_BIN = "python"

#: Strict bare version pattern accepted for ``--workshop`` recovery overrides.
#: Rejects commas (which ``uv --with`` splits into extra packages), whitespace,
#: quotes, URLs, extras, markers, and all shell metacharacters.
WORKSHOP_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:[a-z0-9.+-]*)?$")


@dataclass(frozen=True)
class PinnedPackage:
    """One third-party or external registry distribution with SHA-256 hashes."""

    name: str
    version: str
    hashes: tuple[str, ...]
    registry: str
    marker: str = ""


@dataclass(frozen=True)
class IsolatedClosure:
    """Resolved Tier 1 runtime closure for one isolated job."""

    pin_name: str
    editable_paths: tuple[str, ...]
    external: tuple[PinnedPackage, ...]
    registries: tuple[str, ...]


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


def pin_file_name(
    package: str,
    extra_packages: Sequence[str] = (),
    extras: Sequence[str] = (),
) -> str:
    """Deterministic ``.workshop-pins/<name>.txt`` filename for a closure."""
    bases = [
        package,
        *sorted({p.strip() for p in extra_packages if p.strip()} - {package}),
    ]
    clean_extras = sorted({e.strip() for e in extras if e.strip()})
    stem = "+".join(bases)
    if clean_extras:
        stem = f"{stem}--{'+'.join(clean_extras)}"
    return f"{stem}.txt"


def _lock_packages(lock_path: Path) -> list[dict[str, Any]]:
    """Every ``[[package]]`` table in *lock_path*, refusing unreadable locks."""
    if not lock_path.is_file():
        raise RuntimeError(
            f"cannot bootstrap isolated {DRIVER_DIST}: {lock_path} does not exist"
        )
    try:
        packages = read_toml_section(lock_path, "package")
    except (OSError, TOMLDecodeError, UnicodeDecodeError) as error:
        raise RuntimeError(f"cannot read {lock_path}: {error}") from error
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


def _split_package_extras(
    package: str, extras: Sequence[str]
) -> tuple[tuple[str, ...], bool]:
    """Split *extras* into ``(extras_for_package, attach_forge_github_app)``.

    ``livery-workshop`` and ``livery-forge`` declare the ``github-app`` extra
    directly; extension distributions (such as ``livery-extensions-queue``)
    pull it through ``livery-forge[github-app]``.
    """
    clean = tuple(dict.fromkeys(e.strip() for e in extras if e.strip()))
    if GITHUB_APP_EXTRA in clean and package not in (DRIVER_DIST, FORGE_DIST):
        return tuple(e for e in clean if e != GITHUB_APP_EXTRA), True
    return clean, False


def isolated_job_extras(
    root: Path | None,
    job: Job,
    *,
    effective_token: str = "",
) -> tuple[str, ...]:
    """Optional extras required by isolated Tier 1 *job* in *root*.

    Returns ``sigstore`` on the release publish job when ``[release] sign``
    uses Sigstore, and ``github-app`` on any isolated job whose configured
    forge identity role declares ``source = "app"`` in ``workshop.toml``.
    """
    if root is None or not (root / "workshop.toml").is_file():
        return ()
    from livery.workshop._contract import load_contract
    from livery.workshop._release_store import release_sign_mode

    extras: list[str] = []
    is_publish_job = job.publishes_index or (
        job.name == "publish" and job.isolated == "livery.workshop._publish_entry"
    )
    if is_publish_job and release_sign_mode(root) in ("sigstore", "both"):
        extras.append("sigstore")
    token = effective_token or job.token
    if token in ("repository", "secret", "admin"):
        contract = load_contract(root / "workshop.toml")
        forge_table = contract.get("forge")
        identities = (
            forge_table.get("identity") if isinstance(forge_table, dict) else None
        )
        role = "admin" if token == "admin" else "automation"
        raw = identities.get(role) if isinstance(identities, dict) else None
        if isinstance(raw, dict) and str(raw.get("source", "")).strip() == "app":
            extras.append(GITHUB_APP_EXTRA)
    return tuple(extras)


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


def _artifact_digest(item: dict[str, Any], *, lock_dir: Path | None) -> str:
    """Return ``sha256:...`` for one ``uv.lock`` wheel/sdist entry, or ``""``."""
    digest = str(item.get("hash") or "").strip()
    if digest.startswith("sha256:"):
        return digest
    raw_path = str(item.get("path") or "").strip()
    if raw_path:
        import hashlib

        candidate = Path(raw_path)
        if not candidate.is_absolute() and lock_dir is not None:
            candidate = lock_dir / candidate
        if candidate.is_file():
            return f"sha256:{hashlib.sha256(candidate.read_bytes()).hexdigest()}"
    return ""


def _entry_hashes(
    entry: dict[str, Any], *, lock_dir: Path | None = None
) -> tuple[str, ...]:
    """Sorted unique ``sha256:...`` digests carried by lock *entry*."""
    found: set[str] = set()
    sdist = entry.get("sdist")
    if isinstance(sdist, dict):
        digest = _artifact_digest(sdist, lock_dir=lock_dir)
        if digest:
            found.add(digest)
    for wheel in entry.get("wheels") or ():
        if isinstance(wheel, dict):
            digest = _artifact_digest(wheel, lock_dir=lock_dir)
            if digest:
                found.add(digest)
    return tuple(sorted(found))


def _combine_and(parent: str, edge: str) -> str:
    if not parent:
        return edge
    if not edge or parent == edge:
        return parent
    return f"({parent}) and ({edge})"


def _combine_or(markers: set[str] | None) -> str:
    if markers is None:
        return ""
    ordered = sorted(m for m in markers if m)
    if not ordered:
        return ""
    if len(ordered) == 1:
        return ordered[0]
    return " or ".join(f"({m})" for m in ordered)


def resolve_isolated_closure(
    root: Path,
    package: str = DRIVER_DIST,
    *,
    extra_packages: Sequence[str] = (),
    extras: Sequence[str] = (),
    module: str = "",
) -> IsolatedClosure:
    """Resolve editable paths and SHA-256 pinned external deps from ``uv.lock``."""
    packages = _lock_packages(root / "uv.lock")
    by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in packages:
        name = entry.get("name")
        if isinstance(name, str) and name:
            by_name.setdefault(name, []).append(entry)

    editable_order: list[str] = []
    seen_editable: set[str] = set()
    # Map (name, version) -> (entry, markers | None where None = unconditional)
    external_map: dict[tuple[str, str], tuple[dict[str, Any], set[str] | None]] = {}
    visited_states: set[tuple[str, str, str, str]] = set()
    clean_extras = tuple(dict.fromkeys(e.strip() for e in extras if e.strip()))

    def visit(
        pkg_name: str,
        *,
        version_hint: str = "",
        extra_hint: str = "",
        path_marker: str = "",
        required: bool = False,
    ) -> None:
        candidates = by_name.get(pkg_name, [])
        if version_hint:
            matched = [
                c for c in candidates if str(c.get("version") or "") == version_hint
            ]
            candidates = matched or candidates
        if not candidates:
            if required:
                where = f" for isolated {module}" if module else ""
                raise RuntimeError(
                    f"uv.lock names no {pkg_name} entry; cannot resolve closure{where}"
                )
            return

        for entry in candidates:
            ver = str(entry.get("version") or "").strip()
            state_key = (pkg_name, ver, extra_hint, path_marker)
            if state_key in visited_states:
                continue
            visited_states.add(state_key)

            source = entry.get("source")
            is_editable = isinstance(source, dict) and "editable" in source

            dep_edges: list[dict[str, Any]] = []
            for dep in entry.get("dependencies") or ():
                if isinstance(dep, dict) and isinstance(dep.get("name"), str):
                    dep_edges.append(dep)
            if extra_hint:
                opt = entry.get("optional-dependencies")
                if isinstance(opt, dict):
                    for dep in opt.get(extra_hint) or ():
                        if isinstance(dep, dict) and isinstance(dep.get("name"), str):
                            dep_edges.append(dep)

            for dep in dep_edges:
                edge_marker = str(dep.get("marker") or "").strip()
                combined = _combine_and(path_marker, edge_marker)
                dep_extras = dep.get("extra")
                if isinstance(dep_extras, list) and dep_extras:
                    for sub_extra in dep_extras:
                        visit(
                            dep["name"],
                            version_hint=str(dep.get("version") or "").strip(),
                            extra_hint=str(sub_extra).strip(),
                            path_marker=combined,
                        )
                else:
                    visit(
                        dep["name"],
                        version_hint=str(dep.get("version") or "").strip(),
                        path_marker=combined,
                    )

            if is_editable:
                assert isinstance(source, dict)
                rel_path = str(source.get("editable") or "").strip()
                if rel_path and rel_path not in seen_editable:
                    seen_editable.add(rel_path)
                    editable_order.append(rel_path)
                continue

            if not ver:
                raise RuntimeError(f"uv.lock entry for {pkg_name} carries no version")
            if (
                not isinstance(source, dict)
                or not str(source.get("registry") or "").strip()
            ):
                raise RuntimeError(
                    f"uv.lock entry for {pkg_name}=={ver} has non-registry source"
                    f" {source!r}; Tier 1 isolated jobs require hash-pinned registry"
                    " distributions"
                )
            key = (pkg_name, ver)
            prev = external_map.get(key)
            if prev is None:
                external_map[key] = (
                    entry,
                    None if not path_marker else {path_marker},
                )
            else:
                prev_entry, prev_markers = prev
                if prev_markers is None or not path_marker:
                    external_map[key] = (prev_entry, None)
                else:
                    prev_markers.add(path_marker)

    roots = tuple(dict.fromkeys((package, *extra_packages)))
    for root_pkg in roots:
        if root_pkg == package and clean_extras:
            visit(root_pkg, required=True)
            for ext in clean_extras:
                if (
                    ext == GITHUB_APP_EXTRA
                    and root_pkg not in (DRIVER_DIST, FORGE_DIST)
                    and FORGE_DIST in by_name
                    and not any(
                        isinstance(c.get("optional-dependencies"), dict)
                        and ext in c["optional-dependencies"]
                        for c in by_name.get(root_pkg, ())
                    )
                ):
                    visit(FORGE_DIST, extra_hint=ext, required=True)
                else:
                    visit(root_pkg, extra_hint=ext, required=True)
        else:
            visit(root_pkg, required=True)

    pinned: list[PinnedPackage] = []
    registries: list[str] = []
    for (pkg_name, ver), (entry, markers) in sorted(external_map.items()):
        hashes = _entry_hashes(entry, lock_dir=root)
        if not hashes:
            raise RuntimeError(
                f"uv.lock entry for {pkg_name}=={ver} carries no sha256 hashes;"
                " Tier 1 isolated jobs require hash-verified distributions"
            )
        source = entry["source"]
        registry = str(source["registry"]).strip()
        if registry not in registries:
            registries.append(registry)
        pinned.append(
            PinnedPackage(
                name=pkg_name,
                version=ver,
                hashes=hashes,
                registry=registry,
                marker=_combine_or(markers),
            )
        )

    return IsolatedClosure(
        pin_name=pin_file_name(package, extra_packages, clean_extras),
        editable_paths=tuple(editable_order),
        external=tuple(pinned),
        registries=tuple(registries),
    )


def render_pin_file(closure: IsolatedClosure, *, header: str = "") -> str:
    """Render ``.workshop-pins/<name>.txt`` with sorted SHA-256 hash entries."""
    lines: list[str] = []
    if header:
        lines.append(header.rstrip("\n"))
    for pkg in closure.external:
        spec = f"{pkg.name}=={pkg.version}"
        if pkg.marker:
            spec = f"{spec} ; {pkg.marker}"
        block = " \\\n".join([spec, *(f"    --hash={digest}" for digest in pkg.hashes)])
        lines.append(block)
    return "\n".join(lines) + "\n"


def _normalize_registry_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    if cleaned and "://" not in cleaned and Path(cleaned).is_absolute():
        return Path(cleaned).as_uri().rstrip("/")
    return cleaned


def _index_flags(registries: Sequence[str]) -> list[str]:
    """Build ``--default-index`` (and any ``--extra-index-url``) flags."""
    ordered = list(
        dict.fromkeys(_normalize_registry_url(r) for r in registries if r.strip())
    )
    if not ordered:
        return ["--default-index", _PYPI_SIMPLE]
    if len(ordered) == 1:
        return ["--default-index", ordered[0]]
    default = _PYPI_SIMPLE if _PYPI_SIMPLE in ordered else ordered[0]
    flags = ["--default-index", default]
    for extra in ordered:
        if extra != default:
            flags.extend(["--extra-index-url", extra])
    return flags


def locked_index_url(root: Path, package: str = DRIVER_DIST) -> str:
    """Primary registry URL for *package* in ``uv.lock``, else PyPI simple."""
    lock_path = root / "uv.lock"
    if not lock_path.is_file():
        return _PYPI_SIMPLE
    try:
        packages = _lock_packages(lock_path)
    except RuntimeError:
        return _PYPI_SIMPLE
    for entry in packages:
        if entry.get("name") == package:
            source = entry.get("source")
            if isinstance(source, dict):
                reg = str(source.get("registry") or "").strip()
                if reg:
                    return reg.rstrip("/")
    return _PYPI_SIMPLE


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
        if (
            not isinstance(source, dict)
            or not str(source.get("registry") or "").strip()
        ):
            raise RuntimeError(
                f"uv.lock entry for {pkg_name}=={version} has non-registry source"
                f" {source!r}"
            )
        registry = str(source["registry"]).strip()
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
    """Build the config-isolated ``uv run`` argv for Tier 1 *module*.

    Consumer repositories install ``<package>==<locked-version>`` from
    the locked index (never installing ``packages/*/``). Self-hosting
    repositories install only *package* (plus any *extra_packages*) and
    their transitive editable dependencies (all guarded in ``CODEOWNERS``).
    An explicit *workshop_version* overrides ``uv.lock`` (for
    ``release.yml --workshop`` recovery runs).
    """
    cmd = ["uv", "run", "--no-config", "--isolated", "--no-project"]
    pkg_extras, need_forge_app = _split_package_extras(package, extras)
    if workshop_version:
        safe_version = validate_workshop_version(workshop_version)
        cmd.extend(["--with", _with_extras(f"{package}=={safe_version}", pkg_extras)])
        if need_forge_app:
            cmd.extend(["--with", _with_extras(FORGE_DIST, (GITHUB_APP_EXTRA,))])
    else:
        packages = _lock_packages(root / "uv.lock")
        seen_with: set[str] = set()
        seen_registries: set[str] = set()
        all_pkgs = list(dict.fromkeys((package, *extra_packages)))
        if need_forge_app and FORGE_DIST not in all_pkgs:
            all_pkgs.append(FORGE_DIST)
        for pkg_name in all_pkgs:
            item_extras: tuple[str, ...] = ()
            if pkg_name == package:
                item_extras = pkg_extras
            elif need_forge_app and pkg_name == FORGE_DIST:
                item_extras = (GITHUB_APP_EXTRA,)
            _append_lock_package(
                cmd,
                packages,
                pkg_name,
                module=module,
                seen_with=seen_with,
                seen_registries=seen_registries,
                extras=item_extras,
            )
    cmd.extend(["--", _PYTHON_BIN, "-I", "-m", module, *args])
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
    """Build the static ``uv run --no-config --isolated --no-project`` argv.

    Reads ``uv.lock`` when present and refuses corrupt or incomplete lock
    entries without falling back. When *allow_unlocked* is True and
    ``uv.lock`` does not exist yet (for example in a newly seeded or
    scratch workspace before locking), uses editable workspace paths if
    *package* is a local member or an unpinned ``--with <package>``
    otherwise.
    """
    lock_path = root / "uv.lock"
    if lock_path.is_file() or not allow_unlocked:
        return isolated_command(
            root,
            module,
            args,
            package=package,
            extra_packages=extra_packages,
            extras=extras,
        )

    cmd = ["uv", "run", "--no-config", "--isolated", "--no-project"]
    seen_with: set[str] = set()
    pkg_extras_base, need_forge_app = _split_package_extras(package, extras)
    all_pkgs = list(dict.fromkeys((package, *extra_packages)))
    if need_forge_app and FORGE_DIST not in all_pkgs:
        all_pkgs.append(FORGE_DIST)
    for pkg_name in all_pkgs:
        editable = isolated_editable_paths(root, pkg_name)
        pkg_extras: Sequence[str] = ()
        if pkg_name == package:
            pkg_extras = pkg_extras_base
        elif need_forge_app and pkg_name == FORGE_DIST:
            pkg_extras = (GITHUB_APP_EXTRA,)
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
    cmd.extend(["--", _PYTHON_BIN, "-I", "-m", module, *args])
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
    """Render the static shell command for an isolated Tier 1 job.

    When ``uv.lock`` exists, creates a fresh ``uv venv --no-config``,
    installs locked external distributions via ``uv pip install --no-config
    --require-hashes --no-deps -r .workshop-pins/<closure>.txt``,
    installs any ``CODEOWNERS``-guarded self-hosting editable closure with
    ``--no-deps --no-index``, and launches ``python -I -m <module>``.
    When ``uv.lock`` does not exist yet (scratch workspace before locking),
    renders the unlocked ``uv run --no-config --isolated --no-project`` form.
    """
    lock_path = root / "uv.lock"
    if not lock_path.is_file():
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

    closure = resolve_isolated_closure(
        root,
        package=package,
        extra_packages=extra_packages,
        extras=extras,
        module=module,
    )
    parts: list[str] = [
        '_t1="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/livery-t1-$$"',
        'uv venv --no-config "$_t1"',
    ]
    if closure.external:
        idx_flags = shlex.join(_index_flags(closure.registries))
        pin_rel = f"{PINS_DIR}/{closure.pin_name}"
        parts.append(
            f"uv pip install --no-config {idx_flags}"
            f' --require-hashes --no-deps --python "$_t1" -r {shlex.quote(pin_rel)}'
        )
    if closure.editable_paths:
        ed_args = shlex.join([f"./{rel}" for rel in closure.editable_paths])
        parts.append(
            f'uv pip install --no-config --no-deps --no-index --python "$_t1" {ed_args}'
        )
    tail = shlex.join(["--", _PYTHON_BIN, "-I", "-m", module, *args])
    parts.append(f'uv run --no-config --no-project --python "$_t1" {tail}')
    return " && ".join(parts)


def isolated_override_shell_command(
    module: str,
    args: Sequence[str] = (),
    *,
    package: str = DRIVER_DIST,
    extra_packages: Sequence[str] = (),
    extras: Sequence[str] = (),
    version_var: str,
    default_index: str = _PYPI_SIMPLE,
) -> str:
    """Render the single-line version-override command for ``--workshop`` runs."""
    tail = shlex.join(["--", _PYTHON_BIN, "-I", "-m", module, *args])
    pkg_extras, need_forge_app = _split_package_extras(package, extras)
    spec = _with_extras(package, pkg_extras)
    extra_with = "".join(
        f" --with {shlex.quote(extra)}"
        for extra in dict.fromkeys(p.strip() for p in extra_packages if p.strip())
        if extra != package
    )
    forge_with = (
        f" --with {_with_extras(FORGE_DIST, (GITHUB_APP_EXTRA,))}"
        if need_forge_app
        else ""
    )
    # Single-quote-free POSIX case guard: safe inside GitLab single-quoted
    # script entries and blocks uv --with comma injection and shell payloads.
    guard = (
        f'case "${{{version_var}}}" in'
        ' ""|[!0-9]*|*[!0-9a-z.+-]*)'
        ' echo "refused invalid workshop version" >&2; exit 1 ;; esac'
    )
    idx = shlex.quote((default_index or _PYPI_SIMPLE).rstrip("/"))
    return (
        f"{guard} && uv run --no-config --isolated --no-project"
        f" --default-index {idx}"
        f' --with "{spec}==${{{version_var}}}"{extra_with}{forge_with} {tail}'
    )


def isolated_pin_files(
    root: Path,
    everything: Sequence[Trigger],
    *,
    header: str = "",
) -> dict[str, str]:
    """Render ``.workshop-pins/<closure>.txt`` for every isolated job."""
    if not (root / "uv.lock").is_file():
        return {}
    files: dict[str, str] = {}
    for trigger in everything:
        for job in trigger.jobs:
            if job.joins or not job.isolated:
                continue
            package = resolve_isolated_package(root, job.isolated, job.isolated_package)
            extras = isolated_job_extras(root, job)
            closure = resolve_isolated_closure(
                root,
                package=package,
                extra_packages=job.isolated_with,
                extras=extras,
                module=job.isolated,
            )
            if closure.external:
                files[f"{PINS_DIR}/{closure.pin_name}"] = render_pin_file(
                    closure, header=header
                )
    return files
