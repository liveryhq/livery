"""Sparse-checkout cone management and cone-scoped uv workspace projection.

Manages ``git sparse-checkout --cone --sparse-index`` cones around package
or subtree dependency closures, and projects a cone-scoped uv workspace
under ``.workshop/sparse/`` so ``fm sync`` installs only materialized
members into ``.venv`` while leaving root manifests and ``uv.lock``
untouched on disk.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import livery.footman as footman
from livery import git
from livery.footman import doc, fail, group
from livery.workshop._contract import CONTRACT
from livery.workshop._extensions import (
    BASE_DISTRIBUTION,
    distribution_of,
    installed_set,
    normal_name,
    workspace_root,
)
from livery.workshop._graph import dependencies_closure, dependents_closure
from livery.workshop._packages import (
    WORKSPACE_TESTS,
    Package,
    discover_packages,
    package_roots,
)
from livery.workshop._shipped_files import PROJECT_FILE
from livery.workshop._toml import TOMLDecodeError, open_toml, parse_toml_text

#: Directory inside the checkout holding sparse-cone metadata and uv projection.
SPARSE_DIR = ".workshop/sparse"

#: State metadata written alongside the projected workspace.
STATE_FILE = "state.json"

#: Lockfile name mirrored into the projected workspace.
LOCK_FILE = "uv.lock"

#: Relative prefix from ``.workshop/sparse/`` back to the workspace root.
_ROOT_PREFIX = "../../"

_BARE_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_REQ_SPLIT = re.compile(r"[<>=!~;\[@\s]")
_LOCK_PACKAGE_SPLIT = re.compile(r"(?=^\[\[package\]\]\r?\n)", re.M)
_LOCK_NAME_RE = re.compile(r'^name\s*=\s*"([^"]+)"', re.M)
_LOCK_EDITABLE_SOURCE_RE = re.compile(r"^source\s*=\s*\{\s*editable\s*=", re.M)
_LOCK_INLINE_DEP_RE = re.compile(r'\{\s*name\s*=\s*"([^"]+)"')
_LOCK_EDITABLE_FIELD_RE = re.compile(r'editable\s*=\s*"([^"]+)"')
_LOCK_MEMBERS_RE = re.compile(r"(?ms)^members\s*=\s*\[.*?\]")


sparse = group(
    "sparse",
    help="Focus a checkout on a package or subtree dependency cone",
)


def sparse_dir(root: Path) -> Path:
    """Directory holding sparse-checkout state and uv projection for *root*."""
    return root / ".workshop" / "sparse"


def state_path(root: Path) -> Path:
    """Path to the sparse-checkout state metadata file for *root*."""
    return sparse_dir(root) / STATE_FILE


def is_package_materialized(package: Package) -> bool:
    """Whether *package* is materialized on disk (contract or declared manifest)."""
    if (package.directory / CONTRACT).is_file():
        return True
    if not package.directory.is_dir():
        return False
    from livery.workshop._composition import extension_set
    from livery.workshop._extensions import (
        _installed_meta,  # pyright: ignore[reportPrivateUsage]
    )

    manifests: list[str] = []
    seen: set[str] = set()
    for ext in extension_set(package):
        meta = _installed_meta(ext)
        if meta is None:
            continue
        for name in getattr(meta, "manifests", ()):
            if name not in seen:
                seen.add(name)
                manifests.append(name)
    if not manifests:
        return False
    for name in manifests:
        if (package.directory / name).is_file():
            return True
    crates_dir = package.directory / "crates"
    if crates_dir.is_dir():
        try:
            with os.scandir(crates_dir) as entries:
                for entry in entries:
                    if not entry.is_dir():
                        continue
                    for name in manifests:
                        if os.path.isfile(os.path.join(entry.path, name)):
                            return True
        except OSError:
            return False
    return False


def materialized_packages(
    root: Path, packages: tuple[Package, ...] | None = None
) -> tuple[Package, ...]:
    """Discovered workspace packages currently materialized on disk."""
    all_pkgs = discover_packages(root) if packages is None else packages
    return tuple(p for p in all_pkgs if is_package_materialized(p))


def cleanup_uv_projection(root: Path) -> None:
    """Remove ``.workshop/sparse/`` when a checkout is no longer sparse."""
    directory = sparse_dir(root)
    if directory.exists():
        shutil.rmtree(directory, ignore_errors=True)


def _req_dist_name(spec: str) -> str:
    """Normalized PEP 503 distribution name extracted from a requirement spec."""
    head = _REQ_SPLIT.split(spec.strip(), maxsplit=1)[0]
    return normal_name(head) if head else ""


def _filter_requirements(
    items: Sequence[object], unmaterialized: set[str]
) -> list[object]:
    """Drop requirement strings naming distributions in *unmaterialized*."""
    kept: list[object] = []
    for item in items:
        if isinstance(item, str) and _req_dist_name(item) in unmaterialized:
            continue
        kept.append(item)
    return kept


def _prefix_relative_path(raw: str) -> str:
    """Prefix a root-relative path so it resolves from ``.workshop/sparse/``."""
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or (
        len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()
    ):
        return raw
    if norm.startswith(_ROOT_PREFIX):
        return norm
    return f"{_ROOT_PREFIX}{norm.removeprefix('./')}"


def _rewrite_source_entry(entry: object) -> object:
    """Prefix any relative ``path`` inside a ``[tool.uv.sources]`` entry."""
    if isinstance(entry, Mapping):
        updated = dict(entry)
        path_val = updated.get("path")
        if isinstance(path_val, str):
            updated["path"] = _prefix_relative_path(path_val)
        return updated
    if isinstance(entry, list):
        return [_rewrite_source_entry(item) for item in entry]
    return entry


def _toml_key(key: str) -> str:
    """Format *key* as a valid TOML key."""
    return key if _BARE_TOML_KEY.match(key) else json.dumps(key)


def _toml_value(value: object) -> str:
    """Format *value* as a valid inline TOML literal."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, Mapping):
        inner = ", ".join(
            f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items()
        )
        return "{ " + inner + " }" if inner else "{}"
    return json.dumps(str(value))


