"""The proved record: per-unit step verdicts written beside today's records.

A **unit** is one thing that gives a verdict: a step over one package
(``lint.ruff@packages/workshop``), or a workspace step over the root
(``drift.check@.``). Each CI check leg writes its unit rows under the
keyed family ``proved/<base>/<leg>`` in the state store ([livery.git][]),
one file per unit holding the newest `KEEP_READ_SETS` distinct
fingerprints seen for that unit on that platform.

A row records the unit, the platform (OS, runner image version, Python
version), the verdict (``green``, ``red``, ``skipped`` or
``unfinished``), how many times each verdict was seen under the same
fingerprint (so two verdicts under one fingerprint mark the unit flaky),
the run metadata, and the fingerprint of what the step read (its matched
files, pinned tool versions, and declared options).

Concurrent writers targeting the same ref (such as shards of one
platform leg) combine through compare-and-swap with `merge_unit_files`,
so both writers land and per-fingerprint verdict counts accumulate
instead of clobbering one another.
"""

from __future__ import annotations

import configparser
import contextlib
import hashlib
import json
import os
import platform as _platform
import re
import sys
import threading
import tomllib
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar

from livery import git
from livery.workshop._footprint import (
    Footprint as Footprint,
)
from livery.workshop._footprint import (
    ItemReadSet as ItemReadSet,
)
from livery.workshop._footprint import (
    PieceDigester,
    decode_footprint_blob,
    digest_piece,
    workspace_piece_digesters,
)
from livery.workshop._footprint import (
    _gitignore_dir_names as _gitignore_dir_names,  # pyright: ignore[reportPrivateUsage]
)
from livery.workshop._footprint import (
    _is_ignored_dir_entry as _is_ignored_dir_entry,  # pyright: ignore[reportPrivateUsage]
)
from livery.workshop._footprint import (
    dir_listing_digest as dir_listing_digest,
)
from livery.workshop._footprint import (
    file_digest as _file_digest,
)
from livery.workshop._footprint import (
    footprint_matches_cached as _footprint_matches_cached,
)
from livery.workshop._footprint import (
    normalize_relpath as _normalize_relpath,
)
from livery.workshop._footprint import (
    tracked_repo_paths as tracked_repo_paths,
)
from livery.workshop._fragment_engine import RENDERED_MANIFEST
from livery.workshop._packages import RUNTIME_LANGUAGE
from livery.workshop._shipped_files import PROJECT_FILE

if TYPE_CHECKING:
    from livery.workshop._ci_context import RunContext
    from livery.workshop._graph import LockClosures, Node
    from livery.workshop._influence import InputEntry
    from livery.workshop._packages import Package
    from livery.workshop._phases import PhaseContext
    from livery.workshop._queries import ProvedPartsValidRows
    from livery.workshop._steps import StepRecord

#: Row schema version for the proved family and local desk series.
SCHEMA = 1

#: How many newest distinct read-sets (fingerprints) each unit keeps per
#: platform on a ref. Bounds the record by unit count while letting a
#: revert within the last few revisions still hit its proved row.
KEEP_READ_SETS = 3

#: Base key for main's proved rows.
MAIN = "main"

#: Verdicts a unit row may carry.
GREEN = "green"
RED = "red"
SKIPPED = "skipped"
UNFINISHED = "unfinished"
VERDICTS: tuple[str, ...] = (GREEN, RED, SKIPPED, UNFINISHED)