def _dump_toml(data: Mapping[str, Any]) -> str:
    """Serialize a parsed manifest mapping to valid TOML."""
    lines: list[str] = []

    def emit_table(
        prefix: tuple[str, ...],
        table: Mapping[str, Any],
        *,
        inline_values: bool = False,
    ) -> None:
        scalars: list[tuple[str, object]] = []
        subtables: list[tuple[str, Mapping[str, Any]]] = []
        for key, value in table.items():
            if not inline_values and isinstance(value, Mapping):
                subtables.append((key, value))
            else:
                scalars.append((key, value))
        if prefix and (scalars or not subtables):
            if lines:
                lines.append("")
            header = ".".join(_toml_key(part) for part in prefix)
            lines.append(f"[{header}]")
        for key, value in scalars:
            if (
                isinstance(value, list)
                and value
                and all(isinstance(v, str) for v in value)
            ):
                lines.append(f"{_toml_key(key)} = [")
                for item in value:
                    lines.append(f"    {json.dumps(item)},")
                lines.append("]")
            else:
                lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
        for key, sub in subtables:
            child_prefix = (*prefix, key)
            # Keep [tool.uv.sources] entries compact inline tables.
            emit_table(
                child_prefix,
                sub,
                inline_values=(child_prefix == ("tool", "uv", "sources")),
            )

    emit_table((), data)
    return "\n".join(lines) + "\n"


def _project_manifest(
    root_data: Mapping[str, Any],
    *,
    mat_paths: Sequence[str],
    unmat_names: set[str],
) -> dict[str, Any]:
    """Build the cone-scoped root manifest mapping from *root_data*."""
    projected: dict[str, Any] = {}
    for key, value in root_data.items():
        if key == "project" and isinstance(value, Mapping):
            proj = {
                k: v for k, v in value.items() if k not in ("readme", "license-files")
            }
            if isinstance(proj.get("dependencies"), list):
                proj["dependencies"] = _filter_requirements(
                    proj["dependencies"], unmat_names
                )
            if isinstance(proj.get("optional-dependencies"), Mapping):
                proj["optional-dependencies"] = {
                    extra: _filter_requirements(reqs, unmat_names)
                    if isinstance(reqs, list)
                    else reqs
                    for extra, reqs in proj["optional-dependencies"].items()
                }
            projected["project"] = proj
        elif key == "dependency-groups" and isinstance(value, Mapping):
            projected["dependency-groups"] = {
                grp: _filter_requirements(reqs, unmat_names)
                if isinstance(reqs, list)
                else reqs
                for grp, reqs in value.items()
            }
        elif key == "tool" and isinstance(value, Mapping):
            tool_out: dict[str, Any] = {}
            for tool_key, tool_val in value.items():
                if tool_key == "uv" and isinstance(tool_val, Mapping):
                    uv_out: dict[str, Any] = {}
                    for uv_key, uv_val in tool_val.items():
                        if uv_key == "workspace" and isinstance(uv_val, Mapping):
                            ws = dict(uv_val)
                            ws["members"] = [f"{_ROOT_PREFIX}{p}" for p in mat_paths]
                            if isinstance(ws.get("exclude"), list):
                                ws["exclude"] = [
                                    _prefix_relative_path(str(item))
                                    for item in ws["exclude"]
                                ]
                            uv_out["workspace"] = ws
                        elif uv_key == "sources" and isinstance(uv_val, Mapping):
                            uv_out["sources"] = {
                                src_name: _rewrite_source_entry(src_val)
                                for src_name, src_val in uv_val.items()
                                if normal_name(str(src_name)) not in unmat_names
                            }
                        else:
                            uv_out[uv_key] = uv_val
                    tool_out["uv"] = uv_out
                else:
                    tool_out[tool_key] = tool_val
            projected["tool"] = tool_out
        else:
            projected[key] = value
    return projected


def _project_lock(
    lock_text: str,
    *,
    mat_paths: set[str],
    unmat_names: set[str],
) -> str:
    """Filter *lock_text* to materialized members and their reachable dependencies."""
    blocks = _LOCK_PACKAGE_SPLIT.split(lock_text)
    header = blocks[0]

    kept_members: list[str] = []
    try:
        header_data = parse_toml_text(header)
    except TOMLDecodeError:
        header_data = {}
    manifest = header_data.get("manifest")
    if isinstance(manifest, Mapping) and isinstance(manifest.get("members"), list):
        kept_members = [
            str(member)
            for member in manifest["members"]
            if normal_name(str(member)) not in unmat_names
        ]
        if kept_members:
            replacement = (
                "members = [\n"
                + "".join(f"    {json.dumps(m)},\n" for m in kept_members)
                + "]"
            )
        else:
            replacement = "members = []"
        header = _LOCK_MEMBERS_RE.sub(replacement, header, count=1)

    def _rewrite_editable(match: re.Match[str]) -> str:
        rel = match.group(1)
        if rel in mat_paths:
            return f'editable = "{_ROOT_PREFIX}{rel}"'
        return match.group(0)

    parsed_blocks: list[tuple[str, set[str], str]] = []
    for block in blocks[1:]:
        m_name = _LOCK_NAME_RE.search(block)
        pkg_norm = normal_name(m_name.group(1)) if m_name else ""
        if pkg_norm in unmat_names and _LOCK_EDITABLE_SOURCE_RE.search(block):
            continue
        deps: set[str] = set()
        out_lines: list[str] = []
        for line in block.splitlines():
            m_dep = _LOCK_INLINE_DEP_RE.search(line)
            if m_dep:
                dep_norm = normal_name(m_dep.group(1))
                if dep_norm in unmat_names:
                    continue
                deps.add(dep_norm)
            if "editable" in line:
                line = _LOCK_EDITABLE_FIELD_RE.sub(_rewrite_editable, line)
            out_lines.append(line)
        parsed_blocks.append((pkg_norm, deps, "\n".join(out_lines).rstrip()))

    if kept_members:
        by_name: dict[str, list[set[str]]] = {}
        for pkg_norm, deps, _text in parsed_blocks:
            by_name.setdefault(pkg_norm, []).append(deps)
        reachable: set[str] = {normal_name(m) for m in kept_members}
        queue = list(reachable)
        while queue:
            current = queue.pop()
            for deps in by_name.get(current, ()):
                for dep in deps:
                    if dep not in reachable:
                        reachable.add(dep)
                        queue.append(dep)
        kept_blocks = [
            text for pkg_norm, _deps, text in parsed_blocks if pkg_norm in reachable
        ]
    else:
        kept_blocks = [text for _pkg_norm, _deps, text in parsed_blocks]

    sections = [header.rstrip(), *kept_blocks]
    return "\n\n".join(sections) + "\n"