@dataclass(frozen=True, init=False)
class Platform:
    """The execution platform recorded on every proved row.

    Attributes:
        os: Runner or host OS label (e.g. ``ubuntu-latest`` or ``darwin``).
        image: Runner image identifier and version when reported by CI, or
            the host OS release outside CI.
        runtimes: Sorted ``(runtime_name, version)`` tokens identifying the
            execution runtimes used on this platform.
    """

    os: str
    image: str
    runtimes: tuple[tuple[str, str], ...]

    def __init__(
        self,
        os: str,
        image: str = "",
        python: str = "",
        *,
        runtimes: Iterable[tuple[str, str]] = (),
    ) -> None:
        merged: dict[str, str] = {}
        for name, version in runtimes:
            clean_name = name.strip()
            clean_ver = version.strip()
            if clean_name and clean_ver:
                merged[clean_name] = clean_ver
        clean_py = python.strip()
        if clean_py and RUNTIME_LANGUAGE not in merged:
            merged[RUNTIME_LANGUAGE] = clean_py
        object.__setattr__(self, "os", os)
        object.__setattr__(self, "image", image)
        object.__setattr__(self, "runtimes", tuple(sorted(merged.items())))

    def runtime_version(self, name: str) -> str:
        """Exact version recorded for runtime *name*, or empty string."""
        for rt_name, rt_ver in self.runtimes:
            if rt_name == name:
                return rt_ver
        return ""

    def runtime_minor(self, name: str) -> str:
        """Major.minor version for runtime *name*, or empty string."""
        ver = self.runtime_version(name)
        parts = ver.strip().split(".")
        return ".".join(parts[:2]) if len(parts) >= 2 else ver.strip()

    @property
    def python(self) -> str:
        """Exact runtime-language interpreter version (compatibility accessor)."""
        return self.runtime_version(RUNTIME_LANGUAGE)

    @property
    def os_family(self) -> str:
        """Normalized OS family (``linux``, ``macos``, ``windows``, or raw lower)."""
        low = self.os.strip().lower()
        tokens = [t for t in re.split(r"[-_/. ]+", low) if t]
        if any(t.startswith(("linux", "ubuntu")) for t in tokens):
            return "linux"
        if any(t.startswith(("darwin", "macos")) for t in tokens):
            return "macos"
        if any(t.startswith(("win", "msys", "cygwin")) for t in tokens):
            return "windows"
        return low

    @property
    def python_minor(self) -> str:
        """Major.minor interpreter version (e.g. ``3.14`` from ``3.14.6``)."""
        return self.runtime_minor(RUNTIME_LANGUAGE)

    def matches(
        self,
        other: Platform,
        *,
        exact_image: bool,
        ignore_os: bool = False,
    ) -> bool:
        """Whether *self* proves work for *other*.

        CI requires an exact OS family, runner image, and exact runtime
        versions; a desk reading CI's mirrored rows matches OS family and
        major.minor versions across the same runtime set. When *ignore_os* is
        true (for ``platform-independent`` steps), OS family differences are
        ignored.
        """
        if not ignore_os and self.os_family != other.os_family:
            return False
        if exact_image:
            return self.image == other.image and self.runtimes == other.runtimes
        self_names = {name for name, _ in self.runtimes}
        other_names = {name for name, _ in other.runtimes}
        if self_names != other_names:
            return False
        return all(
            self.runtime_minor(name) == other.runtime_minor(name) for name in self_names
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary (v1 shape for single runtime)."""
        out: dict[str, Any] = {
            "image": self.image,
            "os": self.os,
            "python": self.python,
        }
        if any(name != RUNTIME_LANGUAGE for name, _ in self.runtimes):
            out["runtimes"] = dict(self.runtimes)
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Platform:
        """Deserialize from a row's ``platform`` mapping."""
        raw_runtimes = data.get("runtimes")
        parsed: list[tuple[str, str]] = []
        if isinstance(raw_runtimes, Mapping):
            parsed.extend((str(k), str(v)) for k, v in raw_runtimes.items())
        elif isinstance(raw_runtimes, list):
            for entry in raw_runtimes:
                if isinstance(entry, (list, tuple)) and len(entry) == 2:
                    parsed.append((str(entry[0]), str(entry[1])))
        return cls(
            os=str(data.get("os", "")),
            image=str(data.get("image", "")),
            python=str(data.get("python", "")),
            runtimes=parsed,
        )


def current_platform(
    leg: str = "", environ: Mapping[str, str] | None = None
) -> Platform:
    """The platform of the current process, including runner image when reported."""
    env = os.environ if environ is None else environ
    os_name = env.get("RUNNER_OS", "").strip()
    if not os_name and leg:
        from livery.workshop._runners import runner_of_leg

        os_name = runner_of_leg(leg)
        if not os_name:
            parts = leg.removeprefix("test-").removeprefix("suite-").split("-")
            if len(parts) >= 2:
                os_name = "-".join(parts[:2])
    if not os_name:
        os_name = sys.platform
    image_os = env.get("ImageOS", "").strip()
    image_ver = env.get("ImageVersion", "").strip()
    if image_os and image_ver:
        image = f"{image_os}:{image_ver}"
    elif image_ver:
        image = image_ver
    else:
        image = _platform.release()
    py = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    return Platform(os=os_name, image=image, python=py)


#: Blob directory holding deduplicated per-item read-sets on a proved ref.
READS_PREFIX = "reads/"

#: Valid values for root ``[tests] unrecorded-fallback``.
UNRECORDED_FALLBACK_MODES: tuple[str, ...] = ("closure", "tree", "never")

#: Workspace-root lock and contract files pinned into unrecorded fallback digests.
_FALLBACK_ROOT_PINS: tuple[str, ...] = (
    PROJECT_FILE,
    "uv.lock",
    "toolroom.lock",
    "workshop.toml",
)

#: Top-level root config suffixes pinned into unrecorded closure fallbacks.
_FALLBACK_ROOT_CONFIG_SUFFIXES: tuple[str, ...] = (
    ".toml",
    ".lock",
    ".cfg",
    ".ini",
)

#: Top-level directories excluded from transitive dependency packages in closure mode.
_FALLBACK_DEP_IGNORED: frozenset[str] = frozenset({"tests", "docs", "notes"})

#: Top-level bookkeeping manifests excluded from unrecorded closure fallbacks
#: (they mirror raw hashes of rendered root files already hashed closure-scoped).
_FALLBACK_ROOT_IGNORED: frozenset[str] = frozenset(
    {RENDERED_MANIFEST, ".taplo.toml", ".workshop-governance.toml"}
)


def read_set_blob_name(digest: str) -> str:
    """Content-addressed blob path on a proved ref for read-set *digest*."""
    return f"{READS_PREFIX}{digest}.json"


def unrecorded_fallback_mode(root: Path) -> str:
    """Read ``[tests] unrecorded-fallback`` from root ``workshop.toml``."""
    import tomllib

    contract = root / "workshop.toml"
    if not contract.is_file():
        return "closure"
    try:
        data = tomllib.loads(contract.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return "closure"
    tests = data.get("tests")
    if not isinstance(tests, Mapping):
        return "closure"
    raw = tests.get("unrecorded-fallback")
    if isinstance(raw, str) and raw in UNRECORDED_FALLBACK_MODES:
        return raw
    return "closure"


def _workspace_nonignored_files(root: Path) -> tuple[str, ...]:
    """Sorted repo-relative regular files in *root*, respecting ``.gitignore``.

    Tracked files are never dropped by ephemeral directory-name filters (so
    tracked paths such as ``scikit/build/core/**`` and dotfiles remain in
    fallback fingerprints); ephemeral filters apply to untracked files alone.
    """
    if (root / ".git").exists():
        tracked_res = git.call(root, "ls-files", "-z", "--cached")
        untracked_res = git.call(
            root, "ls-files", "-z", "--others", "--exclude-standard"
        )
        if tracked_res.code == 0 and untracked_res.code == 0:
            found: list[str] = []
            for raw in tracked_res.stdout.split("\0"):
                if not raw:
                    continue
                rel = _normalize_relpath(raw)
                if not rel:
                    continue
                base = rel.rsplit("/", 1)[-1]
                if base == ".coverage" or base.startswith(".coverage."):
                    continue
                if (root / rel).is_file():
                    found.append(rel)
            for raw in untracked_res.stdout.split("\0"):
                if not raw:
                    continue
                rel = _normalize_relpath(raw)
                if not rel or any(
                    _is_ignored_dir_entry(part) for part in rel.split("/")
                ):
                    continue
                if (root / rel).is_file():
                    found.append(rel)
            return tuple(sorted(set(found)))

    extra_ignored = _gitignore_dir_names(root)
    files: list[str] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not _is_ignored_dir_entry(d) and d not in extra_ignored
        )
        cur_path = Path(current)
        for name in sorted(filenames):
            if _is_ignored_dir_entry(name):
                continue
            target = cur_path / name
            if target.is_file():
                files.append(target.relative_to(root).as_posix())
    return tuple(sorted(files))


def _owning_package(item: str, packages: Sequence[Package]) -> Package | None:
    """The workspace package owning *item* by longest path prefix, or None."""
    norm = _normalize_relpath(item)
    best: Package | None = None
    for pkg in packages:
        if norm.startswith(pkg.path + "/") and (
            best is None or len(pkg.path) > len(best.path)
        ):
            best = pkg
    return best


def _transitive_depends(
    packages: Sequence[Package], package: Package
) -> tuple[Package, ...]:
    """Direct test/extra plus strict transitive source/build/tool dependencies."""
    by_path = {pkg.path: pkg for pkg in packages}
    seen: dict[str, Package] = {}
    pending = [by_path[edge.path] for edge in package.depends if edge.path in by_path]
    while pending:
        current = pending.pop()
        if current.path == package.path or current.path in seen:
            continue
        seen[current.path] = current
        pending.extend(
            by_path[edge.path]
            for edge in current.depends
            if edge.kind in ("runtime", "build", "tool") and edge.path in by_path
        )
    return tuple(seen[path] for path in sorted(seen))


def unrecorded_fallback_fingerprint(
    root: Path,
    item: str,
    *,
    mode: str = "closure",
    packages: Sequence[Package] | None = None,
    installed_dists: Mapping[str, str] | None = None,
    file_cache: dict[str, str] | None = None,
    workspace_files: Sequence[str] | None = None,
    fallback_cache: dict[str, str] | None = None,
) -> str:
    """Compute the coarse fallback SHA-256 digest for an unrecorded test *item*.

    Under ``"closure"``, an item belonging to package ``P`` hashes ``P``'s
    full directory tree, each transitive ``[[depends]]`` package's directory
    tree excluding ``tests/`` and ``docs/``, workspace root lock/config files,
    and installed distributions. Items outside any package (such as root
    ``tests/``) or under ``"tree"`` hash the full non-ignored workspace tree
    plus root pins and installed distributions. Under ``"never"``, returns
    ``""`` so unrecorded items always re-run.
    """
    if mode == "never":
        return ""
    if mode not in UNRECORDED_FALLBACK_MODES:
        return ""
    from livery.workshop._packages import WORKSPACE_TESTS

    pkgs: tuple[Package, ...]
    if packages is not None:
        pkgs = tuple(p for p in packages if p.path != WORKSPACE_TESTS)
    else:
        from livery.workshop._packages import (
            discover_packages,
            is_sparse_checkout,
            package_roots,
        )

        if any(
            (root / pkg_root).is_dir() for pkg_root in package_roots(root)
        ) or is_sparse_checkout(root):
            try:
                pkgs = tuple(
                    p for p in discover_packages(root) if p.path != WORKSPACE_TESTS
                )
            except (ValueError, OSError):
                pkgs = ()
        else:
            pkgs = ()
    owner = _owning_package(item, pkgs) if mode == "closure" else None
    effective_mode = "closure" if (mode == "closure" and owner is not None) else "tree"
    cache_key = f"{effective_mode}:{owner.path if owner is not None else '.'}"
    if fallback_cache is not None and cache_key in fallback_cache:
        return fallback_cache[cache_key]

    all_files = (
        _workspace_nonignored_files(root)
        if workspace_files is None
        else tuple(workspace_files)
    )
    f_cache = {} if file_cache is None else file_cache
    versions = (
        _installed_distributions() if installed_dists is None else installed_dists
    )

    selected_paths: set[str] = set(_FALLBACK_ROOT_PINS)
    if effective_mode == "closure" and owner is not None:
        from livery.workshop._composition import extension_set
        from livery.workshop._graph import root_fragment_owners
        from livery.workshop._steps import steps_by_name

        own_prefix = owner.path + "/"
        dep_prefixes = tuple(dep.path + "/" for dep in _transitive_depends(pkgs, owner))
        frag_owners = root_fragment_owners(root, pkgs)
        test_step_exts = {
            rec.extension
            for rec in steps_by_name().values()
            if rec.phase == "test" and rec.extension
        }
        relevant_root_exts = frozenset(
            {"coverage", *extension_set(owner), *test_step_exts}
        )
        for rel in all_files:
            if (
                "/" not in rel
                and rel not in _FALLBACK_ROOT_IGNORED
                and (
                    rel.endswith(_FALLBACK_ROOT_CONFIG_SUFFIXES) or rel.startswith(".")
                )
            ):
                owners = frag_owners.get(rel)
                if owners and not (owners & relevant_root_exts):
                    continue
                selected_paths.add(rel)
                continue
            if rel.startswith(own_prefix):
                selected_paths.add(rel)
                continue
            for dp in dep_prefixes:
                if rel.startswith(dp):
                    rest = rel[len(dp) :]
                    top = rest.split("/", 1)[0]
                    if top not in _FALLBACK_DEP_IGNORED and not (
                        "/" not in rest and _is_ignored_dep_config(rest)
                    ):
                        selected_paths.add(rel)
                    break
    else:
        selected_paths.update(all_files)

    parts: list[str] = [f"mode={effective_mode}"]
    if effective_mode == "closure" and owner is not None:
        own_prefix = owner.path + "/"
        deps = _transitive_depends(pkgs, owner)
        dep_prefixes = tuple(dep.path + "/" for dep in deps)
        digesters = workspace_piece_digesters(root)
        closure_pkgs = (owner, *deps)
        closure_paths = frozenset(p.path for p in closure_pkgs)
        closure_names = frozenset(
            _norm_dist_name(p.name) for p in closure_pkgs if p.name
        )
        all_member_names = frozenset(_norm_dist_name(p.name) for p in pkgs if p.name)
        all_package_paths = frozenset(p.path for p in pkgs)
        for rel in sorted(selected_paths):
            if rel == "uv.lock":
                digest = _unrecorded_lock_digest(root, closure_paths)
            elif rel == PROJECT_FILE:
                digest = _unrecorded_pyproject_digest(
                    root,
                    closure_paths=closure_paths,
                    closure_names=closure_names,
                    all_member_names=all_member_names,
                )
            elif rel.endswith(".ini"):
                digest = _unrecorded_ini_digest(
                    root,
                    rel,
                    closure_paths=closure_paths,
                    all_package_paths=all_package_paths,
                )
            elif not rel.startswith(own_prefix) and rel.startswith(dep_prefixes):
                iface_key = f"iface:{rel}"
                cached = f_cache.get(iface_key)
                if cached is None:
                    cached = digest_piece(root, rel, "interface", digesters=digesters)
                    f_cache[iface_key] = cached
                digest = cached
            else:
                cached = f_cache.get(rel)
                if cached is None:
                    cached = _file_digest(root, rel)
                    f_cache[rel] = cached
                digest = cached
            parts.append(f"file:{rel}={digest}")
    else:
        for rel in sorted(selected_paths):
            cached = f_cache.get(rel)
            if cached is None:
                cached = _file_digest(root, rel)
                f_cache[rel] = cached
            parts.append(f"file:{rel}={cached}")
    for dist, ver in sorted(versions.items()):
        parts.append(f"dist:{dist}={ver}")
    result = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    if fallback_cache is not None:
        fallback_cache[cache_key] = result
    return result


_UV_LOCK_PARSED_CACHE: dict[tuple[Path, int, int], dict[str, Any]] = {}


def _version_tuple(raw: str) -> tuple[int, ...] | None:
    """Parse a dotted numeric version string into a tuple of ints, or None."""
    parts = raw.strip().split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return tuple(nums)


def _eval_pep508_marker(marker: str, env: Mapping[str, str]) -> bool:
    """Evaluate a PEP 508 environment *marker* string against *env*."""
    import ast as _ast

    if not marker.strip():
        return True
    try:
        parsed = _ast.parse(marker, mode="eval")
    except SyntaxError:
        return True

    def _val(expr: _ast.AST) -> str:
        if isinstance(expr, _ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, _ast.Name):
            return env.get(expr.id, "")
        raise ValueError("unsupported marker operand")

    def _cmp_one(op: _ast.cmpop, lhs: str, rhs: str, *, ver_cmp: bool) -> bool:
        if isinstance(op, _ast.In):
            return lhs in rhs
        if isinstance(op, _ast.NotIn):
            return lhs not in rhs
        if ver_cmp:
            lv = _version_tuple(lhs)
            rv = _version_tuple(rhs)
            if lv is not None and rv is not None:
                if isinstance(op, _ast.Eq):
                    return lv == rv
                if isinstance(op, _ast.NotEq):
                    return lv != rv
                if isinstance(op, _ast.Lt):
                    return lv < rv
                if isinstance(op, _ast.LtE):
                    return lv <= rv
                if isinstance(op, _ast.Gt):
                    return lv > rv
                if isinstance(op, _ast.GtE):
                    return lv >= rv
        if isinstance(op, _ast.Eq):
            return lhs == rhs
        if isinstance(op, _ast.NotEq):
            return lhs != rhs
        if isinstance(op, _ast.Lt):
            return lhs < rhs
        if isinstance(op, _ast.LtE):
            return lhs <= rhs
        if isinstance(op, _ast.Gt):
            return lhs > rhs
        if isinstance(op, _ast.GtE):
            return lhs >= rhs
        raise ValueError("unsupported marker operator")

    def _eval(expr: _ast.AST) -> bool:
        if isinstance(expr, _ast.Expression):
            return _eval(expr.body)
        if isinstance(expr, _ast.BoolOp):
            if isinstance(expr.op, _ast.And):
                return all(_eval(v) for v in expr.values)
            if isinstance(expr.op, _ast.Or):
                return any(_eval(v) for v in expr.values)
            raise ValueError("unsupported bool op")
        if isinstance(expr, _ast.UnaryOp) and isinstance(expr.op, _ast.Not):
            return not _eval(expr.operand)
        if isinstance(expr, _ast.Compare):
            cur_expr = expr.left
            cur = _val(cur_expr)
            for op, right_expr in zip(expr.ops, expr.comparators, strict=True):
                rhs = _val(right_expr)
                ver_cmp = (
                    isinstance(cur_expr, _ast.Name) and "version" in cur_expr.id
                ) or (isinstance(right_expr, _ast.Name) and "version" in right_expr.id)
                if not _cmp_one(op, cur, rhs, ver_cmp=ver_cmp):
                    return False
                cur_expr = right_expr
                cur = rhs
            return True
        raise ValueError("unsupported marker item")

    try:
        return _eval(parsed)
    except ValueError:
        return True


def _marker_env_for_platform(platform: Platform) -> dict[str, str]:
    """Build a PEP 508 environment dict for target *platform*."""
    fam = platform.os_family
    raw_os = platform.os.lower()
    is_arm = "arm" in raw_os or "aarch64" in raw_os or fam == "macos"
    if fam == "windows":
        sys_plat = "win32"
        os_name = "nt"
        plat_sys = "Windows"
        machine = "ARM64" if "arm" in raw_os else "AMD64"
    elif fam == "macos":
        sys_plat = "darwin"
        os_name = "posix"
        plat_sys = "Darwin"
        machine = "arm64" if is_arm else "x86_64"
    else:
        sys_plat = "linux"
        os_name = "posix"
        plat_sys = "Linux"
        machine = "aarch64" if "arm" in raw_os or "aarch64" in raw_os else "x86_64"
    minor = (
        platform.python_minor or f"{sys.version_info.major}.{sys.version_info.minor}"
    )
    full_ver = platform.python if platform.python.count(".") >= 2 else f"{minor}.0"
    return {
        "os_name": os_name,
        "sys_platform": sys_plat,
        "platform_system": plat_sys,
        "platform_machine": machine,
        "python_version": minor,
        "python_full_version": full_ver,
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
    }


def uv_lock_distributions_for_platform(
    root: Path, platform: Platform
) -> dict[str, str] | None:
    """Derive active ``{dist_name: version}`` from ``uv.lock`` markers for *platform*.

    Returns ``None`` when ``root / "uv.lock"`` is absent or malformed so callers
    can fall back to host metadata in synthetic workspaces without a lockfile.
    """
    from collections import deque

    lock_path = root / "uv.lock"
    try:
        st = lock_path.stat()
    except OSError:
        return None
    cache_key = (lock_path, st.st_mtime_ns, st.st_size)
    data = _UV_LOCK_PARSED_CACHE.get(cache_key)
    if data is None:
        try:
            loaded = tomllib.loads(lock_path.read_text("utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            return None
        if not isinstance(loaded, dict):
            return None
        if len(_UV_LOCK_PARSED_CACHE) >= 8:
            _UV_LOCK_PARSED_CACHE.clear()
        _UV_LOCK_PARSED_CACHE[cache_key] = loaded
        data = loaded
    raw_pkgs = data.get("package")
    if not isinstance(raw_pkgs, list) or not raw_pkgs:
        return None
    env = _marker_env_for_platform(platform)
    by_name: dict[str, list[Mapping[str, Any]]] = {}
    roots: list[Mapping[str, Any]] = []
    for entry in raw_pkgs:
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        pkg_marker = entry.get("marker")
        if isinstance(pkg_marker, str) and not _eval_pep508_marker(pkg_marker, env):
            continue
        norm = _norm_dist_name(name)
        by_name.setdefault(norm, []).append(entry)
        src = entry.get("source")
        if isinstance(src, Mapping) and (
            "virtual" in src or "editable" in src or "directory" in src
        ):
            roots.append(entry)
    if not roots:
        roots = [e for entries in by_name.values() for e in entries]
    seen_ids: set[int] = set()
    queue_entries: deque[Mapping[str, Any]] = deque()
    resolved: dict[str, str] = {}
    for root_entry in roots:
        seen_ids.add(id(root_entry))
        queue_entries.append(root_entry)
    while queue_entries:
        cur = queue_entries.popleft()
        cname = _norm_dist_name(str(cur.get("name", "")))
        cver = str(cur.get("version", "") or "")
        if cname and cver:
            resolved.setdefault(cname, cver)
        dep_items: list[Any] = []
        raw_deps = cur.get("dependencies")
        if isinstance(raw_deps, list):
            dep_items.extend(raw_deps)
        for sec in ("optional-dependencies", "dev-dependencies"):
            sec_map = cur.get(sec)
            if isinstance(sec_map, Mapping):
                for grp in sec_map.values():
                    if isinstance(grp, list):
                        dep_items.extend(grp)
        for dep in dep_items:
            if not isinstance(dep, Mapping):
                continue
            dname = dep.get("name")
            if not isinstance(dname, str) or not dname:
                continue
            dmarker = dep.get("marker")
            if isinstance(dmarker, str) and not _eval_pep508_marker(dmarker, env):
                continue
            for target_entry in by_name.get(_norm_dist_name(dname), ()):
                if id(target_entry) not in seen_ids:
                    seen_ids.add(id(target_entry))
                    queue_entries.append(target_entry)
    return resolved


def _receipt_tool_aliases(root: Path) -> dict[str, str]:
    """Map executable basenames from ``.toolroom/state.cbor`` to tool names."""
    from livery.toolroom import Env, EnvError

    try:
        receipts = Env.for_project(root).receipts()
    except (EnvError, OSError, ValueError):
        return {}
    aliases: dict[str, str] = {}
    for key, receipt in sorted(receipts.items()):
        tool = (receipt.tool or key).strip()
        if not tool:
            continue
        for ep in receipt.entry_points:
            ep_name = ep.strip().lower()
            if ep_name:
                aliases.setdefault(ep_name, tool)
        for entry in receipt.paths:
            bin_dir = Path(entry)
            if not bin_dir.is_dir():
                continue
            try:
                for child in sorted(bin_dir.iterdir(), key=lambda p: p.as_posix()):
                    stem = child.name.lower()
                    for suffix in (".exe", ".cmd", ".bat"):
                        if stem.endswith(suffix):
                            stem = stem[: -len(suffix)]
                            break
                    if stem:
                        aliases.setdefault(stem, tool)
            except OSError:
                continue
    return aliases


def _lookup_tool_version(
    name: str,
    versions: Mapping[str, str],
    aliases: Mapping[str, str] | None = None,
) -> str:
    """Resolve executable basename *name* against *versions* from ``toolroom.lock``."""
    stem = name.strip().lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    alias = aliases.get(stem, "") if aliases is not None else ""
    for candidate in (
        stem,
        stem.replace("-", "_"),
        stem.replace("_", "-"),
        alias,
        alias.replace("-", "_") if alias else "",
        alias.replace("_", "-") if alias else "",
    ):
        if candidate and candidate in versions:
            return versions[candidate]
    return ""


def native_tool_versions_for(
    root: Path,
    native_tools: Sequence[str],
    *,
    tool_versions: Mapping[str, str] | None = None,
    tool_aliases: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Pinned ``toolroom.lock`` version tokens for locked tools in *native_tools*."""
    if not native_tools:
        return {}
    versions = _read_toolroom_versions(root) if tool_versions is None else tool_versions
    if not versions:
        return {}
    aliases = _receipt_tool_aliases(root) if tool_aliases is None else tool_aliases
    out: dict[str, str] = {}
    for tool in sorted(set(native_tools)):
        token = _lookup_tool_version(tool, versions, aliases)
        if token:
            out[tool] = token
    return out


def item_read_set_matches(
    read_set: ItemReadSet,
    root: Path,
    *,
    item: str = "",
    unrecorded_fallback: str | None = None,
    packages: Sequence[Package] | None = None,
    installed_dists: Mapping[str, str] | None = None,
    tool_versions: Mapping[str, str] | None = None,
    digesters: Mapping[str, PieceDigester] | None = None,
) -> tuple[bool, str]:
    """Whether *read_set* still matches *root* on disk, and the first mismatch.

    For an ``unrecorded`` read-set, checks the recorded coarse fallback
    fingerprint when *item* is given, ``fallback_fingerprint`` is non-empty,
    and ``unrecorded_fallback != "never"``; fails closed otherwise. For
    recorded read-sets, checks opened files, piece digests, absent paths (a
    created file invalidates the item), listed directories, imported
    third-party distributions, and pinned native tool versions from
    ``toolroom.lock``.
    """
    return _item_read_set_matches_cached(
        read_set,
        root,
        file_cache={},
        dir_cache={},
        installed_dists=installed_dists,
        tool_versions=tool_versions,
        item=item,
        unrecorded_fallback=unrecorded_fallback,
        packages=packages,
        digesters=digesters,
    )


def _item_read_set_matches_cached(
    read_set: ItemReadSet,
    root: Path,
    *,
    file_cache: dict[str, str],
    dir_cache: dict[str, str],
    piece_cache: dict[tuple[str, str], str] | None = None,
    digesters: Mapping[str, PieceDigester] | None = None,
    installed_dists: Mapping[str, str] | None = None,
    tool_versions: Mapping[str, str] | None = None,
    check_missing_dists: bool = True,
    item: str = "",
    unrecorded_fallback: str | None = None,
    packages: Sequence[Package] | None = None,
    workspace_files: Sequence[str] | None = None,
    fallback_cache: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Cached implementation of `item_read_set_matches` delegating to `_footprint`."""
    aliases: dict[str, str] | None = None
    resolved_digesters: Mapping[str, PieceDigester] = (
        digesters
        if digesters is not None
        else (workspace_piece_digesters(root) if read_set.pieces else {})
    )

    def _unrecorded(fp: Footprint) -> tuple[bool, str]:
        mode = (
            unrecorded_fallback_mode(root)
            if unrecorded_fallback is None
            else unrecorded_fallback
        )
        if mode != "never" and fp.fallback_fingerprint and item:
            current = unrecorded_fallback_fingerprint(
                root,
                item,
                mode=mode,
                packages=packages,
                installed_dists=installed_dists,
                file_cache=file_cache,
                workspace_files=workspace_files,
                fallback_cache=fallback_cache,
            )
            if current and current == fp.fallback_fingerprint:
                return True, ""
            return False, f"unrecorded ({mode} changed)"
        return False, "unrecorded (child lost observer hook)"

    def _tool_lookup(tool: str, current_tools: Mapping[str, str]) -> str:
        nonlocal aliases
        if aliases is None:
            aliases = _receipt_tool_aliases(root) if current_tools else {}
        return _lookup_tool_version(tool, current_tools, aliases)

    return _footprint_matches_cached(
        read_set,
        root,
        file_cache=file_cache,
        dir_cache=dir_cache,
        piece_cache=piece_cache,
        digesters=resolved_digesters,
        installed_dists=installed_dists,
        installed_dists_loader=_installed_distributions,
        tool_versions=tool_versions,
        tool_versions_loader=_read_toolroom_versions,
        tool_lookup=_tool_lookup,
        check_missing_dists=check_missing_dists,
        unrecorded_check=_unrecorded,
    )


def _installed_distributions() -> dict[str, str]:
    """Installed third-party distribution versions keyed by normalized name."""
    import importlib.metadata

    out: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = dist.name
        if name:
            out[name.lower().replace("_", "-")] = dist.version
    return out


@dataclass(frozen=True)
class ReadSetEntry:
    """One fingerprint's verdict history on a unit row.

    Attributes:
        fingerprint: SHA-256 hex digest of what the unit read.
        verdict: Latest verdict observed for this fingerprint.
        counts: Cumulative counts per verdict in `VERDICTS`.
        run: Forge run identifier that last wrote this entry.
        sha: Commit SHA of the run.
        branch: Branch name of the run.
        attempt: Run attempt string (empty when unreported).
        trigger: CI point / trigger name (e.g. ``gate``, ``nightly``).
        when: ISO 8601 UTC timestamp of the latest observation.
        platform: Execution platform that produced this entry.
        read_set: SHA-256 digest naming the ``reads/<digest>.json`` blob.
        since: ISO 8601 UTC timestamp of the first observation for this
            fingerprint and platform. Preserved across merges so bounded reads
            match every shard to the same snapshot.
    """

    fingerprint: str
    verdict: str
    counts: Mapping[str, int]
    run: str = ""
    sha: str = ""
    branch: str = ""
    attempt: str = ""
    trigger: str = ""
    when: str = ""
    platform: Platform | None = None
    read_set: str = ""
    since: str = ""

    @property
    def flaky(self) -> bool:
        """Whether both green and red verdicts were observed for this read-set."""
        return self.counts.get(GREEN, 0) > 0 and self.counts.get(RED, 0) > 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        out: dict[str, Any] = {
            "attempt": self.attempt,
            "branch": self.branch,
            "counts": {v: self.counts.get(v, 0) for v in VERDICTS},
            "fingerprint": self.fingerprint,
            "run": self.run,
            "sha": self.sha,
            "trigger": self.trigger,
            "verdict": self.verdict,
            "when": self.when,
        }
        if self.platform is not None:
            out["platform"] = self.platform.to_dict()
        if self.read_set:
            out["read-set"] = self.read_set
        if self.since:
            out["since"] = self.since
        return out

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, default_platform: Platform | None = None
    ) -> ReadSetEntry:
        """Deserialize one entry from a unit row's ``entries`` list."""
        raw_counts = data.get("counts")
        counts = {
            v: int(raw_counts.get(v, 0)) if isinstance(raw_counts, dict) else 0
            for v in VERDICTS
        }
        raw_plat = data.get("platform")
        plat = (
            Platform.from_dict(raw_plat)
            if isinstance(raw_plat, Mapping)
            else default_platform
        )
        return cls(
            fingerprint=str(data.get("fingerprint", "")),
            verdict=str(data.get("verdict", "")),
            counts=counts,
            run=str(data.get("run", "")),
            sha=str(data.get("sha", "")),
            branch=str(data.get("branch", "")),
            attempt=str(data.get("attempt", "")),
            trigger=str(data.get("trigger", "")),
            when=str(data.get("when", "")),
            platform=plat,
            read_set=str(data.get("read-set", "")),
            since=str(data.get("since", "") or ""),
        )


@dataclass(frozen=True)
class UnitRow:
    """One unit's stored row on a proved ref, holding its newest read-sets.

    Attributes:
        unit: Canonical unit identifier (``<step>@<target>``).
        step: Step name (``lint.ruff``, ``drift.check``).
        target: Target unit path (``.`` for workspace, or package path).
        platform: Execution platform that produced the row.
        entries: Newest distinct read-set entries, newest first.
    """

    unit: str
    step: str
    target: str
    platform: Platform
    entries: tuple[ReadSetEntry, ...]

    @property
    def latest(self) -> ReadSetEntry | None:
        """The most recent read-set entry, or ``None`` if empty."""
        return self.entries[0] if self.entries else None

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary (without store stamp)."""
        return {
            "entries": [entry.to_dict() for entry in self.entries],
            "platform": self.platform.to_dict(),
            "step": self.step,
            "target": self.target,
            "unit": self.unit,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UnitRow:
        """Deserialize from a store row's data mapping."""
        raw_platform = data.get("platform")
        plat = (
            Platform.from_dict(raw_platform)
            if isinstance(raw_platform, Mapping)
            else Platform("", "", "")
        )
        raw_entries = data.get("entries")
        entries = (
            tuple(
                ReadSetEntry.from_dict(item, default_platform=plat)
                for item in raw_entries
                if isinstance(item, Mapping)
            )
            if isinstance(raw_entries, list)
            else ()
        )
        return cls(
            unit=str(data.get("unit", "")),
            step=str(data.get("step", "")),
            target=str(data.get("target", "")),
            platform=plat,
            entries=entries,
        )


@dataclass(frozen=True)
class Observation:
    """One unit outcome observed during a gate walk, ready to record.

    Attributes:
        step: Registered step name (``lint.ruff``, ``drift.check``).
        target: Package path (``packages/workshop``) or ``"."`` for workspace.
        verdict: One of `VERDICTS` (``green``, ``red``, ``skipped``, ``unfinished``).
        fingerprint: SHA-256 hex digest of the step unit's inputs.
        platform: Platform that ran (or skipped) the unit.
        run: Forge run id (empty locally).
        sha: Commit SHA of the run.
        branch: Branch name of the run.
        attempt: Run attempt string.
        trigger: CI point / trigger name.
        when: ISO 8601 UTC timestamp (stamped now when omitted).
    """

    step: str
    target: str
    verdict: str
    fingerprint: str
    platform: Platform
    run: str = ""
    sha: str = ""
    branch: str = ""
    attempt: str = ""
    trigger: str = ""
    when: str = ""
    read_set: ItemReadSet | None = None

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ValueError(
                f"verdict {self.verdict!r} is not one of {', '.join(VERDICTS)}"
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this observation (including any item read-set) for spooling."""
        out: dict[str, Any] = {
            "step": self.step,
            "target": self.target,
            "verdict": self.verdict,
            "fingerprint": self.fingerprint,
            "platform": self.platform.to_dict(),
            "run": self.run,
            "sha": self.sha,
            "branch": self.branch,
            "attempt": self.attempt,
            "trigger": self.trigger,
            "when": self.when,
        }
        if self.read_set is not None:
            out["read_set"] = self.read_set.to_dict()
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Observation:
        """Deserialize a spooled observation written by `to_dict`."""
        raw_plat = data.get("platform")
        plat = (
            Platform.from_dict(raw_plat)
            if isinstance(raw_plat, Mapping)
            else Platform(os="", image="", python="")
        )
        raw_rs = data.get("read_set")
        read_set = (
            ItemReadSet.from_dict(raw_rs) if isinstance(raw_rs, Mapping) else None
        )
        return cls(
            step=str(data.get("step", "")),
            target=str(data.get("target", "")),
            verdict=str(data.get("verdict", "")),
            fingerprint=str(data.get("fingerprint", "")),
            platform=plat,
            run=str(data.get("run", "")),
            sha=str(data.get("sha", "")),
            branch=str(data.get("branch", "")),
            attempt=str(data.get("attempt", "")),
            trigger=str(data.get("trigger", "")),
            when=str(data.get("when", "")),
            read_set=read_set,
        )


#: Per-run spool file carrying non-red shardable-step proved observations from
#: each shard until `ci.fold` proves every shard of the platform succeeded.
PROVED_SHARDED_FILE = "proved-sharded.json"

#: Per-run spool file carrying selection measure rows from read-only check legs
#: until `ci.fold` flushes them to `MEASURES` in one batch.
MEASURES_SPOOL_FILE = "measures-spooled.json"

#: Per-run spool file carrying audit escape rows from read-only ``audit/suite``
#: legs until ``audit-verdict`` (or ``ci.fold``) flushes them to `ESCAPES`.
ESCAPES_SPOOL_FILE = "escapes-spooled.json"


def unit_id(step: str, target: str) -> str:
    """Canonical unit identifier for *step* over *target*."""
    return f"{step}@{target}"


def row_name(step: str, target: str) -> str:
    """Stable ref-safe filename for one unit's row file on a proved ref."""
    return f"{git.slug(step)}--{git.slug(target)}.json"


def _branches(root: Path) -> list[str] | None:
    """Branches currently on origin, or ``None`` if unlistable."""
    from livery.workshop._ci_context import state_store

    heads = git.list_refs(state_store(root), "refs/heads/")
    if heads is None:
        return None
    return sorted(name[len("refs/heads/") :] for name in heads)


def _test_leg_keys(root: Path) -> set[tuple[str, ...]] | None:
    """Active ``(base, leg)`` keys for test legs across ``main`` and origin branches."""
    from livery.workshop import check_legs, optional_check_legs

    try:
        legs = [*check_legs(root), *optional_check_legs(root)]
    except (Exception, SystemExit):
        return None
    heads = _branches(root)
    if heads is None:
        return None
    bases = {MAIN, *(git.slug(branch) for branch in heads)}
    return {(base, git.slug(leg)) for base in bases for leg in legs}


def current_keys(root: Path) -> set[tuple[str, ...]] | None:
    """The keys the world produces: main and every branch on origin, per leg."""
    base_legs = _test_leg_keys(root)
    if base_legs is None:
        return None
    bases = {base for base, _ in base_legs}
    extra_legs: set[str] = {"static"}
    if (root / "workshop.toml").is_file():
        with contextlib.suppress(Exception, SystemExit):
            from livery.workshop._contract import load_contract
            from livery.workshop._pythons import gate_pythons, python_matrix

            contract = load_contract(root / "workshop.toml")
            runners = list(
                (contract.get("ci") or {}).get("runners") or ["ubuntu-latest"]
            )
            primary = runners[0] if runners else "ubuntu-latest"
            gate_set = set(gate_pythons(root))
            for py in python_matrix(root):
                if py not in gate_set:
                    extra_legs.add(git.slug(f"test-{primary}-{py}"))
    return base_legs | {(base, leg) for base in bases for leg in extra_legs}


#: Row schema version for the opaque per-extension proved parts family.
PARTS_SCHEMA = 1

#: Blob directory prefix on ``proved-parts`` refs for extension-owned shared blobs.
PARTS_BLOBS_PREFIX = "blobs/"


def current_parts_keys(root: Path) -> set[tuple[str, ...]] | None:
    """Active ``(extension, base, leg)`` keys for the proved-parts family.

    Combines every extension listed by the workspace with every active
    ``(base, leg)`` from `current_keys`. Returns ``None`` when the contract
    or remote cannot be read so the janitor drops nothing.
    """
    from livery.workshop._extensions import extension_names

    base_legs = _test_leg_keys(root)
    if base_legs is None:
        return None
    try:
        exts = {git.slug(name) for name in extension_names(root)}
    except (Exception, SystemExit):
        return None
    return {(ext, base, leg) for ext in exts for base, leg in base_legs}


#: Opaque extension parts keyed by ``(extension, base, leg)``, kept on refs
#: of their own (``refs/workshop/proved-parts/<extension>/<base>/<leg>``) so
#: a leg asking what is proved fetches ``proved/`` alone and never fetches
#: extension parts.
PROVED_PARTS: git.Keyed = git.Keyed(
    "proved-parts",
    ("extension", "base", "leg"),
    schema=PARTS_SCHEMA,
    current=current_parts_keys,
    linger=timedelta(days=1),
    blobs=PARTS_BLOBS_PREFIX,
)


def proved_parts_series(
    extension: str,
    base: str,
    leg: str,
    *,
    schema: int | None = None,
) -> git.Series:
    """Return the proved-parts series for *extension*, *base*, and *leg*.

    The ref lives under ``proved-parts/<extension>/<base>/<platform-leg>``,
    separate from ``proved/``. *schema* lets the owning extension stamp and
    validate its own row schema without the base reading the part's format.
    """
    from livery.workshop._shard import platform_leg

    series = PROVED_PARTS.series(extension, base, platform_leg(leg))
    if schema is not None and schema != series.schema:
        return replace(series, schema=schema)
    return series


def proved_parts_prefixes(extension: str, bases: Sequence[str]) -> tuple[str, ...]:
    """Return ref prefixes to fetch *extension*'s proved parts for *bases*."""
    ext = git.slug(extension)
    return tuple(f"{PROVED_PARTS.prefix}{ext}/{git.slug(base)}/" for base in bases)


def put_proved_part(
    root: Path,
    *,
    extension: str,
    base: str,
    leg: str,
    unit: str,
    row_key: str,
    payload: Mapping[str, Any],
    message: str = "",
    local: bool = False,
) -> str:
    """Store an opaque *payload* for *extension* under *unit* and *row_key*.

    When *local* is true and *extension* is ``"coverage"``, writes into the
    local strongroom v2 `CoverageStore` under `.workshop/strongroom/` without
    touching `.git/`. Returns ``""`` on success or an error description.
    """
    from livery.workshop._ci_context import run_context, state_store

    if local and extension == "coverage":
        if not unit or not row_key:
            return "refusing: unit and row key are required"
        from livery.workshop._local_strongroom import CoverageStore

        CoverageStore.for_checkout(root).put_part(unit, row_key, payload)
        return ""

    active_run = run_context()
    if active_run is not None and active_run.is_fork_pr:
        return ""

    if not extension:
        return "refusing: extension name is required"
    if not base:
        return "refusing: base branch is required"
    if not leg:
        return "refusing: leg label is required"
    if not unit or not row_key:
        return "refusing: unit and row key are required"
    series = proved_parts_series(extension, base, leg)
    file_name = f"{git.slug(unit)}.json"
    row = {
        "unit": unit,
        "key": row_key,
        "payload": dict(payload),
    }
    return series.put(
        state_store(root),
        {file_name: row},
        message=message or f"proved-parts: {extension}/{base}/{leg} {unit}",
    )


def read_proved_part(
    root: Path,
    *,
    extension: str,
    base: str,
    leg: str,
    unit: str,
    row_key: str,
    local: bool = False,
) -> dict[str, Any] | None:
    """Read an opaque payload stored by `put_proved_part` for *unit* at *row_key*.

    When *local* is true and *extension* is ``"coverage"``, reads from the
    local strongroom v2 `CoverageStore` under `.workshop/strongroom/`.
    """
    from livery.workshop._ci_context import state_store

    if local and extension == "coverage":
        if not unit or not row_key:
            return None
        from livery.workshop._local_strongroom import CoverageStore

        return CoverageStore.for_checkout(root).get_part(unit, row_key=row_key)

    if not extension or not base or not leg or not unit or not row_key:
        return None
    series = proved_parts_series(extension, base, leg)
    found, why = series.row(state_store(root), f"{git.slug(unit)}.json")
    if why or found is None:
        return None
    if str(found.data.get("key", "")) != row_key:
        return None
    payload = found.data.get("payload")
    return dict(payload) if isinstance(payload, dict) else None


#: The remote keyed family: one ref per base branch and platform leg,
#: ``refs/workshop/proved/<base>/<leg>``. Gone branches linger for a day
#: so main's run after a merge can still copy their proved rows.
FAMILY: git.Keyed = git.Keyed(
    "proved",
    ("base", "leg"),
    schema=SCHEMA,
    current=current_keys,
    linger=timedelta(days=1),
    blobs=READS_PREFIX,
)

#: The local desk series: rows written locally on a machine, never pushed.
LOCAL: git.Series = git.Series(
    "proved-local",
    window=None,
    ci_only=False,
    local=True,
    schema=SCHEMA,
    blobs=READS_PREFIX,
)

#: Shadow comparison series: one compact row per CI leg recording where the
#: proved record differed from today's decision (empty list when they agree).
SHADOW_DIFFS: git.Series = git.Series(
    "proved/differences",
    window=400,
    schema=SCHEMA,
)

#: Measure series: compact per-leg rows recording operational measures such as
#: ``selected`` (the share of test items and seconds item rows would run).
MEASURES: git.Series = git.Series(
    "measures",
    window=400,
    schema=SCHEMA,
)

#: Escape audit series: rows written when a scheduled full run catches a test
#: item that was proved green by its row but failed when executed.
ESCAPES: git.Series = git.Series(
    "proved/escapes",
    window=400,
    schema=SCHEMA,
)

#: Proved-tree series: one row per git tree SHA proved green across a run's
#: check legs, letting a push to main with the exact same tree skip re-running
#: the check matrix after promoting the branch's proved rows and parts to main.
TREES: git.Series = git.Series(
    "proved/trees",
    window=600,
    schema=SCHEMA,
)

#: Prefix of synthetic merge-queue branches that carry batch provenance.
QUEUE_BRANCH_PREFIX = "livery-queue/"

#: Batch provenance series: one row per synthetic merge-queue batch
#: (``refs/workshop/queue/batches/<batch_id>.json``), written by the queue
#: engine and read by CI jobs for cross-branch proof reuse and batch-member
#: ``proved/trees`` stamping.
QUEUE_BATCHES: git.Series = git.Series(
    "queue/batches",
    window=200,
    ci_only=False,
    schema=SCHEMA,
)

#: Local escape audit series for desk / loop runs, never pushed.
LOCAL_ESCAPES: git.Series = git.Series(
    "proved-escapes-local",
    window=200,
    ci_only=False,
    local=True,
    schema=SCHEMA,
)

#: Bounded family prefix mirrored into checkouts by ``fm sync`` and ``fm start``
#: so desks read main's proved rows offline in the same fetch round trip.
MAIN_PREFIX = f"{FAMILY.name}/{MAIN}/"


def leg_base(run: RunContext) -> str:
    """The proved-record base key (``main`` or branch slug) for *run*."""
    if run.is_fork_pr:
        return MAIN
    if run.event == "pull_request" and run.head_ref:
        return git.slug(run.head_ref)
    branch = run.ref.removeprefix("refs/heads/")
    if branch == MAIN or not branch:
        return MAIN
    return git.slug(branch)


def is_queue_branch(branch_or_ref: str) -> bool:
    """Whether *branch_or_ref* names a synthetic ``livery-queue/*`` branch."""
    clean = branch_or_ref.strip().removeprefix("refs/heads/")
    return clean.startswith(QUEUE_BRANCH_PREFIX)


def _is_queue_branch_or_slug(branch_or_ref: str) -> bool:
    """Whether *branch_or_ref* names a ``livery-queue/*`` branch or its slug."""
    if is_queue_branch(branch_or_ref):
        return True
    clean = branch_or_ref.strip().removeprefix("refs/heads/")
    return clean.startswith(git.slug(QUEUE_BRANCH_PREFIX))


@dataclass(frozen=True)
class BatchProvenance:
    """Provenance manifest for a synthetic ``livery-queue/*`` merge batch.

    Written before pushing the synthetic batch branch and read by CI jobs
    (``plan_legs``, ``check``, ``coverage.union``, ``gate``) so disjoint PRs
    reuse proved units/items from their member branches and parent/speculative
    batches, and so ``ci.verdict`` stamps intermediate squash trees as
    ``batch-member`` on ``proved/trees``.

    Attributes:
        batch_id: Deterministic identifier of this batch (also the row stem).
        branch: Short branch name (e.g. ``livery-queue/batch-<id>``).
        base_sha: Commit SHA of the base branch (``main``) the batch built on.
        members: Ordered pull request numbers included in this batch.
        member_bases: Ordered branch names or slugs of the member pull requests.
        parent_batch: Branch name or slug of a parent batch (from bisect) whose
            proved rows remain reusable; empty when none.
        extra_bases: Additional reusable base branches or slugs (for example an
            earlier speculative train branch).
        expected_trees: Ordered git tree SHAs ``[T_1, ..., T_K]`` synthesized
            for each batch member commit, with ``T_K`` being the batch tip tree.
        when: ISO 8601 UTC timestamp of creation.
        skip_docs: Whether the docs job can be skipped for this batch.
        platform_neutral: Whether the batch touches only platform-neutral units.
        skip_check: Whether the check matrix can be skipped for this batch.
    """

    batch_id: str
    branch: str
    base_sha: str
    members: tuple[int, ...] = ()
    member_bases: tuple[str, ...] = ()
    parent_batch: str = ""
    extra_bases: tuple[str, ...] = ()
    expected_trees: tuple[str, ...] = ()
    when: str = ""
    skip_docs: bool = False
    platform_neutral: bool = False
    skip_check: bool = False

    @property
    def parent_base(self) -> str:
        """Normalized proved-store base slug for `parent_batch`, or ``""``."""
        if not self.parent_batch:
            return ""
        clean = self.parent_batch.strip().removeprefix("refs/heads/")
        if not clean:
            return ""
        return MAIN if clean == MAIN else git.slug(clean)

    def lookup_bases(self) -> tuple[str, ...]:
        """Ordered deduplicated extra proved-store base slugs for this batch."""
        raw: list[str] = [
            *self.member_bases,
            *([self.parent_batch] if self.parent_batch else ()),
            *self.extra_bases,
        ]
        return _normalize_extra_bases(raw)

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "base_sha": self.base_sha,
            "batch_id": self.batch_id,
            "branch": self.branch,
            "expected_trees": list(self.expected_trees),
            "extra_bases": list(self.extra_bases),
            "member_bases": list(self.member_bases),
            "members": list(self.members),
            "parent_batch": self.parent_batch,
            "platform_neutral": self.platform_neutral,
            "skip_check": self.skip_check,
            "skip_docs": self.skip_docs,
            "when": self.when,
        }

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, when: str = ""
    ) -> BatchProvenance | None:
        """Deserialize from a `QUEUE_BATCHES` row; returns ``None`` if malformed."""
        batch_id = str(data.get("batch_id", "") or "").strip()
        branch = str(data.get("branch", "") or "").strip()
        if not batch_id or not branch:
            return None
        base_sha = str(data.get("base_sha", "") or "").strip()
        raw_members = data.get("members")
        members: list[int] = []
        if isinstance(raw_members, list):
            for item in raw_members:
                if isinstance(item, int) and not isinstance(item, bool):
                    members.append(item)
                elif isinstance(item, str) and item.strip().isdigit():
                    members.append(int(item.strip()))
        raw_member_bases = data.get("member_bases")
        member_bases = (
            tuple(str(b).strip() for b in raw_member_bases if str(b).strip())
            if isinstance(raw_member_bases, list)
            else ()
        )
        raw_extra = data.get("extra_bases")
        extra_bases = (
            tuple(str(b).strip() for b in raw_extra if str(b).strip())
            if isinstance(raw_extra, list)
            else ()
        )
        raw_trees = data.get("expected_trees")
        expected_trees = (
            tuple(str(t).strip() for t in raw_trees if str(t).strip())
            if isinstance(raw_trees, list)
            else ()
        )
        parent_batch = str(
            data.get("parent_batch") or data.get("parent_base") or ""
        ).strip()
        return cls(
            batch_id=batch_id,
            branch=branch,
            base_sha=base_sha,
            members=tuple(members),
            member_bases=member_bases,
            parent_batch=parent_batch,
            extra_bases=extra_bases,
            expected_trees=expected_trees,
            when=str(data.get("when", "") or "") or when,
            skip_docs=bool(data.get("skip_docs", False)),
            platform_neutral=bool(data.get("platform_neutral", False)),
            skip_check=bool(data.get("skip_check", False)),
        )


def batch_row_name(batch_id: str) -> str:
    """Stable row filename on `QUEUE_BATCHES` for *batch_id*."""
    return f"{git.slug(batch_id)}.json"


def write_batch_provenance(
    root: Path,
    provenance: BatchProvenance,
    *,
    store: git.StateStore | None = None,
) -> str:
    """Record *provenance* on `QUEUE_BATCHES`; returns ``""`` or failure reason."""
    if not provenance.batch_id.strip():
        return "refusing: batch_id is required"
    if not provenance.branch.strip():
        return "refusing: branch is required"
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    record = (
        provenance
        if provenance.when
        else replace(provenance, when=datetime.now(UTC).isoformat(timespec="seconds"))
    )
    return QUEUE_BATCHES.put(
        target_store,
        {batch_row_name(record.batch_id): record.to_dict()},
        message=(
            f"queue: batch provenance {record.batch_id} ({len(record.members)} PR(s))"
        ),
    )


def _branch_matches_provenance(provenance: BatchProvenance, clean_branch: str) -> bool:
    """Whether *provenance* describes *clean_branch* (short name or slug)."""
    prov_clean = provenance.branch.strip().removeprefix("refs/heads/")
    return prov_clean == clean_branch or git.slug(prov_clean) == git.slug(clean_branch)


def read_batch_provenance(
    root: Path,
    branch: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[BatchProvenance | None, str]:
    """Look up `BatchProvenance` for *branch*; ``(None, "")`` when absent.

    Accepts full ref names (``refs/heads/livery-queue/batch-<id>``), short
    branch names (``livery-queue/batch-<id>``), or proved-store slugs.
    """
    clean = branch.strip().removeprefix("refs/heads/")
    if not clean:
        return None, ""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    # Fast path when the branch follows ``livery-queue/batch-<id>`` (or its slug).
    slug_prefix = git.slug(QUEUE_BRANCH_PREFIX)
    if clean.startswith(QUEUE_BRANCH_PREFIX):
        tail = clean[len(QUEUE_BRANCH_PREFIX) :]
    elif clean.startswith(slug_prefix):
        tail = clean[len(slug_prefix) :]
    else:
        tail = ""
    if tail:
        candidate_id = (
            tail.removeprefix("batch-") if tail.startswith("batch-") else tail
        )
        if candidate_id:
            found, why = QUEUE_BATCHES.row(target_store, batch_row_name(candidate_id))
            if why:
                return None, why
            if found is not None:
                parsed = BatchProvenance.from_dict(found.data, when=found.when)
                if parsed is not None and _branch_matches_provenance(parsed, clean):
                    return parsed, ""
    # Fallback scan across the bounded window (at most 200 small rows).
    listed = QUEUE_BATCHES.rows(target_store)
    if listed.failed:
        return None, listed.reason
    for raw in listed.rows:
        parsed = BatchProvenance.from_dict(raw.data, when=raw.when)
        if parsed is not None and _branch_matches_provenance(parsed, clean):
            return parsed, ""
    return None, ""


def _normalize_extra_bases(
    bases: Sequence[str], *, exclude: Sequence[str] = ()
) -> tuple[str, ...]:
    """Normalize and deduplicate proved-store base slugs, excluding *exclude*."""
    excluded = {
        (
            MAIN
            if item.strip().removeprefix("refs/heads/") == MAIN
            else git.slug(item.strip().removeprefix("refs/heads/"))
        )
        for item in exclude
        if item.strip()
    }
    out: list[str] = []
    seen: set[str] = set()
    for item in bases:
        clean = item.strip().removeprefix("refs/heads/")
        if not clean:
            continue
        slugged = MAIN if clean == MAIN else git.slug(clean)
        if slugged == MAIN or slugged in excluded or slugged in seen:
            continue
        seen.add(slugged)
        out.append(slugged)
    return tuple(out)


def _resolve_extra_bases(
    root: Path,
    run: RunContext | None,
    *,
    extra_bases: Sequence[str] = (),
    store: git.StateStore | None = None,
) -> tuple[str, ...]:
    """Combine explicit *extra_bases* with `BatchProvenance` bases on queue runs."""
    collected: list[str] = list(extra_bases)
    exclude: list[str] = []
    if run is not None:
        own_base = leg_base(run)
        if own_base != MAIN:
            exclude.append(own_base)
        if not run.is_fork_pr:
            branch = run.head_ref or run.ref.removeprefix("refs/heads/")
            if is_queue_branch(branch):
                from livery.workshop._ci_context import state_store

                target_store = state_store(root) if store is None else store
                with git.remote_snapshot(target_store, fetch=(QUEUE_BATCHES.name,)):
                    prov, why = read_batch_provenance(root, branch, store=target_store)
                if not why and prov is not None:
                    collected.extend(prov.lookup_bases())
    return _normalize_extra_bases(collected, exclude=exclude)


def leg_key(run: RunContext) -> str:
    """The platform leg key for *run*, stripping any shard suffix."""
    from livery.workshop._shard import platform_leg

    label = platform_leg(run.leg) if run.leg else ""
    if label.startswith("suite-"):
        label = f"test-{label.removeprefix('suite-')}"
    if label:
        return git.slug(label)
    plat = current_platform()
    return git.slug(f"{plat.os}-{sys.version_info.major}.{sys.version_info.minor}")


_DECISIVE: frozenset[str] = frozenset({GREEN, RED})


def _merge_entries(
    left: Sequence[ReadSetEntry],
    right: Sequence[ReadSetEntry],
    *,
    keep: int = KEEP_READ_SETS,
) -> tuple[ReadSetEntry, ...]:
    """Merge entries by ``(fingerprint, platform)``, keeping decisive verdicts.

    A later ``skipped`` or ``unfinished`` observation increments its count
    without downgrading an already-observed ``green`` or ``red`` verdict
    for the same fingerprint and platform.
    """
    by_key: dict[tuple[str, Platform | None], ReadSetEntry] = {}
    for entry in (*left, *right):
        key = (entry.fingerprint, entry.platform)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = entry
            continue
        same_obs = (
            bool(entry.run)
            and entry.run == existing.run
            and entry.attempt == existing.attempt
            and entry.when == existing.when
        )
        merged_counts = {
            v: (
                max(existing.counts.get(v, 0), entry.counts.get(v, 0))
                if same_obs
                else existing.counts.get(v, 0) + entry.counts.get(v, 0)
            )
            for v in VERDICTS
        }
        newer, older = (
            (entry, existing)
            if (entry.when, entry.run, entry.attempt)
            >= (existing.when, existing.run, existing.attempt)
            else (existing, entry)
        )
        # Never let a later skipped/unfinished observation overwrite an
        # existing green or red proof for the same fingerprint.
        chosen = (
            older
            if newer.verdict not in _DECISIVE and older.verdict in _DECISIVE
            else newer
        )
        first_candidates = [
            ts
            for ts in (existing.since or existing.when, entry.since or entry.when)
            if ts
        ]
        by_key[key] = ReadSetEntry(
            fingerprint=entry.fingerprint,
            verdict=chosen.verdict,
            counts=merged_counts,
            run=chosen.run,
            sha=chosen.sha,
            branch=chosen.branch,
            attempt=chosen.attempt,
            trigger=chosen.trigger,
            when=max(existing.when, entry.when),
            platform=entry.platform or existing.platform,
            read_set=chosen.read_set or existing.read_set or entry.read_set,
            since=min(first_candidates) if first_candidates else "",
        )
    ordered = sorted(
        by_key.values(),
        key=lambda e: (e.when, e.run, e.fingerprint),
        reverse=True,
    )
    return tuple(ordered[: max(1, keep)])


def merge_unit_files(
    existing: dict[str, str],
    incoming: dict[str, str],
    *,
    keep: int = KEEP_READ_SETS,
) -> dict[str, str]:
    """Combine *existing* and *incoming* proved unit files for CAS retry.

    Files present in only one side stand as-is. When both sides write
    the same unit file, their read-set entries merge by fingerprint,
    accumulating verdict counts across concurrent writers and retaining
    the newest *keep* distinct fingerprints.
    """
    merged = dict(existing)
    for name, raw_new in incoming.items():
        if name.startswith(READS_PREFIX) or name not in merged:
            merged[name] = raw_new
            continue
        try:
            old_data = json.loads(merged[name])
            new_data = json.loads(raw_new)
        except ValueError:
            merged[name] = raw_new
            continue
        if not isinstance(old_data, dict) or not isinstance(new_data, dict):
            merged[name] = raw_new
            continue
        old_row = UnitRow.from_dict(old_data)
        new_row = UnitRow.from_dict(new_data)
        entries = _merge_entries(old_row.entries, new_row.entries, keep=keep)
        combined = UnitRow(
            unit=new_row.unit or old_row.unit,
            step=new_row.step or old_row.step,
            target=new_row.target or old_row.target,
            platform=new_row.platform if new_row.platform.os else old_row.platform,
            entries=entries,
        )
        stamp = max(str(old_data.get("when", "")), str(new_data.get("when", "")))
        merged[name] = json.dumps(
            {**combined.to_dict(), "schema": SCHEMA, "when": stamp},
            sort_keys=True,
        )
    return merged


def _rows_from_observations(
    observations: Sequence[Observation], *, keep: int = KEEP_READ_SETS
) -> dict[str, dict[str, Any]]:
    """Group *observations* by unit filename into row payloads."""
    base_time = datetime.now(UTC)
    grouped: dict[str, UnitRow] = {}
    for idx, obs in enumerate(observations):
        fname = row_name(obs.step, obs.target)
        when = obs.when or (base_time + timedelta(microseconds=idx)).isoformat(
            timespec="microseconds"
        )
        counts = {v: (1 if v == obs.verdict else 0) for v in VERDICTS}
        entry = ReadSetEntry(
            fingerprint=obs.fingerprint,
            verdict=obs.verdict,
            counts=counts,
            run=obs.run,
            sha=obs.sha,
            branch=obs.branch,
            attempt=obs.attempt,
            trigger=obs.trigger,
            when=when,
            platform=obs.platform,
            read_set=obs.read_set.fingerprint() if obs.read_set is not None else "",
            since=when,
        )
        held = grouped.get(fname)
        if held is None:
            grouped[fname] = UnitRow(
                unit=unit_id(obs.step, obs.target),
                step=obs.step,
                target=obs.target,
                platform=obs.platform,
                entries=(entry,),
            )
        else:
            grouped[fname] = UnitRow(
                unit=held.unit,
                step=held.step,
                target=held.target,
                platform=obs.platform,
                entries=_merge_entries(held.entries, (entry,), keep=keep),
            )
    return {name: row.to_dict() for name, row in grouped.items()}


def write_observations(
    root: Path,
    observations: Sequence[Observation],
    *,
    base: str = MAIN,
    leg: str = "",
    local: bool = False,
    keep: int = KEEP_READ_SETS,
    store: git.StateStore | None = None,
) -> str:
    """Write *observations* to the proved store preserving untouched blob OIDs."""
    if not observations:
        return ""
    if local and store is None:
        from livery.workshop._local_strongroom import ProofStore

        return ProofStore.for_checkout(root).write_observations(observations, keep=keep)
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    series = LOCAL if local else FAMILY.series(base, leg)
    rows = _rows_from_observations(observations, keep=keep)
    blobs: dict[str, str] = {}
    for obs in observations:
        if obs.read_set is not None:
            digest = obs.read_set.fingerprint()
            blobs[read_set_blob_name(digest)] = json.dumps(
                obs.read_set.to_dict(), sort_keys=True
            )

    stamp = datetime.now(UTC).isoformat(timespec="microseconds")
    incoming_rows = {
        name: json.dumps(
            {**row, "schema": series.schema, "when": stamp}, sort_keys=True
        )
        for name, row in rows.items()
    }

    def _merge_obs(
        existing: dict[str, bytes],
        _incoming: dict[str, bytes],
        read_text: Callable[[bytes], str],
    ) -> tuple[dict[str, bytes], dict[str, str]]:
        kept = dict(existing)
        new_texts: dict[str, str] = {}
        for name, raw_new in incoming_rows.items():
            ex_oid = kept.get(name)
            if ex_oid is None:
                new_texts[name] = raw_new
                continue
            merged = merge_unit_files(
                {name: read_text(ex_oid)},
                {name: raw_new},
                keep=keep,
            )
            new_texts[name] = merged[name]
        for name, blob_text in blobs.items():
            if name not in kept:
                new_texts[name] = blob_text
        if local and sum(1 for k in kept if k.startswith(READS_PREFIX)) > 1800:
            referenced: set[str] = set(blobs)
            for row_name in set(kept) | set(new_texts):
                if row_name.startswith(READS_PREFIX):
                    continue
                raw_row = (
                    new_texts[row_name]
                    if row_name in new_texts
                    else read_text(kept[row_name])
                )
                try:
                    parsed = UnitRow.from_dict(json.loads(raw_row))
                except (ValueError, TypeError):
                    continue
                for entry in parsed.entries:
                    if entry.read_set:
                        referenced.add(read_set_blob_name(entry.read_set))
            kept = {
                k: v
                for k, v in kept.items()
                if not k.startswith(READS_PREFIX) or k in referenced
            }
        return kept, new_texts

    return git.merge_refs(
        target_store,
        [
            git.RefMerge(
                source="",
                target=series.ref,
                message=f"proved: {len(rows)} unit(s)",
                merge=_merge_obs,
            )
        ],
        ci_only=series.ci_only,
    )


def spool_proved_observations(
    root: Path,
    observations: Sequence[Observation],
    *,
    base: str,
    leg: str,
    matched_branches: Sequence[str] = (),
    platform: Platform | None = None,
    exact_image: bool = True,
) -> None:
    """Merge *observations* into ``LEG_SPOOL / PROVED_SHARDED_FILE`` for gate flush.

    Keeps ``check`` legs read-only by carrying proved observations in the
    ephemeral leg artifact so the ``gate`` job flushes them once.
    """
    if not observations and not matched_branches:
        return
    from livery.workshop._metrics import LEG_SPOOL, leave_leg_file

    spool_path = root / LEG_SPOOL / PROVED_SHARDED_FILE
    collected: list[dict[str, Any]] = []
    branches: set[str] = set(matched_branches)
    stored_platform: dict[str, str] | None = (
        platform.to_dict() if platform is not None else None
    )
    stored_exact = exact_image
    if spool_path.is_file():
        try:
            existing = json.loads(spool_path.read_text("utf-8"))
        except (OSError, ValueError):
            existing = {}
        if isinstance(existing, dict):
            if isinstance(existing.get("observations"), list):
                for raw in existing["observations"]:
                    if isinstance(raw, dict):
                        collected.append(raw)
            if isinstance(existing.get("matched_branches"), list):
                branches.update(str(b) for b in existing["matched_branches"] if b)
            if stored_platform is None and isinstance(existing.get("platform"), dict):
                stored_platform = {
                    str(k): str(v) for k, v in existing["platform"].items()
                }
            if "exact_image" in existing:
                stored_exact = bool(existing["exact_image"]) and exact_image
    for obs in observations:
        collected.append(obs.to_dict())
    payload: dict[str, Any] = {
        "base": base,
        "leg": leg,
        "observations": collected,
    }
    if branches:
        payload["matched_branches"] = sorted(branches)
        payload["exact_image"] = stored_exact
        if stored_platform is not None:
            payload["platform"] = stored_platform
    leave_leg_file(root, PROVED_SHARDED_FILE, payload)


def record_item_observations(
    root: Path,
    step: str,
    results: Sequence[tuple[str, str, ItemReadSet]],
    *,
    local: bool = False,
    store: git.StateStore | None = None,
) -> str:
    """Write per-item verdicts and read-sets for *step* to the proved store.

    *results* is a sequence of ``(item_path, verdict, read_set)`` tuples.
    Inside CI gate/merge ``check`` legs (without an explicit *store*),
    spools observations into the leg bundle so ``check`` stays read-only
    and ``gate`` flushes them once. Otherwise writes to
    ``proved/<base>/<leg>`` in CI or ``proved-local`` when *local* is
    true. Outside CI with ``local=False``, writes nothing and returns
    ``""``.
    """
    if not results:
        return ""
    from livery.workshop._ci_context import TRIGGER_VARIABLE, run_context

    run = run_context()
    if run is None and not local:
        return ""
    plat = current_platform(run.leg if run is not None else "")
    branch = (
        (run.head_ref or run.ref.removeprefix("refs/heads/")) if run is not None else ""
    )
    trigger = os.environ.get(TRIGGER_VARIABLE, "pull-request")
    observations = [
        Observation(
            step=step,
            target=item,
            verdict=verdict,
            fingerprint=read_set.fingerprint(),
            platform=plat,
            run=run.run_id if run is not None else "",
            sha=run.head_sha if run is not None else "",
            branch=branch,
            attempt=run.attempt if run is not None else "",
            trigger=trigger,
            read_set=read_set,
        )
        for item, verdict, read_set in results
    ]
    if local or run is None:
        return write_observations(root, observations, local=True, store=store)
    if store is None and trigger in ("pull-request", "merge", "audit"):
        spool_proved_observations(
            root,
            observations,
            base=leg_base(run),
            leg=leg_key(run),
        )
        return ""
    return write_observations(
        root,
        observations,
        base=leg_base(run),
        leg=leg_key(run),
        store=store,
    )


def item_read_details(
    root: Path,
    item: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[tuple[tuple[str, str, UnitRow, ReadSetEntry, ItemReadSet | None], ...], str]:
    """Find proved rows and decoded read-sets for *item* across proved refs.

    Searches remote ``proved/<base>/<leg>`` refs (and local ``proved-local``
    when remote has none), matching units whose ``target`` equals *item*
    or whose ``unit`` equals *item*.
    """
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    normalized = _normalize_relpath(item)
    matched: list[tuple[str, str, UnitRow, ReadSetEntry, ItemReadSet | None]] = []

    def _scan_series(base: str, leg: str, series: git.Series) -> str:
        found = series.rows(target_store)
        if found.failed:
            return found.reason
        for raw in found.rows:
            unit_row = UnitRow.from_dict(raw.data)
            if unit_row.target != normalized and unit_row.unit != normalized:
                continue
            for entry in unit_row.entries:
                decoded: ItemReadSet | None = None
                if entry.read_set:
                    text = found.blobs.get(read_set_blob_name(entry.read_set))
                    if text is not None:
                        try:
                            blob_data = json.loads(text)
                        except ValueError:
                            blob_data = None
                        if isinstance(blob_data, Mapping):
                            decoded = ItemReadSet.from_dict(blob_data)
                matched.append((base, leg, unit_row, entry, decoded))
        return ""

    keys = FAMILY.listed(target_store)
    if keys is None:
        return (), "proved: keys could not be listed"
    for base, leg in keys:
        why = _scan_series(base, leg, FAMILY.at(base, leg))
        if why:
            return (), why
    if not matched:
        _scan_series("local", "local", LOCAL)
    if not matched and store is None:
        from livery.workshop._local_strongroom import ProofStore

        local_rows, local_blobs = ProofStore.for_checkout(root).read_rows_with_blobs()
        for unit_row in local_rows:
            if unit_row.target != normalized and unit_row.unit != normalized:
                continue
            for entry in unit_row.entries:
                decoded = None
                if entry.read_set:
                    text = local_blobs.get(read_set_blob_name(entry.read_set))
                    if text is not None:
                        try:
                            blob_data = json.loads(text)
                        except ValueError:
                            blob_data = None
                        if isinstance(blob_data, Mapping):
                            decoded = ItemReadSet.from_dict(blob_data)
                matched.append(("local", "local", unit_row, entry, decoded))
    matched.sort(key=lambda rec: (rec[3].when, rec[0], rec[1]), reverse=True)
    return tuple(matched), ""


def read_unit_rows(
    root: Path,
    *,
    base: str = MAIN,
    leg: str = "",
    local: bool = False,
    store: git.StateStore | None = None,
) -> tuple[tuple[UnitRow, ...], str]:
    """Read all proved unit rows from one series; ``(rows, reason)``."""
    from livery.workshop._ci_context import state_store

    if local and store is None:
        from livery.workshop._local_strongroom import ProofStore

        return ProofStore.for_checkout(root).read_unit_rows(), ""

    target_store = state_store(root) if store is None else store
    series = LOCAL if local else FAMILY.series(base, leg)
    found = series.rows(
        target_store, only=lambda name: not name.startswith(READS_PREFIX)
    )
    if found.failed:
        return (), found.reason
    out = [UnitRow.from_dict(row.data) for row in found.rows]
    if local:
        from livery.strongroom import MANIFEST_NAME
        from livery.workshop._local_strongroom import (
            ProofStore,
            resolve_local_strongroom,
        )

        pool_dir, _slug = resolve_local_strongroom(root)
        if (pool_dir / MANIFEST_NAME).is_file():
            out.extend(ProofStore.for_checkout(root).read_unit_rows(warm_seed=False))
    return tuple(out), ""


@dataclass(frozen=True)
class FlakyRecord:
    """One flaky ``(leg, unit, fingerprint)`` entry aggregated across proved refs.

    Attributes:
        unit: Canonical unit identifier (``<step>@<target>``).
        step: Step name.
        target: Target path (item path, package path, or ``"."``).
        leg: Platform leg label (or ``"local"``).
        fingerprint: Shared SHA-256 fingerprint across the green and red verdicts.
        green: Aggregated green count across loaded proved refs.
        red: Aggregated red count across loaded proved refs.
        last_seen: Newest ISO 8601 UTC timestamp observed for this fingerprint.
        active: Whether the recorded fingerprint/read-set still matches *root*.
        status: ``"active"`` when *active* is true, else ``"resolved"``.
        reason: Empty when active, else why the entry no longer matches *root*.
        bases: Sorted base names (``main``, branch slugs, ``local``) holding rows.
        sha: Commit SHA of the newest observation.
        run: Forge run id of the newest observation.
    """

    unit: str
    step: str
    target: str
    leg: str
    fingerprint: str
    green: int
    red: int
    last_seen: str
    active: bool
    status: str
    reason: str = ""
    bases: tuple[str, ...] = ()
    sha: str = ""
    run: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "active": self.active,
            "bases": list(self.bases),
            "fingerprint": self.fingerprint,
            "green": self.green,
            "last_seen": self.last_seen,
            "leg": self.leg,
            "reason": self.reason,
            "red": self.red,
            "run": self.run,
            "sha": self.sha,
            "status": self.status,
            "step": self.step,
            "target": self.target,
            "unit": self.unit,
        }


@dataclass
class _FlakyBucket:
    """Mutable accumulator for cross-ref aggregation of one flaky fingerprint."""

    unit: str
    step: str
    target: str
    leg: str
    fingerprint: str
    green: int = 0
    red: int = 0
    last_seen: str = ""
    sha: str = ""
    run: str = ""
    read_set: str = ""
    bases: set[str] = field(default_factory=set)
    blob_series: list[git.Series] = field(default_factory=list)
    seen_runs: dict[tuple[str, str, str], tuple[int, int]] = field(default_factory=dict)

    def add(self, base: str, entry: ReadSetEntry, series: git.Series) -> None:
        self.bases.add(base)
        g = entry.counts.get(GREEN, 0)
        r = entry.counts.get(RED, 0)
        if entry.run:
            obs_key = (entry.run, entry.attempt, entry.when)
            prev = self.seen_runs.get(obs_key)
            if prev is None:
                self.seen_runs[obs_key] = (g, r)
                self.green += g
                self.red += r
            else:
                new_g = max(prev[0], g)
                new_r = max(prev[1], r)
                self.green += new_g - prev[0]
                self.red += new_r - prev[1]
                self.seen_runs[obs_key] = (new_g, new_r)
        else:
            self.green += g
            self.red += r
        if entry.when >= self.last_seen:
            self.last_seen = entry.when
            self.sha = entry.sha or self.sha
            self.run = entry.run or self.run
        if entry.read_set:
            if not self.read_set:
                self.read_set = entry.read_set
            if series not in self.blob_series:
                self.blob_series.append(series)


def collect_flaky_records(
    root: Path,
    *,
    leg: str = "",
    store: git.StateStore | None = None,
) -> tuple[tuple[FlakyRecord, ...], str]:
    """Aggregate flaky entries across proved refs and classify active vs resolved.

    Combines ``green`` and ``red`` counts per ``(leg, unit, fingerprint)`` across
    every loaded ``proved/<base>/<leg>`` ref (or local ``proved-local`` when
    ``leg="local"``), so an entry green on ``main`` and red on a branch at the
    same fingerprint surfaces as flaky. When item-level flaky rows exist for a
    ``(leg, step)`` under a package target, the enclosing package-level row is
    suppressed in favor of item-level precision.

    Each flaky record is checked against *root* on disk: item-level entries via
    their recorded `ItemReadSet` blob, unit-level entries via `step_fingerprint`.
    Falls back cleanly to the offline mirror (``proved/main/*``) when origin is
    unreachable.
    """
    from livery.footman import Failed
    from livery.workshop import _steps
    from livery.workshop._ci_context import state_store
    from livery.workshop._packages import discover_packages
    from livery.workshop._phases import PhaseContext
    from livery.workshop._shard import ONE

    target_store = state_store(root) if store is None else store
    leg_filter = leg.strip()
    leg_slug = git.slug(leg_filter) if leg_filter else ""

    def _leg_matches(candidate: str) -> bool:
        return (
            not leg_filter or candidate == leg_filter or git.slug(candidate) == leg_slug
        )

    buckets: dict[tuple[str, str, str], _FlakyBucket] = {}

    def _scan_series(base: str, leg_name: str, series: git.Series) -> str:
        found = series.rows(
            target_store,
            only=lambda name: not name.startswith(READS_PREFIX),
        )
        if found.failed:
            return found.reason
        for raw in found.rows:
            row = UnitRow.from_dict(raw.data)
            for entry in row.entries:
                if not entry.fingerprint:
                    continue
                key = (leg_name, row.unit, entry.fingerprint)
                bucket = buckets.get(key)
                if bucket is None:
                    bucket = _FlakyBucket(
                        unit=row.unit,
                        step=row.step,
                        target=row.target,
                        leg=leg_name,
                        fingerprint=entry.fingerprint,
                    )
                    buckets[key] = bucket
                bucket.add(base, entry, series)
        return ""

    blob_cache: dict[tuple[str, str], ItemReadSet | None] = {}

    def _load_blobs(flaky_buckets: Sequence[_FlakyBucket]) -> None:
        for bucket in flaky_buckets:
            if not bucket.read_set:
                continue
            blob_name = read_set_blob_name(bucket.read_set)
            for series in bucket.blob_series:
                cache_key = (series.ref, bucket.read_set)
                if cache_key in blob_cache:
                    if blob_cache[cache_key] is not None:
                        break
                    continue
                text, why = series.file(target_store, blob_name)
                decoded: ItemReadSet | None = None
                if not why and text is not None:
                    try:
                        blob_data = json.loads(text)
                    except ValueError:
                        blob_data = None
                    if isinstance(blob_data, Mapping):
                        decoded = ItemReadSet.from_dict(blob_data)
                blob_cache[cache_key] = decoded
                if decoded is not None:
                    break

    def _finish_scan(keys: Sequence[tuple[str, ...]]) -> tuple[list[_FlakyBucket], str]:
        for base_key, leg_name in dict.fromkeys(keys):
            if not _leg_matches(leg_name):
                continue
            why = _scan_series(base_key, leg_name, FAMILY.at(base_key, leg_name))
            if why:
                return [], why
        if leg_filter == "local":
            _scan_series("local", "local", LOCAL)
        flaky_list = [b for b in buckets.values() if b.green > 0 and b.red > 0]
        _load_blobs(flaky_list)
        return flaky_list, ""

    flaky_buckets: list[_FlakyBucket] = []
    scan_error = ""
    if leg_filter == "local":
        local_why = _scan_series("local", "local", LOCAL)
        if local_why:
            return (), local_why
        flaky_buckets = [b for b in buckets.values() if b.green > 0 and b.red > 0]
        _load_blobs(flaky_buckets)
    else:
        with git.remote_snapshot(target_store, fetch=(f"{FAMILY.name}/",)):
            listed = FAMILY.listed(target_store)
            if listed is not None:
                flaky_buckets, scan_error = _finish_scan(listed)
        if listed is None:
            with git.fetched_snapshot(target_store):
                mirrored_keys = FAMILY.listed(target_store, MAIN)
                if mirrored_keys is None:
                    return (), "proved: keys could not be listed"
                flaky_buckets, scan_error = _finish_scan(mirrored_keys)
    if scan_error:
        return (), scan_error
    if not flaky_buckets:
        return (), ""

    # Prefer item-level precision when item-level flaky rows exist under a
    # package target for the same (leg, step).
    effective = [
        bucket
        for bucket in flaky_buckets
        if not any(
            other.leg == bucket.leg
            and other.step == bucket.step
            and other.target.startswith(f"{bucket.target}/")
            for other in flaky_buckets
        )
    ]

    file_cache: dict[str, str] = {}
    dir_cache: dict[str, str] = {}
    installed_dists: dict[str, str] | None = None
    tool_versions: dict[str, str] | None = None
    fp_cache: FingerprintContext | None = None
    phase_ctx: PhaseContext | None = None
    computed_fps: dict[tuple[str, str], str] = {}
    head_sha_cached: str | None = None

    def _current_unit_fp(step_name: str, target: str) -> str:
        nonlocal fp_cache, phase_ctx
        key = (step_name, target)
        if key not in computed_fps:
            if fp_cache is None or phase_ctx is None:
                try:
                    packages = discover_packages(root)
                except ValueError:
                    packages = ()
                fp_cache = FingerprintContext.for_root(root, packages)
                phase_ctx = PhaseContext(
                    root=root, packages=packages, trigger="pull-request", shard=ONE
                )
            try:
                record = _steps.step_for(step_name)
            except (KeyError, Failed):
                computed_fps[key] = ""
            else:
                computed_fps[key] = step_fingerprint(
                    record, phase_ctx, target, cache=fp_cache
                )
        return computed_fps[key]

    def _head_sha() -> str:
        nonlocal head_sha_cached
        if head_sha_cached is None:
            try:
                head_sha_cached = git.head_sha(root)
            except git.GitError:
                head_sha_cached = ""
        return head_sha_cached

    records: list[FlakyRecord] = []
    for bucket in effective:
        if bucket.read_set:
            read_set: ItemReadSet | None = None
            for series in bucket.blob_series:
                read_set = blob_cache.get((series.ref, bucket.read_set))
                if read_set is not None:
                    break
            if read_set is None:
                active = False
                reason = "read-set missing"
            else:
                if installed_dists is None:
                    installed_dists = _installed_distributions()
                if tool_versions is None:
                    tool_versions = _read_toolroom_versions(root)
                active, mismatch = _item_read_set_matches_cached(
                    read_set,
                    root,
                    file_cache=file_cache,
                    dir_cache=dir_cache,
                    installed_dists=installed_dists,
                    tool_versions=tool_versions,
                    check_missing_dists=False,
                    item=bucket.target,
                )
                reason = "" if active else mismatch
        else:
            expected_fp = _current_unit_fp(bucket.step, bucket.target)
            if expected_fp:
                active = bucket.fingerprint == expected_fp
                reason = "" if active else "fingerprint moved"
            else:
                head = _head_sha()
                active = bool(head) and bool(bucket.sha) and bucket.sha == head
                reason = "" if active else "fingerprint moved"
        records.append(
            FlakyRecord(
                unit=bucket.unit,
                step=bucket.step,
                target=bucket.target,
                leg=bucket.leg,
                fingerprint=bucket.fingerprint,
                green=bucket.green,
                red=bucket.red,
                last_seen=bucket.last_seen,
                active=active,
                status="active" if active else "resolved",
                reason=reason,
                bases=tuple(sorted(bucket.bases)),
                sha=bucket.sha,
                run=bucket.run,
            )
        )

    records.sort(key=lambda r: (r.unit, r.leg))
    records.sort(key=lambda r: r.last_seen, reverse=True)
    records.sort(key=lambda r: not r.active)
    return tuple(records), ""


def flaky_units(
    root: Path,
    *,
    store: git.StateStore | None = None,
) -> tuple[tuple[tuple[str, str, UnitRow, ReadSetEntry], ...], str]:
    """Every flagged flaky entry (green and red under one fingerprint) across refs."""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    matched: list[tuple[str, str, UnitRow, ReadSetEntry]] = []

    def _scan(base: str, leg: str, series: git.Series) -> str:
        found = series.rows(target_store)
        if found.failed:
            return found.reason
        for raw in found.rows:
            unit_row = UnitRow.from_dict(raw.data)
            for entry in unit_row.entries:
                if entry.flaky:
                    matched.append((base, leg, unit_row, entry))
        return ""

    keys = FAMILY.listed(target_store)
    if keys is None:
        return (), "proved: keys could not be listed"
    for base, leg in keys:
        why = _scan(base, leg, FAMILY.at(base, leg))
        if why:
            return (), why
    _scan("local", "local", LOCAL)
    matched.sort(key=lambda item: (item[3].when, item[0], item[1]), reverse=True)
    return tuple(matched), ""


def flaky_failing_units(
    root: Path,
    head_sha: str,
    *,
    branch: str = "",
    extra_bases: Sequence[str] = (),
    store: git.StateStore | None = None,
) -> tuple[str, ...]:
    """Return failing unit ids for *head_sha* iff every one is flagged flaky.

    Inspects proved rows for *branch* (when given), any *extra_bases* (plus
    member/parent bases from `BatchProvenance` when *branch* names a
    ``livery-queue/*`` branch), and ``main`` under *root*'s state store. A
    unit is failing on *head_sha* when a proved entry records
    ``entry.sha == head_sha`` and ``entry.verdict == "red"``; when item-level
    red rows exist under a package target for the same ``(leg, step)``, the
    enclosing package-level row is judged by those failing items. A failing
    unit is flagged flaky when combined counts across the loaded refs for the
    same ``(leg, unit, fingerprint)`` carry both ``green > 0`` and ``red > 0``.

    Fails closed (returns ``()``) when *head_sha* is empty, the store cannot
    be listed or read, no proved unit recorded a ``red`` verdict on
    *head_sha*, or any failing unit on *head_sha* is not flagged flaky.
    """
    if not head_sha:
        return ()
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    extra_collected: list[str] = list(extra_bases)
    if branch and is_queue_branch(branch):
        try:
            with git.remote_snapshot(target_store, fetch=(QUEUE_BATCHES.name,)):
                prov, why = read_batch_provenance(root, branch, store=target_store)
            if not why and prov is not None:
                extra_collected.extend(prov.lookup_bases())
        except (git.GitError, OSError):
            pass

    bases: tuple[str, ...]
    if branch:
        clean_branch = branch.strip().removeprefix("refs/heads/")
        branch_slug = MAIN if clean_branch == MAIN else git.slug(clean_branch)
        extra_slugs = _normalize_extra_bases(
            extra_collected, exclude=(branch_slug,) if branch_slug != MAIN else ()
        )
        ordered_bases: list[str] = []
        if branch_slug != MAIN:
            ordered_bases.append(branch_slug)
        ordered_bases.extend(extra_slugs)
        ordered_bases.append(MAIN)
        bases = tuple(dict.fromkeys(ordered_bases))
        prefixes = tuple(f"{FAMILY.name}/{base}/" for base in bases)
    elif extra_collected:
        extra_slugs = _normalize_extra_bases(extra_collected)
        bases = (*extra_slugs, MAIN)
        prefixes = tuple(f"{FAMILY.name}/{base}/" for base in bases)
    else:
        bases = ()
        prefixes = (f"{FAMILY.name}/",)

    green_counts: dict[tuple[str, str, str], int] = {}
    red_counts: dict[tuple[str, str, str], int] = {}
    failing: list[tuple[str, str, str, str, str]] = []

    try:
        with git.remote_snapshot(target_store, fetch=prefixes):
            keys: list[tuple[str, ...]] = []
            if bases:
                for base in bases:
                    listed = FAMILY.listed(target_store, base)
                    if listed is None:
                        return ()
                    keys.extend(listed)
            else:
                listed = FAMILY.listed(target_store)
                if listed is None:
                    return ()
                keys.extend(listed)
            if not keys:
                return ()
            for base_key, leg_key_name in dict.fromkeys(keys):
                found = FAMILY.at(base_key, leg_key_name).rows(
                    target_store,
                    only=lambda name: not name.startswith(READS_PREFIX),
                )
                if found.failed:
                    return ()
                for raw in found.rows:
                    row = UnitRow.from_dict(raw.data)
                    for entry in row.entries:
                        counts_key = (leg_key_name, row.unit, entry.fingerprint)
                        green_counts[counts_key] = green_counts.get(
                            counts_key, 0
                        ) + entry.counts.get(GREEN, 0)
                        red_counts[counts_key] = red_counts.get(
                            counts_key, 0
                        ) + entry.counts.get(RED, 0)
                        if entry.sha == head_sha and entry.verdict == RED:
                            failing.append(
                                (
                                    leg_key_name,
                                    row.step,
                                    row.target,
                                    row.unit,
                                    entry.fingerprint,
                                )
                            )
    except (git.GitError, OSError):
        return ()

    if not failing:
        return ()

    effective = [
        item
        for item in failing
        if not any(
            other[0] == item[0]
            and other[1] == item[1]
            and other[2].startswith(f"{item[2]}/")
            for other in failing
        )
    ]
    for leg_key_name, _step, _target, unit, fp in effective:
        counts_key = (leg_key_name, unit, fp)
        if (
            not fp
            or green_counts.get(counts_key, 0) <= 0
            or red_counts.get(counts_key, 0) <= 0
        ):
            return ()

    return tuple(sorted({unit for _leg, _step, _target, unit, _fp in effective}))


def rows_for_run(
    root: Path,
    run_id: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[tuple[tuple[str, str, UnitRow, ReadSetEntry], ...], str]:
    """All ``(base, leg, unit_row, entry)`` records written by *run_id*."""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    keys = FAMILY.listed(target_store)
    if keys is None:
        return (), "proved: keys could not be listed"
    matched: list[tuple[str, str, UnitRow, ReadSetEntry]] = []
    for base, leg in keys:
        found = FAMILY.at(base, leg).rows(target_store)
        if found.failed:
            return (), found.reason
        for raw in found.rows:
            unit_row = UnitRow.from_dict(raw.data)
            for entry in unit_row.entries:
                if entry.run == run_id:
                    matched.append((base, leg, unit_row, entry))
    matched.sort(key=lambda item: (item[0], item[1], item[2].unit))
    return tuple(matched), ""


# --- Shadow reader and differences --------------------------------------------


@dataclass(frozen=True)
class ShadowDiff:
    """One disagreement between today's decision and the proved record.

    Attributes:
        unit: Canonical unit identifier (``<step>@<target>``).
        today: Today's decision for this unit (``run`` or ``skip``).
        proved: What the proved record would decide (``run`` or ``skip``).
        reason: Why the proved record made its decision.
    """

    unit: str
    today: str
    proved: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "proved": self.proved,
            "reason": self.reason,
            "today": self.today,
            "unit": self.unit,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShadowDiff:
        """Deserialize one difference entry."""
        return cls(
            unit=str(data.get("unit", "")),
            today=str(data.get("today", "")),
            proved=str(data.get("proved", "")),
            reason=str(data.get("reason", "")),
        )


@dataclass(frozen=True)
class ShadowReport:
    """Result of comparing today's gate decision with the proved record."""

    checked: int
    would_skip: int
    today_skip: int
    differences: tuple[ShadowDiff, ...]

    def format_lines(self, *, max_items: int = 20) -> list[str]:
        """Concise human-readable lines for gate logs."""
        if not self.differences:
            return [
                f"  proved (shadow): agrees with today"
                f" ({self.checked} unit(s), {self.would_skip} would skip)"
            ]
        lines = [
            f"  proved (shadow): {len(self.differences)} difference(s)"
            f" across {self.checked} unit(s)"
            f" (today skips {self.today_skip}, proved skips {self.would_skip})"
        ]
        for diff in self.differences[:max_items]:
            lines.append(
                f"    {diff.unit}: today={diff.today},"
                f" proved={diff.proved} ({diff.reason})"
            )
        extra = len(self.differences) - max_items
        if extra > 0:
            lines.append(f"    ... and {extra} more")
        return lines


def _entry_platform(entry: ReadSetEntry, row: UnitRow) -> Platform:
    """Platform carried by *entry*, falling back to its containing *row*."""
    return entry.platform if entry.platform is not None else row.platform


def is_proved_unit(
    row: UnitRow | None,
    fingerprint: str,
    platform: Platform,
    *,
    exact_image: bool,
) -> tuple[bool, str]:
    """Whether *row* proves *fingerprint* on *platform*, and the reason.

    Refuses absence, platform mismatch, fingerprint mismatch, flaky units
    (both green and red observed for the same fingerprint), and any
    non-green verdict (``skipped``, ``red``, ``unfinished``).
    """
    if row is None:
        return False, "no row"
    return is_proved_from_rows((row,), fingerprint, platform, exact_image=exact_image)


def is_proved_from_rows(
    rows: Sequence[UnitRow],
    fingerprint: str,
    platform: Platform,
    *,
    exact_image: bool,
    ignore_os: bool = False,
) -> tuple[bool, str]:
    """Whether candidate *rows* for one unit prove *fingerprint* on *platform*.

    Matches each entry's own platform (falling back to the row's platform),
    and combines verdict counts across all matching entries for the same
    fingerprint so a red on one ref and a green on another still surface
    as flaky, while a later ``skipped`` observation never erases an
    existing green proof.
    """
    if not rows:
        return False, "no row"
    platform_entries = [
        entry
        for row in rows
        for entry in row.entries
        if _entry_platform(entry, row).matches(
            platform, exact_image=exact_image, ignore_os=ignore_os
        )
    ]
    if not platform_entries:
        return False, "platform differs"
    matching_entries = [
        entry for entry in platform_entries if entry.fingerprint == fingerprint
    ]
    if not matching_entries:
        return False, "fingerprint changed"
    counts = {
        v: sum(entry.counts.get(v, 0) for entry in matching_entries) for v in VERDICTS
    }
    if counts[GREEN] > 0 and counts[RED] > 0:
        return False, "flaky"
    if counts[GREEN] > 0:
        return True, "proved"
    latest = max(matching_entries, key=lambda entry: entry.when)
    return False, f"verdict is {latest.verdict}"


def lookup_proved_rows(
    root: Path,
    *,
    run: RunContext | None,
    platform: Platform,
    store: git.StateStore | None = None,
    extra_bases: Sequence[str] = (),
) -> tuple[dict[str, list[UnitRow]], str]:
    """Load candidate proved unit rows for *run* (CI) or offline mirror (desk).

    In CI, fetches the branch's leg ref (when not on main), any *extra_bases*
    (including member and parent bases from `BatchProvenance` on synthetic
    ``livery-queue/*`` branches), and main's leg ref in one snapshot. On a
    desk, reads local ``proved-local`` rows and every mirrored ``proved/main/*``
    ref without touching origin.
    """
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    grouped: dict[str, list[UnitRow]] = {}

    def _collect(rows: Sequence[UnitRow]) -> None:
        for row in rows:
            grouped.setdefault(row.unit, []).append(row)

    if run is not None:
        base = leg_base(run)
        leg = leg_key(run)
        resolved_extra = _resolve_extra_bases(
            root, run, extra_bases=extra_bases, store=target_store
        )
        targets: list[tuple[str, str]] = []
        if base != MAIN:
            targets.append((base, leg))
        for eb in resolved_extra:
            if (eb, leg) not in targets:
                targets.append((eb, leg))
        targets.append((MAIN, leg))
        prefixes = tuple(f"{FAMILY.name}/{b}/{lg}" for b, lg in targets)
        with git.remote_snapshot(target_store, fetch=prefixes):
            for b, lg in targets:
                rows, reason = read_unit_rows(root, base=b, leg=lg, store=target_store)
                if reason:
                    return grouped, reason
                _collect(rows)
        return grouped, ""

    # Desk: local rows first, then mirrored proved/main/* refs matching platform.
    local_rows, local_reason = read_unit_rows(root, local=True, store=store)
    if not local_reason:
        _collect(local_rows)

    def _read_main_rows() -> tuple[Sequence[tuple[str, ...]] | None, str]:
        try:
            main_keys: Sequence[tuple[str, ...]] | None = FAMILY.listed(
                target_store, MAIN
            )
        except (OSError, git.GitError):
            return (() if local_rows else None), ""
        if main_keys is None:
            return None, ""
        for key in main_keys:
            found = FAMILY.at(*key).rows(
                target_store, only=lambda name: not name.startswith(READS_PREFIX)
            )
            if found.failed:
                return main_keys, found.reason
            for raw in found.rows:
                row = UnitRow.from_dict(raw.data)
                if any(
                    _entry_platform(entry, row).matches(platform, exact_image=False)
                    for entry in row.entries
                ) or row.platform.matches(platform, exact_image=False):
                    grouped.setdefault(row.unit, []).append(row)
        return main_keys, ""

    with git.remote_snapshot(target_store, quarantine=True):
        main_keys, read_reason = _read_main_rows()
    if main_keys is None and not read_reason:
        with git.fetched_snapshot(target_store):
            main_keys, read_reason = _read_main_rows()
    if read_reason:
        return grouped, read_reason
    if main_keys is None:
        return grouped, "proved mirror unavailable"
    return grouped, ""


def _is_local_base(base_key: str) -> bool:
    """Whether *base_key* identifies rows loaded from ``proved-local``."""
    return base_key in (LOCAL.name, "local")


def lookup_proved_rows_for_decision(
    root: Path,
    *,
    run: RunContext | None,
    platform: Platform,
    store: git.StateStore | None = None,
    extra_bases: Sequence[str] = (),
    platform_independent_steps: Collection[str] = (),
) -> tuple[
    dict[str, list[UnitRow]],
    dict[str, list[tuple[str, UnitRow]]],
    str,
]:
    """Load primary proved rows plus local or lingering branch rows for decision.

    Returns ``(primary_rows_by_unit, branch_rows_by_unit, reason)``.
    On a local desk (``run is None``), ``primary_rows_by_unit`` holds mirrored
    ``proved/main/*`` rows and ``branch_rows_by_unit`` carries ``proved-local``
    rows under ``LOCAL.name`` so a clean local green proof can override a
    historical flaky flag from ``main``. On PR branches and synthetic queue
    branches, ``branch_rows_by_unit`` is empty (and queue branches load
    member/parent proofs via *extra_bases* / `BatchProvenance`). On a ``main``
    CI run, lingering ``proved/<branch>/<leg>`` refs for the same platform leg
    are loaded into ``branch_rows_by_unit`` so main's run can reuse and copy a
    branch's proved rows without re-executing unchanged units.
    """
    from livery.workshop._ci_context import state_store

    if run is None:
        target_store = state_store(root) if store is None else store
        primary: dict[str, list[UnitRow]] = {}
        branch_rows: dict[str, list[tuple[str, UnitRow]]] = {}
        local_rows, local_reason = read_unit_rows(root, local=True, store=store)
        if not local_reason:
            for row in local_rows:
                branch_rows.setdefault(row.unit, []).append((LOCAL.name, row))
        pi_steps = set(platform_independent_steps)

        def _read_main_rows() -> tuple[Sequence[tuple[str, ...]] | None, str]:
            try:
                main_keys: Sequence[tuple[str, ...]] | None = FAMILY.listed(
                    target_store, MAIN
                )
            except (OSError, git.GitError):
                return (() if local_rows else None), ""
            if main_keys is None:
                return None, ""
            for key in main_keys:
                found = FAMILY.at(*key).rows(
                    target_store, only=lambda name: not name.startswith(READS_PREFIX)
                )
                if found.failed:
                    return main_keys, found.reason
                for raw in found.rows:
                    row = UnitRow.from_dict(raw.data)
                    ignore_os = row.step in pi_steps
                    if any(
                        _entry_platform(entry, row).matches(
                            platform, exact_image=False, ignore_os=ignore_os
                        )
                        for entry in row.entries
                    ) or row.platform.matches(
                        platform, exact_image=False, ignore_os=ignore_os
                    ):
                        primary.setdefault(row.unit, []).append(row)
            return main_keys, ""

        with git.remote_snapshot(target_store, quarantine=True):
            main_keys, read_reason = _read_main_rows()
        if main_keys is None and not read_reason:
            with git.fetched_snapshot(target_store):
                main_keys, read_reason = _read_main_rows()
        if read_reason:
            return primary, branch_rows, read_reason
        if main_keys is None:
            return primary, branch_rows, "proved mirror unavailable"
        return primary, branch_rows, ""

    if run.is_fork_pr or leg_base(run) != MAIN:
        found_rows, why = lookup_proved_rows(
            root,
            run=run,
            platform=platform,
            store=store,
            extra_bases=extra_bases,
        )
        return found_rows, {}, why

    target_store = state_store(root) if store is None else store
    leg = leg_key(run)
    primary = {}
    branch_rows = {}
    with git.remote_snapshot(target_store):
        main_rows, why = read_unit_rows(root, base=MAIN, leg=leg, store=target_store)
        if why:
            return primary, branch_rows, why
        for row in main_rows:
            primary.setdefault(row.unit, []).append(row)
        keys = FAMILY.listed(target_store)
        if keys is None:
            return primary, branch_rows, ""
        branch_bases = sorted(b for b, lg in keys if lg == leg and b != MAIN)
        for base_key in branch_bases:
            rows, b_why = read_unit_rows(
                root, base=base_key, leg=leg, store=target_store
            )
            if b_why:
                continue
            for row in rows:
                branch_rows.setdefault(row.unit, []).append((base_key, row))
    return primary, branch_rows, ""


@dataclass(frozen=True)
class UnitDecision:
    """Gate decision computed from the proved record for a set of candidate units.

    Attributes:
        proved: Canonical unit ids proved green and skipped.
        running: ``(record, target, reason)`` tuples for units that must run.
        copied: Observations matched on lingering branch refs during a ``main``
            run, ready to copy onto ``proved/main/<leg>``.
        matched_branches: Sorted branch base keys whose rows supplied ``copied``.
    """

    proved: frozenset[str]
    running: tuple[tuple[StepRecord, str, str], ...]
    copied: tuple[Observation, ...] = ()
    matched_branches: tuple[str, ...] = ()


def decide_units(
    ctx: PhaseContext,
    *,
    candidate_units: Sequence[tuple[StepRecord, str]],
    primary_rows: Mapping[str, Sequence[UnitRow]],
    branch_rows: Mapping[str, Sequence[tuple[str, UnitRow]]] | None = None,
    platform: Platform,
    exact_image: bool,
    fp_cache: FingerprintContext | None = None,
) -> UnitDecision:
    """Decide which *candidate_units* are proved green and which must run."""
    cache = (
        fp_cache
        if fp_cache is not None
        else FingerprintContext.for_root(ctx.root, ctx.packages)
    )
    proved_ids: set[str] = set()
    running: list[tuple[StepRecord, str, str]] = []
    copied: list[Observation] = []
    matched_branches: set[str] = set()
    branches = branch_rows or {}

    for record, target in candidate_units:
        unit = unit_id(record.name, target)
        fp = step_fingerprint(record, ctx, target, cache=cache)
        own = primary_rows.get(unit, ())
        branch_pairs = branches.get(unit, ())
        local_rows = (
            [row for base_key, row in branch_pairs if _is_local_base(base_key)]
            if not exact_image
            else []
        )
        remote_pairs = (
            [
                (base_key, row)
                for base_key, row in branch_pairs
                if not _is_local_base(base_key)
            ]
            if not exact_image
            else list(branch_pairs)
        )
        ignore_os = record.platform_independent
        local_reason = ""
        if local_rows:
            l_ok, local_reason = is_proved_from_rows(
                local_rows,
                fp,
                platform,
                exact_image=False,
                ignore_os=ignore_os,
            )
            if l_ok:
                proved_ids.add(unit)
                continue
            if local_reason in ("flaky", f"verdict is {RED}"):
                running.append((record, target, local_reason))
                continue
        ok, reason = is_proved_from_rows(
            own,
            fp,
            platform,
            exact_image=exact_image,
            ignore_os=ignore_os,
        )
        if ok:
            proved_ids.add(unit)
            continue
        if remote_pairs:
            combined = (*own, *(row for _, row in remote_pairs))
            b_ok, b_reason = is_proved_from_rows(
                combined,
                fp,
                platform,
                exact_image=exact_image,
                ignore_os=ignore_os,
            )
            if b_ok:
                best: tuple[str, UnitRow, ReadSetEntry] | None = None
                for base_key, row in remote_pairs:
                    for entry in row.entries:
                        if entry.fingerprint != fp:
                            continue
                        if not _entry_platform(entry, row).matches(
                            platform,
                            exact_image=exact_image,
                            ignore_os=ignore_os,
                        ):
                            continue
                        if entry.counts.get(GREEN, 0) <= 0:
                            continue
                        if best is None or entry.when > best[2].when:
                            best = (base_key, row, entry)
                if best is not None:
                    base_key, row, entry = best
                    matched_branches.add(base_key)
                    copied.append(
                        Observation(
                            step=record.name,
                            target=target,
                            verdict=GREEN,
                            fingerprint=fp,
                            platform=_entry_platform(entry, row),
                            run=entry.run,
                            sha=entry.sha,
                            branch=entry.branch or base_key,
                            attempt=entry.attempt,
                            trigger=entry.trigger,
                            when=entry.when,
                        )
                    )
                    proved_ids.add(unit)
                    continue
            reason = b_reason
        elif local_rows and not own:
            reason = local_reason
        running.append((record, target, reason))

    return UnitDecision(
        proved=frozenset(proved_ids),
        running=tuple(running),
        copied=tuple(copied),
        matched_branches=tuple(sorted(matched_branches)),
    )


def copy_branch_rows_to_main(
    root: Path,
    *,
    observations: Sequence[Observation],
    leg: str,
    matched_branches: Sequence[str] = (),
    platform: Platform | None = None,
    exact_image: bool = True,
    store: git.StateStore | None = None,
) -> str:
    """Copy matched branch unit rows and item read-sets onto ``proved/main/<leg>``."""
    if not observations and not matched_branches:
        return ""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    all_obs = list(observations)
    with git.remote_snapshot(target_store):
        if matched_branches:
            for base_key in matched_branches:
                series = FAMILY.series(base_key, leg)
                found = series.rows(target_store)
                if found.failed:
                    continue
                blob_cache: dict[str, ItemReadSet | None] = {}
                for raw in found.rows:
                    row = UnitRow.from_dict(raw.data)
                    for entry in row.entries:
                        if not entry.read_set:
                            continue
                        if entry.counts.get(GREEN, 0) <= 0 or entry.flaky:
                            continue
                        entry_plat = _entry_platform(entry, row)
                        if platform is not None and not entry_plat.matches(
                            platform, exact_image=exact_image
                        ):
                            continue
                        if entry.read_set not in blob_cache:
                            text, why = series.file(
                                target_store, read_set_blob_name(entry.read_set)
                            )
                            decoded: ItemReadSet | None = None
                            if not why and text is not None:
                                try:
                                    blob_data = json.loads(text)
                                except ValueError:
                                    blob_data = None
                                if isinstance(blob_data, Mapping):
                                    decoded = ItemReadSet.from_dict(blob_data)
                            blob_cache[entry.read_set] = decoded
                        read_set = blob_cache[entry.read_set]
                        if read_set is None:
                            continue
                        all_obs.append(
                            Observation(
                                step=row.step,
                                target=row.target,
                                verdict=GREEN,
                                fingerprint=entry.fingerprint,
                                platform=entry_plat,
                                run=entry.run,
                                sha=entry.sha,
                                branch=entry.branch or base_key,
                                attempt=entry.attempt,
                                trigger=entry.trigger,
                                when=entry.when,
                                read_set=read_set,
                            )
                        )
        return write_observations(root, all_obs, base=MAIN, leg=leg, store=target_store)


def evaluate_shadow(
    ctx: PhaseContext,
    *,
    today_running: frozenset[str],
    candidate_units: Sequence[tuple[StepRecord, str]],
    rows_by_unit: Mapping[str, Sequence[UnitRow]],
    platform: Platform,
    exact_image: bool,
    fp_cache: FingerprintContext | None = None,
) -> ShadowReport:
    """Compare *today_running* against what *rows_by_unit* would skip."""
    cache = (
        fp_cache
        if fp_cache is not None
        else FingerprintContext.for_root(ctx.root, ctx.packages)
    )
    diffs: list[ShadowDiff] = []
    would_skip = 0
    today_skip = 0
    for record, target in candidate_units:
        unit = unit_id(record.name, target)
        fp = step_fingerprint(record, ctx, target, cache=cache)
        proved, reason = is_proved_from_rows(
            rows_by_unit.get(unit, ()),
            fp,
            platform,
            exact_image=exact_image,
        )
        proved_action = "skip" if proved else "run"
        today_action = "run" if unit in today_running else "skip"
        if proved:
            would_skip += 1
        if today_action == "skip":
            today_skip += 1
        if proved_action != today_action:
            diffs.append(
                ShadowDiff(
                    unit=unit,
                    today=today_action,
                    proved=proved_action,
                    reason=reason,
                )
            )
    return ShadowReport(
        checked=len(candidate_units),
        would_skip=would_skip,
        today_skip=today_skip,
        differences=tuple(diffs),
    )


def write_shadow_report(
    root: Path,
    report: ShadowReport,
    *,
    run: RunContext,
    leg: str,
    trigger: str,
    platform: Platform,
    store: git.StateStore | None = None,
) -> str:
    """Record one CI leg's shadow comparison on ``proved/differences``."""
    from livery.workshop._ci_context import state_store

    if run.is_fork_pr:
        return ""

    target_store = state_store(root) if store is None else store
    attempt_part = f"-{git.slug(run.attempt)}" if run.attempt else ""
    filename = f"{git.slug(run.run_id)}{attempt_part}-{git.slug(leg)}.json"
    branch = run.head_ref or run.ref.removeprefix("refs/heads/")
    payload: dict[str, Any] = {
        "attempt": run.attempt,
        "branch": branch,
        "checked": report.checked,
        "differences": [diff.to_dict() for diff in report.differences],
        "leg": leg,
        "platform": platform.to_dict(),
        "run": run.run_id,
        "sha": run.head_sha,
        "today-skip": report.today_skip,
        "trigger": trigger,
        "would-skip": report.would_skip,
    }
    return SHADOW_DIFFS.put(
        target_store,
        {filename: payload},
        message=f"proved shadow: run {run.run_id} ({leg})",
    )


def read_shadow_differences(
    root: Path,
    *,
    limit: int = 0,
    store: git.StateStore | None = None,
) -> tuple[int, tuple[dict[str, Any], ...], str]:
    """Read shadow comparison rows newest first: ``(total_runs, non_empty, reason)``."""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    found = SHADOW_DIFFS.rows(target_store)
    if found.failed:
        return 0, (), found.reason
    total = len(found.rows)
    non_empty = [dict(row.data) for row in found.rows if row.data.get("differences")]
    if limit > 0:
        non_empty = non_empty[:limit]
    return total, tuple(non_empty), ""


# --- Item-level shadow selection and measures (Phase C3) ---------------------


@dataclass(frozen=True)
class ItemSelection:
    """Shadow (or live) selection verdict for a set of test items.

    Attributes:
        selected: Repository-relative test items that would run.
        skipped: Repository-relative test items proved by existing rows.
        reasons: Per-item explanation (``"proved"`` for skipped items, or the
            first mismatch / refusal reason for selected items).
        fingerprints: Matched proved row fingerprint for each skipped item.
    """

    selected: tuple[str, ...]
    skipped: tuple[str, ...]
    reasons: Mapping[str, str]
    fingerprints: Mapping[str, str] = field(default_factory=dict)


#: Workspace-relative record of which test items actually ran or were skipped
#: via per-item selection during this check leg, cleared at the start of every
#: gate run and read by extensions and metrics after the gate finishes.
RAN_ITEMS_FILE = ".workshop/ran-items.json"

#: Environment variable that disables live per-item selection for a forced
#: measurement pass (for example a coverage top-up over missing parts).
NO_SELECT_VARIABLE = "WORKSHOP_PROVED_NO_SELECT"

_NO_SELECT_LOCK = threading.Lock()
_NO_SELECT_DEPTH = 0


@contextlib.contextmanager
def without_item_selection() -> Generator[None]:
    """Temporarily disable live per-item selection in this process."""
    global _NO_SELECT_DEPTH
    with _NO_SELECT_LOCK:
        _NO_SELECT_DEPTH += 1
    try:
        yield
    finally:
        with _NO_SELECT_LOCK:
            _NO_SELECT_DEPTH -= 1


def item_selection_disabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether live per-item selection is disabled by context or environment."""
    with _NO_SELECT_LOCK:
        if _NO_SELECT_DEPTH > 0:
            return True
    source = os.environ if env is None else env
    return bool(source.get(NO_SELECT_VARIABLE, os.environ.get(NO_SELECT_VARIABLE, "")))


@dataclass(frozen=True)
class RanItems:
    """What per-item test execution ran and skipped during one check leg.

    Attributes:
        ran: Executed test item path to its recorded read-set fingerprint
            (empty string when the item collected no tests).
        skipped: Live-skipped (or carried) test item path to its matched
            proved read-set fingerprint.
        narrowed: Whether live per-item selection skipped at least one test
            item during the gate run.
    """

    ran: Mapping[str, str] = field(default_factory=dict)
    skipped: Mapping[str, str] = field(default_factory=dict)
    narrowed: bool = False


def clear_ran_items(root: Path) -> None:
    """Remove any prior check leg's per-item execution record under *root*."""
    (root / RAN_ITEMS_FILE).unlink(missing_ok=True)


def read_ran_items(root: Path) -> RanItems:
    """Read the per-item execution record under *root*; empty when absent."""
    path = root / RAN_ITEMS_FILE
    if not path.is_file():
        return RanItems()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return RanItems()
    if not isinstance(raw, Mapping):
        return RanItems()
    raw_ran = raw.get("ran")
    raw_skipped = raw.get("skipped")
    ran = (
        {str(k): str(v) for k, v in raw_ran.items()}
        if isinstance(raw_ran, Mapping)
        else {}
    )
    skipped = (
        {str(k): str(v) for k, v in raw_skipped.items()}
        if isinstance(raw_skipped, Mapping)
        else {}
    )
    return RanItems(ran=ran, skipped=skipped, narrowed=bool(raw.get("narrowed", False)))


def record_ran_items(
    root: Path,
    *,
    ran: Mapping[str, str] | None = None,
    skipped: Mapping[str, str] | None = None,
    narrowed: bool = False,
) -> None:
    """Merge *ran*, *skipped*, and *narrowed* into *root*'s ran-items file.

    Items that execute supersede any earlier skipped entry for the same item
    (for example when a top-up pass runs an item that the gate skipped).
    """
    existing = read_ran_items(root)
    merged_ran = {**existing.ran, **(dict(ran) if ran else {})}
    merged_skipped = {
        k: v
        for k, v in {**existing.skipped, **(dict(skipped) if skipped else {})}.items()
        if k not in merged_ran
    }
    payload = {
        "ran": dict(sorted(merged_ran.items())),
        "skipped": dict(sorted(merged_skipped.items())),
        "narrowed": existing.narrowed or narrowed,
    }
    target = root / RAN_ITEMS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def _candidate_row_names(target_units: frozenset[str]) -> frozenset[str]:
    """Candidate unit row filenames on a proved ref for *target_units*."""
    names: set[str] = set()
    for uid in target_units:
        step, sep, target = uid.partition("@")
        if sep:
            names.add(row_name(step, target))
        names.add(f"{git.slug(uid)}.json")
    return frozenset(names)


def _normalize_bound(before: datetime | None) -> datetime | None:
    """Return *before* as a UTC-aware ``datetime``, or ``None``."""
    if before is None:
        return None
    return before if before.tzinfo is not None else before.replace(tzinfo=UTC)


def _entry_before(entry: ReadSetEntry, bound: datetime) -> bool:
    """Whether *entry* was first observed strictly before UTC *bound*."""
    stamp = entry.since or entry.when
    if not stamp:
        return False
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment < bound


def lookup_proved_item_rows(
    root: Path,
    target_units: frozenset[str],
    *,
    run: RunContext | None,
    platform: Platform,
    store: git.StateStore | None = None,
    bases: Sequence[str] | None = None,
    extra_bases: Sequence[str] = (),
    before: datetime | None = None,
) -> tuple[dict[str, list[tuple[UnitRow, dict[str, ItemReadSet]]]], str]:
    """Load candidate proved rows and decoded read-set blobs for *target_units*.

    Uses a two-pass ``only=`` read per ref: pass 1 reads only the candidate
    unit row files matching *target_units* (skipping all ``reads/`` blobs and
    unrelated unit rows), and pass 2 reads only the ``reads/<digest>.json``
    blobs referenced by platform-matching entries of those matched unit rows.
    When *before* is given, retains only entries first observed strictly before
    *before* so shards of a split leg evaluate one consistent snapshot.
    """
    from livery.workshop._ci_context import state_store

    if not target_units:
        return {}, ""
    target_store = state_store(root) if store is None else store
    grouped: dict[str, list[tuple[UnitRow, dict[str, ItemReadSet]]]] = {}
    wanted_rows = _candidate_row_names(target_units)
    bound = _normalize_bound(before)

    def _load_series(series: git.Series, *, filter_platform: bool) -> str:
        found = series.rows(target_store, only=wanted_rows.__contains__)
        if found.failed:
            return found.reason
        matched_rows: list[UnitRow] = []
        needed_blobs: set[str] = set()
        for raw in found.rows:
            row = UnitRow.from_dict(raw.data)
            if row.unit not in target_units:
                continue
            if bound is not None:
                eligible = tuple(e for e in row.entries if _entry_before(e, bound))
                if not eligible:
                    continue
                row = replace(row, entries=eligible)
            if filter_platform and not (
                any(
                    _entry_platform(entry, row).matches(platform, exact_image=False)
                    for entry in row.entries
                )
                or row.platform.matches(platform, exact_image=False)
            ):
                continue
            matched_rows.append(row)
            for entry in row.entries:
                if entry.read_set and _entry_platform(entry, row).matches(
                    platform, exact_image=False
                ):
                    needed_blobs.add(read_set_blob_name(entry.read_set))
        if not matched_rows:
            return ""
        blob_cache: dict[str, ItemReadSet | None] = {}
        if needed_blobs:
            blobs_found = series.rows(target_store, only=needed_blobs.__contains__)
            if blobs_found.failed:
                return blobs_found.reason
            for blob_path, text in blobs_found.blobs.items():
                digest = blob_path.removeprefix(READS_PREFIX).removesuffix(".json")
                decoded: ItemReadSet | None = None
                try:
                    blob_data = json.loads(text)
                except ValueError:
                    blob_data = None
                if isinstance(blob_data, Mapping):
                    decoded = ItemReadSet.from_dict(blob_data)
                blob_cache[digest] = decoded
        for row in matched_rows:
            decoded_map: dict[str, ItemReadSet] = {}
            for entry in row.entries:
                if not entry.read_set:
                    continue
                cached = blob_cache.get(entry.read_set)
                if cached is not None:
                    decoded_map[entry.read_set] = cached
            grouped.setdefault(row.unit, []).append((row, decoded_map))
        return ""

    if run is not None:
        leg = leg_key(run)
        targets: list[tuple[str, str]] = []
        if bases is not None:
            for base_name in bases:
                clean_name = base_name.strip().removeprefix("refs/heads/")
                if not clean_name:
                    continue
                slug_base = MAIN if clean_name == MAIN else git.slug(clean_name)
                if (slug_base, leg) not in targets:
                    targets.append((slug_base, leg))
            for eb in _normalize_extra_bases(extra_bases):
                if (eb, leg) not in targets:
                    targets.append((eb, leg))
        else:
            base = leg_base(run)
            resolved_extra = _resolve_extra_bases(
                root, run, extra_bases=extra_bases, store=target_store
            )
            if base != MAIN:
                targets.append((base, leg))
            for eb in resolved_extra:
                if (eb, leg) not in targets:
                    targets.append((eb, leg))
            targets.append((MAIN, leg))
        prefixes = tuple(f"{FAMILY.name}/{b}/{lg}" for b, lg in targets)
        with git.remote_snapshot(target_store, fetch=prefixes):
            for b, lg in targets:
                why = _load_series(FAMILY.series(b, lg), filter_platform=False)
                if why:
                    return grouped, why
        return grouped, ""

    _load_series(LOCAL, filter_platform=False)
    main_keys = FAMILY.listed(target_store, MAIN)
    if main_keys is None:
        return grouped, "proved mirror unavailable"
    for key in main_keys:
        why = _load_series(FAMILY.at(*key), filter_platform=True)
        if why:
            return grouped, why
    return grouped, ""


def _check_item_proved(
    candidates: Sequence[tuple[UnitRow, Mapping[str, ItemReadSet]]],
    root: Path,
    platform: Platform,
    *,
    exact_image: bool,
    file_cache: dict[str, str] | None = None,
    dir_cache: dict[str, str] | None = None,
    piece_cache: dict[tuple[str, str], str] | None = None,
    digesters: Mapping[str, PieceDigester] | None = None,
    installed_dists: Mapping[str, str] | None = None,
    tool_versions: Mapping[str, str] | None = None,
    check_missing_dists: bool = True,
    item: str = "",
    unrecorded_fallback: str | None = None,
    packages: Sequence[Package] | None = None,
    workspace_files: Sequence[str] | None = None,
    fallback_cache: dict[str, str] | None = None,
    before: datetime | None = None,
) -> tuple[bool, str, str]:
    """Check *candidates* for a test item; returns ``(proved, reason, fingerprint)``."""
    if not candidates:
        return False, "no row", ""
    bound = _normalize_bound(before)
    matched_entries: list[tuple[ReadSetEntry, ItemReadSet | None]] = []
    for row, read_sets in candidates:
        for entry in row.entries:
            if bound is not None and not _entry_before(entry, bound):
                continue
            if _entry_platform(entry, row).matches(platform, exact_image=exact_image):
                rs = read_sets.get(entry.read_set) if entry.read_set else None
                matched_entries.append((entry, rs))
    if not matched_entries:
        return False, "platform differs", ""

    by_fp: dict[str, list[tuple[ReadSetEntry, ItemReadSet | None]]] = {}
    for entry, rs in matched_entries:
        by_fp.setdefault(entry.fingerprint, []).append((entry, rs))

    ordered_fps = sorted(
        by_fp.items(),
        key=lambda pair: (
            max(
                ((e.since or e.when) if bound is not None else e.when)
                for e, _ in pair[1]
            ),
            pair[0],
        ),
        reverse=True,
    )
    f_cache = {} if file_cache is None else file_cache
    d_cache = {} if dir_cache is None else dir_cache
    first_reason = ""
    saw_green = False
    matched_green_fp = ""
    matched_red = False
    for fp, group in ordered_fps:
        counts = {
            v: sum(entry.counts.get(v, 0) for entry, _ in group) for v in VERDICTS
        }
        read_set = next((rs for _, rs in group if rs is not None), None)
        if counts[GREEN] > 0:
            saw_green = True
        if counts[GREEN] > 0 and counts[RED] > 0:
            first_reason = first_reason or "flaky"
            if (
                read_set is not None
                and _item_read_set_matches_cached(
                    read_set,
                    root,
                    file_cache=f_cache,
                    dir_cache=d_cache,
                    installed_dists=installed_dists,
                    tool_versions=tool_versions,
                    check_missing_dists=check_missing_dists,
                    item=item,
                    unrecorded_fallback=unrecorded_fallback,
                    packages=packages,
                    workspace_files=workspace_files,
                    fallback_cache=fallback_cache,
                )[0]
            ):
                matched_red = True
            continue
        if counts[RED] > 0:
            if (
                read_set is not None
                and _item_read_set_matches_cached(
                    read_set,
                    root,
                    file_cache=f_cache,
                    dir_cache=d_cache,
                    installed_dists=installed_dists,
                    tool_versions=tool_versions,
                    check_missing_dists=check_missing_dists,
                    item=item,
                    unrecorded_fallback=unrecorded_fallback,
                    packages=packages,
                    workspace_files=workspace_files,
                    fallback_cache=fallback_cache,
                )[0]
            ):
                matched_red = True
            continue
        if counts[GREEN] == 0:
            continue
        if read_set is None:
            first_reason = first_reason or "no read-set"
            continue
        ok, mismatch = _item_read_set_matches_cached(
            read_set,
            root,
            file_cache=f_cache,
            dir_cache=d_cache,
            piece_cache=piece_cache,
            digesters=digesters,
            installed_dists=installed_dists,
            tool_versions=tool_versions,
            check_missing_dists=check_missing_dists,
            item=item,
            unrecorded_fallback=unrecorded_fallback,
            packages=packages,
            workspace_files=workspace_files,
            fallback_cache=fallback_cache,
        )
        if ok:
            if not matched_green_fp:
                matched_green_fp = fp
        else:
            first_reason = first_reason or mismatch

    if matched_green_fp and matched_red:
        return False, "flaky", ""
    if matched_green_fp:
        return True, "proved", matched_green_fp
    if not saw_green:
        latest = max((entry for entry, _ in matched_entries), key=lambda e: e.when)
        return False, f"verdict is {latest.verdict}", ""
    return False, first_reason or "changed", ""


def is_item_proved(
    candidates: Sequence[tuple[UnitRow, Mapping[str, ItemReadSet]]],
    root: Path,
    platform: Platform,
    *,
    exact_image: bool,
    file_cache: dict[str, str] | None = None,
    dir_cache: dict[str, str] | None = None,
    installed_dists: Mapping[str, str] | None = None,
    tool_versions: Mapping[str, str] | None = None,
    check_missing_dists: bool = True,
    item: str = "",
    unrecorded_fallback: str | None = None,
    packages: Sequence[Package] | None = None,
    before: datetime | None = None,
) -> tuple[bool, str]:
    """Whether *candidates* prove a test item on *root* and *platform*.

    Refuses absence, platform mismatch, flaky fingerprints (both green and
    red observed across refs), missing read-sets, unrecorded read-sets whose
    coarse fallback does not match (or is empty / under ``"never"``),
    non-green verdicts, and any changed file, created absent path, modified
    listed directory, moved third-party distribution, or moved native tool pin.
    """
    proved, reason, _fp = _check_item_proved(
        candidates,
        root,
        platform,
        exact_image=exact_image,
        file_cache=file_cache,
        dir_cache=dir_cache,
        installed_dists=installed_dists,
        tool_versions=tool_versions,
        check_missing_dists=check_missing_dists,
        item=item,
        unrecorded_fallback=unrecorded_fallback,
        packages=packages,
        before=before,
    )
    return proved, reason


def _is_sharded_leg(leg: str) -> bool:
    """Whether *leg* carries a multi-shard suffix (``1of3``, ``2of4``, ...)."""
    from livery.workshop._shard import ONE, shard_of

    try:
        return shard_of(leg) != ONE
    except ValueError:
        return False


def _platform_for_leg(root: Path, leg: str) -> Platform:
    """Derive a planning ``Platform`` (os, empty image, interpreter) for *leg*."""
    from livery.workshop._contract import read_contract
    from livery.workshop._runners import (
        KNOWN_OS_FAMILIES,
        platform_runners,
        runner_of_leg,
        runner_os_family,
    )
    from livery.workshop._shard import platform_leg

    base = platform_leg(leg)
    known = _known_runners_for_root(root)
    runner = runner_of_leg(base, known)
    if not runner:
        return current_platform(leg)
    ver = ""
    for prefix in ("test-", "suite-"):
        head = f"{prefix}{runner}-"
        if base.startswith(head):
            ver = base[len(head) :]
            break
    os_label = runner
    if Platform(os=runner, image="", python=ver).os_family not in KNOWN_OS_FAMILIES:
        mapping: Mapping[str, tuple[str, ...]] | None = None
        if (root / "workshop.toml").is_file():
            try:
                mapping = platform_runners(read_contract(root))
            except (ValueError, OSError):
                mapping = None
        family = runner_os_family(runner, mapping)
        if family:
            os_label = family
    return Platform(os=os_label, image="", python=ver)


def shadow_select_items(
    root: Path,
    items: Sequence[str],
    *,
    step: str,
    run: RunContext | None = None,
    store: git.StateStore | None = None,
    exact_image: bool | None = None,
    platform: Platform | None = None,
    check_missing_dists: bool = True,
    bases: Sequence[str] | None = None,
    extra_bases: Sequence[str] = (),
    before: datetime | None = None,
    file_cache: dict[str, str] | None = None,
    dir_cache: dict[str, str] | None = None,
    installed_dists: Mapping[str, str] | None = None,
    unrecorded_fallback: str | None = None,
    packages: Sequence[Package] | None = None,
) -> tuple[ItemSelection, str]:
    """Compute which *items* existing proved rows would select or skip.

    Fails open on store errors (selecting every item) while returning the
    reason string so callers can log it without failing the run.
    """
    from livery.workshop._ci_context import run_context

    normalized = tuple(dict.fromkeys(_normalize_relpath(item) for item in items))
    if not normalized:
        return ItemSelection(selected=(), skipped=(), reasons={}), ""
    active_run = run_context() if run is None else run
    plat = (
        platform
        if platform is not None
        else current_platform(active_run.leg if active_run is not None else "")
    )
    has_pinned_scope = bool(os.environ.get("WORKSHOP_PINNED_SCOPE", "").strip())
    strict = (
        (
            active_run is not None
            and not _is_sharded_leg(active_run.leg)
            and not has_pinned_scope
        )
        if exact_image is None
        else exact_image
    )
    target_units = frozenset(unit_id(step, item) for item in normalized)
    rows_by_unit, why = lookup_proved_item_rows(
        root,
        target_units,
        run=active_run,
        platform=plat,
        store=store,
        bases=bases,
        extra_bases=extra_bases,
        before=before,
    )
    if why:
        return (
            ItemSelection(
                selected=normalized,
                skipped=(),
                reasons=dict.fromkeys(normalized, why),
            ),
            why,
        )
    files_memo = {} if file_cache is None else file_cache
    dirs_memo = {} if dir_cache is None else dir_cache
    pieces_memo: dict[tuple[str, str], str] = {}
    has_pieces = any(
        bool(rs.pieces)
        for cands in rows_by_unit.values()
        for _row, rs_map in cands
        for rs in rs_map.values()
    )
    digesters_memo: Mapping[str, PieceDigester] = (
        workspace_piece_digesters(root) if has_pieces else {}
    )
    dists_memo = (
        _installed_distributions() if installed_dists is None else installed_dists
    )
    tools_memo = _read_toolroom_versions(root)
    fallback_mode = (
        unrecorded_fallback_mode(root)
        if unrecorded_fallback is None
        else unrecorded_fallback
    )
    has_unrecorded = any(
        rs.unrecorded and bool(rs.fallback_fingerprint)
        for cands in rows_by_unit.values()
        for _row, rs_map in cands
        for rs in rs_map.values()
    )
    pkgs_memo: tuple[Package, ...] | None = None
    ws_files_memo: tuple[str, ...] | None = None
    fallback_memo: dict[str, str] = {}
    if has_unrecorded and fallback_mode != "never":
        if packages is not None:
            pkgs_memo = tuple(packages)
        else:
            from livery.workshop._packages import (
                discover_packages,
                is_sparse_checkout,
                package_roots,
            )

            if any(
                (root / pkg_root).is_dir() for pkg_root in package_roots(root)
            ) or is_sparse_checkout(root):
                try:
                    pkgs_memo = discover_packages(root)
                except (ValueError, OSError):
                    pkgs_memo = ()
            else:
                pkgs_memo = ()
        ws_files_memo = _workspace_nonignored_files(root)
    selected: list[str] = []
    skipped: list[str] = []
    reasons: dict[str, str] = {}
    fingerprints: dict[str, str] = {}
    for item in normalized:
        proved, reason, fp = _check_item_proved(
            rows_by_unit.get(unit_id(step, item), ()),
            root,
            plat,
            exact_image=strict,
            file_cache=files_memo,
            dir_cache=dirs_memo,
            piece_cache=pieces_memo,
            digesters=digesters_memo,
            installed_dists=dists_memo,
            tool_versions=tools_memo,
            check_missing_dists=check_missing_dists,
            item=item,
            unrecorded_fallback=fallback_mode,
            packages=pkgs_memo,
            workspace_files=ws_files_memo,
            fallback_cache=fallback_memo,
            before=before,
        )
        reasons[item] = reason
        if proved:
            skipped.append(item)
            fingerprints[item] = fp
        else:
            selected.append(item)
    return (
        ItemSelection(
            selected=tuple(selected),
            skipped=tuple(skipped),
            reasons=reasons,
            fingerprints=fingerprints,
        ),
        "",
    )


def proved_item_keys(
    root: Path,
    items: Sequence[str],
    *,
    step: str,
    run: RunContext | None = None,
    store: git.StateStore | None = None,
    exact_image: bool | None = None,
    platform: Platform | None = None,
    check_missing_dists: bool | None = None,
    bases: Sequence[str] | None = None,
    extra_bases: Sequence[str] = (),
    before: datetime | None = None,
    planning: bool = False,
    file_cache: dict[str, str] | None = None,
    dir_cache: dict[str, str] | None = None,
    installed_dists: Mapping[str, str] | None = None,
    unrecorded_fallback: str | None = None,
    packages: Sequence[Package] | None = None,
) -> tuple[dict[str, str], str]:
    """Return the canonical proved validity key per proved item in *items*.

    Evaluates bounded ``proved/<base>/<leg>`` rows through `shadow_select_items`
    so test selection and per-item part stores agree on one validity key per
    item. When *before* is omitted on a sharded check leg, bounds reads to
    [livery.workshop.checkout_time][] so every shard observes one snapshot.
    When *planning* is true, derives the target platform from ``run.leg`` with
    ``exact_image=False`` and skips host-only distribution checks when the
    target OS family differs from the planning host.
    """
    from livery.workshop._ci_context import run_context
    from livery.workshop._shard import checkout_time

    if not items:
        return {}, ""
    active_run = run_context() if run is None else run
    target_platform: Platform | None
    if planning:
        resolved_platform = (
            platform
            if platform is not None
            else (
                _platform_for_leg(root, active_run.leg)
                if active_run is not None and active_run.leg
                else current_platform()
            )
        )
        target_platform = resolved_platform
        strict: bool | None = False if exact_image is None else exact_image
        check_dists = (
            resolved_platform.os_family == current_platform().os_family
            if check_missing_dists is None
            else check_missing_dists
        )
    else:
        target_platform = platform
        strict = exact_image
        check_dists = True if check_missing_dists is None else check_missing_dists
    effective_before = before
    if (
        effective_before is None
        and active_run is not None
        and _is_sharded_leg(active_run.leg)
    ):
        try:
            effective_before = checkout_time(root)
        except git.GitError:
            effective_before = None
    selection, why = shadow_select_items(
        root,
        items,
        step=step,
        run=active_run,
        store=store,
        exact_image=strict,
        platform=target_platform,
        check_missing_dists=check_dists,
        bases=bases,
        extra_bases=extra_bases,
        before=effective_before,
        file_cache=file_cache,
        dir_cache=dir_cache,
        installed_dists=installed_dists,
        unrecorded_fallback=unrecorded_fallback,
        packages=packages,
    )
    return dict(selection.fingerprints), why


def spool_selection_measure(
    root: Path, row_file: str, payload: Mapping[str, Any]
) -> None:
    """Merge *row_file* into ``LEG_SPOOL / MEASURES_SPOOL_FILE`` for gate flush.

    Keeps ``check`` legs read-only by carrying selection measures in the
    ephemeral leg artifact so the ``gate`` job flushes all legs in one batch.
    """
    from livery.workshop._metrics import LEG_SPOOL, leave_leg_file

    spool_path = root / LEG_SPOOL / MEASURES_SPOOL_FILE
    rows: dict[str, dict[str, Any]] = {}
    if spool_path.is_file():
        try:
            existing = json.loads(spool_path.read_text("utf-8"))
        except (OSError, ValueError):
            existing = {}
        if isinstance(existing, dict) and isinstance(existing.get("rows"), dict):
            for name, raw in existing["rows"].items():
                if isinstance(name, str) and isinstance(raw, dict):
                    rows[name] = dict(raw)
    rows[row_file] = dict(payload)
    leave_leg_file(root, MEASURES_SPOOL_FILE, {"rows": rows})


def record_selection_measure(
    root: Path,
    *,
    run: RunContext,
    selection: ItemSelection,
    durations: Mapping[str, float],
    step: str,
    trigger: str = "",
    store: git.StateStore | None = None,
) -> str:
    """Record one ``selected`` share measure row in `MEASURES` for a CI leg.

    Inside CI gate/merge ``check`` legs (without an explicit *store*), spools
    the row into the leg bundle so ``check`` stays read-only and ``gate``
    flushes every leg's rows in one batched push.
    """
    from livery.workshop._ci_context import TRIGGER_VARIABLE, state_store

    if run.is_fork_pr:
        return ""

    total_items = len(selection.selected) + len(selection.skipped)
    if total_items == 0:
        return ""
    selected_items = len(selection.selected)
    skipped_items = len(selection.skipped)
    selected_seconds = sum(
        float(durations.get(item, 0.0)) for item in selection.selected
    )
    skipped_seconds = sum(float(durations.get(item, 0.0)) for item in selection.skipped)
    total_seconds = selected_seconds + skipped_seconds
    items_ratio = round(selected_items / total_items, 4)
    seconds_ratio = (
        round(selected_seconds / total_seconds, 4)
        if total_seconds > 0.0
        else items_ratio
    )
    reason_counts: dict[str, int] = {}
    for item in selection.selected:
        cause = selection.reasons.get(item, "unknown")
        reason_counts[cause] = reason_counts.get(cause, 0) + 1
    top_reasons = dict(
        sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    )
    leg = run.leg or "check"
    branch = run.head_ref or run.ref.removeprefix("refs/heads/")
    row_file = f"{run.run_id}-{git.slug(leg)}.json"
    payload: dict[str, Any] = {
        "branch": branch,
        "items-ratio": items_ratio,
        "items-selected": selected_items,
        "items-skipped": skipped_items,
        "items-total": total_items,
        "leg": leg,
        "measure": "selected",
        "reasons": top_reasons,
        "run": run.run_id,
        "schema": SCHEMA,
        "seconds-ratio": seconds_ratio,
        "seconds-selected": round(selected_seconds, 2),
        "seconds-skipped": round(skipped_seconds, 2),
        "seconds-total": round(total_seconds, 2),
        "sha": run.head_sha,
        "step": step,
        "trigger": trigger,
        "when": datetime.now(UTC).isoformat(),
    }
    point = trigger or os.environ.get(TRIGGER_VARIABLE, "pull-request")
    if store is None and point in ("pull-request", "merge", "audit"):
        spool_selection_measure(root, row_file, payload)
        return ""
    target_store = state_store(root) if store is None else store
    return MEASURES.put(
        target_store,
        {row_file: payload},
        message=f"measures: selected {selected_items}/{total_items} on {leg}",
    )


def read_measures(
    root: Path,
    *,
    measure: str = "",
    limit: int = 0,
    store: git.StateStore | None = None,
) -> tuple[tuple[dict[str, Any], ...], str]:
    """Read measure rows newest first from `MEASURES`."""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    found = MEASURES.rows(target_store)
    if found.failed:
        return (), found.reason
    rows = [
        dict(row.data)
        for row in found.rows
        if not measure or row.data.get("measure") == measure
    ]
    if limit > 0:
        rows = rows[:limit]
    return tuple(rows), ""


# --- Escape audit and automatic fallback to whole runs (Phase C6) ------------


@dataclass(frozen=True)
class Escape:
    """One test item proved green by its row that failed during a scheduled audit.

    Attributes:
        unit: Canonical unit identifier (``<step>@<item>``).
        item: Repository-relative test file path.
        package: Owning package path (or ``"."`` for workspace tests).
        changed_files: Repository-relative files changed since ``proved_sha``.
        proved_sha: Commit SHA of the row that proved the item.
        proved_run: Forge run id of the proving row.
        audit_sha: Commit SHA of the audit run that caught the escape.
        audit_run: Forge run id of the audit run.
        leg: Platform leg label of the audit run.
        contract_digest: SHA-256 of ``<package>/workshop.toml`` at audit time;
            changing the contract (to declare ``[tests] reads``) clears the block.
        item_digest: SHA-256 of *item* at audit time; fixing *item* clears the block.
        when: ISO 8601 UTC timestamp of the audit run.
        resolved: Whether this escape has been explicitly marked resolved.
    """

    unit: str
    item: str
    package: str
    changed_files: tuple[str, ...]
    proved_sha: str = ""
    proved_run: str = ""
    audit_sha: str = ""
    audit_run: str = ""
    leg: str = ""
    contract_digest: str = ""
    item_digest: str = ""
    when: str = ""
    resolved: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        return {
            "audit-run": self.audit_run,
            "audit-sha": self.audit_sha,
            "changed-files": list(self.changed_files),
            "contract-digest": self.contract_digest,
            "item": self.item,
            "item-digest": self.item_digest,
            "leg": self.leg,
            "package": self.package,
            "proved-run": self.proved_run,
            "proved-sha": self.proved_sha,
            "resolved": self.resolved,
            "unit": self.unit,
            "when": self.when,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Escape:
        """Deserialize from a stored escape row."""
        raw_changed = data.get("changed-files")
        changed = (
            tuple(str(p) for p in raw_changed) if isinstance(raw_changed, list) else ()
        )
        return cls(
            unit=str(data.get("unit", "")),
            item=str(data.get("item", "")),
            package=str(data.get("package", "")),
            changed_files=changed,
            proved_sha=str(data.get("proved-sha", "")),
            proved_run=str(data.get("proved-run", "")),
            audit_sha=str(data.get("audit-sha", "")),
            audit_run=str(data.get("audit-run", "")),
            leg=str(data.get("leg", "")),
            contract_digest=str(data.get("contract-digest", "")),
            item_digest=str(data.get("item-digest", "")),
            when=str(data.get("when", "")),
            resolved=bool(data.get("resolved", False)),
        )


def _changed_since_sha(root: Path, since_sha: str) -> tuple[str, ...]:
    """Sorted repository-relative files changed between *since_sha* and ``HEAD``."""
    if not since_sha:
        return ()
    completed = git.call(root, "diff", "--name-only", f"{since_sha}..HEAD")
    if completed.code != 0:
        return ()
    return tuple(
        sorted(
            {
                _normalize_relpath(line.strip())
                for line in completed.stdout.splitlines()
                if line.strip()
            }
        )
    )


def _owner_package_path(item: str, packages: Sequence[Package]) -> str:
    """Longest matching package path for *item*, or ``"."``."""
    norm = _normalize_relpath(item)
    best = ""
    for pkg in packages:
        if norm.startswith(pkg.path + "/") and len(pkg.path) > len(best):
            best = pkg.path
    return best or "."


def detect_item_escapes(
    root: Path,
    *,
    step: str,
    selection: ItemSelection,
    red_items: Sequence[str],
    packages: Sequence[Package] = (),
    run: RunContext | None = None,
    store: git.StateStore | None = None,
) -> tuple[Escape, ...]:
    """Return `Escape` rows for any *red_items* that *selection* marked proved."""
    from livery.workshop._ci_context import run_context

    skipped = set(selection.skipped)
    escaped_items = [
        norm for item in red_items if (norm := _normalize_relpath(item)) in skipped
    ]
    if not escaped_items:
        return ()
    active_run = run_context() if run is None else run
    plat = current_platform(active_run.leg if active_run is not None else "")
    target_units = frozenset(unit_id(step, item) for item in escaped_items)
    rows_by_unit, _why = lookup_proved_item_rows(
        root, target_units, run=active_run, platform=plat, store=store
    )
    audit_sha = active_run.head_sha if active_run is not None else ""
    if not audit_sha:
        try:
            audit_sha = git.head_sha(root)
        except git.GitError:
            audit_sha = ""
    audit_run = active_run.run_id if active_run is not None else ""
    leg = active_run.leg if active_run is not None else "local"
    now = datetime.now(UTC).isoformat(timespec="microseconds")

    found: list[Escape] = []
    for item in escaped_items:
        u_id = unit_id(step, item)
        proved_sha = ""
        proved_run = ""
        best_when = ""
        for row, _rs in rows_by_unit.get(u_id, ()):
            for entry in row.entries:
                if entry.counts.get(GREEN, 0) > 0 and entry.when >= best_when:
                    best_when = entry.when
                    proved_sha = entry.sha
                    proved_run = entry.run
        changed = _changed_since_sha(root, proved_sha)
        pkg_path = _owner_package_path(item, packages)
        contract_rel = (
            "workshop.toml"
            if pkg_path in (".", "tests")
            else f"{pkg_path}/workshop.toml"
        )
        contract_digest = _file_digest(root, contract_rel)
        found.append(
            Escape(
                unit=u_id,
                item=item,
                package=pkg_path,
                changed_files=changed,
                proved_sha=proved_sha,
                proved_run=proved_run,
                audit_sha=audit_sha,
                audit_run=audit_run,
                leg=leg,
                contract_digest=contract_digest,
                item_digest=_file_digest(root, item),
                when=now,
            )
        )
    return tuple(found)


def spool_escapes(root: Path, new_rows: Mapping[str, Mapping[str, Any]]) -> None:
    """Merge *new_rows* into ``LEG_SPOOL / ESCAPES_SPOOL_FILE`` for verdict flush."""
    from livery.workshop._metrics import LEG_SPOOL, leave_leg_file

    spool_path = root / LEG_SPOOL / ESCAPES_SPOOL_FILE
    rows: dict[str, dict[str, Any]] = {}
    if spool_path.is_file():
        try:
            existing = json.loads(spool_path.read_text("utf-8"))
        except (OSError, ValueError):
            existing = {}
        if isinstance(existing, dict) and isinstance(existing.get("rows"), dict):
            for name, raw in existing["rows"].items():
                if isinstance(name, str) and isinstance(raw, dict):
                    rows[name] = dict(raw)
    for name, payload in new_rows.items():
        rows[name] = dict(payload)
    leave_leg_file(root, ESCAPES_SPOOL_FILE, {"rows": rows})


def record_escapes(
    root: Path,
    escapes: Sequence[Escape],
    *,
    local: bool = False,
    store: git.StateStore | None = None,
) -> str:
    """Write *escapes* to `ESCAPES` (CI) or `LOCAL_ESCAPES` (desk/local)."""
    if not escapes:
        return ""
    from livery.workshop._ci_context import TRIGGER_VARIABLE, run_context, state_store

    active_run = run_context()
    rows: dict[str, dict[str, Any]] = {}
    for idx, esc in enumerate(escapes):
        run_part = git.slug(esc.audit_run or esc.audit_sha[:12] or "local")
        fname = (
            f"{run_part}-{git.slug(esc.leg or 'local')}-{git.slug(esc.item)}-{idx}.json"
        )
        rows[fname] = esc.to_dict()
    if (
        store is None
        and not local
        and active_run is not None
        and os.environ.get(TRIGGER_VARIABLE) in ("pull-request", "merge", "audit")
    ):
        if not active_run.is_fork_pr:
            spool_escapes(root, rows)
        return ""
    target_store = state_store(root) if store is None else store
    series = LOCAL_ESCAPES if (local or active_run is None) else ESCAPES
    return series.put(
        target_store,
        rows,
        message=f"proved escapes: {len(rows)} escape(s)",
    )


def read_escapes(
    root: Path,
    *,
    limit: int = 0,
    store: git.StateStore | None = None,
) -> tuple[tuple[Escape, ...], str]:
    """Read recorded escapes newest first from `ESCAPES` and `LOCAL_ESCAPES`."""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    collected: list[Escape] = []
    remote_found = ESCAPES.rows(target_store)
    if not remote_found.failed:
        collected.extend(Escape.from_dict(r.data) for r in remote_found.rows)
    local_found = LOCAL_ESCAPES.rows(target_store)
    if not local_found.failed:
        collected.extend(Escape.from_dict(r.data) for r in local_found.rows)
    if remote_found.failed and local_found.failed:
        return (), remote_found.reason
    collected.sort(key=lambda e: e.when, reverse=True)
    if limit > 0:
        collected = collected[:limit]
    return tuple(collected), ""


def active_escaped_packages(
    root: Path,
    *,
    store: git.StateStore | None = None,
) -> tuple[frozenset[str], str]:
    """Packages put back to whole runs due to an unaddressed recorded escape.

    An escape stays active until the package's contract (``[tests] reads``)
    or the escaped test item itself changes on disk, or the row is marked
    resolved.
    """
    escapes, why = read_escapes(root, store=store)
    if why:
        return frozenset(), why
    blocked: set[str] = set()
    for esc in escapes:
        if esc.resolved or not esc.package:
            continue
        contract_rel = (
            "workshop.toml"
            if esc.package in (".", "tests")
            else f"{esc.package}/workshop.toml"
        )
        contract_still_same = (
            not esc.contract_digest
            or _file_digest(root, contract_rel) == esc.contract_digest
        )
        item_still_same = (
            not esc.item_digest or _file_digest(root, esc.item) == esc.item_digest
        )
        if contract_still_same and item_still_same:
            blocked.add(esc.package)
    return frozenset(blocked), ""


# --- Step fingerprinting ------------------------------------------------------


def _read_toolroom_versions(root: Path) -> dict[str, str]:
    """Pinned tool versions (and graph digests) from ``toolroom.lock``."""
    lock = root / "toolroom.lock"
    if not lock.is_file():
        return {}
    try:
        data = tomllib.loads(lock.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return {}
    tools_table = data.get("tools")
    if not isinstance(tools_table, dict):
        return {}
    out: dict[str, str] = {}
    for name, entry in tools_table.items():
        if not isinstance(entry, dict):
            continue
        version = str(entry.get("version", ""))
        graph = entry.get("graph")
        digest = str(graph.get("digest", "")) if isinstance(graph, dict) else ""
        out[str(name)] = f"{version}:{digest}" if digest else version
    return out


# `_file_digest` is re-exported from `livery.workshop._footprint` above.


#: Path categories of an upstream dependency that cannot affect downstream units.
_DEP_IGNORED_CATEGORIES: frozenset[str] = frozenset(
    {"test", "example", "prose", "site", "readme", "nav", "asset", "notes"}
)

#: Package-root metadata files under an upstream dependency that downstream
#: consumers never import, compile, or execute against.
_DEP_IGNORED_CONFIG_NAMES: frozenset[str] = frozenset(
    {
        "LICENSE",
        RENDERED_MANIFEST,
        ".gitignore",
        ".gitattributes",
    }
)


def _is_ignored_dep_config(rel_in_dep: str) -> bool:
    """Whether a ``configuration``-categorised file in an upstream dep is prose/meta."""
    return (
        rel_in_dep.endswith(".md")
        or rel_in_dep.startswith("notes/")
        or rel_in_dep in _DEP_IGNORED_CONFIG_NAMES
    )


#: Pattern extracting the leading distribution name from a PEP 508 requirement.
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _norm_dist_name(name: str) -> str:
    """Normalize a Python distribution name to PEP 503 lowercase-hyphen form."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_dist_name(spec: str) -> str:
    """Normalized leading distribution name of a PEP 508 requirement, or empty."""
    match = _REQ_NAME_RE.match(spec)
    return _norm_dist_name(match.group(1)) if match else ""


def _is_workspace_source(value: Any) -> bool:
    """Whether a ``[tool.uv.sources]`` entry points at a workspace member."""
    if isinstance(value, Mapping):
        return value.get("workspace") is True
    if isinstance(value, list):
        return any(
            isinstance(item, Mapping) and item.get("workspace") is True
            for item in value
        )
    return False


def _lock_nodes_digest(settings: Mapping[str, Any], nodes: frozenset[Node]) -> str:
    """Deterministic SHA-256 digest of lock settings and resolved package nodes."""
    payload = {
        "nodes": sorted(nodes),
        "settings": settings,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _filter_root_pyproject(
    data: Mapping[str, Any],
    *,
    closure_paths: frozenset[str],
    closure_names: frozenset[str],
    all_member_names: frozenset[str],
) -> dict[str, Any]:
    """Return *data* with unrelated workspace member entries stripped.

    Preserves ``[project]``, global ``[tool.uv]`` settings, non-member entries
    in ``[tool.uv.sources]``, ``[tool.uv].exclude-newer-package``, and
    ``[dependency-groups].dev``, ``[dependency-groups].docs``,
    ``[tool.footman]``, user-edited ``[tool.*]`` tables, and every entry
    belonging to *closure_paths* or *closure_names*.
    """
    workspace_dists: set[str] = set(all_member_names)
    raw_tool = data.get("tool")
    if isinstance(raw_tool, Mapping):
        raw_uv = raw_tool.get("uv")
        if isinstance(raw_uv, Mapping):
            raw_sources = raw_uv.get("sources")
            if isinstance(raw_sources, Mapping):
                for key, val in raw_sources.items():
                    if _is_workspace_source(val):
                        workspace_dists.add(_norm_dist_name(str(key)))

    filtered = dict(data)
    if isinstance(raw_tool, Mapping):
        tool = dict(raw_tool)
        raw_uv = tool.get("uv")
        if isinstance(raw_uv, Mapping):
            uv = dict(raw_uv)
            raw_ws = uv.get("workspace")
            if isinstance(raw_ws, Mapping):
                ws = dict(raw_ws)
                raw_members = ws.get("members")
                if isinstance(raw_members, list):
                    kept_members: list[Any] = []
                    for item in raw_members:
                        if not isinstance(item, str) or any(ch in item for ch in "*?["):
                            kept_members.append(item)
                            continue
                        norm_path = _normalize_relpath(item)
                        if norm_path in closure_paths:
                            kept_members.append(norm_path)
                    ws["members"] = sorted(
                        kept_members, key=lambda v: (not isinstance(v, str), str(v))
                    )
                uv["workspace"] = ws
            raw_sources = uv.get("sources")
            if isinstance(raw_sources, Mapping):
                kept_sources: dict[str, Any] = {}
                for key, val in raw_sources.items():
                    norm_key = _norm_dist_name(str(key))
                    if norm_key in closure_names:
                        kept_sources[str(key)] = val
                    elif _is_workspace_source(val) or norm_key in workspace_dists:
                        continue
                    else:
                        kept_sources[str(key)] = val
                uv["sources"] = kept_sources
            raw_enp = uv.get("exclude-newer-package")
            if isinstance(raw_enp, Mapping):
                kept_enp: dict[str, Any] = {}
                for key, val in raw_enp.items():
                    norm_key = _norm_dist_name(str(key))
                    if norm_key in closure_names:
                        kept_enp[str(key)] = val
                    elif norm_key in workspace_dists:
                        continue
                    else:
                        kept_enp[str(key)] = val
                if kept_enp:
                    uv["exclude-newer-package"] = kept_enp
                else:
                    uv.pop("exclude-newer-package", None)
            tool["uv"] = uv
        filtered["tool"] = tool

    raw_groups = data.get("dependency-groups")
    if isinstance(raw_groups, Mapping):
        groups = dict(raw_groups)
        raw_dev = groups.get("dev")
        if isinstance(raw_dev, list):
            kept_dev: list[Any] = []
            for item in raw_dev:
                if isinstance(item, str):
                    req_name = _requirement_dist_name(item)
                    if (
                        req_name
                        and req_name not in closure_names
                        and req_name in workspace_dists
                    ):
                        continue
                kept_dev.append(item)
            groups["dev"] = kept_dev
        filtered["dependency-groups"] = groups
    return filtered


def _pyproject_closure_digest(
    data: Mapping[str, Any],
    *,
    closure_paths: frozenset[str],
    closure_names: frozenset[str],
    all_member_names: frozenset[str],
) -> str:
    """SHA-256 digest of root ``pyproject.toml`` filtered to one package closure."""
    filtered = _filter_root_pyproject(
        data,
        closure_paths=closure_paths,
        closure_names=closure_names,
        all_member_names=all_member_names,
    )
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_ini_config(
    text: str,
) -> tuple[dict[str, str], dict[str, dict[str, str]]] | None:
    """Parse an INI config file into ``(defaults, sections)``, or ``None`` on error."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    defaults = dict(parser.defaults())
    sections = {
        section: {k: v for k, v in parser.items(section, raw=True) if k not in defaults}
        for section in parser.sections()
    }
    return defaults, sections


def _matches_any_prefix(norm: str, prefixes: frozenset[str]) -> bool:
    """Whether *norm* equals or lies under any slash-delimited path in *prefixes*."""
    if not prefixes:
        return False
    if norm in prefixes:
        return True
    idx = norm.rfind("/")
    while idx > 0:
        if norm[:idx] in prefixes:
            return True
        idx = norm.rfind("/", 0, idx)
    return False


def _filter_ini_path_list(
    raw: str,
    *,
    closure_paths: frozenset[str],
    all_package_paths: frozenset[str],
) -> list[str]:
    """Filter INI ``files`` / ``*_path`` entries to *closure_paths* and root paths."""
    pkg_roots = frozenset(p.split("/", 1)[0] for p in all_package_paths if "/" in p)
    kept: list[str] = []
    for line in raw.splitlines():
        for piece in line.split(","):
            entry = piece.strip()
            if not entry:
                continue
            norm = _normalize_relpath(entry)
            if _matches_any_prefix(norm, closure_paths):
                kept.append(norm)
            elif _matches_any_prefix(norm, all_package_paths) or (
                "/" in norm and norm.partition("/")[0] in pkg_roots
            ):
                continue
            else:
                kept.append(norm)
    return kept


def _ini_closure_digest(
    defaults: Mapping[str, str],
    sections: Mapping[str, Mapping[str, str]],
    *,
    closure_paths: frozenset[str],
    all_package_paths: frozenset[str],
) -> str:
    """SHA-256 digest of an INI config with ``files``/``*_path`` closure-scoped."""
    filtered_sections: dict[str, dict[str, Any]] = {}
    for section_name in sorted(sections):
        items = sections[section_name]
        filtered_items: dict[str, Any] = {}
        for key, val in sorted(items.items()):
            lowered = key.lower()
            if lowered == "files" or lowered.endswith("_path"):
                filtered_items[key] = _filter_ini_path_list(
                    val,
                    closure_paths=closure_paths,
                    all_package_paths=all_package_paths,
                )
            else:
                filtered_items[key] = val
        filtered_sections[section_name] = filtered_items
    payload: dict[str, Any] = {"sections": filtered_sections}
    if defaults:
        payload["defaults"] = dict(sorted(defaults.items()))
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: Bounded content-addressed caches for unrecorded fallback root-file parsing.
_UNRECORDED_CACHE_MAX = 16
_UNRECORDED_LOCK_CACHE: dict[str, LockClosures | None] = {}
_UNRECORDED_PYPROJECT_CACHE: dict[str, dict[str, Any] | None] = {}
_UNRECORDED_INI_CACHE: dict[
    str, tuple[dict[str, str], dict[str, dict[str, str]]] | None
] = {}


_CacheVal = TypeVar("_CacheVal")


def _cache_put(cache: dict[str, _CacheVal], key: str, value: _CacheVal) -> _CacheVal:
    """Insert *key* into bounded FIFO *cache* and return *value*."""
    if len(cache) >= _UNRECORDED_CACHE_MAX and key not in cache:
        cache.pop(next(iter(cache)))
    cache[key] = value
    return value


def _unrecorded_lock_digest(root: Path, closure_paths: frozenset[str]) -> str:
    """Closure-scoped ``uv.lock`` digest for unrecorded fallback, with raw fallback."""
    from livery.workshop._graph import parse_lock_closures

    lock_path = root / "uv.lock"
    if not lock_path.is_file():
        return "missing"
    try:
        raw = lock_path.read_bytes()
    except OSError:
        return _file_digest(root, "uv.lock")
    raw_digest = hashlib.sha256(raw).hexdigest()
    if raw_digest in _UNRECORDED_LOCK_CACHE:
        parsed = _UNRECORDED_LOCK_CACHE[raw_digest]
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            parsed = None
        else:
            parsed = parse_lock_closures(text)
        _cache_put(_UNRECORDED_LOCK_CACHE, raw_digest, parsed)
    if parsed is None:
        return raw_digest
    nodes: set[Node] = set()
    for path in closure_paths:
        norm = _normalize_relpath(path)
        member_nodes = parsed.members.get(norm)
        if member_nodes:
            nodes.update(member_nodes)
    return _lock_nodes_digest(parsed.settings, frozenset(nodes))


def _unrecorded_pyproject_digest(
    root: Path,
    *,
    closure_paths: frozenset[str],
    closure_names: frozenset[str],
    all_member_names: frozenset[str],
) -> str:
    """Closure-scoped root ``pyproject.toml`` digest for unrecorded fallback."""
    pyproject_path = root / PROJECT_FILE
    if not pyproject_path.is_file():
        return "missing"
    try:
        raw = pyproject_path.read_bytes()
    except OSError:
        return _file_digest(root, PROJECT_FILE)
    raw_digest = hashlib.sha256(raw).hexdigest()
    if raw_digest in _UNRECORDED_PYPROJECT_CACHE:
        data = _UNRECORDED_PYPROJECT_CACHE[raw_digest]
    else:
        try:
            data = tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            data = None
        _cache_put(_UNRECORDED_PYPROJECT_CACHE, raw_digest, data)
    if data is None:
        return raw_digest
    return _pyproject_closure_digest(
        data,
        closure_paths=closure_paths,
        closure_names=closure_names,
        all_member_names=all_member_names,
    )


def _unrecorded_ini_digest(
    root: Path,
    rel: str,
    *,
    closure_paths: frozenset[str],
    all_package_paths: frozenset[str],
) -> str:
    """Closure-scoped root INI config digest for unrecorded fallback."""
    ini_path = root / rel
    if not ini_path.is_file():
        return "missing"
    try:
        raw = ini_path.read_bytes()
    except OSError:
        return _file_digest(root, rel)
    raw_digest = hashlib.sha256(raw).hexdigest()
    if raw_digest in _UNRECORDED_INI_CACHE:
        parsed = _UNRECORDED_INI_CACHE[raw_digest]
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            parsed = None
        else:
            parsed = _parse_ini_config(text)
        _cache_put(_UNRECORDED_INI_CACHE, raw_digest, parsed)
    if parsed is None:
        return raw_digest
    defaults, sections = parsed
    return _ini_closure_digest(
        defaults,
        sections,
        closure_paths=closure_paths,
        all_package_paths=all_package_paths,
    )


def _reads_ini_config(record: StepRecord, rel: str) -> bool:
    """Whether *record* belongs to the extension or step matching *rel*'s stem."""
    stem = Path(rel).stem
    return bool(stem) and stem in (record.extension, record.step)


def _reads_root_config(
    record: StepRecord,
    rel: str,
    cache: FingerprintContext,
) -> bool:
    """Whether *record* reads root configuration file *rel*.

    Root config files shipped by an extension under ``content/root/`` or
    ``content/for/*/root/`` (for example ``ruff.toml``, ``pyrightconfig.json``,
    ``ty.toml``, ``pyrefly.toml``, ``mypy.ini``, ``pytest.toml``,
    ``.coveragerc``) are hashed only for steps whose extension closure or
    step name intersects the file's owners. Falls back to stem matching for
    ``.ini`` files when the owning extension is not mounted in the workspace.
    """
    owners = cache.root_config_owners().get(rel)
    if owners:
        return bool(owners & cache.step_relevant_extensions(record))
    if rel.endswith(".ini"):
        return _reads_ini_config(record, rel)
    return True


@dataclass
class FingerprintContext:
    """Shared per-walk cache for computing step unit fingerprints quickly."""

    root: Path
    packages: tuple[Package, ...]
    files: tuple[str, ...] = field(default_factory=tuple)
    _tool_versions: dict[str, str] | None = field(default=None, repr=False)
    _digests: dict[str, str] = field(default_factory=dict, repr=False)
    _channels: dict[str, str] | None = field(default=None, repr=False)
    _categories: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False)
    _workspace_unit: Package | None = field(default=None, repr=False)
    _workspace_unit_loaded: bool = field(default=False, repr=False)
    _sets: dict[str, frozenset[str]] | None = field(default=None, repr=False)
    _dep_paths: dict[str, tuple[str, ...]] = field(default_factory=dict, repr=False)
    _dep_files: dict[str, tuple[str, ...]] = field(default_factory=dict, repr=False)
    _root_configs: tuple[str, ...] | None = field(default=None, repr=False)
    _root_config_owners: dict[str, frozenset[str]] | None = field(
        default=None, repr=False
    )
    _step_relevant_exts: dict[tuple[str, tuple[str, ...], str], frozenset[str]] = field(
        default_factory=dict, repr=False
    )
    _lock_loaded: bool = field(default=False, repr=False)
    _lock_exists: bool = field(default=False, repr=False)
    _lock_closures: LockClosures | None = field(default=None, repr=False)
    _lock_dist_digests: dict[str, str] = field(default_factory=dict, repr=False)
    _pyproject_loaded: bool = field(default=False, repr=False)
    _pyproject_exists: bool = field(default=False, repr=False)
    _pyproject_data: dict[str, Any] | None = field(default=None, repr=False)
    _ini_configs: dict[
        str, tuple[bool, tuple[dict[str, str], dict[str, dict[str, str]]] | None]
    ] = field(default_factory=dict, repr=False)
    _files_by_package: dict[str, tuple[str, ...]] | None = field(
        default=None, repr=False
    )
    _extension_providers: dict[str, str] = field(default_factory=dict, repr=False)
    _extension_distributions: dict[str, str] = field(default_factory=dict, repr=False)
    _resolved_packages: tuple[tuple[Path, str], ...] | None = field(
        default=None, repr=False
    )
    _packages_by_path: dict[str, Package] | None = field(default=None, repr=False)
    _dep_feed_bytes: dict[str, bytes] = field(default_factory=dict, repr=False)
    _pyproject_closure_digests: dict[frozenset[str], str] = field(
        default_factory=dict, repr=False
    )
    _lock_closure_digests: dict[frozenset[str], str] = field(
        default_factory=dict, repr=False
    )
    _ini_closure_digests: dict[tuple[str, frozenset[str]], str] = field(
        default_factory=dict, repr=False
    )
    _root_step_options: dict[str, tuple[tuple[str, object], ...]] | None = field(
        default=None, repr=False
    )
    _toolchain_digests: dict[str, str] | None = field(default=None, repr=False)
    _ext_requires_closure: dict[str, frozenset[str]] = field(
        default_factory=dict, repr=False
    )
    _all_package_paths: frozenset[str] | None = field(default=None, repr=False)
    _all_member_names: frozenset[str] | None = field(default=None, repr=False)
    _member_names_by_path: dict[str, str] | None = field(default=None, repr=False)
    _runtime_dep_paths: dict[str, tuple[str, ...]] = field(
        default_factory=dict, repr=False
    )
    _provider_digests: dict[str, str] = field(default_factory=dict, repr=False)
    _extension_tools: dict[str, tuple[str, ...]] = field(
        default_factory=dict, repr=False
    )
    _workspace_ext_tools: dict[str, tuple[str, ...]] | None = field(
        default=None, repr=False
    )
    _item_steps: frozenset[str] | None = field(default=None, repr=False)
    _target_ext_sets: dict[str, frozenset[str]] = field(
        default_factory=dict, repr=False
    )
    _drift_shape_digest: str | None = field(default=None, repr=False)
    _piece_digesters: dict[str, PieceDigester] | None = field(default=None, repr=False)
    _piece_digests: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)
    _dep_interface_feed_bytes: dict[str, bytes] = field(
        default_factory=dict, repr=False
    )
    _module_index_loaded: bool = field(default=False, repr=False)
    _module_to_file: dict[str, str] = field(default_factory=dict, repr=False)
    _init_lazy_exports: dict[str, dict[str, str]] = field(
        default_factory=dict, repr=False
    )
    _module_direct_imports: dict[str, tuple[str, ...]] = field(
        default_factory=dict, repr=False
    )
    _step_provider_reach_cache: dict[
        tuple[str, tuple[str, ...]], tuple[str, frozenset[str]]
    ] = field(default_factory=dict, repr=False)

    @classmethod
    def for_root(cls, root: Path, packages: tuple[Package, ...]) -> FingerprintContext:
        """Build a context listing the workspace's git-held files once."""
        from livery.workshop._scope import MARKER

        try:
            raw_files = git.ls_files(root, others=True)
        except git.GitError:
            raw_files = [
                p.relative_to(root).as_posix()
                for p in root.rglob("*")
                if p.is_file() and ".git" not in p.parts
            ]
        from livery.toolroom import DEFAULT_ENV_DIR

        listed = tuple(
            path
            for path in sorted(raw_files)
            if path != MARKER
            and not path.startswith("fm-profile")
            and not path.startswith(".workshop/")
            and not path.startswith(f"{DEFAULT_ENV_DIR}/")
        )
        return cls(root=root, packages=packages, files=listed)

    def tool_version(self, name: str) -> str:
        """Pinned version token for tool *name* from ``toolroom.lock``."""
        if self._tool_versions is None:
            self._tool_versions = _read_toolroom_versions(self.root)
        return (
            self._tool_versions.get(name)
            or self._tool_versions.get(name.replace("-", "_"))
            or self._tool_versions.get(name.replace("_", "-"))
            or "unlocked"
        )

    def digest(self, relative: str) -> str:
        """Cached SHA-256 digest for *relative*."""
        found = self._digests.get(relative)
        if found is None:
            found = _file_digest(self.root, relative)
            self._digests[relative] = found
        return found

    def _load_lock(self) -> tuple[bool, LockClosures | None]:
        """Parse root ``uv.lock`` once and cache its resolved closures."""
        if not self._lock_loaded:
            from livery.workshop._graph import LOCK, parse_lock_closures

            lock_path = self.root / LOCK
            if not lock_path.is_file():
                self._lock_exists = False
                self._lock_closures = None
            else:
                self._lock_exists = True
                try:
                    text = lock_path.read_text("utf-8")
                except (OSError, UnicodeDecodeError):
                    self._lock_closures = None
                else:
                    self._lock_closures = parse_lock_closures(text)
            self._lock_loaded = True
        return self._lock_exists, self._lock_closures

    def lock_digest_for_paths(self, paths: Iterable[str]) -> str:
        """Closure-scoped ``uv.lock`` digest for *paths*, falling back to raw digest."""
        key = paths if isinstance(paths, frozenset) else frozenset(paths)
        cached = self._lock_closure_digests.get(key)
        if cached is not None:
            return cached
        exists, parsed = self._load_lock()
        if not exists:
            digest = "missing"
        elif parsed is None:
            digest = self.digest("uv.lock")
        else:
            nodes: set[Node] = set()
            for path in key:
                norm = _normalize_relpath(path)
                member_nodes = parsed.members.get(norm)
                if member_nodes:
                    nodes.update(member_nodes)
            digest = _lock_nodes_digest(parsed.settings, frozenset(nodes))
        self._lock_closure_digests[key] = digest
        return digest

    def lock_digest_for_dist(self, dist_name: str) -> str:
        """Resolved ``uv.lock`` closure digest for *dist_name*, or raw lock fallback."""
        exists, parsed = self._load_lock()
        if not exists:
            return "missing"
        if parsed is None or not dist_name:
            return self.digest("uv.lock")
        norm = _norm_dist_name(dist_name)
        cached = self._lock_dist_digests.get(norm)
        if cached is not None:
            return cached
        closure = parsed.dist_closure(norm)
        if closure is None:
            digest = self.digest("uv.lock")
        else:
            digest = _lock_nodes_digest(parsed.settings, closure)
        self._lock_dist_digests[norm] = digest
        return digest

    def _load_pyproject(self) -> tuple[bool, dict[str, Any] | None]:
        """Parse root ``pyproject.toml`` once and cache its TOML table."""
        if not self._pyproject_loaded:
            pyproject_path = self.root / PROJECT_FILE
            if not pyproject_path.is_file():
                self._pyproject_exists = False
                self._pyproject_data = None
            else:
                self._pyproject_exists = True
                try:
                    self._pyproject_data = tomllib.loads(
                        pyproject_path.read_text("utf-8")
                    )
                except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                    self._pyproject_data = None
            self._pyproject_loaded = True
        return self._pyproject_exists, self._pyproject_data

    def pyproject_digest(self, closure_paths: frozenset[str]) -> str:
        """Closure-scoped root ``pyproject.toml`` digest, falling back to raw digest."""
        cached = self._pyproject_closure_digests.get(closure_paths)
        if cached is not None:
            return cached
        exists, data = self._load_pyproject()
        if not exists:
            digest = "missing"
        elif data is None:
            digest = self.digest(PROJECT_FILE)
        else:
            if self._member_names_by_path is None:
                self._member_names_by_path = {
                    pkg.path: _norm_dist_name(pkg.name)
                    for pkg in self.packages
                    if pkg.name
                }
                self._all_member_names = frozenset(self._member_names_by_path.values())
            assert self._all_member_names is not None
            closure_names = frozenset(
                self._member_names_by_path[path]
                for path in closure_paths
                if path in self._member_names_by_path
            )
            digest = _pyproject_closure_digest(
                data,
                closure_paths=closure_paths,
                closure_names=closure_names,
                all_member_names=self._all_member_names,
            )
        self._pyproject_closure_digests[closure_paths] = digest
        return digest

    def package_for(self, target: str) -> Package | None:
        """Look up *target* among `self.packages` in O(1), indexed once."""
        if self._packages_by_path is None:
            self._packages_by_path = {pkg.path: pkg for pkg in self.packages}
        return self._packages_by_path.get(target)

    def root_step_options(self) -> Mapping[str, tuple[tuple[str, object], ...]]:
        """Root ``[phases]`` option tables cached once per context."""
        if self._root_step_options is None:
            from livery.workshop._steps import root_step_options

            self._root_step_options = dict(root_step_options(self.root))
        return self._root_step_options

    def toolchain_digest(self, extension: str) -> str:
        """Canonical SHA-256 digest of root ``[toolchain.<extension>]``, or empty."""
        if self._toolchain_digests is None:
            from livery.footman import Failed
            from livery.workshop._contract import load_contract

            digests: dict[str, str] = {}
            contract_file = self.root / "workshop.toml"
            if contract_file.is_file():
                try:
                    raw_tc = load_contract(contract_file).get("toolchain")
                except (OSError, ValueError, Failed):
                    raw_tc = None
                if isinstance(raw_tc, Mapping):
                    for key, value in raw_tc.items():
                        if isinstance(value, Mapping) and value:
                            payload = json.dumps(
                                value,
                                sort_keys=True,
                                separators=(",", ":"),
                                default=str,
                            )
                            digests[str(key)] = hashlib.sha256(
                                payload.encode("utf-8")
                            ).hexdigest()
            self._toolchain_digests = digests
        return self._toolchain_digests.get(extension, "")

    def extension_closure(self, extension: str) -> frozenset[str]:
        """Transitive ``requires`` closure including *extension* itself."""
        cached = self._ext_requires_closure.get(extension)
        if cached is not None:
            return cached
        from livery.workshop._composition import closure
        from livery.workshop._extensions import _requires_lookup

        found = frozenset(closure((extension,), _requires_lookup()))
        self._ext_requires_closure[extension] = found
        return found

    def extension_distribution(self, extension: str) -> str:
        """Cached distribution name for *extension*, looked up once per context."""
        cached = self._extension_distributions.get(extension)
        if cached is not None:
            return cached
        from livery.workshop._extensions import distribution_of

        dist_name = distribution_of(extension)
        self._extension_distributions[extension] = dist_name
        return dist_name

    def extension_provider(self, extension: str) -> str:
        """Cached member package path shipping *extension*, or ``""`` when none."""
        cached = self._extension_providers.get(extension)
        if cached is not None:
            return cached
        from livery.workshop._extensions import extension_package
        from livery.workshop._influence import provider_of

        if self._resolved_packages is None:
            self._resolved_packages = tuple(
                (pkg.directory.resolve(), pkg.path) for pkg in self.packages
            )
        provider = provider_of(
            extension_package(extension),
            self.packages,
            resolved_packages=self._resolved_packages,
        )
        self._extension_providers[extension] = provider
        return provider

    def _load_ini_config(
        self,
        rel: str,
    ) -> tuple[bool, tuple[dict[str, str], dict[str, dict[str, str]]] | None]:
        """Parse root INI config *rel* once and cache its sections."""
        cached = self._ini_configs.get(rel)
        if cached is not None:
            return cached
        ini_path = self.root / rel
        if not ini_path.is_file():
            entry: tuple[
                bool, tuple[dict[str, str], dict[str, dict[str, str]]] | None
            ] = (False, None)
        else:
            try:
                text = ini_path.read_text("utf-8")
            except (OSError, UnicodeDecodeError):
                entry = (True, None)
            else:
                entry = (True, _parse_ini_config(text))
        self._ini_configs[rel] = entry
        return entry

    def ini_config_digest(self, rel: str, closure_paths: frozenset[str]) -> str:
        """Closure-scoped INI config digest, falling back to raw digest on error."""
        cache_key = (rel, closure_paths)
        cached = self._ini_closure_digests.get(cache_key)
        if cached is not None:
            return cached
        exists, parsed = self._load_ini_config(rel)
        if not exists:
            digest = "missing"
        elif parsed is None:
            digest = self.digest(rel)
        else:
            defaults, sections = parsed
            if self._all_package_paths is None:
                self._all_package_paths = frozenset(pkg.path for pkg in self.packages)
            digest = _ini_closure_digest(
                defaults,
                sections,
                closure_paths=closure_paths,
                all_package_paths=self._all_package_paths,
            )
        self._ini_closure_digests[cache_key] = digest
        return digest

    def files_under(self, package_path: str) -> tuple[str, ...]:
        """Sorted files under *package_path*, indexed once per context."""
        if self._files_by_package is None:
            by_pkg: dict[str, list[str]] = {pkg.path: [] for pkg in self.packages}
            prefixes = tuple(
                sorted(
                    ((pkg.path + "/", pkg.path) for pkg in self.packages),
                    key=lambda item: len(item[0]),
                    reverse=True,
                )
            )
            for path in self.files:
                for prefix, pkg_path in prefixes:
                    if path.startswith(prefix):
                        by_pkg[pkg_path].append(path)
                        break
            self._files_by_package = {k: tuple(v) for k, v in by_pkg.items()}
        cached = self._files_by_package.get(package_path)
        if cached is not None:
            return cached
        prefix = package_path + "/"
        return tuple(p for p in self.files if p.startswith(prefix))

    def _root_fallback_unit(self) -> Package:
        """Cached workspace unit for paths outside every package."""
        if not self._workspace_unit_loaded:
            from livery.workshop._packages import Package, workspace_suite

            self._workspace_unit = workspace_suite(self.root) or Package(
                directory=self.root, path=".", name="workspace", depends=()
            )
            self._workspace_unit_loaded = True
        assert self._workspace_unit is not None
        return self._workspace_unit

    def category_of_path(self, relative: str) -> tuple[str, str]:
        """``(unit_key, category_name)`` for *relative*, cached lazily per path."""
        found = self._categories.get(relative)
        if found is not None:
            return found
        from livery.workshop._categories import category_of

        unit: Package | None = None
        inside = relative
        for pkg in self.packages:
            if relative.startswith(pkg.path + "/"):
                unit = pkg
                inside = relative[len(pkg.path) + 1 :]
                break
        if unit is None:
            unit = self._root_fallback_unit()
        result = (unit.path, category_of(unit, inside).name)
        self._categories[relative] = result
        return result

    def channel_of_path(self, relative: str) -> str:
        """Provenance channel for *relative*, cached across steps."""
        if self._channels is None:
            from livery.workshop._provenance import classify_channels

            self._channels = classify_channels(self.root, self.files)
        return self._channels.get(relative, "")

    def sets_of_path(self, relative: str) -> frozenset[str]:
        """Named sets containing *relative*, cached across steps."""
        if self._sets is None:
            from livery.workshop._extensions import extension_names
            from livery.workshop._influence import sets_of

            pkg_dirs = frozenset(p.path for p in self.packages)
            providers: tuple[str, ...] = ()
            if (self.root / "workshop.toml").is_file() and self.packages:
                providers = tuple(
                    sorted(
                        {
                            provider
                            for name in extension_names(self.root)
                            if (provider := self.extension_provider(name))
                        }
                    )
                )
            self._sets = {
                path: sets_of(
                    self.root,
                    path,
                    package_dirs=pkg_dirs,
                    providers=providers,
                )
                for path in self.files
            }
        return self._sets.get(relative, frozenset())

    def dependency_paths(self, target: str) -> tuple[str, ...]:
        """Sorted paths of upstream workspace dependencies of *target*."""
        found = self._dep_paths.get(target)
        if found is None:
            from livery.workshop._graph import dependencies_closure

            closure = dependencies_closure(self.packages, {target})
            found = tuple(sorted(p.path for p in closure if p.path != target))
            self._dep_paths[target] = found
        return found

    def runtime_dependency_paths(self, target: str) -> tuple[str, ...]:
        """Sorted paths of upstream non-test workspace dependencies of *target*."""
        found = self._runtime_dep_paths.get(target)
        if found is None:
            by_path = {pkg.path: pkg for pkg in self.packages}
            needed: set[str] = set()
            frontier = [target]
            while frontier:
                pkg = by_path.get(frontier.pop())
                if pkg is None:
                    continue
                for edge in pkg.depends:
                    if edge.kind == "test":
                        continue
                    if edge.path != target and edge.path not in needed:
                        needed.add(edge.path)
                        frontier.append(edge.path)
            found = tuple(sorted(needed))
            self._runtime_dep_paths[target] = found
        return found

    def _ensure_module_index(self) -> None:
        """Index ``module_name -> rel_path`` and lazy ``_EXPORTS`` across packages."""
        if self._module_index_loaded:
            return
        import ast as _ast

        self._module_index_loaded = True
        for pkg in self.packages:
            src_prefix = f"{pkg.path}/src/"
            for rel in self.files_under(pkg.path):
                if not rel.startswith(src_prefix) or not rel.endswith(".py"):
                    continue
                inner = rel[len(src_prefix) :]
                if inner == "__init__.py":
                    continue
                if inner.endswith("/__init__.py"):
                    mod = inner[: -len("/__init__.py")].replace("/", ".")
                    full_path = self.root / rel
                    try:
                        tree = _ast.parse(full_path.read_text("utf-8"))
                    except (OSError, UnicodeDecodeError, SyntaxError):
                        tree = None
                    if tree is not None:
                        for stmt_item in tree.body:
                            val_expr: _ast.AST | None = None
                            if (
                                isinstance(stmt_item, _ast.AnnAssign)
                                and isinstance(stmt_item.target, _ast.Name)
                                and stmt_item.target.id == "_EXPORTS"
                            ) or (
                                isinstance(stmt_item, _ast.Assign)
                                and any(
                                    isinstance(t, _ast.Name) and t.id == "_EXPORTS"
                                    for t in stmt_item.targets
                                )
                            ):
                                val_expr = stmt_item.value
                            if val_expr is not None:
                                try:
                                    lit = _ast.literal_eval(val_expr)
                                except (ValueError, SyntaxError):
                                    lit = None
                                if isinstance(lit, Mapping):
                                    self._init_lazy_exports[mod] = {
                                        str(k): str(v) for k, v in lit.items()
                                    }
                else:
                    mod = inner[:-3].replace("/", ".")
                self._module_to_file[mod] = rel

    def _direct_module_imports(self, mod: str) -> tuple[str, ...]:
        """Direct workspace module imports from *mod*, resolving lazy ``_EXPORTS``."""
        cached = self._module_direct_imports.get(mod)
        if cached is not None:
            return cached
        import ast as _ast

        rel = self._module_to_file.get(mod)
        if rel is None:
            self._module_direct_imports[mod] = ()
            return ()
        try:
            tree = _ast.parse((self.root / rel).read_text("utf-8"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            self._module_direct_imports[mod] = ()
            return ()
        is_init = rel.endswith("/__init__.py")
        pkg_parts = mod.split(".") if is_init else mod.split(".")[:-1]
        next_mods: set[str] = set()
        lazy_aliases: dict[str, str] = {}

        def _add_nearest(dotted: str) -> None:
            cur = dotted
            while cur:
                if cur in self._module_to_file:
                    next_mods.add(cur)
                    return
                cur = cur.rpartition(".")[0]

        def _walk_stmts(stmts: Sequence[_ast.stmt]) -> None:
            for stmt in stmts:
                if isinstance(stmt, _ast.If):
                    test = stmt.test
                    is_tc = (
                        isinstance(test, _ast.Name) and test.id == "TYPE_CHECKING"
                    ) or (
                        isinstance(test, _ast.Attribute)
                        and test.attr == "TYPE_CHECKING"
                    )
                    if is_tc:
                        _walk_stmts(stmt.orelse)
                        continue
                for attr_name in ("body", "orelse", "finalbody"):
                    sub = getattr(stmt, attr_name, None)
                    if isinstance(sub, list):
                        _walk_stmts(sub)
                handlers = getattr(stmt, "handlers", None)
                if isinstance(handlers, list):
                    for h in handlers:
                        _walk_stmts(h.body)
                if isinstance(stmt, _ast.Import):
                    for alias in stmt.names:
                        if alias.name in self._init_lazy_exports:
                            bind = alias.asname or alias.name.rsplit(".", 1)[-1]
                            lazy_aliases[bind] = alias.name
                            if alias.name in self._module_to_file:
                                next_mods.add(alias.name)
                        else:
                            _add_nearest(alias.name)
                elif isinstance(stmt, _ast.ImportFrom):
                    base = stmt.module or ""
                    if stmt.level > 0:
                        up = max(0, len(pkg_parts) - (stmt.level - 1))
                        prefix = ".".join(pkg_parts[:up])
                        base = (
                            f"{prefix}.{base}"
                            if (prefix and base)
                            else (prefix or base)
                        )
                    exps = self._init_lazy_exports.get(base)
                    for alias in stmt.names:
                        if alias.name == "*":
                            _add_nearest(base)
                            if exps:
                                for target_mod in exps.values():
                                    _add_nearest(target_mod)
                            continue
                        sub = f"{base}.{alias.name}" if base else alias.name
                        if sub in self._init_lazy_exports:
                            lazy_aliases[alias.asname or alias.name] = sub
                            if sub in self._module_to_file:
                                next_mods.add(sub)
                            continue
                        if exps and alias.name in exps:
                            _add_nearest(exps[alias.name])
                            if base in self._module_to_file:
                                next_mods.add(base)
                            continue
                        if sub in self._module_to_file:
                            next_mods.add(sub)
                        else:
                            _add_nearest(base)

        _walk_stmts(tree.body)
        if lazy_aliases:
            for ast_elem in _ast.walk(tree):
                if (
                    isinstance(ast_elem, _ast.Attribute)
                    and isinstance(ast_elem.value, _ast.Name)
                    and ast_elem.value.id in lazy_aliases
                ):
                    target_pkg = lazy_aliases[ast_elem.value.id]
                    tmod = self._init_lazy_exports[target_pkg].get(ast_elem.attr)
                    if tmod:
                        _add_nearest(tmod)
                    else:
                        sub = f"{target_pkg}.{ast_elem.attr}"
                        if sub in self._module_to_file:
                            next_mods.add(sub)
        result = tuple(sorted(next_mods))
        self._module_direct_imports[mod] = result
        return result

    def _reachable_files_from_modules(
        self, seed_modules: Iterable[str]
    ) -> frozenset[str]:
        """Transitive workspace ``src/`` ``.py`` files reachable from *seed_modules*."""
        self._ensure_module_index()
        seen_mods: set[str] = set()
        frontier = [m for m in seed_modules if m in self._module_to_file]
        while frontier:
            cur = frontier.pop()
            if cur in seen_mods:
                continue
            seen_mods.add(cur)
            parts = cur.split(".")
            for idx in range(1, len(parts)):
                parent_mod = ".".join(parts[:idx])
                if (
                    parent_mod in self._module_to_file
                    and parent_mod not in seen_mods
                    and parent_mod not in self._init_lazy_exports
                ):
                    frontier.append(parent_mod)
            for nxt in self._direct_module_imports(cur):
                if nxt not in seen_mods:
                    frontier.append(nxt)
        return frozenset(self._module_to_file[m] for m in seen_mods)

    def provider_code_digest(
        self,
        provider: str,
        *,
        seed_modules: Sequence[str] = (),
    ) -> str:
        """Cached SHA-256 over *provider* ``src/`` (narrowed by *seed_modules*)."""
        if not seed_modules:
            cached = self._provider_digests.get(provider)
            if cached is not None:
                return cached
            hasher = hashlib.sha256()
            closure = sorted({provider, *self.runtime_dependency_paths(provider)})
            for pkg_path in closure:
                prefix = f"{pkg_path}/src/"
                for path in self.files_under(pkg_path):
                    if path.startswith(prefix):
                        hasher.update(f"{path}:{self.digest(path)}\n".encode())
            digest = hasher.hexdigest()
            self._provider_digests[provider] = digest
            return digest

        self._ensure_module_index()
        provider_prefix = f"{provider}/src/"
        matched_seeds = [
            m
            for m in seed_modules
            if self._module_to_file.get(m, "").startswith(provider_prefix)
        ]
        if not matched_seeds:
            return self.provider_code_digest(provider)
        reached = set(self._reachable_files_from_modules(seed_modules))
        for path in self.files_under(provider):
            if path.startswith(provider_prefix) and not path.endswith(".py"):
                reached.add(path)
        hasher = hashlib.sha256()
        for path in sorted(reached):
            hasher.update(f"{path}:{self.digest(path)}\n".encode())
        return hasher.hexdigest()

    def step_provider_reach(
        self,
        record: StepRecord,
        governing_extensions: Sequence[str],
    ) -> tuple[str, frozenset[str]]:
        """Return ``(digest, reachable_provider_files)`` for *record*."""
        from livery.workshop._declaration import CodedFix, Reference
        from livery.workshop._extensions import installed_declaration

        gov_tuple = tuple(
            ext
            for ext in governing_extensions
            if ext == record.extension or record.reads_dependencies
        )
        cache_key = (record.name, gov_tuple)
        cached = self._step_provider_reach_cache.get(cache_key)
        if cached is not None:
            return cached

        self._ensure_module_index()
        seed_mods: list[str] = []
        if isinstance(record.run, Reference):
            seed_mods.append(record.run.module)
        elif record.words is not None:
            seed_mods.append("livery.workshop._words")
        else:
            run_mod = getattr(record.run, "__module__", "")
            if isinstance(run_mod, str) and run_mod:
                seed_mods.append(run_mod)
        if isinstance(record.fix, Reference):
            seed_mods.append(record.fix.module)
        elif isinstance(record.fix, CodedFix):
            seed_mods.extend((record.fix.fix.module, record.fix.safe_fix.module))
        if record.inputs is not None and isinstance(record.inputs.widen, Reference):
            seed_mods.append(record.inputs.widen.module)

        reached_files: set[str] = set()
        parts: list[str] = []
        seen_providers: set[str] = set()
        seen_dists: set[str] = set()

        for ext in gov_tuple:
            provider = self.extension_provider(ext)
            if not provider:
                dist_name = self.extension_distribution(ext)
                if dist_name not in seen_dists:
                    seen_dists.add(dist_name)
                    parts.append(
                        f"lock:{dist_name or 'uv.lock'}="
                        f"{self.lock_digest_for_dist(dist_name)}"
                    )
                continue
            if provider in seen_providers:
                continue
            seen_providers.add(provider)
            provider_prefix = f"{provider}/src/"
            ext_seeds = list(seed_mods) if ext == record.extension else []
            if ext != record.extension:
                decl = installed_declaration(ext)
                if decl is not None:
                    for qval in decl.queries.values():
                        if isinstance(qval, Reference):
                            ext_seeds.append(qval.module)
                    for tmap in decl.target_queries.values():
                        for qval in tmap.values():
                            if isinstance(qval, Reference):
                                ext_seeds.append(qval.module)
            has_provider_py = any(
                path.startswith(provider_prefix) and path.endswith(".py")
                for path in self.files_under(provider)
            )
            has_local_seed = any(
                self._module_to_file.get(m, "").startswith(provider_prefix)
                for m in ext_seeds
            )
            if has_local_seed or (record.words is not None and not has_provider_py):
                mod_files = set(self._reachable_files_from_modules(ext_seeds))
                for path in self.files_under(provider):
                    if path.startswith(provider_prefix) and not path.endswith(".py"):
                        mod_files.add(path)
                reached_files.update(mod_files)
                h = hashlib.sha256()
                for path in sorted(mod_files):
                    h.update(f"{path}:{self.digest(path)}\n".encode())
                parts.append(f"provider:{provider}={h.hexdigest()}")
            else:
                closure_pkgs = sorted(
                    {provider, *self.runtime_dependency_paths(provider)}
                )
                for pkg_path in closure_pkgs:
                    p_prefix = f"{pkg_path}/src/"
                    for path in self.files_under(pkg_path):
                        if path.startswith(p_prefix):
                            reached_files.add(path)
                parts.append(
                    f"provider:{provider}={self.provider_code_digest(provider)}"
                )

        if not governing_extensions:
            parts.append(f"lock:uv.lock={self.lock_digest_for_dist('')}")
        digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
        res = (digest, frozenset(reached_files))
        self._step_provider_reach_cache[cache_key] = res
        return res

    def extension_required_tools(self, extension: str) -> tuple[str, ...]:
        """Tool requirements declared under ``[toolroom] requires`` for *extension*."""
        if not extension:
            return ()
        cached = self._extension_tools.get(extension)
        if cached is not None:
            return cached
        from livery.workshop._extensions import (
            _installed_meta,  # pyright: ignore[reportPrivateUsage]
            extension_tools,
        )

        if self._workspace_ext_tools is None:
            if (self.root / "workshop.toml").is_file():
                try:
                    self._workspace_ext_tools = extension_tools(self.root)
                except Exception:
                    self._workspace_ext_tools = {}
            else:
                self._workspace_ext_tools = {}
        tools = self._workspace_ext_tools.get(extension)
        if tools is None:
            meta = _installed_meta(extension)
            tools = tuple(meta.tools) if meta is not None else ()
        self._extension_tools[extension] = tools
        return tools

    def is_item_step(self, step_name: str) -> bool:
        """Whether *step_name* selects per-item via recorded `ItemReadSet`s."""
        if self._item_steps is None:
            if (self.root / "workshop.toml").is_file():
                from livery.workshop._queries import TEST_ITEMS, answer

                try:
                    listers = answer(self.root, TEST_ITEMS)
                except Exception:
                    listers = {}
                self._item_steps = frozenset(listers)
            else:
                self._item_steps = frozenset()
        return step_name in self._item_steps

    def target_extension_set(
        self, package: Package | None, target: str
    ) -> frozenset[str]:
        """Cached active extension set for *package* or workspace *target*."""
        cached = self._target_ext_sets.get(target)
        if cached is not None:
            return cached
        from livery.workshop._composition import extension_set
        from livery.workshop._extensions import extension_names
        from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite

        if package is not None:
            resolved = frozenset(extension_set(package))
        elif target == WORKSPACE_TESTS:
            suite = workspace_suite(self.root)
            resolved = (
                frozenset(extension_set(suite)) if suite is not None else frozenset()
            )
        elif (self.root / "workshop.toml").is_file():
            try:
                resolved = frozenset(extension_names(self.root))
            except Exception:
                resolved = frozenset()
        else:
            resolved = frozenset()
        self._target_ext_sets[target] = resolved
        return resolved

    def drift_shape_digest(self) -> str:
        """Digest of directory shapes read by renders (root_tests, python_dirs)."""
        if self._drift_shape_digest is None:
            from livery.workshop._packages import holds_runtime_language

            has_root_tests = (
                any(p.startswith("tests/") for p in self.files)
                or (self.root / "tests").is_dir()
            )
            py_dirs: list[str] = []
            for pkg in self.packages:
                if not holds_runtime_language(pkg):
                    continue
                pkg_files = self.files_under(pkg.path)
                for sub in ("src", "tests"):
                    prefix = f"{pkg.path}/{sub}/"
                    if any(
                        p.startswith(prefix) and p.endswith((".py", ".pyi"))
                        for p in pkg_files
                    ):
                        py_dirs.append(f"{pkg.path}/{sub}")
            payload = f"root_tests={int(has_root_tests)}\n" + "\n".join(sorted(py_dirs))
            self._drift_shape_digest = hashlib.sha256(
                payload.encode("utf-8")
            ).hexdigest()
        return self._drift_shape_digest

    def dependency_files(self, dep_path: str) -> tuple[str, ...]:
        """Sorted non-test, non-doc files under upstream dependency *dep_path*."""
        found = self._dep_files.get(dep_path)
        if found is None:
            prefix_len = len(dep_path) + 1
            selected: list[str] = []
            for path in self.files_under(dep_path):
                _, cat = self.category_of_path(path)
                if cat in _DEP_IGNORED_CATEGORIES:
                    continue
                if cat == "configuration" and _is_ignored_dep_config(path[prefix_len:]):
                    continue
                selected.append(path)
            found = tuple(selected)
            self._dep_files[dep_path] = found
        return found

    def dependency_feed_bytes(self, dep_path: str) -> bytes:
        """Cached encoded ``dep:<path>:<digest>`` stream for *dep_path*."""
        cached = self._dep_feed_bytes.get(dep_path)
        if cached is None:
            cached = b"".join(
                f"dep:{path}:{self.digest(path)}\n".encode()
                for path in self.dependency_files(dep_path)
            )
            self._dep_feed_bytes[dep_path] = cached
        return cached

    def piece_digesters(self) -> Mapping[str, PieceDigester]:
        """Cached `graph.piece-digesters` mapping for ``self.root``."""
        if self._piece_digesters is None:
            self._piece_digesters = workspace_piece_digesters(self.root)
        return self._piece_digesters

    def piece_digest(self, relative: str, piece: str) -> str:
        """Cached digest for ``(relative, piece)`` under ``self.root``."""
        key = (relative, piece)
        found = self._piece_digests.get(key)
        if found is None:
            found = digest_piece(
                self.root, relative, piece, digesters=self.piece_digesters()
            )
            self._piece_digests[key] = found
        return found

    def dependency_interface_feed_bytes(self, dep_path: str) -> bytes:
        """Cached encoded ``dep-iface:<path>:<digest>`` stream for *dep_path*."""
        cached = self._dep_interface_feed_bytes.get(dep_path)
        if cached is None:
            cached = b"".join(
                f"dep-iface:{path}:{self.piece_digest(path, 'interface')}\n".encode()
                for path in self.dependency_files(dep_path)
            )
            self._dep_interface_feed_bytes[dep_path] = cached
        return cached

    def root_config_files(self) -> tuple[str, ...]:
        """Sorted root workspace configuration files that can affect package steps."""
        if self._root_configs is None:
            from livery.workshop._graph import is_prose, is_site, reaches_no_package
            from livery.workshop._packages import WORKSPACE_TESTS

            pkg_prefixes = tuple(p.path + "/" for p in self.packages)
            ws_tests_prefix = WORKSPACE_TESTS + "/"
            configs: list[str] = []
            for path in self.files:
                if path.startswith(pkg_prefixes) or path.startswith(ws_tests_prefix):
                    continue
                if path in ("toolroom.lock", "tasks.py"):
                    continue
                if is_prose(path) or is_site(path) or reaches_no_package(path):
                    continue
                configs.append(path)
            self._root_configs = tuple(configs)
        return self._root_configs

    def root_config_owners(self) -> Mapping[str, frozenset[str]]:
        """Map extension-shipped root config paths to their owning extension names."""
        if self._root_config_owners is None:
            from livery.workshop._composition import closure
            from livery.workshop._extensions import (
                SELF,
                _requires_lookup,  # pyright: ignore[reportPrivateUsage]
                extension_content,
                root_set,
            )
            from livery.workshop._shipped_files import (
                FOR_CONTENT,
                ROOT_CONTENT,
                TEMPLATE,
            )

            owners: dict[str, set[str]] = {}
            seeds: set[str] = set()
            with contextlib.suppress(ValueError, OSError):
                seeds.update(root_set(self.root))
            for pkg in self.packages:
                seeds.update(pkg.extensions)
            exts = closure(sorted(seeds), _requires_lookup()) if seeds else ()
            for ext in exts:
                if ext == SELF:
                    continue
                content_dir = extension_content(ext)
                if content_dir is None:
                    continue
                root_dir = content_dir / ROOT_CONTENT
                if root_dir.is_dir():
                    for candidate in sorted(
                        root_dir.rglob("*"), key=lambda p: p.as_posix()
                    ):
                        if candidate.is_file():
                            rel = candidate.relative_to(root_dir).as_posix()
                            if rel.endswith(TEMPLATE):
                                rel = rel[: -len(TEMPLATE)]
                            owners.setdefault(rel, set()).add(ext)
                for_dir = content_dir / FOR_CONTENT
                if for_dir.is_dir():
                    for target_dir in sorted(
                        for_dir.iterdir(), key=lambda p: p.as_posix()
                    ):
                        target_root = target_dir / ROOT_CONTENT
                        if not target_root.is_dir():
                            continue
                        for candidate in sorted(
                            target_root.rglob("*"), key=lambda p: p.as_posix()
                        ):
                            if candidate.is_file():
                                rel = candidate.relative_to(target_root).as_posix()
                                if rel.endswith(TEMPLATE):
                                    rel = rel[: -len(TEMPLATE)]
                                owners.setdefault(rel, set()).update(
                                    (ext, target_dir.name)
                                )
            self._root_config_owners = {
                rel: frozenset(exts) for rel, exts in owners.items()
            }
        return self._root_config_owners

    def step_relevant_extensions(self, record: StepRecord) -> frozenset[str]:
        """Extension closure and step identity relevant to *record*'s root configs."""
        key = (record.extension, record.extensions, record.step)
        found = self._step_relevant_exts.get(key)
        if found is None:
            from livery.workshop._composition import closure
            from livery.workshop._extensions import (
                _requires_lookup,  # pyright: ignore[reportPrivateUsage]
            )
            from livery.workshop._steps import BASE_EXTENSION

            seeds = [
                name
                for name in (record.extension, *record.extensions)
                if name and name != BASE_EXTENSION
            ]
            names: set[str] = set()
            if seeds:
                names.update(closure(seeds, _requires_lookup()))
            if record.step:
                names.add(record.step)
            found = frozenset(names)
            self._step_relevant_exts[key] = found
        return found


def _matches_entry(
    entry: InputEntry,
    path: str,
    target: str,
    cache: FingerprintContext,
) -> bool:
    """Whether *path* is matched by an input entry under *target*."""
    from livery.workshop._categories import matches
    from livery.workshop._packages import WORKSPACE_TESTS

    if not entry.matches_suffix(path):
        return False
    in_target = target == "." or path.startswith(target + "/")
    if entry.category:
        unit_path, cat = cache.category_of_path(path)
        if cat != entry.category:
            return False
        return target == "." or unit_path == target
    if entry.channel:
        return in_target and cache.channel_of_path(path) == entry.channel
    if entry.set:
        if not in_target and target == WORKSPACE_TESTS:
            in_target = cache.category_of_path(path)[0] == WORKSPACE_TESTS
        return in_target and entry.set in cache.sets_of_path(path)
    if entry.glob:
        return in_target and matches(entry.glob, path)
    return False


def _matched_files(
    record: StepRecord,
    target: str,
    cache: FingerprintContext,
    *,
    exclude_categories: frozenset[str] = frozenset(),
) -> list[str]:
    """Sorted workspace-relative files read or widened by *record* on *target*."""
    from livery.workshop._packages import WORKSPACE_TESTS

    entries: tuple[InputEntry, ...] = (
        (*record.inputs.reads, *record.inputs.widens)
        if record.inputs is not None
        else ()
    )
    if target != "." and target != WORKSPACE_TESTS:
        candidates: Sequence[str] = cache.files_under(target)
    else:
        candidates = cache.files
    if not entries:
        # Step declares no explicit inputs: hash files under target (or root
        # contracts for workspace-wide steps).
        if target == ".":
            matched = list(candidates)
        else:
            prefix = target + "/"
            matched = [p for p in candidates if p.startswith(prefix)]
    else:
        matched = [
            path
            for path in candidates
            if any(_matches_entry(entry, path, target, cache) for entry in entries)
        ]
    if exclude_categories:
        matched = [
            path
            for path in matched
            if cache.category_of_path(path)[1] not in exclude_categories
        ]
    return matched


def step_fingerprint(
    record: StepRecord,
    ctx: PhaseContext,
    target: str,
    *,
    cache: FingerprintContext | None = None,
) -> str:
    """Deterministic SHA-256 fingerprint of what *record* reads on *target*."""
    from livery.workshop._packages import WORKSPACE_TESTS
    from livery.workshop._steps import option_value, root_option_value

    fp_cache = (
        cache
        if cache is not None
        else FingerprintContext.for_root(ctx.root, ctx.packages)
    )
    hasher = hashlib.sha256()

    def feed(tag: str, value: str) -> None:
        hasher.update(f"{tag}:{value}\n".encode())

    feed("schema", str(SCHEMA))
    feed("step", record.name)
    feed("scope", record.scope)
    feed("target", target)
    feed("extension", record.extension)

    package = (
        fp_cache.package_for(target)
        if ctx.packages is fp_cache.packages
        else next((p for p in ctx.packages if p.path == target), None)
    )

    # Governing extensions: the step's own extension plus any extension from
    # ``record.extensions`` active on *target*.
    governing_extensions: list[str] = []
    if record.extension:
        governing_extensions.append(record.extension)
    if record.extensions:
        active_set = fp_cache.target_extension_set(package, target)
        for ext in sorted(record.extensions):
            if active_set and ext not in active_set:
                continue
            if ext not in governing_extensions:
                governing_extensions.append(ext)

    # Pinned tool versions from ``record.tools`` and governing extensions'
    # ``[toolroom] requires``.
    from livery.toolroom import Requirement

    raw_tools: list[str] = list(record.tools)
    for ext in governing_extensions:
        raw_tools.extend(fp_cache.extension_required_tools(ext))
    tool_names = sorted(
        {Requirement.parse(tool, site=f"step {record.name}").name for tool in raw_tools}
    )
    for tool_name in tool_names:
        feed(f"tool:{tool_name}", fp_cache.tool_version(tool_name))

    # Root ``[toolchain.<ext>]`` settings and per-package ``[<ext>]`` overrides
    # across the transitive ``requires`` closure of governing extensions (so
    # changing e.g. ``[toolchain.rust] rust-version`` invalidates every rust,
    # clippy, rustfmt, nextest, and maturin unit while leaving Python green).
    tc_exts: set[str] = set()
    for ext in governing_extensions:
        tc_exts.update(fp_cache.extension_closure(ext))
    for ext in sorted(tc_exts):
        tc_dig = fp_cache.toolchain_digest(ext)
        if tc_dig:
            feed(f"toolchain:{ext}", tc_dig)
    if package is not None and tc_exts:
        from livery.footman import Failed
        from livery.workshop._contract import effective_package_contract

        eff_pkg: Mapping[str, Any] = {}
        try:
            eff_pkg = effective_package_contract(fp_cache.root, package)
        except (OSError, ValueError, Failed):
            eff_pkg = {}
        for ext in sorted(tc_exts):
            override = eff_pkg.get(ext)
            if isinstance(override, Mapping) and override:
                payload = json.dumps(
                    override,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                )
                feed(
                    f"pkg-toolchain:{ext}",
                    hashlib.sha256(payload.encode("utf-8")).hexdigest(),
                )

    # Item-tracked steps (answered by ``ci.test-items``) include
    # ``toolroom.lock``'s digest in their unit key so any tool pin bump wakes
    # up per-item selection, which then re-runs only items whose
    # ``native_tools`` pin moved.
    if fp_cache.is_item_step(record.name):
        feed("root:toolroom.lock", fp_cache.digest("toolroom.lock"))

    # ``drift.check`` depends on ``root_tests`` and ``python_dirs`` directory
    # shapes rendered into root tool configurations.
    if record.name == "drift.check":
        feed("drift:shape", fp_cache.drift_shape_digest())

    # Provider code (narrowed to transitive AST module reach of step callables
    # and governing extension.toml files) or resolved ``uv.lock`` closure.
    provider_digest, _reached_provider_files = fp_cache.step_provider_reach(
        record, governing_extensions
    )
    feed("providers", provider_digest)

    # Step options for the target package (or root options for the tests unit).
    exclude_categories: frozenset[str] = frozenset()
    if package is not None:
        try:
            pkg_root: Path | None = package.root
        except ValueError:
            pkg_root = None
        rt = fp_cache.root_step_options() if pkg_root == fp_cache.root else None
        feed(
            "opt:enabled", str(option_value(record, package, "enabled", root_tables=rt))
        )
        for opt in sorted(record.options, key=lambda o: o.name):
            val = option_value(record, package, opt.name, root_tables=rt)
            feed(f"opt:{opt.name}", repr(val))
            if opt.name == "check-tests" and val is False:
                exclude_categories = frozenset({"test", "test-support"})
    elif target == WORKSPACE_TESTS:
        ws_rt = fp_cache.root_step_options() if ctx.root == fp_cache.root else None
        feed(
            "opt:enabled",
            str(root_option_value(record, ctx.root, "enabled", root_tables=ws_rt)),
        )
        for opt in sorted(record.options, key=lambda o: o.name):
            val = root_option_value(record, ctx.root, opt.name, root_tables=ws_rt)
            feed(f"opt:{opt.name}", repr(val))
            if opt.name == "check-tests" and val is False:
                exclude_categories = frozenset({"test", "test-support"})

    # Matched files and their content digests.
    for path in _matched_files(
        record, target, fp_cache, exclude_categories=exclude_categories
    ):
        feed(f"file:{path}", fp_cache.digest(path))

    # Package targets also depend on closure-scoped root workspace configuration
    # and upstream workspace dependencies (so changing a dependency's source
    # invalidates its consumers without invalidating unrelated packages).
    if target != ".":
        if target == WORKSPACE_TESTS:
            for path in fp_cache.root_config_files():
                if not _reads_root_config(record, path, fp_cache):
                    continue
                if path == "uv.lock" and not record.reads_dependencies:
                    continue
                feed(f"root:{path}", fp_cache.digest(path))
            dep_targets = (
                tuple(sorted(p.path for p in ctx.packages))
                if record.reads_dependencies
                else ()
            )
        else:
            dep_targets = (
                fp_cache.dependency_paths(target) if record.reads_dependencies else ()
            )
            closure_paths = frozenset((target, *dep_targets))
            for path in fp_cache.root_config_files():
                if not _reads_root_config(record, path, fp_cache):
                    continue
                if path.endswith(".ini"):
                    feed(
                        f"root:{path}",
                        fp_cache.ini_config_digest(path, closure_paths),
                    )
                elif path == "uv.lock":
                    if not record.reads_dependencies:
                        continue
                    feed(f"root:{path}", fp_cache.lock_digest_for_paths(closure_paths))
                elif path == PROJECT_FILE:
                    feed(f"root:{path}", fp_cache.pyproject_digest(closure_paths))
                else:
                    feed(f"root:{path}", fp_cache.digest(path))
        for dep in dep_targets:
            if record.dependency_surface == "interface":
                hasher.update(fp_cache.dependency_interface_feed_bytes(dep))
            else:
                hasher.update(fp_cache.dependency_feed_bytes(dep))

    return hasher.hexdigest()


def proving_branch(
    root: Path, *, store: git.StateStore | None = None
) -> tuple[str, str]:
    """Return ``(branch, reason)`` for the pull request branch proving *root*'s tree.

    Scans ``proved/main/*`` and lingering ``proved/<branch>/*`` refs for the
    newest green entry naming a non-main branch whose recorded fingerprint
    matches a current judge unit on *root* (or whose SHA matches ``HEAD``
    when no registered step matches). Returns ``("", reason)`` when the store
    cannot be listed.
    """
    from livery.footman import Failed
    from livery.workshop import _steps
    from livery.workshop._ci_context import state_store
    from livery.workshop._packages import discover_packages
    from livery.workshop._phases import PhaseContext
    from livery.workshop._shard import ONE

    target_store = state_store(root) if store is None else store
    keys = FAMILY.listed(target_store)
    if keys is None:
        return "", "proved: keys could not be listed"
    if not keys:
        return "", ""
    try:
        packages = discover_packages(root)
    except ValueError:
        packages = ()
    try:
        head = git.head_sha(root)
    except git.GitError:
        head = ""
    fp_cache = FingerprintContext.for_root(root, packages)
    ctx = PhaseContext(root=root, packages=packages, trigger="pull-request", shard=ONE)
    computed_fps: dict[tuple[str, str], str] = {}

    def _current_fp(step_name: str, target: str) -> str:
        key = (step_name, target)
        if key not in computed_fps:
            try:
                record = _steps.step_for(step_name)
            except (KeyError, Failed):
                computed_fps[key] = ""
            else:
                computed_fps[key] = step_fingerprint(
                    record, ctx, target, cache=fp_cache
                )
        return computed_fps[key]

    best_when = ""
    best_branch = ""
    for base_key, leg_name in keys:
        found = FAMILY.at(base_key, leg_name).rows(target_store)
        if found.failed:
            continue
        for raw in found.rows:
            row = UnitRow.from_dict(raw.data)
            for entry in row.entries:
                if not entry.branch or entry.branch == MAIN:
                    continue
                if entry.counts.get(GREEN, 0) <= 0 or entry.flaky:
                    continue
                if entry.when < best_when:
                    continue
                expected_fp = _current_fp(row.step, row.target)
                matched = (bool(expected_fp) and entry.fingerprint == expected_fp) or (
                    not expected_fp and bool(head) and entry.sha == head
                )
                if matched:
                    best_when = entry.when
                    best_branch = entry.branch
    return best_branch, ""


def proved_unit_key(
    root: Path,
    packages: Sequence[Package],
    target: str,
    *,
    phase: str = "test",
    cache: FingerprintContext | None = None,
) -> str:
    """Return the proved row key for *target*'s registered steps in *phase*.

    When a single registered step in *phase* judges *target* (the common case),
    returns its exact `step_fingerprint`. When multiple steps in *phase* judge
    *target*, returns a SHA-256 digest over their sorted ``step=fingerprint``
    pairs. Returns ``""`` when no step in *phase* applies to *target*.
    """
    return proved_unit_keys(root, packages, (target,), phase=phase, cache=cache).get(
        target, ""
    )


def proved_unit_keys(
    root: Path,
    packages: Sequence[Package],
    targets: Sequence[str],
    *,
    phase: str = "test",
    cache: FingerprintContext | None = None,
) -> dict[str, str]:
    """Return a ``target -> proved row key`` mapping for *targets* in *phase*.

    Computes one shared `FingerprintContext` across all *targets* so callers
    measuring or unioning a whole workspace hash each file once.
    """
    from livery.workshop import _steps
    from livery.workshop._packages import WORKSPACE_TESTS, workspace_suite
    from livery.workshop._phases import PhaseContext

    if not targets:
        return {}
    phase_steps = sorted(
        (rec for rec in _steps.steps_by_name().values() if rec.phase == phase),
        key=lambda rec: rec.name,
    )
    if not phase_steps:
        return dict.fromkeys(targets, "")
    pkg_tuple = tuple(packages)
    by_path = {pkg.path: pkg for pkg in pkg_tuple}
    suite = workspace_suite(root)
    applicable: dict[str, list[StepRecord]] = {}
    for target in targets:
        if target == WORKSPACE_TESTS:
            matched = (
                [
                    rec
                    for rec in phase_steps
                    if rec.scope != _steps.PACKAGE and _steps.judges_unit(rec, suite)
                ]
                if suite is not None
                else []
            )
        else:
            pkg = by_path.get(target)
            matched = (
                [rec for rec in phase_steps if _steps.judges_unit(rec, pkg)]
                if pkg is not None
                else []
            )
        applicable[target] = matched
    if not any(applicable.values()):
        return dict.fromkeys(targets, "")
    fp_cache = (
        cache if cache is not None else FingerprintContext.for_root(root, pkg_tuple)
    )
    ctx = PhaseContext(root=root, packages=pkg_tuple)
    result: dict[str, str] = {}
    for target in targets:
        recs = applicable[target]
        if not recs:
            result[target] = ""
            continue
        fps = [
            (rec.name, step_fingerprint(rec, ctx, target, cache=fp_cache))
            for rec in recs
        ]
        if len(fps) == 1:
            result[target] = fps[0][1]
        else:
            digest = hashlib.sha256(
                "\n".join(f"{name}={fp}" for name, fp in fps).encode("utf-8")
            ).hexdigest()
            result[target] = digest
    return result


def _known_runners_for_root(root: Path) -> tuple[str, ...]:
    """Configured default and optional runners for *root*, or empty when absent."""
    from livery.workshop._contract import load_contract_unjudged
    from livery.workshop._runners import allowed_runners

    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return ()
    return allowed_runners(load_contract_unjudged(contract_path).get("ci") or {})


def non_degraded_legs(
    proved_tree: ProvedTree,
    *,
    known_runners: Sequence[str] = (),
) -> frozenset[str]:
    """Legs in *proved_tree.legs* whose runner is not in *proved_tree.degraded*."""
    if not proved_tree.degraded:
        return frozenset(proved_tree.legs)
    from livery.workshop._runners import runner_of_leg

    degraded_set = set(proved_tree.degraded)
    return frozenset(
        leg
        for leg in proved_tree.legs
        if runner_of_leg(leg, known_runners) not in degraded_set
    )


def _changed_listing_dirs(
    root: Path,
    changed_set: frozenset[str],
    *,
    before: str = "",
) -> set[str]:
    """Directories whose direct entry listing could have changed due to *changed_set*.

    When *before* names a readable git commit or tree, compares whether each
    changed path and its ancestor directories existed at *before* versus the
    current checkout so only directories whose direct child entry set actually
    changed are returned: modifying an existing file returns an empty set,
    adding a file under an existing directory returns only that directory, and
    creating or removing a whole directory includes its parent. Without a
    readable base tree, includes each changed path's immediate parent and only
    escalates to an ancestor when the child directory is absent or holds no
    untouched non-ignored sibling entries.
    """
    pairs: list[tuple[str, str]] = []
    child_rels: set[str] = set()
    changed_by_parent: dict[str, set[str]] = {}
    for rel in changed_set:
        cur = rel
        while cur:
            parent = cur.rpartition("/")[0] or "."
            pairs.append((parent, cur))
            child_rels.add(cur)
            changed_by_parent.setdefault(parent, set()).add(cur)
            cur = cur.rpartition("/")[0]

    if before and (root / ".git").exists():
        try:
            before_present: set[str] | None = set(
                git.object_ids(root, before, sorted(child_rels))
            )
        except (git.GitError, OSError):
            before_present = None
        if before_present is not None:
            changed_dirs: set[str] = set()
            for parent, child_rel in pairs:
                existed_before = child_rel in before_present
                exists_now = os.path.lexists(root / child_rel)
                if existed_before != exists_now:
                    changed_dirs.add(parent)
            return changed_dirs

    extra_ignored = _gitignore_dir_names(root)
    tracked_files, tracked_dirs = tracked_repo_paths(root)
    changed_dirs = set()
    for rel in changed_set:
        parent = rel.rpartition("/")[0] or "."
        changed_dirs.add(parent)
        cur = rel.rpartition("/")[0]
        while cur:
            target = root / cur
            has_untouched_sibling = False
            if target.is_dir():
                touched_children = changed_by_parent.get(cur, set())
                try:
                    for entry in target.iterdir():
                        name = entry.name
                        entry_rel = f"{cur}/{name}"
                        if entry_rel in touched_children:
                            continue
                        if (
                            entry_rel in tracked_files
                            or entry_rel in tracked_dirs
                            or (
                                not _is_ignored_dir_entry(name)
                                and name not in extra_ignored
                            )
                        ):
                            has_untouched_sibling = True
                            break
                except OSError:
                    has_untouched_sibling = False
            if has_untouched_sibling:
                break
            grandparent = cur.rpartition("/")[0] or "."
            changed_dirs.add(grandparent)
            cur = cur.rpartition("/")[0]
    return changed_dirs


def affected_recorded_items(
    root: Path,
    changed_paths: Sequence[str],
    *,
    before: str = "",
    store: git.StateStore | None = None,
    bases: Sequence[str] = (MAIN,),
    legs: Sequence[str] = (),
    fetch_on_miss: bool = False,
    local: bool = False,
) -> tuple[dict[str, tuple[str, ...]], str]:
    """Map ``step -> sorted affected items`` from base item read-sets.

    Scans recorded item-level rows under ``proved/<base>/<leg>`` (and
    ``proved-local`` when *local* is true) for any item whose newest
    read-set's ``files`` or ``absent`` intersects *changed_paths*, or
    whose recorded ``dirs`` digest changed for a directory whose direct
    entry listing changed. Missing refs return ``({}, "")``; a real store
    read failure returns ``({}, reason)`` so callers fail open.
    """
    if not changed_paths:
        return {}, ""
    from livery.workshop._ci_context import state_store

    changed_set = frozenset(_normalize_relpath(p) for p in changed_paths if p)
    if not changed_set:
        return {}, ""
    changed_ancestors = _changed_listing_dirs(root, changed_set, before=before)
    target_store = state_store(root) if store is None else store
    dir_cache: dict[str, str] = {}
    piece_cache: dict[tuple[str, str], str] = {}
    digesters_loaded = False
    digesters_map: Mapping[str, PieceDigester] = {}

    def _piece_digest(rel_path: str, piece_name: str) -> str:
        nonlocal digesters_loaded, digesters_map
        key = (rel_path, piece_name)
        cached = piece_cache.get(key)
        if cached is None:
            if not digesters_loaded:
                digesters_map = workspace_piece_digesters(root)
                digesters_loaded = True
            cached = digest_piece(root, rel_path, piece_name, digesters=digesters_map)
            piece_cache[key] = cached
        return cached

    def _dir_digest(directory: str) -> str:
        cached = dir_cache.get(directory)
        if cached is None:
            cached = dir_listing_digest(root, directory)
            dir_cache[directory] = cached
        return cached

    def _scan_rows(
        found: git.Rows,
        hits: dict[str, set[str]],
    ) -> None:
        blob_hits: dict[str, bool] = {}
        for raw in found.rows:
            row = UnitRow.from_dict(raw.data)
            entry = next((e for e in row.entries if e.read_set), None)
            if entry is None:
                continue
            blob_key = entry.read_set
            matched = blob_hits.get(blob_key)
            if matched is None:
                text = found.blobs.get(read_set_blob_name(blob_key))
                if text is None:
                    matched = False
                else:
                    try:
                        blob_data = json.loads(text)
                    except ValueError:
                        blob_data = None
                    if isinstance(blob_data, Mapping):
                        rs = decode_footprint_blob(blob_data)
                        matched = bool(changed_set & set(rs.files)) or bool(
                            changed_set & set(rs.absent)
                        )
                        if not matched and rs.pieces:
                            matched = any(
                                p_path in changed_set
                                and _piece_digest(p_path, p_name) != expected
                                for (p_path, p_name), expected in rs.pieces.items()
                            )
                        if not matched and rs.dirs:
                            overlap = changed_ancestors & set(rs.dirs)
                            if overlap:
                                matched = any(
                                    _dir_digest(d) != rs.dirs[d] for d in overlap
                                )
                    else:
                        matched = False
                blob_hits[blob_key] = matched
            if matched:
                hits.setdefault(row.step, set()).add(row.target)

    def _scan() -> tuple[dict[str, tuple[str, ...]], str]:
        hits: dict[str, set[str]] = {}
        if local:
            if store is None:
                from livery.workshop._local_strongroom import ProofStore

                sr_rows, sr_blobs = ProofStore.for_checkout(root).read_rows_with_blobs()
                if sr_rows:
                    _scan_rows(
                        git.Rows(
                            rows=tuple(
                                git.Row(name=r.unit, data=r.to_dict()) for r in sr_rows
                            ),
                            blobs=sr_blobs,
                        ),
                        hits,
                    )
            else:
                local_found = LOCAL.rows(target_store)
                if not local_found.failed and local_found.rows:
                    _scan_rows(local_found, hits)
        series_keys: list[tuple[str, str]] = []
        if legs:
            for base in bases:
                base_slug = git.slug(base)
                for leg in legs:
                    series_keys.append((base_slug, git.slug(leg)))
        else:
            for base in bases:
                listed = FAMILY.listed(target_store, base)
                if listed is None:
                    return {}, "proved store unavailable"
                series_keys.extend(
                    (parts[0], parts[1]) for parts in listed if len(parts) == 2
                )
        for base_slug, leg_slug in sorted(set(series_keys)):
            found = FAMILY.at(base_slug, leg_slug).rows(target_store)
            if found.failed:
                return {}, found.reason
            if found.rows:
                _scan_rows(found, hits)
        return {step: tuple(sorted(items)) for step, items in sorted(hits.items())}, ""

    if fetch_on_miss:
        prefixes = (
            tuple(
                f"{FAMILY.name}/{git.slug(base)}/{git.slug(leg)}"
                for base in bases
                for leg in legs
            )
            if legs
            else tuple(f"{FAMILY.name}/{git.slug(base)}/" for base in bases)
        )
        with (
            contextlib.suppress(git.GitError),
            git.remote_snapshot(target_store, fetch=prefixes, quarantine=True),
        ):
            return _scan()
    with (
        contextlib.suppress(git.GitError),
        git.remote_snapshot(target_store, quarantine=True),
    ):
        return _scan()
    return _scan()


def _tree_proved_for_legs(
    root: Path,
    sha: str,
    legs: Sequence[str],
    *,
    store: git.StateStore,
    fetch_on_miss: bool,
) -> bool:
    """Whether `TREES` records *sha*'s tree as proved and non-degraded across *legs*."""
    try:
        tree_id = git.run(root, "rev-parse", f"{sha}:").strip()
    except git.GitError:
        return False
    if not tree_id:
        return False
    stamped, _ = read_proved_tree(root, tree_id, store=store)
    if stamped is None and fetch_on_miss:
        with (
            contextlib.suppress(git.GitError),
            git.remote_snapshot(store, fetch=(TREES.name,)),
        ):
            stamped, _ = read_proved_tree(root, tree_id, store=store)
    if stamped is None:
        return False
    known = _known_runners_for_root(root)
    return set(legs).issubset(non_degraded_legs(stamped, known_runners=known))


def base_proved(
    root: Path, base: str, *, store: git.StateStore | None = None
) -> tuple[bool, str]:
    """Whether ``proved/trees`` vouches for ``origin/<base>`` on non-degraded legs."""
    from livery.workshop._ci_context import state_store
    from livery.workshop._triggers import check_legs

    try:
        sha = git.remote_head(root, base)
    except git.GitError as error:
        return False, str(error)
    if not sha:
        return False, f"no commit at origin/{base}"
    target_store = state_store(root) if store is None else store
    legs = check_legs(root)
    if not legs:
        return False, ""
    if _tree_proved_for_legs(
        root, sha, legs, store=target_store, fetch_on_miss=store is None
    ):
        return True, ""
    return False, ""


#: Provenance kind on a `ProvedTree` stamp in ``proved/trees``.
ProvedTreeKind: TypeAlias = Literal["direct", "batch-member"]
PROVED_TREE_DIRECT: ProvedTreeKind = "direct"
PROVED_TREE_BATCH_MEMBER: ProvedTreeKind = "batch-member"


@dataclass(frozen=True)
class ProvedTree:
    """Record that a git tree hash was proved green across a set of check legs.

    Attributes:
        tree: Git tree object id (``HEAD:``).
        branch: Proved-record base key (``main`` or branch slug) that proved it.
        run: Forge run id that stamped this tree.
        sha: Commit SHA checked out by that run.
        legs: Sorted platform leg labels proved green for this tree.
        when: ISO 8601 UTC timestamp stamped on the row.
        kind: ``"direct"`` when this tree itself ran and passed CI, or
            ``"batch-member"`` for an intermediate squash tree covered by a
            directly proved batch tip tree.
        batch_tree: When *kind* is ``"batch-member"``, the git tree SHA of the
            batch tip stamped ``"direct"`` in ``proved/trees``; empty otherwise.
    """

    tree: str
    branch: str
    run: str
    sha: str
    legs: tuple[str, ...]
    when: str = ""
    degraded: tuple[str, ...] = ()
    kind: ProvedTreeKind = "direct"
    batch_tree: str = ""
    ratchet_series: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize as a JSON-compatible dictionary."""
        out: dict[str, Any] = {
            "branch": self.branch,
            "kind": self.kind,
            "legs": list(self.legs),
            "run": self.run,
            "sha": self.sha,
            "tree": self.tree,
        }
        if self.degraded:
            out["degraded"] = list(self.degraded)
        if self.batch_tree:
            out["batch_tree"] = self.batch_tree
        if self.ratchet_series:
            out["ratchet_series"] = {
                series_name: {
                    row_name: dict(row_data) for row_name, row_data in rows.items()
                }
                for series_name, rows in self.ratchet_series.items()
                if rows
            }
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, when: str = "") -> ProvedTree | None:
        """Deserialize from a `TREES` row; returns ``None`` if malformed."""
        tree = str(data.get("tree", "") or "")
        branch = str(data.get("branch", "") or "")
        run = str(data.get("run", "") or "")
        sha = str(data.get("sha", "") or "")
        raw_legs = data.get("legs")
        if not tree or not branch or not isinstance(raw_legs, list):
            return None
        legs = tuple(sorted({str(leg) for leg in raw_legs if str(leg)}))
        if not legs:
            return None
        raw_degraded = data.get("degraded")
        degraded = (
            tuple(sorted({str(r) for r in raw_degraded if str(r)}))
            if isinstance(raw_degraded, list)
            else ()
        )
        raw_kind = str(data.get("kind", "") or PROVED_TREE_DIRECT)
        if raw_kind not in (PROVED_TREE_DIRECT, PROVED_TREE_BATCH_MEMBER):
            return None
        kind: ProvedTreeKind = (
            PROVED_TREE_BATCH_MEMBER
            if raw_kind == PROVED_TREE_BATCH_MEMBER
            else PROVED_TREE_DIRECT
        )
        batch_tree = str(data.get("batch_tree", "") or "")
        raw_ratchet = data.get("ratchet_series")
        ratchet_series: dict[str, dict[str, dict[str, Any]]] = {}
        if isinstance(raw_ratchet, Mapping):
            for s_name, s_rows in raw_ratchet.items():
                if not isinstance(s_rows, Mapping):
                    continue
                cleaned_rows = {
                    str(r_name): dict(r_val)
                    for r_name, r_val in s_rows.items()
                    if isinstance(r_val, Mapping)
                }
                if cleaned_rows:
                    ratchet_series[str(s_name)] = cleaned_rows
        return cls(
            tree=tree,
            branch=branch,
            run=run,
            sha=sha,
            legs=legs,
            when=when or str(data.get("when", "") or ""),
            degraded=degraded,
            kind=kind,
            batch_tree=batch_tree,
            ratchet_series=ratchet_series,
        )


#: Local spool file where gate judges record generic ratchet-series candidates
#: on PR / queue branches so ``_stamp_green_tree`` persists them onto
#: ``proved/trees/<tree_id>`` for ``promote_proved_tree_to_main`` to apply on main.
RATCHET_SERIES_FILE = ".workshop/ratchet-series.json"


def leave_ratchet_series(
    root: Path,
    series_name: str,
    rows: Mapping[str, Mapping[str, Any]],
) -> None:
    """Record generic ratchet candidate *rows* for *series_name* on this checkout."""
    if not series_name or not rows:
        return
    path = root / RATCHET_SERIES_FILE
    existing: dict[str, dict[str, dict[str, Any]]] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text("utf-8"))
            if isinstance(loaded, dict):
                existing = {
                    str(k): {
                        str(rk): dict(rv)
                        for rk, rv in v.items()
                        if isinstance(rv, Mapping)
                    }
                    for k, v in loaded.items()
                    if isinstance(v, Mapping)
                }
        except (OSError, ValueError):
            existing = {}
    bucket = existing.setdefault(series_name, {})
    for row_key, row_data in rows.items():
        bucket[row_key] = dict(row_data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, sort_keys=True), encoding="utf-8")


def read_ratchet_series(root: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Read spooled ratchet-series candidates recorded during this gate run."""
    path = root / RATCHET_SERIES_FILE
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(loaded, Mapping):
        return {}
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for s_name, s_rows in loaded.items():
        if not isinstance(s_rows, Mapping):
            continue
        cleaned = {
            str(rk): dict(rv) for rk, rv in s_rows.items() if isinstance(rv, Mapping)
        }
        if cleaned:
            out[str(s_name)] = cleaned
    return out


def clear_ratchet_series(root: Path) -> None:
    """Remove any spooled ratchet-series file under *root*."""
    (root / RATCHET_SERIES_FILE).unlink(missing_ok=True)


def head_tree_id(root: Path) -> str:
    """Return the git tree object id of ``HEAD:``, or ``""`` on error."""
    try:
        return git.run(root, "rev-parse", "HEAD:").strip()
    except git.GitError:
        return ""


def tree_row_name(tree_id: str) -> str:
    """Stable row filename on `TREES` for git tree hash *tree_id*."""
    return f"{tree_id}.json"


def read_proved_tree(
    root: Path,
    tree_id: str,
    *,
    store: git.StateStore | None = None,
) -> tuple[ProvedTree | None, str]:
    """Look up a green `ProvedTree` stamp for *tree_id*; ``(None, "")`` if absent."""
    if not tree_id:
        return None, ""
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    found, why = TREES.row(target_store, tree_row_name(tree_id))
    if why:
        return None, why
    if found is None:
        return None, ""
    parsed = ProvedTree.from_dict(found.data, when=found.when)
    if parsed is None or parsed.tree != tree_id:
        return None, ""
    return parsed, ""


def stamp_proved_tree(
    root: Path,
    *,
    tree_id: str,
    branch: str,
    run_id: str,
    sha: str,
    legs: Sequence[str],
    degraded: Sequence[str] = (),
    ratchet_series: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    store: git.StateStore | None = None,
) -> str:
    """Record *tree_id* as proved green across *legs* on `TREES`; ``""`` or reason."""
    if not tree_id:
        return "no git tree id for HEAD"
    normalized_legs = tuple(sorted({leg for leg in legs if leg}))
    if not normalized_legs:
        return "no check legs to stamp"
    normalized_degraded = tuple(sorted({r for r in degraded if r}))
    normalized_ratchet = (
        {
            s_name: {rk: dict(rv) for rk, rv in s_rows.items()}
            for s_name, s_rows in ratchet_series.items()
            if s_rows
        }
        if ratchet_series
        else {}
    )
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    record = ProvedTree(
        tree=tree_id,
        branch=MAIN if branch == MAIN else git.slug(branch),
        run=run_id,
        sha=sha,
        legs=normalized_legs,
        degraded=normalized_degraded,
        ratchet_series=normalized_ratchet,
    )
    return TREES.put(
        target_store,
        {tree_row_name(tree_id): record.to_dict()},
        message=f"proved: tree {tree_id[:12]} ({len(normalized_legs)} leg(s))",
    )


def stamp_batch_proved_trees(
    root: Path,
    *,
    tip_tree: str,
    member_trees: Sequence[str],
    branch: str,
    run_id: str,
    sha: str,
    legs: Sequence[str],
    degraded: Sequence[str] = (),
    ratchet_series: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    store: git.StateStore | None = None,
) -> str:
    """Stamp *tip_tree* as ``direct`` and unproved *member_trees* as ``batch-member``.

    Every intermediate tree in *member_trees* (other than *tip_tree*) that is
    not already stamped ``kind == "direct"`` on `TREES` receives a
    ``kind = "batch-member"`` row pointing at ``batch_tree = tip_tree``.
    Writes all rows in one atomic `TREES.put`.
    """
    if not tip_tree:
        return "no git tree id for batch tip"
    normalized_legs = tuple(sorted({leg for leg in legs if leg}))
    if not normalized_legs:
        return "no check legs to stamp"
    normalized_degraded = tuple(sorted({r for r in degraded if r}))
    normalized_ratchet = (
        {
            s_name: {rk: dict(rv) for rk, rv in s_rows.items()}
            for s_name, s_rows in ratchet_series.items()
            if s_rows
        }
        if ratchet_series
        else {}
    )
    from livery.workshop._ci_context import state_store

    target_store = state_store(root) if store is None else store
    branch_key = MAIN if branch == MAIN else git.slug(branch)
    tip_record = ProvedTree(
        tree=tip_tree,
        branch=branch_key,
        run=run_id,
        sha=sha,
        legs=normalized_legs,
        degraded=normalized_degraded,
        kind=PROVED_TREE_DIRECT,
        ratchet_series=normalized_ratchet,
    )
    rows: dict[str, dict[str, Any]] = {tree_row_name(tip_tree): tip_record.to_dict()}
    unique_members = tuple(
        dict.fromkeys(
            t.strip() for t in member_trees if t.strip() and t.strip() != tip_tree
        )
    )
    with git.remote_snapshot(target_store, fetch=(TREES.name,)):
        for member_tree in unique_members:
            existing, why = read_proved_tree(root, member_tree, store=target_store)
            if not why and existing is not None and existing.kind == PROVED_TREE_DIRECT:
                continue
            member_record = ProvedTree(
                tree=member_tree,
                branch=branch_key,
                run=run_id,
                sha=sha,
                legs=normalized_legs,
                degraded=normalized_degraded,
                kind=PROVED_TREE_BATCH_MEMBER,
                batch_tree=tip_tree,
            )
            rows[tree_row_name(member_tree)] = member_record.to_dict()
        return TREES.put(
            target_store,
            rows,
            message=(
                f"proved: batch tree {tip_tree[:12]}"
                f" (+{len(rows) - 1} member(s), {len(normalized_legs)} leg(s))"
            ),
        )


def is_tree_proved(
    root: Path,
    tree_id: str,
    *,
    expected_legs: Sequence[str] | None = None,
    store: git.StateStore | None = None,
    fetch: bool = True,
) -> bool:
    """Return True when *tree_id* has a green non-degraded ``proved/trees`` stamp.

    Reads ``workshop.toml`` without judging extension tables so isolated
    runners (such as the merge queue) can call this without workspace
    extensions installed. Rejects trees when any package has an active escape,
    when the stamp is degraded, or when any required leg is absent.

    Args:
        root: Workspace root directory containing ``workshop.toml``.
        tree_id: Git tree object SHA to verify.
        expected_legs: Explicit required ``check-<runner>-<version>`` leg labels.
            Derived unjudged from ``workshop.toml`` when omitted.
        store: Optional state store override.
        fetch: Whether to open a remote snapshot fetching ``proved/trees`` and
            ``escapes`` before reading.

    Returns:
        True only when *tree_id* is verified green and non-degraded across
        every expected leg.
    """
    if not tree_id:
        return False
    from contextlib import nullcontext

    from livery.footman import Failed
    from livery.workshop._ci_context import state_store
    from livery.workshop._contract import load_contract_unjudged
    from livery.workshop._pythons import gate_pythons_unjudged
    from livery.workshop._runners import allowed_runners

    contract_path = root / "workshop.toml"
    ci: Mapping[str, Any] = {}
    if contract_path.is_file():
        try:
            loaded = load_contract_unjudged(contract_path)
            raw_ci = loaded.get("ci")
            if isinstance(raw_ci, Mapping):
                ci = raw_ci
        except (Failed, OSError, UnicodeDecodeError):
            return False
    if expected_legs is not None:
        required = tuple(leg for leg in expected_legs if leg)
    else:
        if not contract_path.is_file():
            return False
        raw_runners = ci.get("runners")
        runners = (
            [str(r) for r in raw_runners if str(r)]
            if isinstance(raw_runners, list) and raw_runners
            else ["ubuntu-latest"]
        )
        versions = gate_pythons_unjudged(root)
        required = tuple(
            f"test-{runner}-{version}" for runner in runners for version in versions
        )
    if not required:
        return False
    known = allowed_runners(ci) if ci else ()
    target_store = state_store(root) if store is None else store
    snap_ctx = (
        git.remote_snapshot(target_store, fetch=(TREES.name, ESCAPES.name))
        if fetch
        else nullcontext()
    )
    try:
        with snap_ctx:
            escaped, escaped_why = active_escaped_packages(root, store=target_store)
            if escaped_why or escaped:
                return False
            proved_tree, why = read_proved_tree(root, tree_id, store=target_store)
            if why or proved_tree is None:
                return False
            if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
                if not proved_tree.batch_tree:
                    return False
                batch_tip, tip_why = read_proved_tree(
                    root, proved_tree.batch_tree, store=target_store
                )
                if (
                    tip_why
                    or batch_tip is None
                    or batch_tip.kind != PROVED_TREE_DIRECT
                    or batch_tip.degraded
                ):
                    return False
                valid = non_degraded_legs(batch_tip, known_runners=known)
                return set(required) <= valid
            if proved_tree.degraded:
                return False
            valid = non_degraded_legs(proved_tree, known_runners=known)
            return set(required) <= valid
    except (git.GitError, OSError):
        return False


def is_superseded_on_main(
    root: Path,
    head_sha: str = "",
    *,
    default_branch: str = MAIN,
) -> bool:
    """Whether *head_sha* (or ``HEAD``) is superseded on ``origin/<default_branch>``.

    Used on ``push`` to ``main`` for a ``batch-member`` commit so already-
    superseded intermediate commits fast-exit without running redundant
    ``docs`` / ``pages`` / ``coverage`` / ``release`` / ``janitor`` work.
    Fails closed (returns ``False``) on shallow clones or unreachable remotes.
    """
    try:
        sha = head_sha or git.head_sha(root)
    except git.GitError:
        return False
    if not sha:
        return False
    try:
        origin_sha = git.remote_head(root, default_branch)
    except git.GitError:
        origin_sha = ""
    if not origin_sha or origin_sha == sha:
        try:
            res = git.call(
                root,
                "fetch",
                "--quiet",
                "--no-tags",
                "origin",
                f"refs/heads/{default_branch}:refs/remotes/origin/{default_branch}",
            )
            if res.code == 0:
                origin_sha = git.remote_head(root, default_branch)
        except git.GitError:
            return False
    if not origin_sha or origin_sha == sha:
        return False
    try:
        return git.is_ancestor(root, sha, f"origin/{default_branch}")
    except git.GitError:
        return False


def is_superseded_batch_member(
    root: Path,
    *,
    run: RunContext | None = None,
    store: git.StateStore | None = None,
) -> tuple[ProvedTree | None, bool]:
    """Return ``(proved_tree, superseded)`` when *run* is a ``batch-member`` main push.

    Returns ``(None, False)`` outside a ``push`` to ``main``, when ``HEAD`` has
    no ``proved/trees`` row, or when ``HEAD`` is stamped ``kind == "direct"``.
    """
    from livery.workshop._ci_context import is_main_push, run_context, state_store

    active_run = run_context() if run is None else run
    if not is_main_push(active_run):
        return None, False
    tree_id = head_tree_id(root)
    if not tree_id:
        return None, False
    target_store = state_store(root) if store is None else store
    try:
        with git.remote_snapshot(target_store, fetch=(TREES.name,)):
            proved_tree, why = read_proved_tree(root, tree_id, store=target_store)
    except (git.GitError, OSError):
        return None, False
    if why or proved_tree is None or proved_tree.kind != PROVED_TREE_BATCH_MEMBER:
        return None, False
    sha = active_run.head_sha if active_run is not None else ""
    return proved_tree, is_superseded_on_main(root, sha)


#: How long a kept ``proved-parts`` row stays before promotion/janitor drops it.
PARTS_KEPT_FOR = timedelta(days=1)

#: Maximum distinct closures retained per unit once rows age past `PARTS_MIN_KEPT_AGE`.
KEEP_PARTS_CLOSURES = 5

#: Minimum age below which kept ``proved-parts`` rows stay for in-flight runs.
PARTS_MIN_KEPT_AGE = timedelta(hours=2)

#: UTC timestamp format at the start of a kept ``proved-parts`` filename.
_PARTS_KEPT_STAMP = "%Y%m%dT%H%M%SZ"


def _parse_kept_part_name(name: str) -> tuple[datetime, str, str] | None:
    """Parse ``<stamp>.<closure>.<slug>.json`` into ``(when, closure, slug)``."""
    if not name.endswith(".json"):
        return None
    pieces = name.removesuffix(".json").split(".")
    if len(pieces) != 3 or not pieces[1] or not pieces[2]:
        return None
    try:
        when = datetime.strptime(pieces[0], _PARTS_KEPT_STAMP).replace(tzinfo=UTC)
    except ValueError:
        return None
    return when, pieces[1], pieces[2]


def _is_expired_kept_part(name: str, now: datetime) -> bool:
    """Whether *name* is a kept ``proved-parts`` row older than `PARTS_KEPT_FOR`."""
    if "/" in name or name.startswith(PARTS_BLOBS_PREFIX) or name.count(".") <= 1:
        return False
    parsed = _parse_kept_part_name(name)
    if parsed is None:
        return True
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return moment - parsed[0] > PARTS_KEPT_FOR


def _prunable_kept_parts(names: Iterable[str], now: datetime) -> frozenset[str]:
    """Kept ``proved-parts`` row names to drop at *now*.

    Drops rows older than `PARTS_KEPT_FOR` or with an unparseable shape/stamp,
    unconditionally retains every row younger than `PARTS_MIN_KEPT_AGE`, and
    caps each unit at `KEEP_PARTS_CLOSURES` distinct closures once rows reach
    `PARTS_MIN_KEPT_AGE` (dropping excess older rows and duplicate older stamps
    for the same ``(unit, closure)``).
    """
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    drop: set[str] = set()
    by_slug: dict[str, list[tuple[datetime, str, str]]] = {}
    for name in names:
        if "/" in name or name.startswith(PARTS_BLOBS_PREFIX) or name.count(".") <= 1:
            continue
        parsed = _parse_kept_part_name(name)
        if parsed is None:
            drop.add(name)
            continue
        when, closure_key, slug = parsed
        if moment - when > PARTS_KEPT_FOR:
            drop.add(name)
            continue
        by_slug.setdefault(slug, []).append((when, closure_key, name))

    for entries in by_slug.values():
        young: list[tuple[datetime, str, str]] = []
        aged: list[tuple[datetime, str, str]] = []
        for entry in entries:
            if moment - entry[0] < PARTS_MIN_KEPT_AGE:
                young.append(entry)
            else:
                aged.append(entry)
        young.sort(key=lambda item: (item[0], item[2]), reverse=True)
        young_closures: set[str] = set()
        for _when, closure_key, name in young:
            if closure_key in young_closures:
                drop.add(name)
            else:
                young_closures.add(closure_key)
        budget = max(0, KEEP_PARTS_CLOSURES - len(young_closures))
        seen = set(young_closures)
        added = 0
        aged.sort(key=lambda item: (item[0], item[2]), reverse=True)
        for _when, closure_key, name in aged:
            if closure_key in seen:
                drop.add(name)
            elif added < budget:
                seen.add(closure_key)
                added += 1
            else:
                drop.add(name)
    return frozenset(drop)


def _collect_json_strings(
    value: Any,
    out: set[str],
    candidates: frozenset[str] | None = None,
) -> None:
    """Collect string keys and values inside a decoded JSON structure.

    When *candidates* is provided, records only strings present in *candidates*
    and skips non-container scalar list/dict elements without recursing.
    """
    if isinstance(value, str):
        if candidates is None or value in candidates:
            out.add(value)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and (candidates is None or key in candidates):
                out.add(key)
            if isinstance(item, str):
                if candidates is None or item in candidates:
                    out.add(item)
            elif isinstance(item, (Mapping, list)):
                _collect_json_strings(item, out, candidates)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                if candidates is None or item in candidates:
                    out.add(item)
            elif isinstance(item, (Mapping, list)):
                _collect_json_strings(item, out, candidates)


def _find_orphan_part_blobs(
    blob_names: Sequence[str],
    surviving_rows: Iterable[Mapping[str, Any] | None],
    dropped_rows: Iterable[Mapping[str, Any] | None] = (),
) -> frozenset[str]:
    """Lazily return ``blobs/**`` entries not referenced by any surviving JSON row.

    Exits early as soon as every blob in *blob_names* has been matched in a
    surviving row so untouched kept rows never need to be decoded or walked.
    Fails closed (returning an empty set) if any inspected surviving row is
    ``None`` (unreadable) or if neither surviving nor dropped rows carry blob
    references or a ``parts`` table.
    """
    if not blob_names:
        return frozenset()
    stem_by_blob = {name: Path(name).stem for name in blob_names}
    candidates = frozenset(blob_names) | frozenset(
        stem for stem in stem_by_blob.values() if stem
    )
    unseen = set(blob_names)
    surviving_tokens: set[str] = set()
    has_parts_schema = False
    saw_surviving = False

    for row in surviving_rows:
        if row is None:
            return frozenset()
        saw_surviving = True
        if "parts" in row:
            has_parts_schema = True
        before_len = len(surviving_tokens)
        _collect_json_strings(row, surviving_tokens, candidates)
        if len(surviving_tokens) != before_len:
            unseen.difference_update(
                name
                for name in tuple(unseen)
                if name in surviving_tokens
                or (stem_by_blob[name] and stem_by_blob[name] in surviving_tokens)
            )
            if not unseen:
                return frozenset()

    if not saw_surviving:
        return frozenset(blob_names)

    if len(unseen) == len(blob_names) and not has_parts_schema:
        dropped_tokens: set[str] = set()
        for row in dropped_rows:
            if row is None:
                continue
            if "parts" in row:
                has_parts_schema = True
            _collect_json_strings(row, dropped_tokens, candidates)
        dropped_referenced = any(
            name in dropped_tokens
            or (stem_by_blob[name] and stem_by_blob[name] in dropped_tokens)
            for name in blob_names
        )
        if not has_parts_schema and not dropped_referenced:
            return frozenset()

    return frozenset(name for name in blob_names if name in unseen)


def _unreferenced_part_blobs(
    blob_names: Sequence[str],
    surviving_rows: Sequence[Mapping[str, Any]],
    dropped_rows: Sequence[Mapping[str, Any]] = (),
) -> frozenset[str]:
    """Return ``blobs/**`` entries not referenced by any surviving JSON row.

    A blob entry ``blobs/<rel>`` is referenced if its full path or its stem
    (``Path(name).stem``) appears as a string in any surviving row's JSON
    structure. When surviving rows exist but neither surviving nor dropped rows
    carry blob references or a ``parts`` table, fails closed and keeps all
    blobs so opaque extensions without row-to-blob links stay intact.
    """
    return _find_orphan_part_blobs(blob_names, surviving_rows, dropped_rows)


def _numeric_run(data: Mapping[str, Any] | None) -> int | None:
    """Return integer CI run id from a decoded part row when present."""
    if not isinstance(data, Mapping):
        return None
    raw = str(data.get("run", "") or "").strip()
    return int(raw) if raw.isdigit() else None


def _resolve_valid_rows_lookup(
    root: Path, leg_by_slug: Mapping[str, str]
) -> Callable[[str, str], frozenset[str] | None]:
    """Build a cached ``(ext, leg_slug) -> valid_rows | None`` lookup for *root*."""
    providers: Mapping[str, ProvedPartsValidRows] = {}
    if leg_by_slug and (root / "workshop.toml").is_file():
        from livery.workshop._queries import PROVED_PARTS_VALID_ROWS, answer

        try:
            providers = answer(root, PROVED_PARTS_VALID_ROWS)
        except Exception:
            providers = {}
    cache: dict[tuple[str, str], frozenset[str] | None] = {}

    def _lookup(ext: str, leg_slug: str) -> frozenset[str] | None:
        key = (ext, leg_slug)
        if key in cache:
            return cache[key]
        leg_label = leg_by_slug.get(leg_slug)
        provider = providers.get(ext) if leg_label is not None else None
        if provider is None or leg_label is None:
            cache[key] = None
            return None
        try:
            resolved: frozenset[str] | None = provider(root, leg=leg_label)
        except Exception:
            resolved = None
        cache[key] = resolved
        return resolved

    return _lookup


def _merge_parts_entries_for_promotion(
    existing: dict[str, bytes],
    incoming: dict[str, bytes],
    read_text: Callable[[bytes], str],
    *,
    stamp: str,
    now: datetime | None = None,
    preserve_newer_run: bool = False,
    valid_rows: Collection[str] | None = None,
    stamp_since: bool = False,
) -> tuple[dict[str, bytes], dict[str, str]]:
    """Merge branch ``proved-parts`` blob OIDs onto ``main`` without rewriting blobs.

    Current rows (top-level files with a single dot) in *incoming* replace
    *existing*'s current rows, demoting any replaced ``main`` current row whose
    ``closure`` changed into a kept row under ``<stamp>.<closure>.<name>`` by
    reusing its existing blob OID (unchanged closures keep ``main``'s existing
    blob OID when their payload matches, and never create duplicate kept rows).
    Branch-local kept rows in *incoming* are not copied onto ``main``. When
    *valid_rows* is given, any surviving current row not in *valid_rows* is
    likewise demoted to a kept row (or dropped when it carries no closure),
    preventing deleted or retired units from lingering on ``main``. Kept rows
    are bounded by `PARTS_KEPT_FOR`, `PARTS_MIN_KEPT_AGE`, and
    `KEEP_PARTS_CLOSURES`, and unreferenced ``blobs/**`` entries are dropped
    while preserving every blob referenced by any surviving current or kept row.
    """
    moment = now or datetime.now(UTC)
    promoted_since = moment.astimezone(UTC).isoformat()
    incoming_current = {
        name for name in incoming if "/" not in name and name.count(".") == 1
    }
    current_rows: dict[str, bytes] = {}
    new_texts: dict[str, str] = {}
    new_decoded: dict[str, Mapping[str, Any]] = {}
    kept_rows: dict[str, bytes] = {}
    nested_rows: dict[str, bytes] = {}
    blobs: dict[str, bytes] = {}
    dropped_row_oids: list[bytes] = []
    decoded_cache: dict[bytes, Mapping[str, Any] | None] = {}

    def _decode(oid: bytes) -> Mapping[str, Any] | None:
        if oid in decoded_cache:
            return decoded_cache[oid]
        try:
            parsed = json.loads(read_text(oid))
        except ValueError:
            parsed = None
        result = parsed if isinstance(parsed, Mapping) else None
        decoded_cache[oid] = result
        return result

    skipped_older: set[str] = set()
    for name, oid in existing.items():
        if name.startswith(PARTS_BLOBS_PREFIX):
            blobs[name] = oid
            continue
        if "/" in name:
            nested_rows[name] = oid
            continue
        if name.count(".") != 1:
            kept_rows[name] = oid
            continue
        if name not in incoming_current or incoming[name] == oid:
            current_rows[name] = oid
            continue
        old_data = _decode(oid)
        new_data = _decode(incoming[name])
        if preserve_newer_run:
            old_run = _numeric_run(old_data)
            new_run = _numeric_run(new_data)
            if old_run is not None and new_run is not None and new_run < old_run:
                current_rows[name] = oid
                skipped_older.add(name)
                dropped_row_oids.append(incoming[name])
                continue
        old_closure = (
            str(old_data.get("closure", "") or "")
            if isinstance(old_data, Mapping)
            else ""
        )
        new_closure = (
            str(new_data.get("closure", "") or "")
            if isinstance(new_data, Mapping)
            else ""
        )
        if old_closure and old_closure == new_closure:
            if (
                isinstance(old_data, Mapping)
                and isinstance(new_data, Mapping)
                and old_data.get("parts") == new_data.get("parts")
            ):
                current_rows[name] = oid
                skipped_older.add(name)
                dropped_row_oids.append(incoming[name])
            else:
                dropped_row_oids.append(oid)
            continue
        # Replaced current row at a different closure: keep under
        # <stamp>.<closure>.<name> when it carries a closure so concurrent
        # runs still find it.
        if old_closure:
            kept_rows[f"{stamp}.{old_closure}.{name}"] = oid
        else:
            dropped_row_oids.append(oid)

    for name, oid in incoming.items():
        if name.startswith(PARTS_BLOBS_PREFIX):
            blobs[name] = oid
        elif "/" in name:
            nested_rows[name] = oid
        elif name.count(".") != 1:
            dropped_row_oids.append(oid)
        elif name not in skipped_older:
            if existing.get(name) == oid or not stamp_since:
                current_rows[name] = oid
            else:
                inc_data = _decode(oid)
                if isinstance(inc_data, Mapping):
                    stamped = dict(inc_data)
                    stamped["since"] = promoted_since
                    new_texts[name] = (
                        json.dumps(stamped, indent=2, sort_keys=True) + "\n"
                    )
                    new_decoded[name] = stamped
                else:
                    current_rows[name] = oid

    if valid_rows is not None:
        allowed = set(valid_rows)
        for name in [row for row in list(current_rows) if row not in allowed]:
            oid = current_rows.pop(name)
            stale_data = _decode(oid)
            closure = (
                str(stale_data.get("closure", "") or "")
                if isinstance(stale_data, Mapping)
                else ""
            )
            if closure:
                kept_rows[f"{stamp}.{closure}.{name}"] = oid
            else:
                dropped_row_oids.append(oid)
        for name in [row for row in list(new_texts) if row not in allowed]:
            new_texts.pop(name, None)
            stale_data = new_decoded.pop(name, None)
            inc_oid = incoming.get(name)
            closure = (
                str(stale_data.get("closure", "") or "")
                if isinstance(stale_data, Mapping)
                else ""
            )
            if closure and inc_oid is not None:
                kept_rows[f"{stamp}.{closure}.{name}"] = inc_oid
            elif inc_oid is not None:
                dropped_row_oids.append(inc_oid)

    pruned_kept = _prunable_kept_parts(kept_rows, moment)
    for name in pruned_kept:
        dropped_row_oids.append(kept_rows.pop(name))

    if blobs:
        import itertools

        orphan_blobs = _find_orphan_part_blobs(
            tuple(blobs),
            itertools.chain(
                new_decoded.values(),
                (
                    _decode(oid)
                    for oid in (
                        *current_rows.values(),
                        *kept_rows.values(),
                        *nested_rows.values(),
                    )
                ),
            ),
            (_decode(oid) for oid in dropped_row_oids),
        )
        for name in orphan_blobs:
            blobs.pop(name, None)

    return {**current_rows, **kept_rows, **nested_rows, **blobs}, new_texts


def sweep_proved_store(
    root: Path,
    *,
    remote: bool = True,
    dry_run: bool = False,
    now: datetime | None = None,
    store: git.StateStore | None = None,
) -> list[str]:
    """Prune stale item rows, unreferenced ``reads/`` blobs, and excess kept parts.

    Always inspects the local ``proved-local`` series to drop deleted test item
    rows, stale item rows belonging to packages with ``selection = "off"``, and
    orphaned ``reads/`` blobs without rewriting live blob OIDs. When *remote*
    is true, also inspects every ``proved/<base>/<leg>`` ref (dropping stale
    ``selection = "off"`` item rows on ``main`` and unreferenced ``reads/``
    blobs without decompressing ``reads/``) and every
    ``proved-parts/<ext>/<base>/<leg>`` ref (demoting stale ``main`` current
    rows outside ``ci.proved-parts.valid-rows``, dropping duplicate, expired,
    or over-cap kept rows, and pruning unreferenced ``blobs/**`` entries),
    landing all remote rewrites in a single OID-preserving `git.merge_refs`
    batch push.
    """
    from livery.workshop._ci_context import state_store

    moment = now or datetime.now(UTC)
    stamp = moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    target_store = state_store(root) if store is None else store
    verb = "would drop" if dry_run else "dropped"
    demote_verb = "would demote" if dry_run else "demoted"
    lines: list[str] = []

    def _make_rewrite(
        drop_set: frozenset[str],
        renames: Mapping[str, str] = {},
    ) -> Callable[
        [dict[str, bytes], dict[str, bytes], Callable[[bytes], str]],
        tuple[dict[str, bytes], dict[str, str]],
    ]:
        rename_map = dict(renames)

        def _rewrite_entries(
            existing: dict[str, bytes],
            _incoming: dict[str, bytes],
            _read: Callable[[bytes], str],
        ) -> tuple[dict[str, bytes], dict[str, str]]:
            out = {
                k: v
                for k, v in existing.items()
                if k not in drop_set and k not in rename_map
            }
            for old_name, new_name in rename_map.items():
                if old_name in existing:
                    out[new_name] = existing[old_name]
            return out, {}

        return _rewrite_entries

    ws_suites: tuple[Package, ...] = ()
    if (root / "workshop.toml").is_file():
        from livery.workshop._packages import discover_packages, workspace_suite

        try:
            ws_pkgs_init = discover_packages(root)
        except (ValueError, OSError):
            ws_pkgs_init = ()
        try:
            ws_unit_init = workspace_suite(root)
        except (ValueError, OSError):
            ws_unit_init = None
        ws_suites = (
            (*ws_pkgs_init, ws_unit_init) if ws_unit_init is not None else ws_pkgs_init
        )

    def _orphan_reads_op(
        series: git.Series,
        *,
        prune_missing_items: bool = False,
        prune_selection_off: bool = False,
    ) -> git.RefMerge | None:
        found = series.rows(
            target_store, only=lambda name: not name.startswith(READS_PREFIX)
        )
        if found.failed or found.skipped:
            return None
        dead_rows: set[str] = set()
        off_rows: set[str] = set()
        referenced: set[str] = set()
        for raw in found.rows:
            row = UnitRow.from_dict(raw.data)
            item_rel = row.unit.partition("@")[2] if row.unit else ""
            if (
                prune_missing_items
                and item_rel
                and item_rel.endswith(".py")
                and not (root / item_rel).is_file()
            ):
                dead_rows.add(raw.name)
                continue
            if prune_selection_off and item_rel and ws_suites:
                owner = _owning_package(item_rel, ws_suites)
                if owner is not None and owner.test_selection == "off":
                    off_rows.add(raw.name)
                    continue
            for entry in row.entries:
                if entry.read_set:
                    referenced.add(read_set_blob_name(entry.read_set))
        orphans = frozenset(
            name
            for name in found.unread
            if name.startswith(READS_PREFIX) and name not in referenced
        )
        drop = frozenset(dead_rows) | frozenset(off_rows) | orphans
        if not drop:
            return None
        if dead_rows:
            lines.append(
                f"  {series.ref}: {verb} {len(dead_rows)} deleted test item row(s)"
            )
        if off_rows:
            lines.append(
                f"  {series.ref}: {verb} {len(off_rows)} selection=off test item row(s)"
            )
        if orphans:
            lines.append(
                f"  {series.ref}: {verb} {len(orphans)} unreferenced read-set blob(s)"
            )
        return git.RefMerge(
            source=series.ref,
            target=series.ref,
            message=(
                f"proved: prune {len(dead_rows) + len(off_rows)} dead row(s) and"
                f" {len(orphans)} unreferenced read-set(s)"
            ),
            merge=_make_rewrite(drop),
        )

    if store is None:
        from livery.strongroom import MANIFEST_NAME
        from livery.workshop._local_strongroom import (
            ProofStore,
            resolve_local_strongroom,
        )

        pool_dir, _slug = resolve_local_strongroom(root)
        if (pool_dir / MANIFEST_NAME).is_file():
            proof_store = ProofStore.for_checkout(root)
            drop_units: set[str] = set()
            prune_missing = (root / "workshop.toml").is_file()
            prune_off = bool(ws_suites)
            for row in proof_store.read_unit_rows(warm_seed=False):
                item_rel = row.unit.partition("@")[2] if row.unit else ""
                if (
                    prune_missing
                    and item_rel
                    and item_rel.endswith(".py")
                    and not (root / item_rel).is_file()
                ):
                    drop_units.add(row.unit)
                elif prune_off and item_rel and ws_suites:
                    owner = _owning_package(item_rel, ws_suites)
                    if owner is not None and owner.test_selection == "off":
                        drop_units.add(row.unit)
            n_units, n_reads = proof_store.prune(drop_units=drop_units, dry_run=dry_run)
            if n_units:
                lines.append(
                    f"  {proof_store.namespace}: {verb} {n_units} stale row(s)"
                )
            if n_reads:
                lines.append(
                    f"  {proof_store.namespace}: {verb} {n_reads}"
                    " unreferenced read-set(s)"
                )
    local_op = _orphan_reads_op(
        LOCAL,
        prune_missing_items=(root / "workshop.toml").is_file(),
        prune_selection_off=bool(ws_suites),
    )
    if local_op is not None and not dry_run:
        local_why = git.merge_refs(target_store, [local_op], ci_only=False)
        if local_why:
            lines.append(f"  proved sweep (local): {local_why}")

    if not remote:
        return lines

    leg_by_slug: dict[str, str] = {}
    if (root / "workshop.toml").is_file():
        from livery.workshop._triggers import check_legs, optional_check_legs

        try:
            for leg in (*check_legs(root), *optional_check_legs(root)):
                leg_by_slug.setdefault(git.slug(leg), leg)
        except Exception:
            leg_by_slug = {}
    valid_rows_for = _resolve_valid_rows_lookup(root, leg_by_slug)

    def _parse_named_row(
        row_name: str,
        files_map: Mapping[str, str] | None,
        cache: dict[str, Mapping[str, Any] | None],
    ) -> Mapping[str, Any] | None:
        if row_name in cache:
            return cache[row_name]
        text = (files_map or {}).get(row_name)
        if text is None:
            cache[row_name] = None
            return None
        try:
            loaded = json.loads(text)
        except ValueError:
            loaded = None
        res = loaded if isinstance(loaded, Mapping) else None
        cache[row_name] = res
        return res

    def _is_current_part(name: str) -> bool:
        return "/" not in name and name.count(".") == 1

    def _iter_surviving_rows(
        ref: str,
        files_map: dict[str, str],
        cache: dict[str, Mapping[str, Any] | None],
        current_names: Sequence[str],
        kept_names: Sequence[str],
        non_current_wanted: frozenset[str],
    ) -> Generator[Mapping[str, Any] | None]:
        for name in current_names:
            yield _parse_named_row(name, files_map, cache)
        if not non_current_wanted:
            return
        kept_read = git.read(target_store, ref, only=non_current_wanted.__contains__)
        if kept_read.failed or kept_read.files is None:
            yield None
            return
        files_map.update(kept_read.files)
        for name in kept_names:
            yield _parse_named_row(name, files_map, cache)

    degraded_leg_slugs: set[str] = set()
    live_suite_slugs: set[str] = set()
    if (root / "workshop.toml").is_file():
        from livery.workshop._contract import read_contract
        from livery.workshop._degrade import active_degraded_runners
        from livery.workshop._packages import (
            WORKSPACE_TESTS,
            discover_packages,
            workspace_suite,
        )
        from livery.workshop._runners import allowed_runners, runner_of_leg
        from livery.workshop._triggers import (
            check_legs,
            optional_check_legs,
        )

        active_deg = {entry.runner for entry in active_degraded_runners(root)}
        if active_deg:
            ci_cfg = read_contract(root).get("ci") or {}
            known_runners = allowed_runners(ci_cfg)
            for candidate_leg in (*check_legs(root), *optional_check_legs(root)):
                if runner_of_leg(candidate_leg, known_runners) in active_deg:
                    degraded_leg_slugs.add(git.slug(candidate_leg))
            if degraded_leg_slugs:
                try:
                    ws_pkgs = discover_packages(root)
                except ValueError:
                    ws_pkgs = ()
                for pkg in ws_pkgs:
                    if (pkg.directory / "tests").is_dir():
                        live_suite_slugs.add(f"{git.slug(pkg.path)}.json")
                if workspace_suite(root) is not None:
                    live_suite_slugs.add(f"{git.slug(WORKSPACE_TESTS)}.json")

    def _keep_degraded_counterpart(
        row_name: str, parsed_row: Mapping[str, Any] | None
    ) -> bool:
        if row_name in live_suite_slugs:
            return True
        unit_path = (
            str(parsed_row.get("unit", "") or "")
            if isinstance(parsed_row, Mapping)
            else ""
        )
        if not unit_path:
            return False
        candidate = root / unit_path
        return candidate.is_file() or (candidate / "tests").is_dir()

    ops: list[git.RefMerge] = []
    with git.remote_snapshot(
        target_store, fetch=(f"{FAMILY.name}/", f"{PROVED_PARTS.name}/")
    ):
        proved_keys = FAMILY.listed(target_store)
        for key in proved_keys or ():
            base_key = key[0]
            op = _orphan_reads_op(
                FAMILY.at(*key),
                prune_selection_off=(base_key == MAIN and bool(ws_suites)),
            )
            if op is not None:
                ops.append(op)

        parts_keys = PROVED_PARTS.listed(target_store)
        for key in parts_keys or ():
            ext, base, leg_slug = key
            series = PROVED_PARTS.at(*key)
            listing = git.read(target_store, series.ref, only=lambda _name: False)
            if listing.failed or not listing.names:
                continue
            valid_rows = valid_rows_for(ext, leg_slug) if base == MAIN else None
            stale_current = frozenset(
                name
                for name in listing.names
                if valid_rows is not None
                and _is_current_part(name)
                and name not in valid_rows
            )
            blob_names = tuple(
                name for name in listing.names if name.startswith(PARTS_BLOBS_PREFIX)
            )
            raw_files: dict[str, str] | None = None
            if blob_names or stale_current:
                wanted = _is_current_part if blob_names else stale_current.__contains__
                raw_rows = git.read(target_store, series.ref, only=wanted)
                if raw_rows.failed or raw_rows.files is None:
                    continue
                raw_files = dict(raw_rows.files)

            parsed_cache: dict[str, Mapping[str, Any] | None] = {}
            if stale_current and base == MAIN and leg_slug in degraded_leg_slugs:
                stale_current = frozenset(
                    name
                    for name in stale_current
                    if not _keep_degraded_counterpart(
                        name, _parse_named_row(name, raw_files, parsed_cache)
                    )
                )
            demoted_by_old: dict[str, str] = {}
            dropped_stale: set[str] = set()
            for name in sorted(stale_current):
                stale_data = _parse_named_row(name, raw_files, parsed_cache)
                closure = (
                    str(stale_data.get("closure", "") or "")
                    if isinstance(stale_data, Mapping)
                    else ""
                )
                if closure:
                    demoted_by_old[name] = f"{stamp}.{closure}.{name}"
                else:
                    dropped_stale.add(name)

            candidate_names = [
                *(name for name in listing.names if name not in stale_current),
                *demoted_by_old.values(),
            ]
            raw_drop_kept = _prunable_kept_parts(candidate_names, moment)
            surviving_renames = {
                old_name: new_name
                for old_name, new_name in demoted_by_old.items()
                if new_name not in raw_drop_kept
            }
            dropped_stale.update(
                old_name
                for old_name, new_name in demoted_by_old.items()
                if new_name in raw_drop_kept
            )
            drop_kept = frozenset(
                name for name in raw_drop_kept if name in listing.names
            )

            orphan_blobs: frozenset[str] = frozenset()
            if blob_names and raw_files is not None:
                all_row_names = [
                    name
                    for name in listing.names
                    if not name.startswith(PARTS_BLOBS_PREFIX)
                ]
                surviving_current = [
                    name
                    for name in all_row_names
                    if _is_current_part(name)
                    and name not in drop_kept
                    and name not in dropped_stale
                ]
                surviving_kept = [
                    name
                    for name in all_row_names
                    if not _is_current_part(name) and name not in drop_kept
                ]
                dropped_row_names = [
                    name
                    for name in all_row_names
                    if name in drop_kept or name in dropped_stale
                ]
                non_current_rows = frozenset(
                    name for name in all_row_names if not _is_current_part(name)
                )
                orphan_blobs = _find_orphan_part_blobs(
                    blob_names,
                    _iter_surviving_rows(
                        series.ref,
                        raw_files,
                        parsed_cache,
                        surviving_current,
                        surviving_kept,
                        non_current_rows,
                    ),
                    (
                        _parse_named_row(name, raw_files, parsed_cache)
                        for name in dropped_row_names
                    ),
                )

            if surviving_renames:
                lines.append(
                    f"  {series.ref}: {demote_verb} {len(surviving_renames)}"
                    " stale current part(s)"
                )
            if dropped_stale:
                lines.append(
                    f"  {series.ref}: {verb} {len(dropped_stale)} stale current part(s)"
                )
            if drop_kept:
                lines.append(
                    f"  {series.ref}: {verb} {len(drop_kept)} expired kept part(s)"
                )
            if orphan_blobs:
                lines.append(
                    f"  {series.ref}: {verb} {len(orphan_blobs)}"
                    " unreferenced part blob(s)"
                )
            drop_all = drop_kept | frozenset(dropped_stale) | orphan_blobs
            if drop_all or surviving_renames:
                ops.append(
                    git.RefMerge(
                        source=series.ref,
                        target=series.ref,
                        message=(
                            f"proved-parts: demote {len(surviving_renames)} stale,"
                            f" prune {len(drop_kept) + len(dropped_stale)} row(s)"
                            f" and {len(orphan_blobs)} orphan blob(s)"
                        ),
                        merge=_make_rewrite(drop_all, surviving_renames),
                    )
                )

        if ops and not dry_run:
            why = git.merge_refs(target_store, ops, ci_only=True)
            if why:
                lines.append(f"  proved sweep: {why}")
    return lines


def _merge_unit_entries_for_promotion(
    existing: dict[str, bytes],
    incoming: dict[str, bytes],
    read_text: Callable[[bytes], str],
    *,
    keep: int = KEEP_READ_SETS,
) -> tuple[dict[str, bytes], dict[str, str]]:
    """Merge branch ``proved`` unit entries onto ``main`` by blob OID."""
    kept = dict(existing)
    new_texts: dict[str, str] = {}
    for name, in_oid in incoming.items():
        ex_oid = kept.get(name)
        if name.startswith(READS_PREFIX) or ex_oid is None or ex_oid == in_oid:
            kept[name] = in_oid
            continue
        merged = merge_unit_files(
            {name: read_text(ex_oid)},
            {name: read_text(in_oid)},
            keep=keep,
        )
        new_texts[name] = merged[name]
    return kept, new_texts


def promote_proved_tree_to_main(
    root: Path,
    proved_tree: ProvedTree,
    *,
    expected_legs: Sequence[str],
    store: git.StateStore | None = None,
) -> tuple[bool, str]:
    """Promote branch proved rows and extension proved-parts to ``main``.

    Merges ``proved/<branch>/<leg>`` into ``proved/main/<leg>`` and every
    extension's ``proved-parts/<ext>/<branch>/<leg>`` into
    ``proved-parts/<ext>/main/<leg>`` for each leg in *expected_legs* in
    OID-preserving batch pushes. When *proved_tree* names a ``livery-queue/*``
    batch branch, also carries forward the proved rows and ``proved-parts``
    from its `BatchProvenance.lookup_bases` first so rows reused (and skipped)
    on the batch branch land on ``main`` while the batch tip's fresher rows
    still win on overlap. Returns ``(True, "")`` when already on ``main`` or
    when every ref promotes cleanly; returns ``(False, reason)`` on any store
    read/write failure so callers fail open and run checks normally.
    """
    if proved_tree.kind == PROVED_TREE_BATCH_MEMBER:
        return (
            False,
            "refusing to promote batch-member tree to main; wait for batch tip",
        )
    if proved_tree.branch == MAIN:
        return True, ""
    from livery.workshop._ci_context import state_store
    from livery.workshop._runners import runner_of_leg
    from livery.workshop._shard import platform_leg

    target_store = state_store(root) if store is None else store
    branch_slug = git.slug(proved_tree.branch.strip().removeprefix("refs/heads/"))
    if proved_tree.degraded:
        degraded_set = set(proved_tree.degraded)
        known_runners = _known_runners_for_root(root)
        effective_legs = [
            leg
            for leg in expected_legs
            if runner_of_leg(leg, known_runners) not in degraded_set
        ]
    else:
        effective_legs = list(expected_legs)
    leg_by_slug: dict[str, str] = {}
    for leg in effective_legs:
        if leg:
            plat_leg = platform_leg(leg)
            leg_by_slug.setdefault(git.slug(plat_leg), plat_leg)
    leg_slugs = sorted(leg_by_slug)
    if not leg_slugs:
        return True, ""

    is_batch = _is_queue_branch_or_slug(proved_tree.branch)
    promotion_moment = datetime.now(UTC)
    stamp = promotion_moment.strftime("%Y%m%dT%H%M%SZ")

    def _merge_units(
        existing: dict[str, bytes],
        incoming: dict[str, bytes],
        read_text: Callable[[bytes], str],
    ) -> tuple[dict[str, bytes], dict[str, str]]:
        return _merge_unit_entries_for_promotion(
            existing, incoming, read_text, keep=KEEP_READ_SETS
        )

    def _make_parts_merger(
        *,
        preserve_newer_run: bool,
        valid_rows: Collection[str] | None = None,
    ) -> Callable[
        [dict[str, bytes], dict[str, bytes], Callable[[bytes], str]],
        tuple[dict[str, bytes], dict[str, str]],
    ]:
        def _merge_parts(
            existing: dict[str, bytes],
            incoming: dict[str, bytes],
            read_text: Callable[[bytes], str],
        ) -> tuple[dict[str, bytes], dict[str, str]]:
            return _merge_parts_entries_for_promotion(
                existing,
                incoming,
                read_text,
                stamp=stamp,
                now=promotion_moment,
                preserve_newer_run=preserve_newer_run,
                valid_rows=valid_rows,
                stamp_since=True,
            )

        return _merge_parts

    _valid_rows_for = _resolve_valid_rows_lookup(root, leg_by_slug)

    outer_fetch = (QUEUE_BATCHES.name,) if is_batch else ()
    with git.remote_snapshot(target_store, fetch=outer_fetch):
        extra_slugs: tuple[str, ...] = ()
        if is_batch:
            try:
                prov, prov_why = read_batch_provenance(
                    root, proved_tree.branch, store=target_store
                )
            except (git.GitError, OSError):
                prov, prov_why = None, "error"
            if not prov_why and prov is not None:
                extra_slugs = tuple(
                    dict.fromkeys(
                        s
                        for s in prov.lookup_bases()
                        if s and s != MAIN and s != branch_slug
                    )
                )
        source_slugs = (*extra_slugs, branch_slug)
        source_set = set(source_slugs)

        # Discover which extensions hold proved-parts for any source branch and legs.
        parts_keys = PROVED_PARTS.listed(target_store)
        if parts_keys is None:
            return False, "proved-parts refs could not be listed"
        matching_parts_by_base: dict[str, list[tuple[str, str]]] = {}
        for ext, base, leg_slug in sorted(parts_keys):
            if base in source_set and leg_slug in leg_slugs:
                matching_parts_by_base.setdefault(base, []).append((ext, leg_slug))

        if is_batch and extra_slugs:
            batch_parts = set(matching_parts_by_base.get(branch_slug, ()))
            for extra_slug in extra_slugs:
                for ext, leg_slug in matching_parts_by_base.get(extra_slug, ()):
                    if (ext, leg_slug) not in batch_parts:
                        return (
                            False,
                            f"batch {branch_slug} has no proved-parts/{ext} for"
                            f" {leg_slug}; refusing to promote stale member-PR"
                            " parts without batch tip",
                        )

        proved_keys = FAMILY.listed(target_store) or ()
        static_sources = {
            base
            for base, leg_s in proved_keys
            if base in source_set and leg_s == "static"
        }
        prefixes: list[str] = []
        for leg_slug in leg_slugs:
            for src_slug in source_slugs:
                prefixes.append(f"{FAMILY.name}/{src_slug}/{leg_slug}")
            prefixes.append(f"{FAMILY.name}/{MAIN}/{leg_slug}")
        if static_sources:
            for src_slug in sorted(static_sources):
                prefixes.append(f"{FAMILY.name}/{src_slug}/static")
            prefixes.append(f"{FAMILY.name}/{MAIN}/static")
        for src_slug in source_slugs:
            for ext, leg_slug in matching_parts_by_base.get(src_slug, ()):
                prefixes.append(f"{PROVED_PARTS.name}/{ext}/{src_slug}/{leg_slug}")
                prefixes.append(f"{PROVED_PARTS.name}/{ext}/{MAIN}/{leg_slug}")

        with git.remote_snapshot(target_store, fetch=tuple(dict.fromkeys(prefixes))):
            for src_slug in source_slugs:
                non_static = [s for s in leg_slugs if s != "static"]
                promote_legs: Sequence[str] = (
                    (*non_static, "static")
                    if src_slug in static_sources
                    else non_static
                )
                ops: list[git.RefMerge] = [
                    git.RefMerge(
                        source=FAMILY.at(src_slug, leg_slug).ref,
                        target=FAMILY.at(MAIN, leg_slug).ref,
                        message=(
                            f"proved: promote {src_slug} ({proved_tree.tree[:12]})"
                            f" to main on {leg_slug}"
                        ),
                        merge=_merge_units,
                    )
                    for leg_slug in promote_legs
                ]
                is_final_source = src_slug == branch_slug
                ops.extend(
                    git.RefMerge(
                        source=PROVED_PARTS.at(ext, src_slug, leg_slug).ref,
                        target=PROVED_PARTS.at(ext, MAIN, leg_slug).ref,
                        message=(
                            f"proved-parts({ext}): promote {src_slug}"
                            f" ({proved_tree.tree[:12]}) to main on {leg_slug}"
                        ),
                        merge=_make_parts_merger(
                            preserve_newer_run=not is_final_source,
                            valid_rows=(
                                _valid_rows_for(ext, leg_slug)
                                if is_final_source
                                else None
                            ),
                        ),
                    )
                    for ext, leg_slug in matching_parts_by_base.get(src_slug, ())
                )
                if ops:
                    why = git.merge_refs(target_store, ops, ci_only=True)
                    if why:
                        return False, why

    if proved_tree.ratchet_series:
        ratchet_why = _apply_ratchet_series(
            target_store, proved_tree.ratchet_series, tree_id=proved_tree.tree
        )
        if ratchet_why:
            return False, ratchet_why

    return True, ""


def _apply_ratchet_series(
    store: git.StateStore,
    ratchet_series: Mapping[str, Mapping[str, Mapping[str, Any]]],
    *,
    tree_id: str,
) -> str:
    """Generically ratchet monotonic high-water-mark series rows onto *store*.

    For each ``series_name -> {row_name: row_data}``, loads current rows from
    ``git.Series(series_name, window=None, ci_only=False)`` and writes only
    rows that are absent or whose numeric ``value`` clears the existing
    ``value`` by more than optional ``epsilon`` (default ``0.0``). Never
    writes the internal ``epsilon`` comparison key into the persisted row.
    """
    for series_name, candidates in sorted(ratchet_series.items()):
        if not series_name or not candidates:
            continue
        series = git.Series(series_name, window=None, ci_only=False)
        with git.remote_snapshot(store, fetch=(series_name,)):
            found = series.rows(store)
            if found.failed:
                return found.reason
            existing_by_name = {row.name: row.data for row in found.rows}
            to_write: dict[str, dict[str, Any]] = {}
            for row_name, raw_row in sorted(candidates.items()):
                cand_val = raw_row.get("value")
                if isinstance(cand_val, bool) or not isinstance(cand_val, (int, float)):
                    continue
                eps_raw = raw_row.get("epsilon", 0.0)
                eps = (
                    float(eps_raw)
                    if isinstance(eps_raw, (int, float))
                    and not isinstance(eps_raw, bool)
                    else 0.0
                )
                cur = existing_by_name.get(row_name)
                if cur is not None:
                    cur_val = cur.get("value")
                    if (
                        isinstance(cur_val, (int, float))
                        and not isinstance(cur_val, bool)
                        and float(cand_val) <= float(cur_val) + eps
                    ):
                        continue
                persisted = {k: v for k, v in raw_row.items() if k != "epsilon"}
                if cur is None and persisted.get("kind") == "ratchet":
                    persisted["kind"] = "first"
                elif cur is not None and persisted.get("kind") == "first":
                    persisted["kind"] = "ratchet"
                to_write[row_name] = persisted
            if to_write:
                why = series.put(
                    store,
                    to_write,
                    message=(
                        f"{series_name}: ratchet {len(to_write)} row(s)"
                        f" from tree {tree_id[:12]}"
                    ),
                )
                if why:
                    return why
    return ""


PROVED_FAMILY = FAMILY