def project_uv_workspace(root: Path) -> Path | None:
    """Write cone-scoped manifest and lockfile under ``.workshop/sparse/``.

    Returns the projection directory when *root* carries a root manifest,
    or ``None`` when there is no root manifest to project.
    """
    root_manifest = root / PROJECT_FILE
    if not root_manifest.is_file():
        return None
    root_data = open_toml(root_manifest).to_dict()
    all_pkgs = discover_packages(root)
    mat_pkgs = [p for p in all_pkgs if (p.directory / PROJECT_FILE).is_file()]
    mat_paths = [p.path for p in mat_pkgs]
    mat_path_set = set(mat_paths)
    unmat_names = {
        normal_name(p.name) for p in all_pkgs if p.path not in mat_path_set and p.name
    }

    target_dir = sparse_dir(root)
    target_dir.mkdir(parents=True, exist_ok=True)
    projected_manifest = _project_manifest(
        root_data, mat_paths=mat_paths, unmat_names=unmat_names
    )
    (target_dir / PROJECT_FILE).write_text(
        _dump_toml(projected_manifest), encoding="utf-8"
    )

    root_lock = root / LOCK_FILE
    target_lock = target_dir / LOCK_FILE
    if root_lock.is_file():
        projected_lock = _project_lock(
            root_lock.read_text("utf-8"),
            mat_paths=mat_path_set,
            unmat_names=unmat_names,
        )
        target_lock.write_text(projected_lock, encoding="utf-8")
    elif target_lock.is_file():
        target_lock.unlink()
    return target_dir


@dataclass(frozen=True)
class ConePlan:
    """Resolved sparse-checkout cone for a set of user-requested targets."""

    targets: tuple[str, ...]
    matched_paths: tuple[str, ...]
    closure_packages: tuple[Package, ...]
    cone_dirs: tuple[str, ...]
    total_packages: int


def _match_target(
    raw: str,
    all_packages: tuple[Package, ...],
    roots: tuple[str, ...],
) -> tuple[Package, ...]:
    """Resolve one target token to the package(s) it names."""
    norm = raw.strip().replace("\\", "/").strip("/")
    if not norm:
        fail("sparse target must not be empty")
    exact_path = [p for p in all_packages if p.path == norm]
    if exact_path:
        return tuple(exact_path)
    by_member = [
        p
        for p in all_packages
        if p.member == norm or any(p.path == f"{pkg_root}/{norm}" for pkg_root in roots)
    ]
    if by_member:
        return tuple(by_member)
    norm_dist = normal_name(norm)
    by_name = [
        p
        for p in all_packages
        if p.name and (p.name == norm or normal_name(p.name) == norm_dist)
    ]
    if by_name:
        return tuple(by_name)
    prefix = f"{norm}/"
    by_subtree = [p for p in all_packages if p.path.startswith(prefix)]
    if by_subtree:
        return tuple(by_subtree)
    fail(f"unknown sparse target {raw!r}: no package or subtree matches it")


def _extension_provider_paths(
    root: Path, all_packages: tuple[Package, ...]
) -> set[str]:
    """Workspace member paths that ship the base or a mounted workspace extension."""
    if not (root / CONTRACT).is_file():
        return set()
    needed_dists = {normal_name(BASE_DISTRIBUTION)} | {
        normal_name(distribution_of(ext)) for ext in installed_set(root)
    }
    return {
        pkg.path
        for pkg in all_packages
        if pkg.name and normal_name(pkg.name) in needed_dists
    }


def _has_root_tests(root: Path) -> bool:
    """Whether a root ``tests/`` directory exists on disk or in ``HEAD``."""
    if (root / WORKSPACE_TESTS).is_dir():
        return True
    if git.has_commits(root):
        return WORKSPACE_TESTS in git.object_ids(root, "HEAD", (WORKSPACE_TESTS,))
    return False


def resolve_cone_targets(
    root: Path,
    targets: Sequence[str],
    *,
    include_dependents: bool = False,
    include_root_tests: bool = False,
) -> ConePlan:
    """Resolve *targets* into their transitive dependency cone and git cone dirs."""
    if not targets:
        fail("sparse target required: name one or more packages or subtrees")
    all_packages = discover_packages(root)
    roots = package_roots(root)
    matched: set[str] = set()
    cleaned_targets: list[str] = []
    for raw in targets:
        hits = _match_target(raw, all_packages, roots)
        cleaned_targets.append(raw.strip().replace("\\", "/").strip("/"))
        matched.update(p.path for p in hits)

    closure_paths = {p.path for p in dependencies_closure(all_packages, matched)}
    if include_dependents:
        dep_seeds = {p.path for p in dependents_closure(all_packages, matched)}
        closure_paths |= {p.path for p in dependencies_closure(all_packages, dep_seeds)}

    providers = _extension_provider_paths(root, all_packages)
    if providers:
        closure_paths |= {p.path for p in dependencies_closure(all_packages, providers)}

    closure_pkgs = tuple(p for p in all_packages if p.path in closure_paths)
    cone_dirs = [p.path for p in closure_pkgs]
    if include_root_tests and _has_root_tests(root):
        cone_dirs.append(WORKSPACE_TESTS)
    if (root / CONTRACT).is_file():
        from livery.workshop._queries import WORKSPACE_LOCKS, QueryError, answer

        try:
            ext_locks = answer(root, WORKSPACE_LOCKS)
        except QueryError:
            ext_locks = ()
        for handler in ext_locks:
            for extra_dir in handler.cone_dirs:
                if extra_dir not in cone_dirs and (
                    (root / extra_dir).is_dir()
                    or (
                        git.has_commits(root)
                        and extra_dir in git.object_ids(root, "HEAD", (extra_dir,))
                    )
                ):
                    cone_dirs.append(extra_dir)
    cone_dirs.sort()
    return ConePlan(
        targets=tuple(dict.fromkeys(cleaned_targets)),
        matched_paths=tuple(sorted(matched)),
        closure_packages=closure_pkgs,
        cone_dirs=tuple(cone_dirs),
        total_packages=len(all_packages),
    )


def _dirty_paths_outside_cone(root: Path, cone_dirs: Sequence[str]) -> list[str]:
    """Uncommitted or untracked non-ignored paths that lie outside *cone_dirs*."""
    dirty = git.dirty_paths(root)
    if not dirty:
        return []
    prefixes = tuple(f"{d}/" for d in cone_dirs)
    cone_set = set(cone_dirs)
    outside: list[str] = []
    for raw in dirty:
        parts = raw.split(" -> ") if " -> " in raw else [raw]
        for part in parts:
            path = part.strip().strip('"').rstrip("/")
            if not path or "/" not in path:
                # Root-level files remain materialized in cone mode.
                continue
            if path in cone_set or path.startswith(prefixes):
                continue
            outside.append(path)
    return sorted(set(outside))


def _read_state(root: Path) -> dict[str, Any]:
    """Read ``.workshop/sparse/state.json``; empty dict when absent or unreadable."""
    path = state_path(root)
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _write_state(
    root: Path,
    *,
    targets: Sequence[str],
    dependents: bool,
    root_tests: bool,
    cone: Sequence[str],
) -> None:
    """Persist requested targets and computed cone metadata."""
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "targets": list(targets),
        "dependents": dependents,
        "root_tests": root_tests,
        "cone": list(cone),
    }
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _sync_after_cone_change(root: Path, *, offline: bool) -> None:
    """Reconcile the workspace environment after changing the sparse cone."""
    from livery.workshop._reconcile import record_receipt
    from livery.workshop._sync import sync_checkout
    from livery.workshop._uv import run_uv

    if git.is_sparse_checkout(root) and (root / CONTRACT).is_file():
        from livery.workshop._queries import WORKSPACE_LOCKS, QueryError, answer

        try:
            ext_locks = answer(root, WORKSPACE_LOCKS)
        except QueryError:
            ext_locks = ()
        mat = materialized_packages(root)
        for handler in ext_locks:
            if handler.project_sparse is not None:
                handler.project_sparse(root, mat)

    if (root / LOCK_FILE).is_file():
        sync_checkout(root, frozen=True, offline=offline)
    elif (root / PROJECT_FILE).is_file():
        flags = ("--offline",) if offline else ()
        run_uv("sync", *flags, root=root)
        record_receipt(root)


def _format_cone_summary(paths: Sequence[str]) -> str:
    """Concise summary of materialized package paths."""
    if len(paths) <= 5:
        return ", ".join(paths)
    head = ", ".join(paths[:5])
    return f"{head}, and {len(paths) - 5} more"


def _tree_bytes(directory: Path) -> int:
    """Approximate on-disk byte size of *directory*."""
    total = 0
    if not directory.is_dir():
        return 0
    stack = [str(directory)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    else:
                        try:
                            total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            continue
        except OSError:
            continue
    return total


def _format_bytes(size: int) -> str:
    """Human-readable byte footprint."""
    units = ("B", "KiB", "MiB", "GiB")
    value = float(size)
    for unit in units[:-1]:
        if value < 1024.0:
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} {units[-1]}"


def _require_workspace_git() -> Path:
    """Resolve the workspace root and verify it is a git checkout with commits."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    if not git.has_commits(root):
        fail("sparse checkout requires a git repository with at least one commit")
    return root


@sparse.task(name="enter")
def enter(
    *targets: Annotated[
        str, doc("packages, member names, or subtree prefixes to materialize")
    ],
    dependents: Annotated[
        bool, doc("also materialize packages that depend on the targets")
    ] = False,
    root_tests: Annotated[
        bool, doc("also materialize the workspace's root tests/ directory")
    ] = False,
    offline: Annotated[
        bool, doc("sync the projected environment without touching the network")
    ] = False,
) -> None:
    """Enter a sparse-checkout cone over *targets* and their dependency closure."""
    root = _require_workspace_git()
    plan = resolve_cone_targets(
        root,
        targets,
        include_dependents=dependents,
        include_root_tests=root_tests,
    )
    outside = _dirty_paths_outside_cone(root, plan.cone_dirs)
    if outside:
        shown = ", ".join(outside[:5]) + (
            f" and {len(outside) - 5} more" if len(outside) > 5 else ""
        )
        fail(
            "cannot shrink sparse cone: uncommitted changes outside target cone"
            f" ({shown}); commit, stash, or include those packages"
        )
    git.run(root, "sparse-checkout", "set", "--cone", "--sparse-index", *plan.cone_dirs)
    _write_state(
        root,
        targets=plan.targets,
        dependents=dependents,
        root_tests=root_tests,
        cone=plan.cone_dirs,
    )
    _sync_after_cone_change(root, offline=offline)
    mat_paths = [p.path for p in plan.closure_packages]
    print(
        f"  sparse cone active: {len(mat_paths)}/{plan.total_packages}"
        f" packages materialized ({_format_cone_summary(mat_paths)})"
    )


@sparse.task(name="add")
def add(
    *targets: Annotated[str, doc("additional packages or subtrees to add to the cone")],
    dependents: Annotated[
        bool, doc("also materialize packages that depend on the added targets")
    ] = False,
    offline: Annotated[
        bool, doc("sync the projected environment without touching the network")
    ] = False,
) -> None:
    """Expand the active sparse cone to include *targets* and their dependencies."""
    root = _require_workspace_git()
    if not git.is_sparse_checkout(root):
        fail(
            "sparse cone is not active;"
            f" run `{footman.prog()} sparse.enter <targets>` to enter one"
        )
    if not targets:
        fail("sparse target required: name one or more packages or subtrees")
    state = _read_state(root)
    prev_targets = [str(t) for t in state.get("targets") or ()]
    prev_dependents = bool(state.get("dependents", False))
    prev_root_tests = bool(state.get("root_tests", False))
    existing_mat = [p.path for p in materialized_packages(root)]

    # Resolve the new targets alone first so unknown targets refuse clearly.
    new_plan = resolve_cone_targets(
        root,
        targets,
        include_dependents=dependents,
        include_root_tests=prev_root_tests,
    )
    combined_targets = tuple(dict.fromkeys([*prev_targets, *new_plan.targets]))
    combined_seeds = tuple(
        dict.fromkeys([*existing_mat, *(p.path for p in new_plan.closure_packages)])
    )
    merged_plan = resolve_cone_targets(
        root,
        combined_seeds,
        include_dependents=False,
        include_root_tests=prev_root_tests,
    )
    git.run(
        root,
        "sparse-checkout",
        "set",
        "--cone",
        "--sparse-index",
        *merged_plan.cone_dirs,
    )
    _write_state(
        root,
        targets=combined_targets,
        dependents=prev_dependents or dependents,
        root_tests=prev_root_tests,
        cone=merged_plan.cone_dirs,
    )
    _sync_after_cone_change(root, offline=offline)
    mat_paths = [p.path for p in merged_plan.closure_packages]
    print(
        f"  sparse cone active: {len(mat_paths)}/{merged_plan.total_packages}"
        f" packages materialized ({_format_cone_summary(mat_paths)})"
    )


@sparse.task(name="status", effect="query")
def status() -> None:
    """Show the active sparse cone, materialized packages, and disk footprint."""
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    all_pkgs = discover_packages(root)
    total = len(all_pkgs)
    if not git.is_sparse_checkout(root):
        print(
            f"  sparse cone: inactive (full checkout, {total}/{total}"
            " packages materialized)"
        )
        return
    mat_pkgs = materialized_packages(root, all_pkgs)
    state = _read_state(root)
    requested = [str(t) for t in state.get("targets") or ()]
    footprint = sum(_tree_bytes(pkg.directory) for pkg in mat_pkgs)
    print(
        f"  sparse cone: active ({len(mat_pkgs)}/{total} packages materialized,"
        f" {_format_bytes(footprint)})"
    )
    shown_targets = (
        ", ".join(requested) if requested else "(custom git sparse-checkout)"
    )
    print(f"  targets: {shown_targets}")
    for pkg in mat_pkgs:
        print(f"    {pkg.path}")


@sparse.task(name="reset")
def reset(
    offline: Annotated[
        bool, doc("sync the full environment without touching the network")
    ] = False,
) -> None:
    """Disable sparse checkout, restore every package on disk, and sync."""
    root = _require_workspace_git()
    if git.is_sparse_checkout(root):
        git.run(root, "sparse-checkout", "disable")
    cleanup_uv_projection(root)
    _sync_after_cone_change(root, offline=offline)
    total = len(discover_packages(root))
    print(f"  sparse cone disabled: all {total} packages materialized")
