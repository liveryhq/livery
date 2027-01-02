"""Host capability bindings, Footprint recorder, and declarative SDK adapters."""

from __future__ import annotations

import ast
import contextlib
import functools
import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, is_dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast

from livery import git
from livery.footman import Failed, fail
from livery.workshop._packages import WatchedPackageMemo
from livery.workshop_sdk import (
    ActionRequest,
    ActionResult,
    DeployOutcome,
    DeployTarget,
    DirEntry,
    ExecRequest,
    ExecResult,
    LogLevel,
    PackageInfo,
    SdkError,
    StepInput,
    TOMLDecodeError,
    UnitResult,
    bind_host,
    bound_host,
    find_workspace_root,
    is_host_bound,
    normalize_relpath,
    parse_toml_text,
    validate_series_name,
)

if TYPE_CHECKING:
    from livery.workshop._declaration import DeclaredOutput, Reference
    from livery.workshop._destinations import (
        DeployResult,
        DestinationProviderSpec,
        ResolvedDestination,
    )
    from livery.workshop._footprint import Footprint, PieceDigester
    from livery.workshop._graph import RepositoryGraph
    from livery.workshop._packages import Package
    from livery.workshop._phases import PhaseContext
    from livery.workshop._publish import Registry
    from livery.workshop._queries import Query, QuerySpec
    from livery.workshop._registries import RegistryTarget
    from livery.workshop._steps import StepRecord

_T = TypeVar("_T")

_HOST_INTERPRETER = Path(sys.executable).stem
_HOST_INTERPRETER_BASE = _HOST_INTERPRETER.rstrip("0123456789.")
_HOST_INTERPRETERS: frozenset[str] = frozenset(
    {
        _HOST_INTERPRETER,
        _HOST_INTERPRETER_BASE,
        f"{_HOST_INTERPRETER_BASE}3",
    }
)

#: Built-in host tools permitted when declared or available on the host system.
_BUILTIN_HOST_TOOLS: frozenset[str] = frozenset(
    {
        "git",
        *_HOST_INTERPRETERS,
        "ssh",
        "ssh-keyscan",
        "cmd",
        "cmd.exe",
        "vswhere",
        "vswhere.exe",
        "xcrun",
        "clang",
        "clang++",
        "cc",
        "c++",
        "gcc",
        "g++",
        "gcov",
        "c++filt",
        "llvm-profdata",
        "llvm-cov",
        "llvm-cxxfilt",
        "docker",
    }
)

_IMPL_INTERFACE_DIGEST = hashlib.sha256(b"cpp:impl-no-interface").hexdigest()


@dataclass
class FootprintRecorder:
    """Mutable accumulator recording VFS reads, TOML pieces, dirs, and tool receipts."""

    files: dict[str, str] = field(default_factory=dict)
    absent: set[str] = field(default_factory=set)
    dirs: dict[str, str] = field(default_factory=dict)
    pieces: dict[tuple[str, str], str] = field(default_factory=dict)
    native_tools: set[str] = field(default_factory=set)
    native_tool_versions: dict[str, str] = field(default_factory=dict)
    writes: set[str] = field(default_factory=set)

    def record_file_bytes(self, relpath: str, content: bytes | None) -> None:
        """Record a whole-file read or absence at normalized *relpath*."""
        if content is None:
            if relpath not in self.files:
                self.absent.add(relpath)
        else:
            self.absent.discard(relpath)
            self.files[relpath] = hashlib.sha256(content).hexdigest()

    def record_piece(self, relpath: str, piece: str, digest: str) -> None:
        """Record a sub-file ``(relpath, piece)`` digest."""
        self.pieces[(relpath, piece)] = digest

    def record_dir(self, relpath: str, digest: str) -> None:
        """Record a directory-listing digest for *relpath*."""
        self.dirs["" if relpath == "." else relpath] = digest

    def record_tool(self, tool_name: str, version_or_digest: str) -> None:
        """Record an executed native/toolroom tool and its receipt digest/version."""
        self.native_tools.add(tool_name)
        if version_or_digest:
            self.native_tool_versions[tool_name] = version_or_digest

    def to_footprint(self) -> Footprint:
        """Freeze accumulated reads and tool receipts into an immutable Footprint."""
        from livery.workshop._footprint import Footprint

        return Footprint(
            files=dict(self.files),
            absent=tuple(sorted(self.absent)),
            dirs=dict(self.dirs),
            native_tools=tuple(sorted(self.native_tools)),
            native_tool_versions=dict(self.native_tool_versions),
            pieces=dict(self.pieces),
            writes=tuple(sorted(self.writes)),
        )


def _to_cbor_data(value: Any, root: Path) -> Any:
    """Convert internal workshop records/paths into pure CBOR-serializable data."""
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    if isinstance(value, Path):
        try:
            return value.resolve().relative_to(root.resolve()).as_posix() or "."
        except ValueError:
            return value.as_posix()
    if isinstance(value, Mapping):
        return {str(k): _to_cbor_data(v, root) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_cbor_data(item, root) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_to_cbor_data(item, root) for item in sorted(value, key=str)]
    if is_dataclass(value) and not isinstance(value, type):
        return {
            f_name: _to_cbor_data(getattr(value, f_name), root)
            for f_name in value.__dataclass_fields__
            if not f_name.startswith("_")
        }
    if type(value).__name__ == "SimpleNamespace":
        return {
            str(k): _to_cbor_data(v, root)
            for k, v in vars(value).items()
            if not str(k).startswith("_")
        }
    return str(value)


_PKG_INFO_GUARD = threading.local()


def package_to_info(
    root: Path, pkg: Package, *, include_version: bool = False
) -> PackageInfo:
    """Build a serializable [livery.workshop_sdk.PackageInfo][] from *pkg*."""
    from livery.workshop._composition import extension_set
    from livery.workshop._queries import CURRENT_VERSION, answer

    active: set[tuple[str, str]] | None = getattr(_PKG_INFO_GUARD, "active", None)
    if active is None:
        active = set()
        _PKG_INFO_GUARD.active = active
    guard_key = (str(root), pkg.path or str(pkg.directory))
    reentrant = guard_key in active
    active.add(guard_key)
    try:
        if reentrant:
            exts = tuple(pkg.extensions)
        else:
            try:
                exts = tuple(extension_set(pkg))
            except Exception:
                exts = tuple(pkg.extensions)
        if include_version and not reentrant and exts:
            try:
                ver = answer(pkg, CURRENT_VERSION) or ""
            except Exception:
                ver = ""
        else:
            ver = ""
    finally:
        if not reentrant:
            active.discard(guard_key)
    root_files: list[str] = []
    if pkg.directory.is_dir():
        try:
            root_files = sorted(
                entry.name
                for entry in os.scandir(pkg.directory)
                if entry.is_file(follow_symlinks=False)
            )
        except OSError:
            root_files = []
    depends = [
        {"path": edge.path, "kind": edge.kind, "floor": edge.floor}
        for edge in pkg.depends
    ]
    return PackageInfo(
        path=pkg.path or ".",
        name=pkg.name or pkg.member or "workspace",
        version=ver,
        extensions=exts,
        root_files=tuple(root_files),
        metadata={
            "directory": str(pkg.directory),
            "member": pkg.member,
            "description": pkg.description,
            "publish": pkg.publish,
            "use_release": pkg.use_release,
            "raw_extensions": list(pkg.extensions),
            "depends": depends,
        },
    )


def _raw_package_dict(pkg: Package) -> dict[str, Any]:
    return {
        "path": pkg.path or ".",
        "name": pkg.name or pkg.member or "workspace",
        "member": pkg.member,
        "description": pkg.description,
        "publish": pkg.publish,
        "use_release": pkg.use_release,
        "extensions": list(pkg.extensions),
        "depends": [
            {"path": edge.path, "kind": edge.kind, "floor": edge.floor}
            for edge in pkg.depends
        ],
    }


def _extension_declared_contract_keys(
    extension: str,
) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(root_keys, package_keys)`` owned by *extension* and its closure."""
    from livery.workshop._extensions import installed_declaration

    if not extension:
        return frozenset(), frozenset()
    root_keys: set[str] = set()
    pkg_keys: set[str] = set()
    seen: set[str] = set()
    stack = [extension]
    while stack:
        cur = stack.pop()
        if not cur or cur in seen:
            continue
        seen.add(cur)
        decl = installed_declaration(cur)
        if decl is None:
            continue
        stack.extend(getattr(decl, "requires", ()))
        tables = getattr(decl, "tables", {})
        contract_tbl = tables.get("contract") if isinstance(tables, Mapping) else None
        if isinstance(contract_tbl, Mapping):
            r_tbl = contract_tbl.get("root")
            if isinstance(r_tbl, Mapping):
                root_keys.update(str(k) for k in r_tbl)
            p_tbl = contract_tbl.get("package")
            if isinstance(p_tbl, Mapping):
                pkg_keys.update(str(k) for k in p_tbl)
    return frozenset(root_keys), frozenset(pkg_keys)


def _extension_capabilities(extension: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(store_read, store_write)`` declared by *extension*."""
    if not extension:
        return frozenset(), frozenset()
    from livery.workshop._extensions import installed_declaration

    decl = installed_declaration(extension)
    if decl is None:
        return frozenset(), frozenset()
    return (
        frozenset(getattr(decl, "store_read", ())),
        frozenset(getattr(decl, "store_write", ())),
    )


def _receipt_binaries_map(root: Path) -> dict[str, tuple[str, ...]]:
    """Discover executable basenames for each provisioned toolroom receipt in *root*."""
    from livery.toolroom import EnvError
    from livery.workshop._tools import tool_receipts

    try:
        receipts = tool_receipts(root)
    except (EnvError, ValueError, OSError):
        return {}
    mapping: dict[str, tuple[str, ...]] = {}
    for tool_name, receipt in receipts.items():
        names: dict[str, None] = {}
        for ep in getattr(receipt, "entry_points", ()):
            if ep:
                base = Path(ep).name
                names[base] = None
                names[base.removesuffix(".exe")] = None
        scan_dirs = [Path(p) for p in getattr(receipt, "paths", ()) if p]
        tdir = getattr(receipt, "tool_dir", "")
        if tdir:
            scan_dirs.extend((Path(tdir) / "bin", Path(tdir)))
        for sdir in scan_dirs:
            if not sdir.is_dir():
                continue
            try:
                with os.scandir(sdir) as it:
                    for entry in it:
                        if entry.is_file():
                            names[entry.name] = None
                            names[entry.name.removesuffix(".exe")] = None
            except OSError:
                continue
        if names:
            mapping[tool_name] = tuple(names)
    return mapping


def _extension_allowed_tools(
    root: Path,
    extension: str,
    step_tools: Sequence[str] = (),
    scoped_packages: Sequence[Package] = (),
) -> frozenset[str] | None:
    """Compute allowed tool and binary names for *extension* and *step_tools*."""
    from livery.toolroom import Requirement
    from livery.workshop._extensions import installed_declaration

    if not extension and not step_tools:
        return None
    tool_reqs: list[str] = list(step_tools)
    extra_binaries: set[str] = set()
    seen_exts: set[str] = set()
    stack = [extension] if extension else []
    for pkg in scoped_packages:
        stack.extend(pkg.extensions)
    while stack:
        cur = stack.pop()
        if not cur or cur in seen_exts:
            continue
        seen_exts.add(cur)
        decl = installed_declaration(cur)
        if decl is None:
            continue
        tool_reqs.extend(getattr(decl, "tools", ()))
        for t_tools in getattr(decl, "target_tools", {}).values():
            tool_reqs.extend(t_tools)
        for phase_steps in getattr(decl, "phases", {}).values():
            for rec in phase_steps:
                tool_reqs.extend(getattr(rec, "tools", ()))
        tables = getattr(decl, "tables", {})
        if isinstance(tables, Mapping):
            cap_tbl = tables.get("capabilities")
            if isinstance(cap_tbl, Mapping):
                raw_bins = cap_tbl.get("binaries")
                if isinstance(raw_bins, list):
                    extra_binaries.update(
                        str(b).strip() for b in raw_bins if str(b).strip()
                    )
        stack.extend(getattr(decl, "requires", ()))

    allowed: set[str] = {"uv", *_BUILTIN_HOST_TOOLS, *extra_binaries}
    if scoped_packages and (root / "workshop.toml").is_file():
        from livery.workshop._queries import HOST_TOOLS, answer

        for pkg in scoped_packages:
            try:
                allowed.update(answer(pkg, HOST_TOOLS))
            except Exception:
                continue

    receipt_bins = _receipt_binaries_map(root)
    for raw in tool_reqs:
        try:
            tool_name = Requirement.parse(raw, where="tools").name
        except Exception:
            tool_name = raw.split("@", 1)[0].split(">", 1)[0].strip()
        if not tool_name:
            continue
        allowed.add(tool_name)
        allowed.add(tool_name.replace("_", "-"))
        allowed.update(receipt_bins.get(tool_name, ()))
    return frozenset(allowed)


def _binary_to_tool_name(
    binary: str,
    declared_tools: Collection[str],
    receipt_bins: Mapping[str, tuple[str, ...]] = {},
) -> str:
    """Map an executable basename to its provisioned toolroom record name."""
    clean = binary.removesuffix(".exe")
    if clean in declared_tools:
        return clean
    underscored = clean.replace("-", "_")
    if underscored in declared_tools:
        return underscored
    for tool_name, binaries in receipt_bins.items():
        if clean in binaries and (not declared_tools or tool_name in declared_tools):
            return tool_name
    return clean


class WorkshopSdkHost:
    """Live ``livery-workshop`` implementation of ``HostBindings``."""

    def __init__(
        self,
        root: Path,
        *,
        extension: str = "",
        recorder: FootprintRecorder | None = None,
        allowed_tools: Collection[str] | None = None,
        strict_tools: bool = False,
        offline: bool = False,
        scoped_packages: Sequence[Package] = (),
        view: PhaseContext | None = None,
    ) -> None:
        self.root: Path = root
        self.extension: str = extension
        self.recorder: FootprintRecorder = (
            recorder if recorder is not None else FootprintRecorder()
        )
        self.strict_tools: bool = strict_tools
        self.offline: bool = offline
        self.scoped_packages: tuple[Package, ...] = tuple(scoped_packages)
        self.view: PhaseContext | None = view
        self._package_memo: tuple[WatchedPackageMemo, WatchedPackageMemo] = (
            WatchedPackageMemo(),
            WatchedPackageMemo(),
        )
        self._piece_digesters: dict[Path, Mapping[str, PieceDigester]] = {}
        self._graphs: dict[
            tuple[Path, bool], tuple[tuple[Package, ...], RepositoryGraph]
        ] = {}
        self._test_reach: dict[
            tuple[Path, str], tuple[RepositoryGraph, frozenset[str]]
        ] = {}
        self._resolved_tool_paths: dict[str, str] = {}
        self._allowed_tools_computed: bool = allowed_tools is not None
        self._allowed_tools_cache: frozenset[str] | None = (
            frozenset(allowed_tools) if allowed_tools is not None else None
        )

    @property
    def allowed_tools(self) -> frozenset[str] | None:
        """Lazily resolve declared toolroom and host-tools allowlist for *extension*."""
        if not self._allowed_tools_computed:
            self._allowed_tools_cache = _extension_allowed_tools(
                self.root,
                self.extension,
                scoped_packages=self.scoped_packages,
            )
            self._allowed_tools_computed = True
        return self._allowed_tools_cache

    def _discovered_packages(self) -> tuple[Package, ...]:
        from livery.workshop._packages import discover_packages

        return tuple(discover_packages(self.root))

    def _raw_file_bytes(self, norm: str, *, quiet_piece: bool = False) -> bytes | None:
        disk_path = self.root / norm
        if disk_path.is_file():
            resolved = os.path.realpath(str(disk_path)) if quiet_piece else ""
            if quiet_piece:
                sys.audit("livery.piece.begin", resolved)
            try:
                return disk_path.read_bytes()
            except OSError:
                return None
            finally:
                if quiet_piece:
                    sys.audit("livery.piece.end", resolved)
        if (self.root / "workshop.toml").is_file():
            from livery.workshop._packages import is_sparse_checkout, sparse_file_bytes

            try:
                if is_sparse_checkout(self.root):
                    return sparse_file_bytes(self.root, norm)
            except OSError:
                return None
        return None

    def read_file(self, relpath: str) -> bytes | None:
        """Read *relpath* from working tree or sparse git HEAD and record Footprint."""
        norm = normalize_relpath(relpath)
        if norm == ".":
            raise SdkError(
                "read_file requires a file path, not workspace root '.'",
                code="invalid_path",
            )
        raw = self._raw_file_bytes(norm)
        self.recorder.record_file_bytes(norm, raw)
        return raw

    def record_toml_section(self, relpath: str, section: str) -> None:
        """Record a section-level TOML digest for ``(relpath, section)``."""
        from livery.workshop._footprint import (
            digest_workshop_toml_piece,
            toml_section_digest,
        )

        norm = normalize_relpath(relpath)
        raw = self._raw_file_bytes(norm, quiet_piece=True)
        if raw is None:
            self.recorder.record_file_bytes(norm, None)
            return
        disk_path = self.root / norm
        if disk_path.is_file():
            resolved = os.path.realpath(str(disk_path))
            if section:
                sys.audit("livery.piece.read", resolved, section)
            else:
                sys.audit("livery.piece.whole", resolved)
        if norm == "workshop.toml" or norm.endswith("/workshop.toml"):
            digest = digest_workshop_toml_piece(self.root, norm, section, raw)
        else:
            digest = toml_section_digest(raw, section)
        self.recorder.record_piece(norm, section, digest)

    def read_toml_section(
        self, relpath: str, section: str = "", *, default: Any = None
    ) -> Any:
        """Read a TOML table or dotted *section* via the cached piecewise reader."""
        from livery.workshop_sdk import (
            extract_dotted_toml,
            open_toml,
            parse_toml_text,
            read_toml_file,
        )

        norm = normalize_relpath(relpath)
        disk_path = self.root / norm
        if disk_path.is_file():
            if not section:
                raw = self.read_file(norm)
                if raw is None:
                    return default
                return open_toml(disk_path).to_dict()
            self.record_toml_section(norm, section)
            return read_toml_file(disk_path, section, default=default)
        raw = self._raw_file_bytes(norm)
        if raw is None:
            self.recorder.record_file_bytes(norm, None)
            return default
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SdkError(
                f"file {norm!r} is not valid UTF-8: {exc}",
                code="invalid_payload",
            ) from exc
        parsed = parse_toml_text(text)
        if not section:
            self.recorder.record_file_bytes(norm, raw)
            return parsed
        self.record_toml_section(norm, section)
        found, value = extract_dotted_toml(parsed, section)
        return value if found else default

    def scoped_config(
        self,
        *,
        package: Package | None = None,
        record: StepRecord | None = None,
        include_all_root: bool = False,
    ) -> dict[str, Any]:
        """Build scoped judged configuration and record TOML section digests."""
        from livery.workshop._contract import (
            CONTRACT,
            effective_package_contract,
            load_contract,
            read_package_contract,
        )
        from livery.workshop._steps import option_value

        root_keys, pkg_keys = _extension_declared_contract_keys(self.extension)
        out: dict[str, Any] = {}
        root_contract_file = self.root / CONTRACT
        root_contract: dict[str, Any] = {}
        if root_contract_file.is_file():
            root_contract = load_contract(root_contract_file)
            selected_root_keys = (
                tuple(root_contract) if include_all_root else tuple(sorted(root_keys))
            )
            for key in selected_root_keys:
                self.record_toml_section(CONTRACT, key)
                if key in root_contract:
                    out[key] = _to_cbor_data(root_contract[key], self.root)

        if package is not None:
            eff_pkg = effective_package_contract(
                self.root, package, root_contract=root_contract
            )
            own_pkg = read_package_contract(package)
            pkg_contract_rel = (
                f"{package.path}/{CONTRACT}" if package.path else CONTRACT
            )
            selected_pkg_keys = (
                tuple(eff_pkg) if include_all_root else tuple(sorted(pkg_keys))
            )
            pkg_out: dict[str, Any] = {}
            for key in selected_pkg_keys:
                self.record_toml_section(CONTRACT, "subtrees")
                if (package.directory / CONTRACT).is_file() or key in own_pkg:
                    self.record_toml_section(pkg_contract_rel, key)
                if key in eff_pkg:
                    pkg_out[key] = _to_cbor_data(eff_pkg[key], self.root)
                    out.setdefault(key, pkg_out[key])
            out["package"] = pkg_out
            out["own_package"] = {
                k: _to_cbor_data(own_pkg[k], self.root)
                for k in selected_pkg_keys
                if k in own_pkg
            }

        if record is not None:
            step_opts: dict[str, Any] = {}
            phase_piece = f"phases.{record.phase}.{record.step}"
            if root_contract_file.is_file():
                self.record_toml_section(CONTRACT, phase_piece)
            if package is not None and (package.directory / CONTRACT).is_file():
                self.record_toml_section(f"{package.path}/{CONTRACT}", phase_piece)
            for opt in record.options:
                val = (
                    option_value(record, package, opt.name)
                    if package is not None
                    else opt.default
                )
                step_opts[opt.name] = _to_cbor_data(val, self.root)
            out["options"] = step_opts
        return out

    def list_dir(self, relpath: str = ".") -> tuple[DirEntry, ...]:
        """List directory entries transparently across disk and sparse HEAD."""
        from livery.workshop._footprint import dir_listing_digest
        from livery.workshop._packages import is_sparse_checkout

        norm = normalize_relpath(relpath)
        target = self.root if norm == "." else self.root / norm
        entries: dict[str, DirEntry] = {}

        if target.is_dir():
            try:
                with os.scandir(target) as it:
                    for item in it:
                        try:
                            if item.is_symlink():
                                st = item.stat(follow_symlinks=False)
                                entries[item.name] = DirEntry(
                                    name=item.name,
                                    kind="symlink",
                                    size=max(0, st.st_size),
                                    executable=False,
                                )
                            elif item.is_dir(follow_symlinks=False):
                                entries[item.name] = DirEntry(
                                    name=item.name, kind="dir"
                                )
                            elif item.is_file(follow_symlinks=False):
                                st = item.stat(follow_symlinks=False)
                                is_exec = (
                                    item.name.lower().endswith(
                                        (".exe", ".cmd", ".bat", ".com")
                                    )
                                    if os.name == "nt"
                                    else bool(st.st_mode & stat.S_IXUSR)
                                )
                                entries[item.name] = DirEntry(
                                    name=item.name,
                                    kind="file",
                                    size=max(0, st.st_size),
                                    executable=is_exec,
                                )
                        except OSError:
                            continue
            except OSError:
                pass

        try:
            is_sparse = (self.root / "workshop.toml").is_file() and is_sparse_checkout(
                self.root
            )
        except OSError:
            is_sparse = False
        if is_sparse:
            tree_spec = "HEAD" if norm == "." else f"HEAD:{norm}"
            try:
                res = git.call(self.root, "ls-tree", "-l", tree_spec)
            except OSError:
                res = None
            if res is not None and res.code == 0:
                for line in res.stdout.splitlines():
                    meta, sep, name = line.partition("\t")
                    if not sep or not name or name in entries:
                        continue
                    parts = meta.split()
                    if len(parts) < 4:
                        continue
                    mode, obj_type, _oid, size_raw = (
                        parts[0],
                        parts[1],
                        parts[2],
                        parts[3],
                    )
                    if obj_type == "tree":
                        entries[name] = DirEntry(name=name, kind="dir")
                    elif mode == "120000":
                        sz = int(size_raw) if size_raw.isdigit() else 0
                        entries[name] = DirEntry(name=name, kind="symlink", size=sz)
                    elif obj_type == "blob":
                        sz = int(size_raw) if size_raw.isdigit() else 0
                        entries[name] = DirEntry(
                            name=name,
                            kind="file",
                            size=sz,
                            executable=(mode == "100755"),
                        )

        self.recorder.record_dir(norm, dir_listing_digest(self.root, norm))
        return tuple(entries[name] for name in sorted(entries))

    def exec_tool(self, request: ExecRequest) -> ExecResult:
        """Resolve declared toolroom/host binaries, enforce policy, record receipts."""
        from livery.toolroom import EnvError
        from livery.workshop._tools import (
            locked_tool_versions,
            tool_receipts,
            try_deployed_tool,
        )

        raw_prog = request.argv[0]
        prog_base = Path(raw_prog.replace("\\", "/")).name
        prog_stem = prog_base
        for ext_suf in (".exe", ".EXE", ".cmd", ".CMD", ".bat", ".BAT"):
            if prog_stem.endswith(ext_suf):
                prog_stem = prog_stem[: -len(ext_suf)]
                break
        prog_unversioned = re.sub(r"-\d+$", "", prog_stem)

        if (
            self.allowed_tools is not None
            and raw_prog not in self._resolved_tool_paths
            and prog_base not in self.allowed_tools
            and prog_stem not in self.allowed_tools
            and prog_stem.lower() not in self.allowed_tools
            and prog_unversioned not in self.allowed_tools
            and prog_stem.replace("-", "_") not in self.allowed_tools
        ):
            raise SdkError(
                f"tool {prog_base!r} is not declared in step tools or host-tools",
                code="tool_denied",
            )

        try:
            receipts = tool_receipts(self.root)
        except (EnvError, ValueError, OSError):
            receipts = {}
        try:
            locked_versions = locked_tool_versions(self.root)
        except OSError:
            locked_versions = {}
        receipt_bins = _receipt_binaries_map(self.root)

        tool_name = self._resolved_tool_paths.get(raw_prog) or _binary_to_tool_name(
            prog_stem,
            set(receipts) | set(locked_versions),
            receipt_bins,
        )
        resolved_bin: Path | None = None
        path_prepend: list[str] = []

        if "/" not in raw_prog and "\\" not in raw_prog:
            for candidate_tool in dict.fromkeys(
                (tool_name, prog_stem, prog_stem.replace("-", "_"))
            ):
                found = try_deployed_tool(self.root, candidate_tool, prog_stem)
                if found is None and candidate_tool != prog_stem:
                    found = try_deployed_tool(self.root, candidate_tool)
                if found is not None:
                    resolved_bin = found
                    tool_name = candidate_tool
                    path_prepend.append(str(found.parent))
                    break

        # Prepend all deployed tool directories declared for this host so nested
        # tool calls (such as cmake -> ninja or cargo -> cargo-nextest) stay hermetic.
        for r_name in sorted(receipts):
            if self.allowed_tools is None or r_name in self.allowed_tools:
                dep = try_deployed_tool(self.root, r_name)
                if dep is not None and str(dep.parent) not in path_prepend:
                    path_prepend.append(str(dep.parent))

        child_env = dict(os.environ)
        if (self.root / "workshop.toml").is_file() and tool_name in receipts:
            from livery.workshop._queries import TOOL_ENV, answer

            try:
                providers = answer(self.root, TOOL_ENV)
                provider = (
                    providers.get(tool_name) if isinstance(providers, Mapping) else None
                )
                if callable(provider):
                    extra_env = provider(self.root, self.scoped_packages)
                    if isinstance(extra_env, Mapping):
                        for env_k, env_v in extra_env.items():
                            child_env[f"{env_k}"] = f"{env_v}"
            except Exception:
                pass

        for req_k, req_v in request.env.items():
            if req_v == "\x00":
                child_env.pop(req_k, None)
            else:
                child_env[req_k] = req_v
        if path_prepend:
            cur_path = child_env.get("PATH", "")
            parts = [*path_prepend, *(p for p in cur_path.split(os.pathsep) if p)]
            child_env["PATH"] = os.pathsep.join(dict.fromkeys(parts))

        if resolved_bin is not None:
            exe = str(resolved_bin)
        elif "/" not in raw_prog and "\\" not in raw_prog:
            which_exe = shutil.which(raw_prog, path=child_env.get("PATH", ""))
            if which_exe is not None:
                exe = which_exe
            elif prog_stem in _HOST_INTERPRETERS:
                exe = sys.executable
            else:
                raise SdkError(
                    f"failed to execute tool {prog_base!r}: not found on PATH",
                    code="exec_failed",
                )
        else:
            exe = raw_prog

        from livery.workshop._words import record_invoked_tool_receipt

        if tool_name in receipts:
            rec = receipts[tool_name]
            ver = str(locked_versions.get(tool_name, "") or getattr(rec, "version", ""))
            self.recorder.record_tool(tool_name, ver)
            record_invoked_tool_receipt(tool_name, ver)
        elif tool_name in locked_versions:
            ver = locked_versions[tool_name]
            self.recorder.record_tool(tool_name, ver)
            record_invoked_tool_receipt(tool_name, ver)
        else:
            self.recorder.record_tool(prog_stem, "")

        cwd_path = self.root if request.cwd == "." else self.root / request.cwd
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                [exe, *request.argv[1:]],
                cwd=cwd_path,
                env=child_env,
                input=request.stdin,
                capture_output=True,
                timeout=request.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise SdkError(
                f"tool {prog_base!r} timed out after {request.timeout}s",
                code="exec_timeout",
            ) from exc
        except OSError as exc:
            raise SdkError(
                f"failed to execute tool {prog_base!r}: {exc}",
                code="exec_failed",
            ) from exc
        elapsed_ms = max(0, round((time.perf_counter() - started) * 1000))
        return ExecResult(
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_ms=elapsed_ms,
        )

    def log(self, level: LogLevel, message: str) -> None:
        """Emit a structured diagnostic line."""
        stream = sys.stderr if level in ("warning", "error") else sys.stdout
        prefix = f"  [{level}] " if level in ("warning", "error") else "  "
        print(f"{prefix}{message}", file=stream)

    def read_series(self, series: str) -> tuple[Mapping[str, Any], ...]:
        """Read rows from state-store *series* (`Series` or `Keyed`)."""
        from livery.workshop._ci_context import state_store
        from livery.workshop._series import declared

        checked = validate_series_name(series)
        store = state_store(self.root)
        matched = next(
            (
                item
                for item in declared(self.root)
                if isinstance(item, git.Series) and item.name == checked
            ),
            None,
        )
        if matched is not None and matched.local:
            res = matched.rows(store)
            return tuple(_to_cbor_data(dict(r.data), self.root) for r in res.rows)
        series_obj = git.Series(checked, window=200, ci_only=False)
        if not self.offline and git.has_remote(self.root, "origin"):
            try:
                with git.remote_snapshot(store, fetch=(checked,)):
                    res = series_obj.rows(store)
                    return tuple(
                        _to_cbor_data(dict(r.data), self.root) for r in res.rows
                    )
            except Exception:
                return ()
        try:
            with git.fetched_snapshot(store):
                res = series_obj.rows(store)
                if not res.failed and res.rows:
                    return tuple(
                        _to_cbor_data(dict(r.data), self.root) for r in res.rows
                    )
        except Exception:
            pass
        try:
            local_res = git.Series(checked, window=200, ci_only=False, local=True).rows(
                store
            )
            return tuple(_to_cbor_data(dict(r.data), self.root) for r in local_res.rows)
        except Exception:
            return ()

    def write_series(
        self,
        series: str,
        rows: Mapping[str, Mapping[str, Any]],
        *,
        message: str,
    ) -> None:
        """Persist *rows* into state-store *series*."""
        from livery.workshop._ci_context import state_store
        from livery.workshop._series import declared

        checked = validate_series_name(series)
        store = state_store(self.root)
        matched = next(
            (
                item
                for item in declared(self.root)
                if isinstance(item, git.Series) and item.name == checked
            ),
            None,
        )
        target_series = (
            matched
            if matched is not None
            else git.Series(checked, window=1, ci_only=False)
        )
        payload = {k: dict(v) for k, v in rows.items()}
        if target_series.local:
            reason = target_series.put(store, payload, message=message)
        elif not self.offline and git.has_remote(self.root, "origin"):
            with git.remote_snapshot(store, fetch=(checked,)):
                reason = target_series.put(store, payload, message=message)
        else:
            local_target = git.Series(
                checked,
                window=target_series.window,
                ci_only=False,
                schema=target_series.schema,
                local=True,
            )
            reason = local_target.put(store, payload, message=message)
        if reason:
            raise SdkError(
                f"write_series({checked!r}) skipped: {reason}",
                code="exec_failed",
            )

    def answer(
        self,
        query: str,
        target: str = ".",
        *,
        payload: Mapping[str, Any] | None = None,
    ) -> Any:
        """Answer built-in ``workshop.*`` host queries or declared extension queries."""
        norm_target = normalize_relpath(target)
        if query.startswith("workshop."):
            return self._answer_workshop(query, norm_target, payload or {})

        with self._packages_once():
            return self._answer_extensions(query, norm_target)

    def _answer_extensions(self, query: str, norm_target: str) -> Any:
        """The installed extensions' answer to *query* about *norm_target*, as data."""
        from livery.workshop._packages import discover_packages
        from livery.workshop._queries import (
            PACKAGE_LEVEL,
            Query,
            query_spec,
        )
        from livery.workshop._queries import (
            answer as workshop_answer,
        )

        spec = query_spec(query)
        target_abs = self.root if norm_target == "." else self.root / norm_target
        found_ws = find_workspace_root(str(target_abs))
        eff_root = (
            Path(found_ws)
            if found_ws is not None
            and Path(found_ws).resolve().is_relative_to(self.root.resolve())
            else self.root
        )
        val: object
        if spec.level == PACKAGE_LEVEL:
            rel_in_ws = (
                target_abs.resolve().relative_to(eff_root.resolve()).as_posix() or "."
            )
            pkgs = discover_packages(eff_root)
            pkg = next((p for p in pkgs if p.path == rel_in_ws), None)
            if pkg is None:
                return None
            val = workshop_answer(pkg, Query(query))
        else:
            val = workshop_answer(eff_root, Query(query))
        return _to_cbor_data(val, eff_root)

    def ask(self, subject: Package | Path, query: Query[_T]) -> _T:
        """The installed extensions' answer to *query* about *subject*, as it is."""
        from livery.workshop._queries import answer as workshop_answer

        with self._packages_once():
            return workshop_answer(subject, query)

    def piece_digesters(self, root: Path) -> Mapping[str, PieceDigester]:
        """The digesters of the workspace at *root*, asked of its extensions once."""
        held = self._piece_digesters.get(root)
        if held is None:
            from livery.workshop._footprint import workspace_piece_digesters

            held = workspace_piece_digesters(root)
            self._piece_digesters[root] = held
        return held

    def graph(self, root: Path, *, harnesses: bool = True) -> RepositoryGraph:
        """The dependency graph of the workspace at *root*, built once per discovery.

        Args:
            root: The workspace.
            harnesses: Whether the graph joins each suite to the test
                harnesses it uses.
        """
        from livery.workshop._packages import discover_packages

        packages = discover_packages(root)
        held = self._graphs.get((root, harnesses))
        if held is None or held[0] is not packages:
            from livery.workshop._graph import build_repository_graph

            held = (
                packages,
                build_repository_graph(
                    root, packages, harness_map=None if harnesses else {}
                ),
            )
            self._graphs[root, harnesses] = held
        return held[1]

    def test_reach(self, root: Path, path: str) -> frozenset[str]:
        """The graph nodes the tests of the package at *path* may read.

        Every node when *path* is no package, as for the workspace's own suite.
        """
        graph = self.graph(root)
        held = self._test_reach.get((root, path))
        if held is None or held[0] is not graph:
            from livery.workshop._graph import unit_test_reach

            package = next((p for p in graph.packages if p.path == path), None)
            held = (graph, unit_test_reach(graph, package))
            self._test_reach[root, path] = held
        return held[1]

    def note_tool(self, tool: str, program: Path, root: Path) -> None:
        """Record that the code asked for *program* of the locked *tool*."""
        from livery.workshop._tools import locked_tool_versions

        try:
            locked = locked_tool_versions(root)
        except OSError:
            locked = {}
        self.recorder.record_tool(tool, locked.get(tool, ""))
        self._resolved_tool_paths[str(program)] = tool

    def share_packages(self, other: WorkshopSdkHost) -> None:
        """Answer from the packages *other* discovers, and the other way round."""
        self._package_memo = other._package_memo

    def _packages_once(self) -> contextlib.AbstractContextManager[None]:
        """Serve every discovery made in this scope from the host's first one."""
        from livery.workshop._packages import hold_package_memo

        return hold_package_memo(self._package_memo)

    def _answer_workshop(
        self, query: str, target: str, payload: Mapping[str, Any]
    ) -> Any:
        """Answer the ``workshop.*`` question *query*."""
        from livery.workshop._sdk_questions import QUESTIONS

        question = QUESTIONS.get(query)
        root = self._where(target, payload)
        with self._packages_once():
            if question is not None:
                return question(self, root, payload)
            if query.startswith("workshop.parts:"):
                return _handle_workshop_parts_query(root, query, payload)
            if query.startswith("workshop.unit-ops:"):
                return _handle_workshop_unit_ops_query(root, query, payload)
            return self._answer_builtin(query, target, payload)

    def _where(self, target: str, payload: Mapping[str, Any]) -> Path:
        """The workspace asked about: its ``root``, or *target* under this one."""
        named = payload.get("root")
        if isinstance(named, str):
            return Path(named)
        return self.root if target == "." else self.root / target

    def _answer_builtin(
        self, query: str, target: str, payload: Mapping[str, Any]
    ) -> Any:
        from livery.workshop._contract import (
            CONTRACT,
            effective_package_contract,
            load_contract,
            load_contract_unjudged,
            read_package_contract,
        )
        from livery.workshop._packages import discover_packages, raw_packages

        if query == "workshop.workspace-dir":
            return str(self.root)
        if query in ("workshop.contract", "workshop.contract-unjudged"):
            unjudged = query.endswith("-unjudged")
            if target == ".":
                c_path = self.root / CONTRACT
                if not c_path.is_file():
                    return {}
                data = (
                    load_contract_unjudged(c_path)
                    if unjudged
                    else load_contract(c_path)
                )
                for key in data:
                    self.record_toml_section(CONTRACT, key)
                return _to_cbor_data(data, self.root)
            pkg = next((p for p in self.scoped_packages if p.path == target), None)
            if pkg is None:
                try:
                    pkg = next(
                        (p for p in self._discovered_packages() if p.path == target),
                        None,
                    )
                except (ValueError, Failed, OSError):
                    pkg = None
            if pkg is None:
                p_file = self.root / target / CONTRACT
                if not p_file.is_file():
                    return {}
                data = (
                    load_contract_unjudged(p_file)
                    if unjudged
                    else load_contract(p_file)
                )
                for key in data:
                    self.record_toml_section(f"{target}/{CONTRACT}", key)
                return _to_cbor_data(data, self.root)
            data = read_package_contract(pkg)
            for key in data:
                self.record_toml_section(f"{pkg.path}/{CONTRACT}", key)
            return _to_cbor_data(data, self.root)
        if query == "workshop.effective-contract":
            from livery.workshop._packages import Package

            target_dir = self.root / target
            found_ws = find_workspace_root(str(target_dir))
            eff_ws = (
                Path(found_ws)
                if found_ws is not None
                and Path(found_ws).resolve().is_relative_to(self.root.resolve())
                else self.root
            )
            rel_in_ws = (
                target_dir.resolve().relative_to(eff_ws.resolve()).as_posix() or "."
            )
            pkg = Package(
                directory=target_dir,
                path=rel_in_ws,
                name="",
                depends=(),
            )
            eff = effective_package_contract(
                eff_ws if (eff_ws / CONTRACT).is_file() else None, pkg
            )
            for key in eff:
                if (self.root / CONTRACT).is_file():
                    self.record_toml_section(CONTRACT, key)
                if (pkg.directory / CONTRACT).is_file():
                    self.record_toml_section(f"{target}/{CONTRACT}", key)
            return _to_cbor_data(eff, eff_ws)
        if query == "workshop.packages":
            where = self._where(target, payload)
            pkgs = (
                self._discovered_packages()
                if where == self.root
                else discover_packages(where)
            )
            return [package_to_info(where, p).to_data() for p in pkgs]
        if query == "workshop.raw-packages":
            where = self._where(target, payload)
            return [_raw_package_dict(p) for p in raw_packages(where)]
        if query == "workshop.package":
            pkg = next((p for p in self.scoped_packages if p.path == target), None)
            if pkg is None:
                try:
                    pkg = next(
                        (p for p in self._discovered_packages() if p.path == target),
                        None,
                    )
                except (ValueError, Failed, OSError):
                    pkg = None
            return (
                package_to_info(self.root, pkg).to_data() if pkg is not None else None
            )
        if query == "workshop.contributing":
            from livery.workshop._extensions import contributing

            return {k: list(v) for k, v in contributing(self.root).items()}
        if query.startswith("workshop.contributions-for:"):
            from livery.workshop._extensions import contributions_for

            target_ext = query.partition(":")[2]
            where = self._where(target, payload)
            return list(contributions_for(target_ext, where).keys())
        if query == "workshop.tool-versions":
            from livery.toolroom import EnvError
            from livery.workshop._tools import locked_tool_versions, tool_receipts

            try:
                versions = dict(locked_tool_versions(self.root))
            except OSError:
                versions = {}
            try:
                for name, rec in tool_receipts(self.root).items():
                    if rec.version:
                        versions[name] = rec.version
            except (EnvError, ValueError, OSError):
                pass
            return versions
        if query.startswith("workshop.tool-path:"):
            from livery.workshop._tools import try_deployed_tool

            where = self._where(target, payload)
            spec = query.partition(":")[2]
            tool_name, _, binary = spec.partition(":")
            found = (
                try_deployed_tool(where, tool_name, binary)
                if binary
                else try_deployed_tool(where, tool_name)
            )
            if found is None:
                return None
            self.note_tool(tool_name, found, where)
            return str(found)
        if query.startswith("workshop.materialise-tool:"):
            from livery.workshop._tools import materialise, try_deployed_tool

            where = self._where(target, payload)
            tool_name = query.partition(":")[2]
            materialise(where, (tool_name,))
            found = try_deployed_tool(where, tool_name)
            if found is not None:
                self._resolved_tool_paths[str(found)] = tool_name
                return str(found)
            return None
        if query == "workshop.ci-context":
            from livery.workshop._ci_context import ci_run
            from livery.workshop._proved import is_queue_branch
            from livery.workshop._quality import ci_changes
            from livery.workshop._triggers import main_check_policy

            run = ci_run()
            changes = ci_changes(self.root) if run is not None else None
            branch = (
                (run.head_ref or run.ref).removeprefix("refs/heads/")
                if run is not None
                else ""
            )
            policy = (
                main_check_policy(self.root)
                if (self.root / CONTRACT).is_file()
                else "if-unproved"
            )
            return {
                "run": (
                    {
                        "run_id": run.run_id,
                        "event": run.event,
                        "ref": run.ref,
                        "head_ref": run.head_ref,
                        "leg": run.leg,
                    }
                    if run is not None and bool(run.run_id or run.event)
                    else None
                ),
                "changed_paths": list(changes.paths) if changes is not None else None,
                "is_queue_branch": is_queue_branch(branch) if branch else False,
                "main_check_policy": policy,
            }
        if query == "workshop.forge-info":
            from livery.forge import ForgeError, RateLimited
            from livery.workshop._forge_lane import (
                forge_repository,
                this_forge,
                this_repository,
            )
            from livery.workshop._tokens import forge_token

            c_data = (
                load_contract(self.root / CONTRACT)
                if (self.root / CONTRACT).is_file()
                else {}
            )
            f_tbl = c_data.get("forge")
            f_map = f_tbl if isinstance(f_tbl, Mapping) else {}
            kind = str(f_map.get("kind") or "")
            url = str(f_map.get("url") or "")
            owner = str(f_map.get("owner") or "")
            tok, src = forge_token(kind, url) if kind else ("", "")
            lane_tok = ""
            if not tok and kind:
                try:
                    lane_tok = this_forge(self.root).token
                except (ForgeError, Failed, Exception):
                    lane_tok = ""
            try:
                repo_slug = forge_repository(self.root)
            except (Failed, Exception):
                repo_slug = ""
            rate_reset: int | None = None
            rate_limited = False
            if target == "probe-rate-limit":
                try:
                    this_repository(self.root).pr.get(1)
                except RateLimited as spent:
                    rate_limited = True
                    rate_reset = (
                        int(spent.reset_at) if spent.reset_at is not None else None
                    )
                except (ForgeError, Failed, Exception):
                    pass
            return {
                "kind": kind,
                "url": url,
                "owner": owner,
                "repository": repo_slug,
                "token": tok,
                "token_source": src,
                "lane_token": lane_tok,
                "rate_limited": rate_limited,
                "rate_reset_at": rate_reset,
            }
        if query == "workshop.destinations":
            from livery.workshop._destinations import resolve_destinations

            if not (self.root / CONTRACT).is_file():
                return []
            return [
                {
                    "name": d.name,
                    "kind": d.kind,
                    "path": d.path,
                    "declared_provider": d.declared_provider,
                    "effective_provider": d.effective_provider,
                    "mode": d.mode,
                    "environment": d.environment,
                    "preview_url": d.preview_url,
                }
                for d in resolve_destinations(self.root)
            ]
        if query.startswith("workshop.registries:"):
            from livery.workshop._registries import resolve_registries

            where = self._where(target, payload)
            ecosystem = query.partition(":")[2]
            return [
                _to_cbor_data(t, where) for t in resolve_registries(where, ecosystem)
            ]
        if query == "workshop.release-plan" or query.startswith(
            "workshop.release-plan:"
        ):
            from livery.workshop._publish import discover_release

            where = self._where(target, payload)
            if not (where / CONTRACT).is_file():
                where = self.root
            ref = query.partition(":")[2] or (
                "HEAD" if (target == "." or where != self.root) else target
            )
            plan = discover_release(where, ref)
            return [
                {"package": package_to_info(where, pkg).to_data(), "version": ver}
                for pkg, ver in plan
            ]
        if query == "workshop.git-head-epoch":
            where = self._where(target, payload)
            sha = git.head_sha(where)
            return {
                "sha": sha,
                "epoch": int(git.commit_time(where, sha).timestamp()),
            }
        if query == "workshop.python-matrix":
            from livery.workshop._pythons import python_matrix

            where = self._where(target, payload)
            return list(python_matrix(where))
        if query == "workshop.dependencies-cooldown":
            from livery.workshop._dependencies import dependencies_cooldown

            return dependencies_cooldown(self.root)
        if query == "workshop.dependencies-cooldown-cutoff":
            from datetime import datetime

            from livery.toolroom import parse_exclude_newer
            from livery.workshop._dependencies import dependencies_cooldown

            raw_cd = dependencies_cooldown(self._where(".", payload))
            if not raw_cd:
                return ""
            now = str(payload.get("now") or "")
            anchor = datetime.fromisoformat(now) if now else None
            return parse_exclude_newer(raw_cd, now=anchor).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        if query.startswith("workshop.guidance:"):
            from livery.workshop._prose import AGENT, HUMAN, guidance

            audience = AGENT if query.partition(":")[2] == "agent" else HUMAN
            items = guidance(self.root, audience)
            # Validate both readers when agent asks so duplicate names refuse.
            if audience == AGENT:
                guidance(self.root, HUMAN)
            out_items: list[dict[str, Any]] = []
            for prose in items:
                text = prose.text(self.root, audience) if prose.extension else ""
                src_str = str(prose.source) if prose.source is not None else ""
                out_items.append(
                    {
                        "name": prose.name,
                        "extension": prose.extension,
                        "section": prose.section,
                        "source": src_str,
                        "rendered": prose.render is not None,
                        "text": text,
                    }
                )
            return out_items
        if query == "workshop.shipped-content":
            from livery.workshop._extensions import shipped_content

            shipped_list: list[dict[str, Any]] = []
            for ext_name, content_dir in shipped_content(self.root):
                skills: list[dict[str, str]] = []
                hooks: list[dict[str, str]] = []
                for kind, bucket in (("skills", skills), ("hooks", hooks)):
                    sub = content_dir / kind
                    if sub.is_dir():
                        for entry in sorted(sub.iterdir()):
                            if (
                                not entry.name.startswith(".")
                                and entry.name != "__pycache__"
                            ):
                                bucket.append({"name": entry.name, "path": str(entry)})
                cfg_files: dict[str, str] = {}
                for cfg_name in ("settings.json", "hooks.json"):
                    cfg_path = content_dir / cfg_name
                    if cfg_path.is_file():
                        cfg_files[cfg_name] = cfg_path.read_text("utf-8")
                shipped_list.append(
                    {
                        "extension": ext_name,
                        "content_dir": str(content_dir),
                        "skills": skills,
                        "hooks": hooks,
                        "config_files": cfg_files,
                    }
                )
            return shipped_list
        if query == "workshop.trace-refs":
            from livery.workshop._ci_context import state_store

            if self.offline or not git.has_remote(self.root, "origin"):
                return {}
            try:
                listed = git.list_refs(
                    state_store(self.root), f"{git.TRACE_NAMESPACE}run/"
                )
                return dict(listed) if listed else {}
            except Exception:
                return {}
        if query.startswith("workshop.step-extensions:"):
            from livery.workshop._steps import step_extensions

            return list(step_extensions(query.partition(":")[2]))
        if query.startswith("workshop.step-option:"):
            from livery.workshop._steps import step_option

            rest = query.partition(":")[2]
            step_name, _, opt_name = rest.rpartition(":")
            pkg = next((p for p in self.scoped_packages if p.path == target), None)
            if pkg is None:
                try:
                    pkg = next(
                        (p for p in self._discovered_packages() if p.path == target),
                        None,
                    )
                except (ValueError, Failed, OSError):
                    pkg = None
            if pkg is None:
                return None
            return _to_cbor_data(step_option(step_name, pkg, opt_name), self.root)
        if query == "workshop.fix-files":
            from livery.workshop._quality import fix_files

            fix_files((str(self.root / target),), safe=True)
            return True
        if query == "workshop.venv-python":
            from livery.workshop._pythons import venv_python

            return str(venv_python(self.root / ".venv"))
        if query == "workshop.store-home":
            from livery.workshop._tools import store_home

            return str(store_home().root)
        if query == "workshop.tool-receipts":
            from livery.toolroom import EnvError
            from livery.workshop._tools import tool_receipts

            where = self._where(target, payload)
            try:
                receipts = tool_receipts(where)
            except (EnvError, ValueError, OSError):
                return {}
            return {
                name: {
                    "version": rec.version,
                    "paths": list(rec.paths),
                    "env": dict(rec.env),
                    "tool_dir": rec.tool_dir,
                    "entry_points": list(rec.entry_points),
                    "stamp": rec.stamp.path if rec.stamp is not None else "",
                }
                for name, rec in receipts.items()
            }
        if query.startswith("workshop.undeployed:"):
            from livery.workshop._tools import undeployed

            undeployed(query.partition(":")[2])
        if query.startswith("workshop.build-release:"):
            from livery.workshop._lifecycle import build_release

            epoch_val = int(query.partition(":")[2] or "0")
            target_dir = self.root / target
            found_ws = find_workspace_root(str(target_dir))
            eff_ws = (
                Path(found_ws)
                if found_ws is not None
                and Path(found_ws).resolve().is_relative_to(self.root.resolve())
                else self.root
            )
            rel_in_ws = (
                target_dir.resolve().relative_to(eff_ws.resolve()).as_posix() or "."
            )
            rel_pkg = next(
                (p for p in discover_packages(eff_ws) if p.path == rel_in_ws), None
            )
            if rel_pkg is None:
                return ""
            return str(build_release(rel_pkg, eff_ws, epoch=epoch_val))
        raise SdkError(f"unknown workshop host query {query!r}", code="invalid_payload")


@contextmanager
def bind_workshop_host(
    root: Path,
    *,
    extension: str = "",
    recorder: FootprintRecorder | None = None,
    allowed_tools: Collection[str] | None = None,
    strict_tools: bool = False,
    offline: bool = False,
    scoped_packages: Sequence[Package] = (),
    view: PhaseContext | None = None,
) -> Generator[WorkshopSdkHost]:
    """Bind a `WorkshopSdkHost` in ``contextvars`` with declared capabilities.

    The host discovers a workspace's packages once, on the first question
    that needs them, and answers every later one from them.

    Args:
        root: The workspace the host answers about.
        extension: The extension whose code runs, which decides the tools
            and the series it may use.
        recorder: Where the host records what is read; its own when None.
        allowed_tools: The tools the code may run; the extension's
            declared ones when None.
        strict_tools: Whether a tool outside the workspace's own refuses.
        offline: Whether the host stays off the network.
        scoped_packages: The packages a running step judges.
        view: What the running step was handed; None outside a step.
    """
    store_read, store_write = _extension_capabilities(extension)
    host = WorkshopSdkHost(
        root,
        extension=extension,
        recorder=recorder,
        allowed_tools=allowed_tools,
        strict_tools=strict_tools,
        offline=offline,
        scoped_packages=scoped_packages,
        view=view,
    )
    with bind_host(host, store_read=store_read, store_write=store_write):
        yield host


def _callable_expects_sdk_step(fn: Callable[..., Any]) -> bool:
    """Detect whether *fn* expects an SDK `StepInput` instead of `PhaseContext`."""
    from livery.workshop._declaration import Reference as DeclRef

    target_fn = fn.resolve() if isinstance(fn, DeclRef) else fn
    try:
        sig = inspect.signature(target_fn)
    except (TypeError, ValueError):
        return False
    pos_params = [
        p
        for p in sig.parameters.values()
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if not pos_params:
        return True
    first = pos_params[0]
    ann = str(first.annotation)
    if "StepInput" in ann:
        return True
    if "PhaseContext" in ann:
        return False
    return first.name in ("step", "step_input", "inp", "request")


def _owner_suite_for_unit(unit: str, suites: Sequence[Package]) -> Package | None:
    """Resolve the owning `Package` in *suites* for *unit*, or ``None``."""
    by_path = {s.path: s for s in suites}
    if unit in by_path:
        return by_path[unit]
    best: Package | None = None
    for suite in suites:
        prefix = f"{suite.path}/"
        if unit.startswith(prefix) and (
            best is None or len(suite.path) > len(best.path)
        ):
            best = suite
    if best is not None:
        return best
    if "::" in unit:
        crate_head = unit.split("::", 1)[0].replace("_", "-")
        for suite in suites:
            s_name = (suite.name or Path(suite.path).name).replace("_", "-")
            p_tail = Path(suite.path).name.replace("_", "-")
            if crate_head in (s_name, p_tail) or s_name.endswith(f"-{crate_head}"):
                return suite
    return None


def discover_step_units_for_suites(
    root: Path,
    record: StepRecord,
    suites: Sequence[Package],
    *,
    ctx: PhaseContext | None = None,
    leg: str = "",
) -> dict[str, tuple[str, ...]]:
    """Discover units for a ``scope == 'unit'`` *record* grouped by suite path."""
    from livery.workshop._declaration import Reference as DeclRef
    from livery.workshop._packages import WORKSPACE_TESTS
    from livery.workshop._queries import Query
    from livery.workshop._queries import answer as ws_answer
    from livery.workshop._runners import filter_test_files_for_leg
    from livery.workshop._steps import (
        UNIT,
        UnitsQuery,
        judges_unit,
        option_value,
        root_option_value,
    )

    if record.scope != UNIT or record.units is None or not suites:
        return {}
    eligible: list[Package] = []
    for suite in suites:
        if not judges_unit(record, suite):
            continue
        if suite.path == WORKSPACE_TESTS:
            if not root_option_value(record, root, "enabled"):
                continue
        elif not option_value(record, suite, "enabled"):
            continue
        eligible.append(suite)
    if not eligible:
        return {}

    grouped: dict[str, list[str]] = {}
    if isinstance(record.units, UnitsQuery):
        q_handle: Query[tuple[str, ...]] = Query(record.units.query)
        for suite in eligible:
            raw_ans = ws_answer(suite, q_handle)
            items = [x.strip() for x in (raw_ans or ()) if x.strip()]
            if items:
                grouped[suite.path] = list(dict.fromkeys(items))
    else:
        fn = (
            record.units.resolve()
            if isinstance(record.units, DeclRef)
            else record.units
        )
        if not callable(fn):
            return {}
        list_units = cast("Callable[[object], Iterable[object] | None]", fn)
        if _callable_expects_sdk_step(fn):
            allowed_tools = (
                _extension_allowed_tools(
                    root, record.extension, record.tools, scoped_packages=eligible
                )
                if record.extension
                else None
            )
            with bind_workshop_host(
                root,
                extension=record.extension,
                allowed_tools=allowed_tools,
                offline=ctx.offline if ctx is not None else False,
                scoped_packages=eligible,
            ) as host:
                cfg = host.scoped_config(package=None, record=record)
                cfg["scoped_packages"] = [
                    package_to_info(root, p).to_data() for p in eligible
                ]
                all_pkgs = ctx.packages if ctx is not None else tuple(eligible)
                cfg["all_packages"] = [
                    package_to_info(root, p).to_data() for p in all_pkgs
                ]
                cfg["arguments"] = list(ctx.arguments) if ctx is not None else []
                cfg["trigger"] = ctx.trigger if ctx is not None else ""
                step_inp = StepInput(
                    target=".",
                    units=tuple(p.path for p in eligible),
                    files=ctx.files if ctx is not None else (),
                    config=cfg,
                    fix_mode=ctx.fix if ctx is not None else False,
                )
                raw_units = list_units(step_inp)
        else:
            raw_list: list[str] = []
            for suite in eligible:
                raw_list.extend(str(x) for x in (list_units(suite) or ()))
            raw_units = raw_list

        for raw_u in raw_units or ():
            u_str = str(raw_u).strip()
            if not u_str:
                continue
            owner = _owner_suite_for_unit(u_str, eligible)
            if owner is not None:
                bucket = grouped.setdefault(owner.path, [])
                if u_str not in bucket:
                    bucket.append(u_str)

    if leg and record.phase == "test":
        suite_by_path = {s.path: s for s in eligible}
        filtered: dict[str, tuple[str, ...]] = {}
        for sp, items in grouped.items():
            suite_obj = suite_by_path.get(sp)
            file_items = [it for it in items if it != sp and "::" not in it]
            if suite_obj is not None and suite_obj.test_routes and file_items:
                kept, _ = filter_test_files_for_leg(
                    root, suite_obj, file_items, leg=leg
                )
                if kept:
                    filtered[sp] = tuple(sorted(kept))
            else:
                filtered[sp] = tuple(sorted(items))
        return filtered

    return {sp: tuple(sorted(items)) for sp, items in grouped.items() if items}


def discover_step_units_map(
    root: Path,
    suites: Sequence[Package],
    *,
    phase: str | None = "test",
    ctx: PhaseContext | None = None,
    leg: str = "",
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Discover each ``scope == 'unit'`` step's units, grouped by suite path."""
    from livery.workshop import _extensions, _steps
    from livery.workshop._contract import CONTRACT

    records: dict[str, StepRecord] = {
        rec.name: rec
        for rec in _steps.steps_by_name().values()
        if rec.scope == _steps.UNIT and (phase is None or rec.phase == phase)
    }
    if (root / CONTRACT).is_file():
        try:
            for ext in _extensions.extension_names(root):
                decl = _extensions.installed_declaration(ext)
                if decl is None:
                    continue
                for rec in decl.additions.steps:
                    if (
                        rec.scope == _steps.UNIT
                        and (phase is None or rec.phase == phase)
                        and rec.name not in records
                    ):
                        records[rec.name] = rec
        except Exception:
            pass
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    for step_name, rec in sorted(records.items()):
        by_suite = discover_step_units_for_suites(root, rec, suites, ctx=ctx, leg=leg)
        if by_suite:
            out[step_name] = by_suite
    return out


def spool_leg_unit_parts_cbor(
    root: Path,
    namespace: str,
    unit_entries: Mapping[str, Mapping[str, Any]],
    *,
    facts: Mapping[str, Any] | None = None,
    blobs: Mapping[str, bytes] | None = None,
    item_keys: Mapping[str, str] | None = None,
    leg: str = "",
    scope: str = "",
    packages: Sequence[str] = (),
    run_id: str = "",
    forge: str = "",
) -> Path:
    """Merge *unit_entries* for *namespace* into the leg's ``proved-parts.cbor``."""
    from livery import cbor
    from livery.workshop._fold import PROVED_PARTS_SPOOL_FILE
    from livery.workshop._metrics import LEG_SPOOL, leave_leg_cbor
    from livery.workshop._sealed import sealed

    spool_path = root / LEG_SPOOL / PROVED_PARTS_SPOOL_FILE
    existing: dict[str, Any] = {}
    if spool_path.is_file():
        with contextlib.suppress(OSError, ValueError):
            decoded = cbor.decode(spool_path.read_bytes())
            if isinstance(decoded, dict):
                existing = dict(decoded)

    ns_map_raw = existing.get("namespaces")
    ns_map: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in ns_map_raw.items() if isinstance(v, Mapping)}
        if isinstance(ns_map_raw, Mapping)
        else {}
    )
    bucket = ns_map.setdefault(
        namespace, {"units": {}, "blobs": {}, "facts": {}, "item-keys": {}}
    )
    b_units = dict(bucket.get("units") or {})
    for u_path, u_data in sorted(unit_entries.items()):
        b_units[u_path] = sealed(u_data)
    bucket["units"] = b_units

    if facts:
        b_facts = dict(bucket.get("facts") or {})
        for f_key, f_val in facts.items():
            b_facts.setdefault(f_key, sealed(f_val))
        bucket["facts"] = b_facts
    if blobs:
        b_blobs = dict(bucket.get("blobs") or {})
        for b_key, b_val in blobs.items():
            b_blobs.setdefault(b_key, b_val)
        bucket["blobs"] = b_blobs
    if item_keys:
        b_ikeys = dict(bucket.get("item-keys") or {})
        for ik, iv in item_keys.items():
            b_ikeys[ik] = iv
        bucket["item-keys"] = b_ikeys

    doc_out: dict[str, Any] = {
        "v": 1,
        "leg": leg or str(existing.get("leg", "")),
        "scope": scope or str(existing.get("scope", "")),
        "packages": list(packages)
        if packages
        else list(existing.get("packages") or []),
        "run": run_id or str(existing.get("run", "")),
        "forge": forge or str(existing.get("forge", "")),
        "namespaces": ns_map,
    }
    return leave_leg_cbor(root, PROVED_PARTS_SPOOL_FILE, doc_out)


def _footprint_from_reads_meta(reads_meta: Mapping[str, Any]) -> Footprint | None:
    """Decode the serialized `Footprint` in ``UnitResult.reads``, if present."""
    from livery.workshop._footprint import Footprint, decode_footprint_cbor

    raw_cbor = reads_meta.get("footprint_cbor")
    if isinstance(raw_cbor, (bytes, bytearray, memoryview)):
        return decode_footprint_cbor(bytes(raw_cbor))
    raw_fp = reads_meta.get("footprint")
    if isinstance(raw_fp, Mapping):
        return Footprint.from_dict(raw_fp)
    return None


def _prepare_unit_step_execution(
    view: PhaseContext,
    record: StepRecord,
    scoped: Sequence[Package],
) -> tuple[tuple[Package, ...], tuple[str, ...], dict[str, Any]]:
    """Prepare a unit step's suites, its selected or sharded units, and its state."""
    from livery.workshop._ci_context import ci_run
    from livery.workshop._packages import WORKSPACE_TESTS
    from livery.workshop._phases import record_target_verdicts
    from livery.workshop._plan import read_run_plan
    from livery.workshop._proved import (
        ItemSelection,
        active_escaped_packages,
        head_tree_id,
        item_selection_disabled,
        shadow_select_items,
    )
    from livery.workshop._runners import (
        LOCAL_RUNNER_VARIABLE,
        filter_test_files_for_leg,
    )
    from livery.workshop._shard import (
        add_to_shard,
        checkout_time,
        partition,
        platform_leg,
        read_durations,
    )
    from livery.workshop._steps import scoped_suite

    members = (
        tuple(p for p in scoped if p.path not in view.examples)
        if record.phase == "test"
        else tuple(scoped)
    )
    ws_unit = (
        scoped_suite(view, record.name)
        if record.phase == "test" and view.package is None
        else None
    )
    suites = (*members, ws_unit) if ws_unit is not None else members
    if not suites:
        return (), (), {"is_sub_unit": False}

    by_suite = discover_step_units_for_suites(view.root, record, suites, ctx=view)
    all_suite_paths = {s.path for s in suites}
    all_raw_units = [u for items in by_suite.values() for u in items]
    if all_raw_units:
        is_sub_unit = any(u not in all_suite_paths for u in all_raw_units)
    else:
        is_sub_unit = (
            bool(view.tests)
            or view.shard.count > 1
            or (record.phase != "test" and record.units is not None)
        )
    if not is_sub_unit:
        # A suite the step finds nothing in, such as the workspace's own
        # tests for a step that runs crates, is not the step's to run.
        owning = tuple(s for s in suites if s.path in by_suite) or suites
        return owning, tuple(s.path for s in owning), {"is_sub_unit": False}

    run = ci_run()
    has_explicit_pos_args = any(
        not w.startswith("-")
        and bool(w.split("::", 1)[0])
        and (view.root / w.split("::", 1)[0]).exists()
        for w in view.arguments
    )

    candidate_by_suite: dict[str, tuple[str, ...]] = {}
    omitted_suites: set[str] = set()
    for suite in suites:
        if suite.path in view.tests:
            named = view.tests[suite.path]
            if not named:
                omitted_suites.add(suite.path)
                continue
            base_items = tuple(sorted(named))
        else:
            base_items = by_suite.get(suite.path, ())
        if not base_items:
            continue
        file_like = all("::" not in it and it != suite.path for it in base_items)
        if suite.test_routes and file_like:
            bypass_local = run is None and (
                bool(view.tests.get(suite.path)) or has_explicit_pos_args
            )
            if not bypass_local:
                kept, skipped_routed = filter_test_files_for_leg(
                    view.root, suite, base_items, run=run
                )
                if run is None and skipped_routed:
                    print(
                        f"  {record.name}: {suite.path} skips {len(skipped_routed)}"
                        f" routed test file(s) on this host (set"
                        f" {LOCAL_RUNNER_VARIABLE}=<runner> or pass paths"
                        " explicitly to run)"
                    )
                if skipped_routed and not kept:
                    omitted_suites.add(suite.path)
                    continue
                base_items = kept
        if base_items:
            candidate_by_suite[suite.path] = base_items

    if omitted_suites:
        record_target_verdicts(dict.fromkeys(sorted(omitted_suites), "skipped"))

    all_candidates = tuple(
        u for s in suites for u in candidate_by_suite.get(s.path, ())
    )
    if not all_candidates and view.shard.count <= 1:
        if record.phase == "test" and not view.tests and not omitted_suites:
            return suites, tuple(s.path for s in suites), {"is_sub_unit": False}
        return (
            suites,
            (),
            {
                "is_sub_unit": True,
                "all_candidates": (),
                "selected_units": (),
                "skipped_fps": {},
                "selection": None,
                "omitted_suites": omitted_suites,
            },
        )

    is_scheduled = view.trigger in ("audit", "scheduled")
    no_select = (
        item_selection_disabled()
        or is_scheduled
        or bool(view.files)
        or bool(view.tests)
        or has_explicit_pos_args
    )

    run_plan = None
    leg_plan = None
    if run is not None and run.run_id and run.leg:
        run_plan, _ = read_run_plan(
            view.root, run.run_id, expected_tree=head_tree_id(view.root)
        )
        if run_plan is not None:
            leg_plan = run_plan.legs.get(platform_leg(run.leg))

    selected_units: tuple[str, ...] = all_candidates
    skipped_fps: dict[str, str] = {}
    selection_obj: ItemSelection | None = None

    if not no_select:
        if leg_plan is not None and record.name in leg_plan.selected_items:
            planned_set = set(leg_plan.selected_items.get(record.name, ()))
            selected_units = tuple(u for u in all_candidates if u in planned_set)
            plan_fps = leg_plan.skipped_fingerprints.get(record.name, {})
            skipped_units_list = tuple(
                u for u in all_candidates if u not in planned_set
            )
            skipped_fps = {u: plan_fps.get(u, "") for u in skipped_units_list}
            selection_obj = ItemSelection(
                selected=selected_units,
                skipped=skipped_units_list,
                reasons={
                    **dict.fromkeys(selected_units, "planned"),
                    **dict.fromkeys(skipped_units_list, "proved"),
                },
                fingerprints=skipped_fps,
            )
        else:
            escaped: frozenset[str] = (
                frozenset(run_plan.escaped_packages)
                if run_plan is not None
                else active_escaped_packages(view.root)[0]
            )
            suite_by_path = {s.path: s for s in suites}
            selectable_items: list[str] = []
            forced_items: set[str] = set()
            for sp, s_items in candidate_by_suite.items():
                s_obj = suite_by_path.get(sp)
                is_selectable = (
                    True
                    if record.phase != "test"
                    else (
                        s_obj is not None
                        and (s_obj.test_selection == "on" or sp == WORKSPACE_TESTS)
                        and sp not in escaped
                    )
                )
                if is_selectable:
                    selectable_items.extend(s_items)
                else:
                    forced_items.update(s_items)
            if selectable_items:
                bound_sel = None
                if run is not None and view.shard.count > 1:
                    with contextlib.suppress(Exception):
                        bound_sel = checkout_time(view.root)
                sel, why = shadow_select_items(
                    view.root,
                    selectable_items,
                    step=record.name,
                    run=run,
                    before=bound_sel,
                    packages=view.packages,
                )
                if not why:
                    selection_obj = sel
                    sel_set = set(sel.selected) | forced_items
                    selected_units = tuple(u for u in all_candidates if u in sel_set)
                    skipped_fps = dict(sel.fingerprints)
    elif is_scheduled:
        sel_sched, why_sched = shadow_select_items(
            view.root,
            all_candidates,
            step=record.name,
            run=run,
            packages=view.packages,
            required_parts=(),
        )
        if not why_sched:
            selection_obj = sel_sched

    assigned_units = selected_units
    durations_map: dict[str, float] = {}
    if view.shard.count > 1:
        bound = checkout_time(view.root)
        leg = run.leg if run is not None else ""
        dur_head = 0.0
        dur_rows: tuple[str, ...] = ()
        dur_why = ""
        unit_noun = "test file" if record.phase == "test" else "unit"
        if not leg:
            print(
                f"  {record.name}: no leg names a durations series here;"
                f" every {unit_noun} weighs the same"
            )
        elif leg_plan is not None and leg_plan.durations_loaded:
            durations_map = dict(leg_plan.durations)
            dur_head = leg_plan.duration_head
            dur_rows = tuple(leg_plan.duration_rows)
            if not dur_rows:
                print(
                    f"  {record.name}: no durations row of {platform_leg(leg)}"
                    f" before {bound.isoformat(timespec='seconds')};"
                    f" every {unit_noun} weighs the same"
                )
        else:
            loaded_d, dur_head, dur_rows, dur_why = read_durations(
                view.root, leg, before=bound
            )
            if dur_why:
                print(
                    f"  {record.name}: the durations of {platform_leg(leg)} could"
                    f" not be read ({dur_why}); the first shard runs every"
                    f" {unit_noun}"
                )
            else:
                durations_map = dict(loaded_d)
                if not dur_rows:
                    print(
                        f"  {record.name}: no durations row of {platform_leg(leg)}"
                        f" before {bound.isoformat(timespec='seconds')};"
                        f" every {unit_noun} weighs the same"
                    )
        if leg and dur_why:
            assigned_units = selected_units if view.shard.first else ()
            recorded_rows: tuple[str, ...] = ()
        else:
            slices = partition(
                selected_units, durations_map, view.shard.count, head=dur_head
            )
            assigned_units = slices[view.shard.index - 1]
            recorded_rows = dur_rows
        selected_set = set(selected_units)
        partitioned_suites = tuple(
            path
            for path, names in candidate_by_suite.items()
            if any(name in selected_set for name in names)
        )
        add_to_shard(
            view.root,
            step=record.name,
            shard=view.shard,
            partitioned=selected_units,
            items=assigned_units,
            suites=partitioned_suites,
            rows=recorded_rows,
            before=bound,
            attempt=run.attempt if run is not None else "",
        )
        print(
            f"  {record.name}: shard {view.shard} runs"
            f" {len(assigned_units) or 'none'} of {len(selected_units)}"
            f" {unit_noun}(s)"
        )
    elif run is not None and leg_plan is not None and leg_plan.durations_loaded:
        durations_map = dict(leg_plan.durations)

    return (
        suites,
        assigned_units,
        {
            "is_sub_unit": True,
            "all_candidates": all_candidates,
            "selected_units": selected_units,
            "assigned_units": assigned_units,
            "skipped_fps": skipped_fps,
            "selection": selection_obj,
            "durations": durations_map,
            "is_scheduled": is_scheduled,
        },
    )


def invoke_step_body(
    view: PhaseContext,
    record: StepRecord,
    body: Callable[..., Any],
    *,
    fixing: bool = False,
) -> Footprint:
    """Execute *body* under a bound `WorkshopSdkHost` (SDK and legacy steps)."""
    from livery.workshop._footprint import Footprint
    from livery.workshop._metrics import leave_leg_file
    from livery.workshop._phases import mark_unit_skipped, record_target_verdicts
    from livery.workshop._steps import PACKAGE, UNIT, scoped_packages

    is_sdk_step = _callable_expects_sdk_step(body)
    if view.package is not None:
        scoped: tuple[Package, ...] = (view.package,)
    elif not is_sdk_step:
        scoped = view.subset if view.subset is not None else view.packages
    elif record.scope != PACKAGE and record.extensions:
        try:
            scoped = scoped_packages(view, record.name)
        except KeyError:
            scoped = view.judged
    else:
        scoped = view.judged

    unit_state: dict[str, Any] = {"is_sub_unit": False}
    precomputed_units: tuple[str, ...] | None = None
    effective_scoped = scoped
    if is_sdk_step and record.scope == UNIT and not fixing and not view.fix:
        unit_suites, precomputed_units, unit_state = _prepare_unit_step_execution(
            view, record, scoped
        )
        if unit_suites:
            effective_scoped = unit_suites
        if unit_state.get("is_sub_unit") and not precomputed_units:
            _finalize_unit_step_results(
                view,
                record,
                (),
                effective_scoped,
                unit_state,
                default_footprint=Footprint(),
                record_target_verdicts=record_target_verdicts,
            )
            if not unit_state.get("skipped_fps"):
                mark_unit_skipped()
            return Footprint()

    allowed_tools = (
        _extension_allowed_tools(
            view.root,
            record.extension,
            record.tools,
            scoped_packages=effective_scoped,
        )
        if record.extension
        else None
    )
    with bind_workshop_host(
        view.root,
        extension=record.extension,
        allowed_tools=allowed_tools,
        offline=view.offline,
        scoped_packages=effective_scoped,
        view=view,
    ) as host:
        if not is_sdk_step:
            body(view)
            return host.recorder.to_footprint()

        target = view.package.path if view.package is not None else "."
        cfg = host.scoped_config(package=view.package, record=record)
        cfg["arguments"] = list(view.arguments)
        cfg["offline"] = view.offline
        cfg["safe_fix"] = view.safe
        cfg["trigger"] = view.trigger
        cfg["shard"] = {"index": view.shard.index, "count": view.shard.count}
        cfg["selection"] = list(view.selection)
        cfg["scoped_packages"] = [
            package_to_info(view.root, p).to_data() for p in effective_scoped
        ]
        cfg["all_packages"] = [
            package_to_info(view.root, p).to_data() for p in view.packages
        ]
        if unit_state.get("durations"):
            cfg["durations"] = dict(unit_state["durations"])

        phase_inputs: dict[str, Any] = {}
        for key in record.reads:
            phase_inputs[key] = _to_cbor_data(view.read(key), view.root)
        cfg["phase_inputs"] = phase_inputs

        files = (
            tuple(f"{view.package.path}/{s}" for s in view.selection)
            if view.package is not None and view.selection
            else view.files
        )
        if precomputed_units is not None:
            units = precomputed_units
        else:
            units = (
                tuple(p.path for p in effective_scoped)
                if record.scope != PACKAGE
                else (target,)
            )
        step_input = StepInput(
            target=target,
            units=units,
            files=files,
            config=cfg,
            fix_mode=fixing or view.fix,
        )

        from livery.workshop._declaration import Reference as DeclRef

        resolved_body = body.resolve() if isinstance(body, DeclRef) else body
        sig = inspect.signature(resolved_body)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        has_varargs = any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
        )
        try:
            raw_res = (
                resolved_body()
                if (not pos_params and not has_varargs)
                else resolved_body(step_input)
            )
        except SdkError as err:
            fail(f"{record.name}: {err}")

        host_fp = host.recorder.to_footprint()
        _apply_step_return(
            view,
            record,
            raw_res,
            mark_unit_skipped=mark_unit_skipped,
            record_target_verdicts=record_target_verdicts,
            leave_leg_file=leave_leg_file,
            suites=effective_scoped,
            unit_state=unit_state,
            default_footprint=host_fp,
        )
        return host_fp


def _apply_provided_values(
    view: PhaseContext,
    record: StepRecord,
    provided_map: Mapping[str, Any],
) -> None:
    declared_kinds = dict(record.provides)
    for key, val in provided_map.items():
        kind = declared_kinds.get(key, "")
        if kind == "path" and isinstance(val, str):
            p_val = Path(val)
            view.provide(key, p_val if p_val.is_absolute() else (view.root / p_val))
        elif kind == "paths" and isinstance(val, (list, tuple)):
            view.provide(
                key,
                tuple(
                    Path(item)
                    if Path(str(item)).is_absolute()
                    else (view.root / str(item))
                    for item in val
                ),
            )
        elif kind == "strs" and isinstance(val, (list, tuple)):
            view.provide(key, [str(item) for item in val])
        else:
            view.provide(key, val)


def _persist_unit_parts(
    root: Path,
    results: Sequence[UnitResult],
    *,
    unit_keys: Mapping[str, str],
    run: Any,
) -> None:
    """Store CBOR `UnitResult.parts`: Strongroom at a desk, the leg spool in CI."""
    from livery.workshop._proved_backend import (
        PartEnvelope,
        StrongroomProvedBackend,
        decode_part_cbor,
    )
    from livery.workshop._scope import leg_scope

    has_parts = any(bool(res.parts) for res in results)
    if not has_parts:
        return

    by_ns: dict[str, dict[str, dict[str, Any]]] = {}
    facts_by_ns: dict[str, dict[str, Any]] = {}
    envelopes_by_ns: dict[str, list[PartEnvelope]] = {}
    blobs_by_ns: dict[str, dict[str, bytes]] = {}
    item_keys_by_ns: dict[str, dict[str, str]] = {}

    head_sha = ""
    if run is not None:
        head_sha = str(getattr(run, "head_sha", "") or "")
        if not head_sha:
            with contextlib.suppress(Exception):
                head_sha = git.head_sha(root)

    for res in results:
        if not res.parts or res.status == "skipped":
            continue
        v_key = unit_keys.get(res.unit, "")
        for ns, raw_part in res.parts.items():
            decoded = decode_part_cbor(raw_part)
            part_facts: dict[str, Any] = {}
            blob_refs: tuple[str, ...] = ()
            if (
                isinstance(decoded, Mapping)
                and "parts" in decoded
                and isinstance(decoded.get("parts"), list)
            ):
                entry_parts = list(decoded["parts"])
                raw_f = decoded.get("facts")
                if isinstance(raw_f, Mapping):
                    part_facts = {str(fk): fv for fk, fv in raw_f.items()}
                    blob_refs = tuple(sorted(part_facts))
                eff_key = str(decoded.get("closure") or v_key or "unkeyed")
                unit_entry: dict[str, Any] = {
                    "unit": res.unit,
                    "closure": eff_key,
                    "key": eff_key,
                    "run": str(getattr(run, "run_id", "") or "")
                    if run is not None
                    else "",
                    "sha": head_sha,
                    "parts": entry_parts,
                }
            else:
                eff_key = v_key or "unkeyed"
                entry_parts = (
                    [dict(p) for p in decoded if isinstance(p, Mapping)]
                    if isinstance(decoded, list)
                    else ([dict(decoded)] if isinstance(decoded, Mapping) else [])
                )
                unit_entry = {
                    "unit": res.unit,
                    "closure": eff_key,
                    "key": eff_key,
                    "run": str(getattr(run, "run_id", "") or "")
                    if run is not None
                    else "",
                    "sha": head_sha,
                    "parts": entry_parts if entry_parts else [],
                    "payload": decoded,
                }

            by_ns.setdefault(ns, {})[res.unit] = unit_entry
            if part_facts:
                ns_f = facts_by_ns.setdefault(ns, {})
                ns_b = blobs_by_ns.setdefault(ns, {})
                for fk, fv in part_facts.items():
                    ns_f.setdefault(fk, fv)
                    ns_b.setdefault(
                        f"facts/{fk}.json",
                        json.dumps(fv, sort_keys=True, separators=(",", ":")).encode(
                            "utf-8"
                        ),
                    )
            if v_key:
                item_keys_by_ns.setdefault(ns, {})[res.unit] = v_key
            envelopes_by_ns.setdefault(ns, []).append(
                PartEnvelope(
                    namespace=ns,
                    unit=res.unit,
                    key=eff_key,
                    payload=unit_entry,
                    blob_refs=tuple(f"facts/{fk}.json" for fk in blob_refs),
                    run=str(getattr(run, "run_id", "") or "")
                    if run is not None
                    else "",
                    sha=head_sha,
                )
            )

    if run is None:
        if (root / ".git").exists():
            sr = StrongroomProvedBackend.for_checkout(root)
            for ns, envs in sorted(envelopes_by_ns.items()):
                sr.put_parts(
                    ns,
                    envs,
                    blobs=blobs_by_ns.get(ns),
                    base="main",
                    leg="local",
                )
        return

    marker = leg_scope(root)
    active_leg = marker.leg or str(getattr(run, "leg", "") or "")
    for ns, entries in sorted(by_ns.items()):
        spool_leg_unit_parts_cbor(
            root,
            ns,
            entries,
            facts=facts_by_ns.get(ns),
            blobs=blobs_by_ns.get(ns),
            item_keys=item_keys_by_ns.get(ns),
            leg=active_leg,
            scope=marker.scope,
            packages=marker.packages,
            run_id=str(getattr(run, "run_id", "") or ""),
            forge=str(getattr(run, "forge", "") or ""),
        )


def _finalize_unit_step_results(
    view: PhaseContext,
    record: StepRecord,
    results: Sequence[UnitResult],
    suites: Sequence[Package],
    unit_state: Mapping[str, Any],
    *,
    default_footprint: Footprint,
    record_target_verdicts: Callable[[Mapping[str, str]], None],
) -> list[str]:
    """Persist what *results* recorded: footprints, escapes, durations and parts."""
    from livery.workshop._ci_context import ci_run
    from livery.workshop._footprint import Footprint
    from livery.workshop._proved import (
        detect_item_escapes,
        proved_unit_keys,
        record_escapes,
        record_item_observations,
        record_ran_items,
        record_selection_measure,
    )
    from livery.workshop._steps import UNIT

    run = ci_run()
    is_sub_unit = bool(unit_state.get("is_sub_unit"))
    skipped_fps: dict[str, str] = dict(unit_state.get("skipped_fps") or {})
    selection_obj = unit_state.get("selection")
    is_scheduled = bool(unit_state.get("is_scheduled"))

    failures: list[str] = []
    ran_fps: dict[str, str] = {}
    to_record: list[tuple[str, str, Footprint]] = []
    durations_sec: dict[str, float] = {}
    red_units: list[str] = []

    for res in results:
        if res.duration_ms > 0:
            durations_sec[res.unit] = round(res.duration_ms / 1000.0, 3)
        fp_obj = _footprint_from_reads_meta(res.reads)
        if (
            fp_obj is None
            and is_sub_unit
            and len(results) == 1
            and default_footprint != Footprint()
        ):
            fp_obj = default_footprint
        disable_rec = bool(res.reads.get("disable_recording"))
        repeat_verdicts = res.reads.get("repeat_verdicts")
        if res.status == "failed":
            red_units.append(res.unit)
            failures.append(res.message or f"{record.name} failed on {res.unit}")
        if is_sub_unit:
            if res.status == "skipped" or fp_obj is None:
                ran_fps[res.unit] = ""
            else:
                fp_hex = (
                    ""
                    if fp_obj.unrecorded and not fp_obj.fallback_fingerprint
                    else fp_obj.fingerprint()
                )
                ran_fps[res.unit] = fp_hex
                if not disable_rec and not bool(res.reads.get("already_recorded")):
                    if isinstance(repeat_verdicts, (list, tuple)) and repeat_verdicts:
                        for r_verd in repeat_verdicts:
                            to_record.append((res.unit, str(r_verd), fp_obj))
                    else:
                        v_str = "red" if res.status == "failed" else "green"
                        to_record.append((res.unit, v_str, fp_obj))

    if is_sub_unit and is_scheduled and selection_obj is not None and red_units:
        escapes = detect_item_escapes(
            view.root,
            step=record.name,
            selection=selection_obj,
            red_items=red_units,
            packages=suites,
        )
        if escapes:
            esc_by_item = {esc.item: esc for esc in escapes}
            record_escapes(view.root, escapes, local=run is None)
            for esc in escapes:
                changed = ", ".join(esc.changed_files) or "(unknown)"
                print(
                    f"  ESCAPE: {esc.unit} proved green but failed on scheduled"
                    f" audit (changed: {changed}); putting {esc.package} back to"
                    " whole runs"
                )

            def described(res: UnitResult) -> str:
                escape = esc_by_item.get(res.unit)
                if escape is None:
                    return res.message or f"{record.name} failed on {res.unit}"
                changed = ", ".join(escape.changed_files) or "unknown"
                return f"{res.unit} (ESCAPE: changed {changed})"

            failures = [described(res) for res in results if res.status == "failed"]

    if to_record:
        why = record_item_observations(
            view.root, record.name, to_record, local=run is None
        )
        if why and "not a git repository" not in why:
            print(f"  proved (items): {why}")

    if is_sub_unit and record.phase == "test" and (ran_fps or skipped_fps):
        record_ran_items(
            view.root,
            ran=ran_fps,
            skipped=skipped_fps,
            narrowed=bool(skipped_fps),
        )

    if (
        is_sub_unit
        and run is not None
        and selection_obj is not None
        and not is_scheduled
    ):
        record_selection_measure(
            view.root,
            run=run,
            selection=selection_obj,
            durations=durations_sec,
            step=record.name,
            trigger=view.trigger,
        )

    if durations_sec and run is None and (view.root / ".git").exists():
        from livery.workshop._proved_backend import StrongroomProvedBackend

        with contextlib.suppress(Exception):
            StrongroomProvedBackend.for_checkout(view.root).write_durations(
                "local", durations_sec
            )

    # Resolve validity keys for any `UnitResult.parts`.
    if any(bool(r.parts) for r in results):
        part_unit_keys = dict(ran_fps)
        pkg_units_needed = [
            r.unit for r in results if r.parts and not part_unit_keys.get(r.unit)
        ]
        if pkg_units_needed:
            computed = proved_unit_keys(
                view.root, view.packages, pkg_units_needed, phase=record.phase
            )
            for u_p, k_p in computed.items():
                if k_p:
                    part_unit_keys[u_p] = k_p
        _persist_unit_parts(view.root, results, unit_keys=part_unit_keys, run=run)

    # Attribute verdicts to owning packages when units are sub-package items/harnesses,
    # or directly when units are package paths.
    if record.scope == UNIT and is_sub_unit:
        per_pkg: dict[str, set[str]] = {}
        res_by_unit = {r.unit: r.status for r in results}
        all_cands: Sequence[str] = unit_state.get("all_candidates") or tuple(
            r.unit for r in results
        )
        for cand in all_cands:
            owner = _owner_suite_for_unit(cand, suites)
            if owner is None:
                continue
            status = res_by_unit.get(cand)
            if status is None:
                v_pkg = "green" if cand in skipped_fps else "skipped"
            elif status == "failed":
                v_pkg = "red"
            elif status == "skipped":
                v_pkg = "skipped"
            else:
                v_pkg = "green"
            per_pkg.setdefault(owner.path, set()).add(v_pkg)
        pkg_verdicts: dict[str, str] = {}
        for pkg_path, seen in per_pkg.items():
            if "red" in seen:
                pkg_verdicts[pkg_path] = "red"
            elif "green" in seen:
                pkg_verdicts[pkg_path] = "green"
            else:
                pkg_verdicts[pkg_path] = "skipped"
        if pkg_verdicts:
            record_target_verdicts(pkg_verdicts)
    elif results and (
        len(results) > 1 or (results[0].unit != "." and view.package is None)
    ):
        direct_verdicts = {
            r.unit: (
                "skipped"
                if r.status == "skipped"
                else ("red" if r.status == "failed" else "green")
            )
            for r in results
        }
        record_target_verdicts(direct_verdicts)

    return failures


def _apply_step_return(
    view: PhaseContext,
    record: StepRecord,
    raw_res: Any,
    *,
    mark_unit_skipped: Callable[[], None],
    record_target_verdicts: Callable[[Mapping[str, str]], None],
    leave_leg_file: Callable[[Path, str, Mapping[str, Any]], Any],
    suites: Sequence[Package] = (),
    unit_state: Mapping[str, Any] | None = None,
    default_footprint: Footprint | None = None,
) -> None:
    from livery.workshop._footprint import Footprint

    if raw_res is None:
        return
    if isinstance(raw_res, Mapping):
        if "provides" in raw_res and isinstance(raw_res["provides"], Mapping):
            _apply_provided_values(view, record, raw_res["provides"])
        if "exit_code" in raw_res and isinstance(raw_res["exit_code"], int):
            view.exit(raw_res["exit_code"])
        if "leg_files" in raw_res and isinstance(raw_res["leg_files"], Mapping):
            for fname, payload in raw_res["leg_files"].items():
                if isinstance(payload, Mapping):
                    leave_leg_file(view.root, str(fname), payload)
        if raw_res.get("status") == "skipped":
            mark_unit_skipped()
        elif raw_res.get("status") == "failed":
            fail(str(raw_res.get("message") or f"{record.name} failed"))
        return

    results: list[UnitResult]
    if isinstance(raw_res, UnitResult):
        results = [raw_res]
    elif isinstance(raw_res, (list, tuple)) and all(
        isinstance(r, UnitResult) for r in raw_res
    ):
        results = list(raw_res)
    else:
        return

    if not results:
        if unit_state and unit_state.get("is_sub_unit"):
            _finalize_unit_step_results(
                view,
                record,
                (),
                suites,
                unit_state,
                default_footprint=default_footprint or Footprint(),
                record_target_verdicts=record_target_verdicts,
            )
        if not (unit_state and unit_state.get("skipped_fps")):
            mark_unit_skipped()
        return

    all_skipped = True
    for res in results:
        reads_meta = res.reads
        if isinstance(reads_meta.get("provides"), Mapping):
            _apply_provided_values(view, record, reads_meta["provides"])
        if isinstance(reads_meta.get("exit_code"), int) and not isinstance(
            reads_meta.get("exit_code"), bool
        ):
            view.exit(int(reads_meta["exit_code"]))
        if isinstance(reads_meta.get("leg_files"), Mapping):
            for fname, payload in reads_meta["leg_files"].items():
                if isinstance(payload, Mapping):
                    leave_leg_file(view.root, str(fname), payload)
        if res.status != "skipped":
            all_skipped = False

    failures = _finalize_unit_step_results(
        view,
        record,
        results,
        suites or view.judged,
        unit_state or {},
        default_footprint=default_footprint or Footprint(),
        record_target_verdicts=record_target_verdicts,
    )
    custom_fail = next(
        (
            str(res.reads["fail_message"])
            for res in results
            if isinstance(res.reads.get("fail_message"), str)
            and res.reads["fail_message"]
        ),
        "",
    )
    if custom_fail:
        fail(custom_fail)
    if failures:
        fail("\n".join(failures))
    if all_skipped and not (unit_state and unit_state.get("skipped_fps")):
        mark_unit_skipped()


def _drop_spooled_parts(root: Path, namespace: str) -> None:
    """Take *namespace* out of the leg's ``proved-parts.cbor``.

    An extension that leaves its own file for the namespace has read the
    spooled parts into it, and the gate job reads that file, so a second copy
    would only be uploaded, downloaded and folded for nobody.
    """
    from livery import cbor
    from livery.workshop._fold import PROVED_PARTS_SPOOL_FILE
    from livery.workshop._metrics import LEG_SPOOL

    path = root / LEG_SPOOL / PROVED_PARTS_SPOOL_FILE
    try:
        held = cbor.decode(path.read_bytes())
    except (OSError, ValueError):
        return
    namespaces = held.get("namespaces") if isinstance(held, dict) else None
    if not isinstance(held, dict) or not isinstance(namespaces, dict):
        return
    if namespaces.pop(namespace, None) is None:
        return
    if namespaces:
        path.write_bytes(cbor.encode(held))
    else:
        path.unlink()


def _handle_workshop_parts_query(
    root: Path, query: str, spec: Mapping[str, Any]
) -> Any:
    """Host-supplied compact CBOR `proved-parts` & folded leg parts operations."""
    from livery.workshop._ci_context import state_store
    from livery.workshop._contract import CONTRACT
    from livery.workshop._fold import PROVED_PARTS_SPOOL_FILE
    from livery.workshop._metrics import (
        LEG_SPOOL,
        RUN_LEGS,
        leave_leg_cbor,
        read_leg_cbor,
        run_leg_dirs,
    )
    from livery.workshop._packages import discover_packages
    from livery.workshop._proved import (
        PROVED_PARTS,
        proved_parts_prefixes,
        proved_parts_series,
        proved_unit_keys,
        read_ran_items,
    )
    from livery.workshop._shard import (
        platform_leg,
        read_shard,
        read_shard_plan,
    )

    op = query.removeprefix("workshop.parts:")
    if op.startswith("prefixes:"):
        rest = op.removeprefix("prefixes:")
        ns, _, raw_bases = rest.partition(":")
        bases = [b for b in raw_bases.split(",") if b]
        return list(proved_parts_prefixes(ns, bases))
    if op.startswith("ref:"):
        rest = op.removeprefix("ref:")
        ns, _, tail = rest.partition(":")
        base, _, leg = tail.partition(":")
        return proved_parts_series(ns, base or "main", leg).ref
    if op == "unit-keys":
        pkgs = discover_packages(root) if (root / CONTRACT).is_file() else ()
        targets = [str(t) for t in spec.get("targets", ())]
        phase = str(spec.get("phase") or "test")
        return proved_unit_keys(root, pkgs, targets, phase=phase)
    if op == "ran-items":
        ran_state = read_ran_items(root)
        return {
            "ran": dict(ran_state.ran),
            "skipped": dict(ran_state.skipped),
            "narrowed": ran_state.narrowed,
        }
    if op == "shard-info":
        rec, why = read_shard(root)
        if why:
            return {"error": why}
        if rec is None:
            return {"record": None}
        return {
            "record": {
                "shard": {
                    "index": rec.shard.index,
                    "count": rec.shard.count,
                    "first": rec.shard.first,
                },
                "suites": list(rec.suites),
                "items": list(rec.items),
            }
        }
    if op.startswith("plan-shards:"):
        run_id = op.removeprefix("plan-shards:")
        planned, why = read_shard_plan(root, run_id)
        return {"shards": dict(planned) if planned else {}, "error": why}
    if op.startswith("discover-units"):
        phase = op.partition(":")[2] or "test"
        leg = str(spec.get("leg") or "")
        pkgs = discover_packages(root) if (root / CONTRACT).is_file() else ()
        from livery.workshop._packages import workspace_suite

        ws_s = workspace_suite(root)
        suites = (*pkgs, ws_s) if ws_s is not None else pkgs
        raw_map = discover_step_units_map(root, suites, phase=phase, leg=leg)
        return {
            step: {sp: list(items) for sp, items in by_s.items()}
            for step, by_s in raw_map.items()
        }
    if op.startswith("spooled-leg:"):
        ns = op.removeprefix("spooled-leg:")
        doc, _why = read_leg_cbor(root / LEG_SPOOL, PROVED_PARTS_SPOOL_FILE)
        ns_map = doc.get("namespaces") if doc is not None else None
        return ns_map.get(ns) if isinstance(ns_map, Mapping) else None
    if op == "leave-leg-cbor-doc":
        leave_leg_cbor(root, str(spec["file"]), spec["document"])
        _drop_spooled_parts(root, str(spec["file"]).removesuffix(".cbor"))
        return True
    if op.startswith("run-legs:"):
        ns = op.removeprefix("run-legs:")
        cbor_fname = f"{ns}.cbor"
        from livery.workshop._shard import platform_leg
        from livery.workshop._variants import BASE_LEG

        out_legs: list[dict[str, Any]] = []
        for slug, leg_dir in run_leg_dirs(root):
            if platform_leg(slug) == BASE_LEG:
                continue
            # 1. Dedicated compact CBOR file (<ns>.cbor).
            if (leg_dir / cbor_fname).is_file():
                found_cbor, why = read_leg_cbor(leg_dir, cbor_fname)
                out_legs.append(
                    {"slug": slug, "data": found_cbor, "why": why, "format": "cbor"}
                )
                continue
            # 2. Engine-folded multi-namespace proved-parts.cbor.
            if (leg_dir / PROVED_PARTS_SPOOL_FILE).is_file():
                found_pp, why = read_leg_cbor(leg_dir, PROVED_PARTS_SPOOL_FILE)
                if why:
                    out_legs.append({"slug": slug, "data": None, "why": why})
                    continue
                if found_pp is not None:
                    ns_map = found_pp.get("namespaces")
                    if isinstance(ns_map, Mapping) and isinstance(
                        ns_map.get(ns), Mapping
                    ):
                        ns_doc = dict(ns_map[ns])
                        merged_doc = {
                            "leg": found_pp.get("leg", ""),
                            "scope": found_pp.get("scope", ""),
                            "packages": found_pp.get("packages", []),
                            "run": found_pp.get("run", ""),
                            "forge": found_pp.get("forge", ""),
                            **ns_doc,
                        }
                        out_legs.append(
                            {
                                "slug": slug,
                                "data": merged_doc,
                                "why": "",
                                "format": "cbor",
                            }
                        )
                        continue
            out_legs.append(
                {
                    "slug": slug,
                    "data": None,
                    "why": f"{RUN_LEGS}/{slug} carries no {cbor_fname}",
                }
            )
        return out_legs
    if op == "read-tree":
        ns = str(spec["namespace"])
        base = str(spec["base"])
        leg = platform_leg(str(spec["leg"]))
        mode = str(spec.get("mode") or "all")
        names_filter = {str(x) for x in (spec.get("names") or ())}
        series = PROVED_PARTS.series(
            git.slug(ns),
            "main" if base == "main" else git.slug(base),
            git.slug(leg),
        )
        store = state_store(root)
        cbor_or_json = (".cbor", ".json")
        selectors: dict[str, Callable[[str], bool]] = {
            "names": lambda name: name in names_filter,
            "rollups": lambda name: (
                name.startswith("rollups/") and name.endswith(cbor_or_json)
            ),
            "current": lambda name: (
                "/" not in name and name.count(".") == 1 and name.endswith(cbor_or_json)
            ),
        }
        found = git.read_bytes(store, series.ref, only=selectors.get(mode))
        if found.failed:
            return {"failed": True, "reason": found.reason}
        if found.files is None:
            return {"failed": False, "files": {}, "when": "", "unread": []}
        import base64

        loaded_set = set(found.files)
        unread = sorted(f for f in (found.names or ()) if f not in loaded_set)
        encoded_files = {
            fname: base64.b64encode(raw_b).decode("ascii")
            for fname, raw_b in found.files.items()
        }
        ref_when = ""
        if found.sha:
            with contextlib.suppress(Exception):
                ref_when = git.run(
                    store.root, "log", "-1", "--format=%cI", found.sha
                ).strip()
        return {
            "failed": False,
            "files": encoded_files,
            "when": ref_when,
            "unread": unread,
        }
    if op == "write-tree":
        import base64

        ns = str(spec["namespace"])
        base = str(spec["base"])
        leg = platform_leg(str(spec["leg"]))
        series = PROVED_PARTS.series(
            git.slug(ns),
            "main" if base == "main" else git.slug(base),
            git.slug(leg),
        )
        store = state_store(root)
        raw_files: dict[str, str | bytes] = {
            str(fname): base64.b64decode(str(b64).encode("ascii"))
            for fname, b64 in (spec.get("files") or {}).items()
        }
        removed = [str(r) for r in (spec.get("remove") or ())]
        msg = str(spec.get("message") or f"proved-parts({ns})")
        return git.put(store, series.ref, raw_files, remove=removed, message=msg)
    if op == "leave-lookups":
        from livery.workshop._ci_context import run_context
        from livery.workshop._lookups import leave

        run = run_context()
        if run is not None:
            leave(
                root,
                run,
                str(spec["store"]),
                platform_leg(str(spec["leg"])),
                writes=spec.get("writes") or {},
                reads=spec.get("reads") or {},
            )
        return True
    if op == "leave-ratchet":
        from livery.workshop._proved import leave_ratchet_series

        leave_ratchet_series(
            root,
            str(spec["series"]),
            {str(k): dict(v) for k, v in (spec.get("candidates") or {}).items()},
        )
        return True
    if op == "leg-suites":
        from livery.workshop._packages import workspace_suite
        from livery.workshop._runners import filter_packages_for_leg, suite_runs_on_leg
        from livery.workshop._steps import tested

        leg_val = str(spec.get("leg") or "")
        include_routes = bool(spec.get("include_test_routes", True))
        wanted_paths = {str(p) for p in (spec.get("suites") or ())}
        pkgs = discover_packages(root) if (root / CONTRACT).is_file() else ()
        suites_in = tuple(p for p in pkgs if p.path in wanted_paths)
        ws_u = workspace_suite(root)
        own_tested = tested((ws_u,)) if ws_u is not None else ()
        if not leg_val:
            return {
                "kept": [p.path for p in suites_in],
                "own_tests": [u.path for u in own_tested],
                "suite_runs_on_leg": True,
            }
        kept_pkgs = filter_packages_for_leg(
            root, suites_in, leg=leg_val, include_test_routes=include_routes
        )
        ws_runs = suite_runs_on_leg(root, leg=leg_val)
        return {
            "kept": [p.path for p in kept_pkgs],
            "own_tests": [u.path for u in own_tested] if ws_runs else [],
            "suite_runs_on_leg": ws_runs,
        }
    if op == "runner-info":
        from livery.workshop._contract import read_contract
        from livery.workshop._runners import (
            package_all_runners,
            targeted_optional_runners,
        )

        pkgs = discover_packages(root) if (root / CONTRACT).is_file() else ()
        ci_cfg = (
            (read_contract(root).get("ci") or {}) if (root / CONTRACT).is_file() else {}
        )
        ci_tbl = ci_cfg if isinstance(ci_cfg, Mapping) else {}
        return {
            "targeted_optional": list(targeted_optional_runners(root, pkgs)),
            "package_runners": {
                p.path: list(package_all_runners(p, ci_tbl)) for p in pkgs
            },
        }
    raise SdkError(f"unknown workshop.parts operation {op!r}", code="invalid_payload")


def _handle_workshop_unit_ops_query(
    root: Path, query: str, spec: Mapping[str, Any]
) -> Any:
    """Host-supplied unit execution, selection, footprint, and escape operations."""
    from livery.workshop._ci_context import ci_run, state_store
    from livery.workshop._contract import CONTRACT
    from livery.workshop._env_tasks import test_item_env
    from livery.workshop._footprint import Footprint
    from livery.workshop._packages import discover_packages, workspace_suite
    from livery.workshop._phases import active_step_env
    from livery.workshop._plan import read_run_plan
    from livery.workshop._proved import (
        ItemSelection,
        active_escaped_packages,
        detect_item_escapes,
        head_tree_id,
        item_selection_disabled,
        native_tool_versions_for,
        record_escapes,
        record_item_observations,
        record_ran_items,
        record_selection_measure,
        shadow_select_items,
        unrecorded_fallback_fingerprint,
        unrecorded_fallback_mode,
    )
    from livery.workshop._shard import checkout_time, platform_leg, read_durations

    def _all_suites() -> tuple[Package, ...]:
        pkgs: tuple[Package, ...] = ()
        if (root / "packages").is_dir() or (root / CONTRACT).is_file():
            with contextlib.suppress(ValueError, OSError):
                pkgs = discover_packages(root)
        ws_s = None
        with contextlib.suppress(ValueError, OSError):
            ws_s = workspace_suite(root)
        return (*pkgs, ws_s) if ws_s is not None else pkgs

    def _opt_store(spec: Mapping[str, Any]) -> git.StateStore | None:
        raw_sr = spec.get("store_root")
        return state_store(Path(str(raw_sr))) if raw_sr else None

    op = query.removeprefix("workshop.unit-ops:")
    if op == "step-env":
        cur = active_step_env()
        return dict(cur) if cur is not None else None
    if op == "item-env":
        pkg_dir = Path(str(spec["pkg_dir"])) if spec.get("pkg_dir") else None
        return test_item_env(
            root,
            {str(k): str(v) for k, v in (spec.get("base_env") or {}).items()},
            declared_env=tuple(str(x) for x in (spec.get("declared_env") or ())),
            pkg_dir=pkg_dir,
        )
    if op == "tool-versions":
        tools = [str(x) for x in (spec.get("tools") or ())]
        return dict(native_tool_versions_for(root, tools))
    if op == "fallback-mode":
        return unrecorded_fallback_mode(root)
    if op == "fallback-fp":
        suites = _all_suites()
        return unrecorded_fallback_fingerprint(
            root,
            str(spec["item"]),
            mode=str(spec.get("mode") or "closure"),
            packages=suites,
        )
    if op == "selection-disabled":
        return item_selection_disabled(
            {str(k): str(v) for k, v in (spec.get("env") or {}).items()}
        )
    if op == "durations":
        run = ci_run()
        if run is None or not run.leg:
            return {"durations": {}, "head": 0.0, "rows": [], "why": ""}
        run_plan, _ = read_run_plan(root, run.run_id, expected_tree=head_tree_id(root))
        lp = run_plan.legs.get(platform_leg(run.leg)) if run_plan is not None else None
        if lp is not None and lp.durations_loaded:
            return {
                "durations": dict(lp.durations),
                "head": lp.duration_head,
                "rows": list(lp.duration_rows),
                "why": "",
            }
        loaded, head, rows, why = read_durations(
            root, run.leg, before=checkout_time(root)
        )
        return {
            "durations": dict(loaded),
            "head": head,
            "rows": list(rows),
            "why": why,
        }
    if op == "select-items":
        ordered = tuple(str(x) for x in (spec.get("items") or ()))
        step_name = str(spec.get("step") or "")
        is_audit = bool(spec.get("audit", False))
        fb_mode = str(spec.get("fallback_mode") or unrecorded_fallback_mode(root))
        store = _opt_store(spec)
        suites = _all_suites()
        active_run = ci_run()
        if not is_audit and active_run is not None and active_run.leg:
            run_plan, _ = read_run_plan(
                root, active_run.run_id, expected_tree=head_tree_id(root)
            )
            if run_plan is not None:
                lp = run_plan.legs.get(platform_leg(active_run.leg))
                if lp is not None and step_name in lp.selected_items:
                    sel_set = set(lp.selected_items[step_name])
                    sel_items = [it for it in ordered if it in sel_set]
                    skip_items = [it for it in ordered if it not in sel_set]
                    fps = dict(lp.skipped_fingerprints.get(step_name, {}))
                    reasons = {
                        it: ("proved" if it in skip_items else "planned")
                        for it in ordered
                    }
                    return {
                        "selected": sel_items,
                        "skipped": skip_items,
                        "reasons": reasons,
                        "fingerprints": fps,
                        "escaped_packages": sorted(run_plan.escaped_packages),
                        "used_plan": True,
                        "why": "",
                    }
        bound = None
        if active_run is not None and active_run.shard.count > 1:
            with contextlib.suppress(git.GitError):
                bound = checkout_time(root)
        sel, shadow_why = shadow_select_items(
            root,
            ordered,
            step=step_name,
            run=active_run,
            store=store,
            before=bound,
            unrecorded_fallback=fb_mode,
            packages=suites,
        )
        if shadow_why:
            return {"why": shadow_why}
        esc_pkgs, _ = active_escaped_packages(root, store=store)
        return {
            "selected": list(sel.selected),
            "skipped": list(sel.skipped),
            "reasons": dict(sel.reasons),
            "fingerprints": dict(sel.fingerprints),
            "escaped_packages": sorted(esc_pkgs),
            "used_plan": False,
            "why": "",
        }
    if op == "record-observations":
        store = _opt_store(spec)
        step_name = str(spec["step"])
        is_local = bool(spec.get("local", False))
        entries = [
            (
                str(entry["unit"]),
                str(entry["verdict"]),
                Footprint.from_dict(entry["footprint"]),
            )
            for entry in (spec.get("items") or ())
        ]
        return record_item_observations(
            root, step_name, entries, local=is_local, store=store
        )
    if op == "record-ran-items":
        record_ran_items(
            root,
            ran={str(k): str(v) for k, v in (spec.get("ran") or {}).items()}
            if "ran" in spec
            else None,
            skipped={str(k): str(v) for k, v in (spec.get("skipped") or {}).items()}
            if "skipped" in spec
            else None,
            narrowed=bool(spec.get("narrowed")),
        )
        return True
    if op == "detect-record-escapes":
        store = _opt_store(spec)
        raw_sel = spec["selection"]
        sel_obj = ItemSelection(
            selected=tuple(str(x) for x in (raw_sel.get("selected") or ())),
            skipped=tuple(str(x) for x in (raw_sel.get("skipped") or ())),
            reasons={str(k): str(v) for k, v in (raw_sel.get("reasons") or {}).items()},
            fingerprints={
                str(k): str(v) for k, v in (raw_sel.get("fingerprints") or {}).items()
            },
        )
        escapes = detect_item_escapes(
            root,
            step=str(spec["step"]),
            selection=sel_obj,
            red_items=[str(x) for x in (spec.get("red_items") or ())],
            packages=_all_suites(),
            store=store,
        )
        esc_why = ""
        if escapes:
            esc_why = record_escapes(
                root, escapes, local=bool(spec.get("local", False)), store=store
            )
        return {
            "escapes": [
                {
                    "unit": esc.unit,
                    "item": esc.item,
                    "package": esc.package,
                    "changed_files": list(esc.changed_files),
                }
                for esc in escapes
            ],
            "why": esc_why,
        }
    if op == "record-measure":
        active_run = ci_run()
        if active_run is None:
            return ""
        store = _opt_store(spec)
        raw_sel = spec["selection"]
        sel_obj = ItemSelection(
            selected=tuple(str(x) for x in (raw_sel.get("selected") or ())),
            skipped=tuple(str(x) for x in (raw_sel.get("skipped") or ())),
            reasons={str(k): str(v) for k, v in (raw_sel.get("reasons") or {}).items()},
            fingerprints={
                str(k): str(v) for k, v in (raw_sel.get("fingerprints") or {}).items()
            },
        )
        return record_selection_measure(
            root,
            run=active_run,
            selection=sel_obj,
            durations={
                str(k): float(v) for k, v in (spec.get("durations") or {}).items()
            },
            step=str(spec["step"]),
            store=store,
        )
    raise SdkError(
        f"unknown workshop.unit-ops operation {op!r}", code="invalid_payload"
    )


# ---------------------------------------------------------------------------
# Declarative package.detect, ci.fold, graph.part-rules, piece-digesters
# ---------------------------------------------------------------------------


def _norm_req_head(req: str) -> str:
    head = re.split(r"[<>=!~;\[@\s]", req.strip(), maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", head).lower() if head else ""


def _extract_dotted(data: Mapping[str, Any], dotted: str) -> tuple[bool, Any]:
    cur: Any = data
    rem = dotted
    while rem:
        if not isinstance(cur, Mapping):
            return False, None
        if rem in cur:
            return True, cur[rem]
        parts = rem.split(".")
        matched_head = ""
        matched_tail = ""
        for end in range(len(parts) - 1, 0, -1):
            cand = ".".join(parts[:end])
            if cand in cur:
                matched_head = cand
                matched_tail = ".".join(parts[end:])
                break
        if not matched_head:
            return False, None
        cur = cur[matched_head]
        rem = matched_tail
    return True, cur


def _eval_detect_rule(
    root: Path,
    directory: Path,
    rule: Mapping[str, Any],
    read_pkg_bytes: Callable[[Path, Path, str], bytes | None],
) -> bool:
    all_files = rule.get("all-files")
    if isinstance(all_files, (list, tuple)) and any(
        read_pkg_bytes(root, directory, str(f)) is None for f in all_files
    ):
        return False

    none_files = rule.get("none-files")
    if isinstance(none_files, (list, tuple)) and any(
        read_pkg_bytes(root, directory, str(f)) is not None for f in none_files
    ):
        return False

    any_files = rule.get("any-files")
    if isinstance(any_files, (list, tuple)) and not any(
        read_pkg_bytes(root, directory, str(f)) is not None for f in any_files
    ):
        return False

    json_has_key = rule.get("json-has-key")
    if isinstance(json_has_key, (list, tuple)) and len(json_has_key) == 2:
        raw = read_pkg_bytes(root, directory, str(json_has_key[0]))
        if raw is None:
            return False
        try:
            parsed_json = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            return False
        if not isinstance(parsed_json, Mapping):
            return False
        found, _ = _extract_dotted(parsed_json, str(json_has_key[1]))
        if not found:
            return False

    toml_equals = rule.get("toml-equals")
    if isinstance(toml_equals, (list, tuple)) and len(toml_equals) == 3:
        raw = read_pkg_bytes(root, directory, str(toml_equals[0]))
        if raw is None:
            return False
        try:
            parsed_toml = parse_toml_text(raw.decode("utf-8", errors="replace"))
        except TOMLDecodeError:
            return False
        found, val = _extract_dotted(parsed_toml, str(toml_equals[1]))
        if not found or val != toml_equals[2]:
            return False

    build_reqs = rule.get("build-requires")
    lacks_reqs = rule.get("lacks-build-requires")
    backend_prefixes = rule.get("build-backend-prefixes")
    if build_reqs is not None or lacks_reqs is not None or backend_prefixes is not None:
        manifest_name = str(rule.get("build-manifest") or "").strip()
        if not manifest_name:
            return False
        raw = read_pkg_bytes(root, directory, manifest_name)
        if raw is None:
            return False
        try:
            py_data = parse_toml_text(raw.decode("utf-8", errors="replace"))
        except TOMLDecodeError:
            return False
        build_sys = py_data.get("build-system")
        if not isinstance(build_sys, Mapping):
            return False
        raw_reqs = build_sys.get("requires")
        req_names = {
            _norm_req_head(item)
            for item in (raw_reqs if isinstance(raw_reqs, list) else ())
            if isinstance(item, str) and _norm_req_head(item)
        }
        if isinstance(lacks_reqs, (list, tuple)) and any(
            _norm_req_head(str(r)) in req_names for r in lacks_reqs
        ):
            return False
        matched_req = False
        if isinstance(build_reqs, (list, tuple)):
            matched_req = any(_norm_req_head(str(r)) in req_names for r in build_reqs)
        matched_backend = False
        backend = build_sys.get("build-backend")
        if isinstance(backend_prefixes, (list, tuple)) and isinstance(backend, str):
            matched_backend = any(
                backend == str(pref)
                or backend.startswith(f"{pref}.")
                or backend.startswith(str(pref))
                for pref in backend_prefixes
            )
        if build_reqs is not None and backend_prefixes is not None:
            if not (matched_req or matched_backend):
                return False
        elif (build_reqs is not None and not matched_req) or (
            backend_prefixes is not None and not matched_backend
        ):
            return False

    any_of = rule.get("any-of")
    if isinstance(any_of, (list, tuple)) and not any(
        isinstance(sub, Mapping)
        and _eval_detect_rule(root, directory, sub, read_pkg_bytes)
        for sub in any_of
    ):
        return False

    all_of = rule.get("all-of")
    return not isinstance(all_of, (list, tuple)) or all(
        isinstance(sub, Mapping)
        and _eval_detect_rule(root, directory, sub, read_pkg_bytes)
        for sub in all_of
    )


def compile_package_detector(
    root: Path, rule: Mapping[str, Any]
) -> Callable[[Path], bool]:
    """Compile a declarative ``package.detect`` TOML rule into a directory predicate."""
    from livery.workshop._packages import package_file_bytes

    frozen_rule = dict(rule)
    return lambda directory: _eval_detect_rule(
        root, directory, frozen_rule, package_file_bytes
    )


def _fold_timings_builtin(shards: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    merged: dict[str, float] = {}
    for entry in shards:
        raw_tests = entry.get("tests")
        if isinstance(raw_tests, Mapping):
            for key, seconds in raw_tests.items():
                if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
                    merged[str(key)] = round(
                        merged.get(str(key), 0.0) + float(seconds), 6
                    )
    return {
        "total_seconds": round(sum(merged.values()), 6),
        "tests": dict(sorted(merged.items())),
    }


def _fold_dict_union_builtin(shards: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for entry in shards:
        for key, val in entry.items():
            if key in merged and merged[key] != val:
                raise ValueError(f"conflicting values for key {key!r}")
            merged[key] = val
    return dict(sorted(merged.items()))


def _fold_sum_counts_builtin(shards: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    totals: dict[str, float | int] = {}
    for entry in shards:
        for key, val in entry.items():
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"non-numeric value for key {key!r}")
            cur = totals.get(key, 0)
            totals[key] = cur + val
    return dict(sorted(totals.items()))


def _fold_concat_lists_builtin(shards: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, list[Any]] = {}
    for entry in shards:
        for key, val in entry.items():
            if not isinstance(val, list):
                raise ValueError(f"expected list for key {key!r}")
            out.setdefault(key, []).extend(val)
    return dict(sorted(out.items()))


BUILTIN_FOLD_STRATEGIES: Mapping[
    str, Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Any]]
] = {
    "timings": _fold_timings_builtin,
    "dict-union": _fold_dict_union_builtin,
    "sum-counts": _fold_sum_counts_builtin,
    "concat-lists": _fold_concat_lists_builtin,
}


def strip_c_comments(content: bytes) -> bytes:
    """Strip C/C++ ``//`` and ``/* */`` comments while preserving literals."""
    out = bytearray()
    n = len(content)
    i = 0
    while i < n:
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else -1
        if ch in (0x22, 0x27):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                cur = content[i]
                out.append(cur)
                i += 1
                if cur == 0x5C and i < n:
                    out.append(content[i])
                    i += 1
                elif cur == quote:
                    break
            continue
        if ch == 0x2F and nxt == 0x2F:
            i += 2
            while i < n and content[i] != 0x0A:
                i += 1
            continue
        if ch == 0x2F and nxt == 0x2A:
            i += 2
            while i < n:
                if content[i] == 0x2A and i + 1 < n and content[i + 1] == 0x2F:
                    i += 2
                    break
                if content[i] == 0x0A:
                    out.append(0x0A)
                i += 1
            continue
        out.append(ch)
        i += 1
    lines = bytes(out).split(b"\n")
    return b"\n".join(line.rstrip(b" \t\r") for line in lines)


def _digest_c_source(root: Path, path: str, piece: str, content: bytes) -> str:
    del root, path
    if piece == "interface":
        return _IMPL_INTERFACE_DIGEST
    return hashlib.sha256(content).hexdigest()


def _digest_c_header(root: Path, path: str, piece: str, content: bytes) -> str:
    del root, path
    if piece == "interface":
        return hashlib.sha256(strip_c_comments(content)).hexdigest()
    return hashlib.sha256(content).hexdigest()


def _canonical_json_sha(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()


def _digest_npm_package_json(root: Path, path: str, piece: str, content: bytes) -> str:
    from livery.workshop._footprint import json_section_digest

    del root, path
    if piece != "dependency-names":
        return json_section_digest(content, piece)
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()
    sections: dict[str, list[str]] = {}
    for key in (
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
    ):
        tbl = data.get(key)
        if isinstance(tbl, Mapping):
            sections[key] = sorted(str(name) for name in tbl)
    return _canonical_json_sha(sections)


def _digest_npm_package_lock(root: Path, path: str, piece: str, content: bytes) -> str:
    from livery.workshop._footprint import clean_relpath

    del root, path
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()

    packages = data.get("packages")
    if isinstance(packages, Mapping):
        norm_piece = clean_relpath(piece)
        seeds: list[str] = []
        if norm_piece in packages:
            seeds.append(norm_piece)
        elif f"node_modules/{norm_piece}" in packages:
            seeds.append(f"node_modules/{norm_piece}")
        elif f"packages/{norm_piece}" in packages:
            seeds.append(f"packages/{norm_piece}")
        else:
            for key, entry in packages.items():
                if isinstance(entry, Mapping) and entry.get("name") == piece:
                    seeds.append(str(key))
        if not seeds:
            return hashlib.sha256(
                f"ABSENT:package-lock.json:{piece}".encode()
            ).hexdigest()
        visited: set[str] = set()
        stack = list(seeds)
        closure: dict[str, Any] = {}
        while stack:
            key = stack.pop()
            if key in visited or key not in packages:
                continue
            visited.add(key)
            raw_entry = packages[key]
            if not isinstance(raw_entry, Mapping):
                continue
            entry = dict(raw_entry)
            is_local = (
                key == ""
                or bool(entry.get("link"))
                or not key.startswith("node_modules/")
            )
            if is_local and "version" in entry:
                entry["version"] = ""
            closure[key] = entry
            if entry.get("link") and isinstance(entry.get("resolved"), str):
                stack.append(clean_relpath(entry["resolved"]))
            for dep_key in (
                "dependencies",
                "optionalDependencies",
                "peerDependencies",
                "devDependencies",
            ):
                deps = raw_entry.get(dep_key)
                if isinstance(deps, Mapping):
                    for dep_name in deps:
                        nested = (
                            f"{key}/node_modules/{dep_name}"
                            if key
                            else f"node_modules/{dep_name}"
                        )
                        if nested in packages:
                            stack.append(nested)
                        elif f"node_modules/{dep_name}" in packages:
                            stack.append(f"node_modules/{dep_name}")
        return _canonical_json_sha(
            {"lockfileVersion": data.get("lockfileVersion"), "packages": closure}
        )

    deps_v1 = data.get("dependencies")
    if isinstance(deps_v1, Mapping) and piece in deps_v1:
        visited_v1: set[str] = set()
        stack_v1 = [piece]
        closure_v1: dict[str, Any] = {}
        while stack_v1:
            name = stack_v1.pop()
            if name in visited_v1 or name not in deps_v1:
                continue
            visited_v1.add(name)
            entry = deps_v1[name]
            closure_v1[name] = entry
            if isinstance(entry, Mapping):
                reqs = entry.get("requires")
                if isinstance(reqs, Mapping):
                    for req_name in reqs:
                        stack_v1.append(str(req_name))
        return _canonical_json_sha(
            {"lockfileVersion": data.get("lockfileVersion"), "dependencies": closure_v1}
        )
    return hashlib.sha256(f"ABSENT:package-lock.json:{piece}".encode()).hexdigest()


def _digest_conan_lock(root: Path, path: str, piece: str, content: bytes) -> str:
    from livery.workshop._footprint import json_section_digest

    del root
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()
    graph_lock = data.get("graph_lock")
    if isinstance(graph_lock, Mapping) and isinstance(graph_lock.get("nodes"), Mapping):
        nodes = graph_lock["nodes"]
        prefix = f"{piece}/"
        seeds = [
            str(nid)
            for nid, node in nodes.items()
            if isinstance(node, Mapping)
            and (
                str(node.get("ref", "")).startswith(prefix)
                or str(node.get("ref", "")) == piece
                or str(node.get("path", "")) == piece
            )
        ]
        if not seeds:
            return hashlib.sha256(f"ABSENT:{path}:{piece}".encode()).hexdigest()
        visited: set[str] = set()
        stack = list(seeds)
        closure: dict[str, Any] = {}
        while stack:
            nid = stack.pop()
            if nid in visited or nid not in nodes:
                continue
            visited.add(nid)
            node = nodes[nid]
            if not isinstance(node, Mapping):
                continue
            entry = dict(node)
            if entry.get("path") and isinstance(entry.get("ref"), str):
                ref_name, sep, rest = entry["ref"].partition("/")
                if sep and "#" in rest:
                    entry["ref"] = f"{ref_name}/#{rest.partition('#')[2]}"
                elif sep:
                    entry["ref"] = ref_name
            closure[nid] = entry
            for edge_key in ("requires", "build_requires"):
                for dep_id in node.get(edge_key) or ():
                    stack.append(str(dep_id))
        return _canonical_json_sha({"nodes": closure})
    prefix = f"{piece}/"
    matched_lists: dict[str, list[Any]] = {}
    for list_key in ("requires", "build_requires", "python_requires"):
        raw = data.get(list_key)
        if isinstance(raw, list):
            hits = [
                item
                for item in raw
                if isinstance(item, str) and (item == piece or item.startswith(prefix))
            ]
            if hits:
                matched_lists[list_key] = sorted(hits)
    if matched_lists:
        return _canonical_json_sha(matched_lists)
    if piece in data:
        return json_section_digest(content, piece)
    return hashlib.sha256(f"ABSENT:{path}:{piece}".encode()).hexdigest()


def _strip_conan_ref_ver(raw: str) -> str:
    head = raw.strip()
    return head.split("/", 1)[0].strip() if "/" in head else head


def _digest_conanfile_py(root: Path, path: str, piece: str, content: bytes) -> str:
    del root, path
    if piece != "interface":
        return hashlib.sha256(content).hexdigest()
    try:
        tree = ast.parse(content.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError):
        return hashlib.sha256(content).hexdigest()

    def _norm_node(node: ast.expr) -> ast.expr:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return ast.Constant(value=_strip_conan_ref_ver(node.value))
        if isinstance(node, (ast.List, ast.Tuple)):
            node.elts = [_norm_node(elt) for elt in node.elts]
        return node

    class _Strip(ast.NodeTransformer):
        def visit_Assign(self, node: ast.Assign) -> ast.AST:
            self.generic_visit(node)
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if (
                "version" in names
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                node.value = ast.Constant(value="")
            if "requires" in names:
                node.value = _norm_node(node.value)
            return node

        def visit_Call(self, node: ast.Call) -> ast.AST:
            self.generic_visit(node)
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in ("requires", "tool_requires", "test_requires")
                and node.args
            ):
                node.args[0] = _norm_node(node.args[0])
            return node

    cleaned = _Strip().visit(tree)
    return hashlib.sha256(
        ast.dump(cleaned, include_attributes=False).encode("utf-8")
    ).hexdigest()


BUILTIN_PIECE_STRATEGIES: Mapping[str, PieceDigester] = {
    "c-source": _digest_c_source,
    "c-header": _digest_c_header,
    "npm-package-json": _digest_npm_package_json,
    "npm-package-lock": _digest_npm_package_lock,
    "conan-lock": _digest_conan_lock,
    "conanfile-py": _digest_conanfile_py,
}


def _wrap_3arg_piece_digester(fn: Callable[..., str]) -> PieceDigester:
    try:
        sig = inspect.signature(fn)
        pos = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if len(pos) == 3:
            return lambda _root, path, piece, content: fn(path, piece, content)
    except (TypeError, ValueError):
        pass
    return cast("PieceDigester", fn)


def _subject_root(subject: Package | Path) -> Path:
    from livery.workshop._extensions import workspace_root

    if isinstance(subject, Path):
        return workspace_root(subject) or subject
    try:
        return subject.root
    except ValueError:
        return workspace_root(subject.directory) or subject.directory


def _callable_expects_sdk_query(fn: Callable[..., Any], level: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    pos = [
        p
        for p in sig.parameters.values()
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if not pos:
        return not any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
        )
    first = pos[0]
    ann = str(first.annotation)
    if "PackageInfo" in ann:
        return True
    if "Package" in ann or "Path" in ann:
        return False
    if level == "workspace":
        return first.name in ("target", "config", "relpath")
    return first.name in ("pkg_info", "info", "target")


def invoke_query_reference(
    extension: str,
    spec: QuerySpec,
    ref: Reference,
    subject: Package | Path,
) -> object:
    """Invoke *ref* under [bind_workshop_host][], bridging SDK and legacy signatures."""
    from livery.workshop._declaration import Reference as DeclRef
    from livery.workshop._packages import discover_packages_cache

    root = _subject_root(subject)
    fn = ref.resolve() if isinstance(ref, DeclRef) else cast("Callable[..., Any]", ref)
    # A query only reads, so one invocation discovers the packages once however
    # many it asks the host about.
    with (
        discover_packages_cache(),
        bind_workshop_host(root, extension=extension) as host,
    ):
        if _callable_expects_sdk_query(fn, spec.level):
            sig = inspect.signature(fn)
            pos = [
                p
                for p in sig.parameters.values()
                if p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                )
            ]
            if not pos:
                raw = fn()
            elif spec.level == "package" and not isinstance(subject, Path):
                raw = fn(package_to_info(root, subject, include_version=False))
            elif pos[0].name == "config":
                raw = fn(host.scoped_config())
            else:
                raw = fn(".")
        else:
            raw = fn(subject)
    return normalize_query_answer(spec.name, raw, subject=subject, extension=extension)


@contextmanager
def _bind_for_extension(root: Path, extension: str) -> Generator[None]:
    """Bind a host for *extension*, in the running step's circumstances when one runs.

    A step's host gives its packages, its discovery, its recorder and its
    network rule to the new one, so the code another extension answered
    with is judged as part of the step. Outside a step each call starts
    from a host of its own, which discovers the packages as they are now.
    """
    bound = bound_host()
    if bound is not None and not isinstance(bound, WorkshopSdkHost):
        yield
        return
    if bound is None or bound.view is None or bound.root != root:
        with bind_workshop_host(root, extension=extension):
            yield
        return
    if bound.extension == extension:
        yield
        return
    with bind_workshop_host(
        root,
        extension=extension,
        recorder=bound.recorder,
        offline=bound.offline,
        scoped_packages=bound.scoped_packages,
        view=bound.view,
    ) as host:
        host.share_packages(bound)
        yield


@dataclass(frozen=True)
class _BoundCallable:
    """A function an extension answered with, called with a host bound for it."""

    function: Callable[..., Any]
    root: Path
    extension: str = field(compare=False)

    @property
    def __wrapped__(self) -> Callable[..., Any]:
        return self.function

    @property
    def __name__(self) -> str:
        return str(getattr(self.function, "__name__", type(self.function).__name__))

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        with _bind_for_extension(self.root, self.extension):
            return self.function(*args, **kwargs)


class _BoundObject:
    """An object an extension answered with, its methods called with a host bound.

    A method may answer with a registry, whose versions are read later
    still, so a registry it returns is bound the same way.
    """

    def __init__(self, inner: object, root: Path, extension: str) -> None:
        self._inner = inner
        self._root = root
        self._extension = extension

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._inner, name)
        if not callable(found):
            return found
        call = _BoundCallable(found, self._root, self._extension)

        def _called(*args: Any, **kwargs: Any) -> Any:
            answered = call(*args, **kwargs)
            if callable(getattr(answered, "versions", None)):
                return _BoundObject(answered, self._root, self._extension)
            return answered

        return _called

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _BoundObject) and self._inner == other._inner

    def __hash__(self) -> int:
        return hash(self._inner)


def _reading_once(function: Callable[..., Any]) -> Callable[..., Any]:
    """*function*, which writes nothing, with each contract and package read once.

    A docs config writer asks the host about every package it writes for.
    """

    @functools.wraps(function)
    def _reading(*args: Any, **kwargs: Any) -> Any:
        from livery.workshop._contract import contract_eval_cache
        from livery.workshop._packages import discover_packages_cache

        with contract_eval_cache(), discover_packages_cache():
            return function(*args, **kwargs)

    return _reading


def bound_answer(value: object, *, root: Path, extension: str) -> Any:
    """*value* with every function in it bound to a host when it is called.

    An extension answers a query while a host is bound, and the workshop
    calls a function the answer holds later, when none may be.
    Tuples, lists, mappings and frozen records are looked through. A value
    that holds no function is returned as it is.
    """
    if isinstance(value, (_BoundCallable, type)) or not _holds_functions(value):
        return value
    if isinstance(value, (tuple, list)):
        return tuple(bound_answer(v, root=root, extension=extension) for v in value)
    if isinstance(value, Mapping):
        return {
            key: bound_answer(held, root=root, extension=extension)
            for key, held in value.items()
        }
    if is_dataclass(value) and not isinstance(value, type):
        return replace(
            value,
            **{
                part.name: bound_answer(
                    getattr(value, part.name), root=root, extension=extension
                )
                for part in fields(value)
                if part.init
            },
        )
    return _BoundCallable(cast("Callable[..., Any]", value), root, extension)


def _holds_functions(value: object) -> bool:
    if isinstance(value, type):
        return False
    if callable(value):
        return True
    if isinstance(value, (tuple, list)):
        return any(_holds_functions(item) for item in value)
    if isinstance(value, Mapping):
        return any(_holds_functions(item) for item in value.values())
    if is_dataclass(value):
        return any(
            _holds_functions(getattr(value, part.name))
            for part in fields(value)
            if part.init
        )
    return False


#: The queries answered with an object whose methods do the work.
_OBJECT_QUERIES = frozenset({"publish.isolated", "registry", "release-notes"})


def normalize_query_answer(
    query_name: str,
    value: object,
    *,
    subject: Package | Path,
    extension: str = "",
) -> object:
    """Convert declarative TOML values and pure-data SDK query returns to core types."""
    root = _subject_root(subject)

    if query_name == "package.detect":
        if isinstance(value, Mapping):
            return compile_package_detector(root, value)
        if callable(value):
            try:
                sig = inspect.signature(value)
                pos = [
                    p
                    for p in sig.parameters.values()
                    if p.kind
                    in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    )
                ]
                if len(pos) == 1 and (
                    "str" in str(pos[0].annotation)
                    or pos[0].name in ("relpath", "target")
                ):
                    fn = cast("Callable[[str], bool]", value)

                    def _sdk_pred(directory: Path) -> bool:
                        try:
                            rel = (
                                directory.resolve()
                                .relative_to(root.resolve())
                                .as_posix()
                            )
                        except ValueError:
                            rel = directory.name
                        with bind_workshop_host(root, extension=extension):
                            return fn(rel or ".")

                    return _sdk_pred
            except (TypeError, ValueError):
                pass
        return bound_answer(value, root=root, extension=extension)

    if query_name == "graph.part-rules" and isinstance(value, (list, tuple)):
        from livery.workshop._graph import PartRule

        rules: list[PartRule] = []
        for item in value:
            if isinstance(item, PartRule):
                rules.append(item)
            elif isinstance(item, Mapping):
                rules.append(
                    PartRule(
                        part=str(item["part"]),
                        directories=tuple(str(d) for d in item.get("directories", ())),
                        patterns=tuple(str(p) for p in item.get("patterns", ())),
                        precedence=int(item.get("precedence", 0)),
                    )
                )
        return tuple(rules)

    if query_name == "ci.fold" and isinstance(value, Mapping):
        resolved_fold: dict[str, Any] = {}
        for fname, strat in value.items():
            if isinstance(strat, str):
                builtin = BUILTIN_FOLD_STRATEGIES.get(strat)
                if builtin is None:
                    raise ValueError(
                        f"unknown declarative ci.fold strategy {strat!r} for {fname!r}"
                    )
                resolved_fold[str(fname)] = builtin
            else:
                resolved_fold[str(fname)] = bound_answer(
                    strat, root=root, extension=extension
                )
        return resolved_fold

    if query_name == "graph.piece-digesters" and isinstance(value, Mapping):
        resolved_pieces: dict[str, PieceDigester] = {}
        for key, strat in value.items():
            if isinstance(strat, str):
                builtin_p = BUILTIN_PIECE_STRATEGIES.get(strat)
                if builtin_p is None:
                    raise ValueError(
                        f"unknown declarative graph.piece-digesters strategy {strat!r}"
                    )
                resolved_pieces[str(key)] = builtin_p
            elif callable(strat):
                resolved_pieces[str(key)] = _wrap_3arg_piece_digester(
                    cast("Callable[..., str]", strat)
                )
        return resolved_pieces

    if query_name == "store.series" and isinstance(value, (list, tuple)):
        out_series: list[git.Series | git.Keyed] = []
        for item in value:
            if isinstance(item, (git.Series, git.Keyed)):
                out_series.append(item)
            elif isinstance(item, Mapping):
                s_name = str(item["name"])
                if item.get("keyed"):
                    raw_keys = item.get("keys")
                    keys = (
                        tuple(str(k) for k in raw_keys)
                        if isinstance(raw_keys, (list, tuple))
                        else ("key",)
                    )
                    out_series.append(git.Keyed(s_name, keys=keys))
                else:
                    out_series.append(
                        git.Series(
                            s_name,
                            window=int(item.get("window", 200)),
                            ci_only=bool(item.get("ci-only", True)),
                            local=bool(item.get("local", False)),
                        )
                    )
        return tuple(out_series)

    if query_name == "package.identity" and isinstance(value, Mapping):
        from livery.workshop._queries import ManifestIdentity

        raw_name = str(value.get("name") or "").strip()
        if not raw_name:
            return None
        return ManifestIdentity(
            name=raw_name,
            description=str(value.get("description") or ""),
            publish=bool(value.get("publish", True)),
        )

    if query_name == "graph.manifest-edges" and isinstance(value, (list, tuple)):
        from livery.workshop._graph import ManifestEdge

        edges: list[ManifestEdge] = []
        for item in value:
            if isinstance(item, ManifestEdge):
                edges.append(item)
            elif isinstance(item, Mapping):
                edges.append(
                    ManifestEdge(
                        target=str(item["target"]),
                        kind=str(item["kind"]),
                        floor=str(item.get("floor", "")),
                        source_subtarget=str(item.get("source_subtarget", "")),
                    )
                )
        return tuple(edges)

    if query_name == "compile-commands" and isinstance(value, str):
        if not value:
            return None
        p = Path(value)
        if p.is_absolute():
            return p
        base = subject.directory if not isinstance(subject, Path) else root
        return (root / value) if value.startswith("packages/") else (base / value)

    if query_name == "version-files" and isinstance(value, (list, tuple)):
        base = subject.directory if not isinstance(subject, Path) else root
        paths: list[Path] = []
        for item in value:
            if isinstance(item, Path):
                paths.append(item)
            elif isinstance(item, str) and item:
                p = Path(item)
                if p.is_absolute():
                    paths.append(p)
                elif not isinstance(subject, Path) and item.startswith(
                    f"{subject.path}/"
                ):
                    paths.append(root / item)
                else:
                    paths.append(base / item)
        return tuple(paths)

    if query_name == "distributions" and isinstance(value, (list, tuple)):
        return tuple(
            (str(item[0]), str(item[1]))
            for item in value
            if isinstance(item, (list, tuple)) and len(item) == 2
        )

    if query_name == "docs.config" and callable(value):
        value = _reading_once(cast("Callable[..., Any]", value))

    if (
        query_name in _OBJECT_QUERIES
        and value is not None
        and not isinstance(
            value,
            (str, _SdkRegistryAdapter, _SdkIsolatedPublisherAdapter, _BoundObject),
        )
    ):
        return _BoundObject(value, root, extension)
    return bound_answer(value, root=root, extension=extension)


# ---------------------------------------------------------------------------
# Fragment render_tree, deploy provider, CI hooks, and ecosystem_action
# ---------------------------------------------------------------------------


def invoke_fragment_render(
    extension: str,
    fragment: DeclaredOutput,
    root: Path,
) -> object:
    """Invoke ``fragment.render`` under `bind_workshop_host` (`render_tree`)."""
    from livery.workshop._declaration import Reference as DeclRef
    from livery.workshop._packages import discover_packages_cache

    assert fragment.render is not None
    fn = (
        fragment.render.resolve()
        if isinstance(fragment.render, DeclRef)
        else cast("Callable[..., Any]", fragment.render)
    )
    with (
        discover_packages_cache(),
        bind_workshop_host(root, extension=extension) as host,
    ):
        sig = inspect.signature(fn)
        pos = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if not pos:
            raw = fn()
        elif pos[0].name == "config" or "Mapping" in str(pos[0].annotation):
            raw = fn(host.scoped_config())
        else:
            raw = fn(root)

    if isinstance(raw, Mapping):
        converted: dict[str, object] = {}
        for rel_name, entry in raw.items():
            if isinstance(entry, Mapping) and "link" in entry:
                converted[str(rel_name)] = Path(str(entry["link"]))
            elif isinstance(entry, bytes):
                converted[str(rel_name)] = entry.decode("utf-8")
            else:
                converted[str(rel_name)] = entry
        return converted
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    return raw


def invoke_deploy_provider(
    root: Path,
    item: ResolvedDestination,
    spec: DestinationProviderSpec,
    handler: Callable[..., Any],
    *,
    dry_run: bool = False,
) -> DeployResult:
    """Invoke a destination deploy provider (`DeployTarget -> DeployOutcome`)."""
    from livery.workshop._destinations import DeployResult

    sig = inspect.signature(handler)
    pos = [
        p
        for p in sig.parameters.values()
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    with bind_workshop_host(root, extension=spec.extension):
        if len(pos) == 1:
            sdk_target = DeployTarget(
                name=item.name,
                provider=spec.name,
                path=item.path or ".",
                options={
                    "kind": item.kind,
                    "mode": item.mode,
                    "environment": item.environment,
                    "fields": _to_cbor_data(item.fields, root),
                    **_to_cbor_data(item.options, root),
                },
            )
            outcome = handler(sdk_target, dry_run=dry_run)
        else:
            outcome = handler(root, item, dry_run=dry_run)

    if isinstance(outcome, DeployResult):
        return outcome
    if isinstance(outcome, DeployOutcome):
        if outcome.message.startswith("skipped:"):
            return DeployResult(
                target_name=item.name,
                kind=item.kind,
                provider=spec.name,
                mode="skipped",
                dry_run=dry_run,
                skip_reason=outcome.message.removeprefix("skipped:").strip(),
            )
        dest_str = outcome.url
        preview_url = (
            outcome.url
            if outcome.url.startswith(("http://", "https://"))
            else item.preview_url
        )
        deleted = 0
        if outcome.message.startswith("destination="):
            parts_map: dict[str, str] = {}
            for seg in outcome.message.split(";"):
                k, eq, v = seg.partition("=")
                if eq:
                    parts_map[k.strip()] = v.strip()
            dest_str = parts_map.get("destination", dest_str)
            if "deleted" in parts_map and parts_map["deleted"].isdigit():
                deleted = int(parts_map["deleted"])
        return DeployResult(
            target_name=item.name,
            kind=item.kind,
            provider=spec.name,
            mode=item.mode,
            destination=dest_str,
            preview_url=preview_url,
            files_written=outcome.uploaded,
            files_skipped=outcome.skipped,
            files_deleted=deleted,
            dry_run=dry_run,
        )
    return DeployResult(
        target_name=item.name,
        kind=item.kind,
        provider=spec.name,
        mode=item.mode,
        preview_url=item.preview_url,
        dry_run=dry_run,
    )


def invoke_root_hook(
    extension: str,
    ref: Reference | Callable[..., Any],
    root: Path,
    *extra: Any,
) -> Any:
    """Invoke a CI job hook (`labels`, `when`, `installs`) under `bind_host`."""
    from livery.workshop._declaration import Reference as DeclRef

    fn = ref.resolve() if isinstance(ref, DeclRef) else ref
    with bind_workshop_host(root, extension=extension) as host:
        sig = inspect.signature(fn)
        pos = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if not pos:
            return fn()
        if pos[0].name == "config" or "Mapping" in str(pos[0].annotation):
            return fn(host.scoped_config(), *extra)
        return fn(root, *extra)


def invoke_ecosystem_action(
    root: Path,
    extension: str,
    action_ref: Reference,
    request: ActionRequest,
    *,
    apply_writes: bool = True,
) -> ActionResult:
    """Invoke an extension's ``[ecosystem] action`` entrypoint and apply writes."""
    from livery.workshop._declaration import Reference as DeclRef

    fn = (
        action_ref.resolve()
        if isinstance(action_ref, DeclRef)
        else cast("Callable[..., Any]", action_ref)
    )
    with bind_workshop_host(root, extension=extension):
        res = fn(request)
    if not isinstance(res, ActionResult):
        raise SdkError(
            f"{extension} ecosystem_action must return ActionResult,"
            f" got {type(res).__name__}",
            code="invalid_payload",
        )
    if not res.ok:
        fail(res.message or f"{extension} ecosystem action {request.action!r} failed")
    if apply_writes and res.files_written:
        for relpath, content in sorted(res.files_written.items()):
            dest = root / relpath
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
    return res


class _SdkReleaseNotesAdapter:
    """Host `ReleaseNotes` adapter backed by an extension's `ecosystem_action`."""

    def __init__(self, extension: str, action_ref: Reference) -> None:
        self._extension = extension
        self._action_ref = action_ref

    def entry(
        self,
        root: Path,
        package: Package,
        version: str = "",
        *,
        offline: bool | None = None,
    ) -> str:
        payload: dict[str, Any] = {"version": version}
        if offline is not None:
            payload["offline"] = offline
        res = invoke_ecosystem_action(
            root,
            self._extension,
            self._action_ref,
            ActionRequest(
                action="release-notes.entry",
                package=package.path,
                payload=payload,
            ),
        )
        return str(res.data.get("entry") or "")

    def record(self, package: Package, version: str, entry: str) -> list[str]:
        root = _subject_root(package)
        res = invoke_ecosystem_action(
            root,
            self._extension,
            self._action_ref,
            ActionRequest(
                action="release-notes.record",
                package=package.path,
                payload={"version": version, "entry": entry},
            ),
        )
        changed = res.data.get("changed")
        return [str(item) for item in changed] if isinstance(changed, list) else []

    def verify(self, package: Package, version: str) -> list[str]:
        root = _subject_root(package)
        res = invoke_ecosystem_action(
            root,
            self._extension,
            self._action_ref,
            ActionRequest(
                action="release-notes.verify",
                package=package.path,
                payload={"version": version},
            ),
        )
        problems = res.data.get("problems")
        return [str(item) for item in problems] if isinstance(problems, list) else []


@dataclass(frozen=True)
class _SdkRegistryAdapter:
    """Host `Registry` probe adapter backed by `ecosystem_action`."""

    root: Path
    extension: str
    action_ref: Reference
    package_path: str
    target_data: Mapping[str, Any] = field(default_factory=dict)

    def versions(self, name: str) -> tuple[str, ...]:
        res = invoke_ecosystem_action(
            self.root,
            self.extension,
            self.action_ref,
            ActionRequest(
                action="registry.versions",
                package=self.package_path,
                payload={"name": name, "target": dict(self.target_data)},
            ),
            apply_writes=False,
        )
        found = res.data.get("versions")
        return tuple(sorted(str(v) for v in found)) if isinstance(found, list) else ()


class _SdkIsolatedPublisherAdapter:
    """Host `IsolatedPublisher` adapter backed by `ecosystem_action`."""

    def __init__(
        self,
        extension: str,
        action_ref: Reference,
        *,
        ecosystem: str,
    ) -> None:
        self._extension = extension
        self._action_ref = action_ref
        self.ecosystem = ecosystem

    def is_publishable(self, package: Package) -> bool:
        if not package.publish:
            return False
        root = _subject_root(package)
        res = invoke_ecosystem_action(
            root,
            self._extension,
            self._action_ref,
            ActionRequest(
                action="publish.is-publishable",
                package=package.path,
            ),
            apply_writes=False,
        )
        return bool(res.data.get("publishable", False))

    def registry_for(
        self, root: Path, package: Package, targets: tuple[RegistryTarget, ...]
    ) -> Registry:
        from livery.workshop._release_store import CompositeRegistry, ReleaseRegistry

        if not targets:
            fail(f"{package.name}: no {self.ecosystem} registry target configured")
        probes: list[Registry] = []
        for t in targets:
            if t.releases:
                probes.append(ReleaseRegistry(root, target=t))
            else:
                probes.append(
                    _SdkRegistryAdapter(
                        root=root,
                        extension=self._extension,
                        action_ref=self._action_ref,
                        package_path=package.path,
                        target_data=_to_cbor_data(t, root),
                    )
                )
        return probes[0] if len(probes) == 1 else CompositeRegistry(probes)

    def validate_wave(
        self,
        root: Path,
        packages: tuple[Package, ...],
        targets: tuple[RegistryTarget, ...],
        manifest: Mapping[str, str],
    ) -> None:
        invoke_ecosystem_action(
            root,
            self._extension,
            self._action_ref,
            ActionRequest(
                action="publish.validate-wave",
                package=".",
                payload={
                    "packages": [package_to_info(root, p).to_data() for p in packages],
                    "targets": [_to_cbor_data(t, root) for t in targets],
                    "manifest": dict(manifest),
                },
            ),
            apply_writes=False,
        )

    def upload(
        self,
        package: Package,
        root: Path,
        *,
        version: str,
        target: RegistryTarget,
    ) -> bool:
        if target.read_only or target.releases:
            return False
        res = invoke_ecosystem_action(
            root,
            self._extension,
            self._action_ref,
            ActionRequest(
                action="publish.upload",
                package=package.path,
                payload={
                    "version": version,
                    "target": _to_cbor_data(target, root),
                },
            ),
        )
        return bool(res.data.get("uploaded", False))


def make_ecosystem_query_adapter(
    extension: str,
    action_ref: Reference,
    query_name: str,
) -> Callable[[Any], Any] | None:
    """Build a host-side query callable backed by *extension*'s ``ecosystem_action``."""
    if query_name == "release-notes":
        provider = _SdkReleaseNotesAdapter(extension, action_ref)
        return lambda _root: provider

    if query_name in ("requirement-writers", "test-requirement-writers"):
        act = (
            "requirement.write"
            if query_name == "requirement-writers"
            else "test-requirement.write"
        )

        def _writer(package: Package, dependency: Package, floor: str) -> Path | None:
            root = _subject_root(package)
            res = invoke_ecosystem_action(
                root,
                extension,
                action_ref,
                ActionRequest(
                    action=act,
                    package=package.path,
                    payload={
                        "dependency": package_to_info(root, dependency).to_data(),
                        "floor": floor,
                    },
                ),
            )
            written_rel = res.data.get("written")
            if isinstance(written_rel, str) and written_rel:
                return root / written_rel
            if res.files_written:
                first_rel = next(iter(sorted(res.files_written)))
                return root / first_rel
            return None

        return lambda _pkg: (_writer,)

    if query_name == "registry":

        def _reg_query(package: Package) -> Registry | None:
            root = _subject_root(package)
            res = invoke_ecosystem_action(
                root,
                extension,
                action_ref,
                ActionRequest(action="registry.probe", package=package.path),
                apply_writes=False,
            )
            if not res.data.get("active", False):
                return None
            target_data = res.data.get("target")
            t_map = target_data if isinstance(target_data, Mapping) else {}
            if t_map.get("releases"):
                from livery.workshop._registries import registry as resolve_reg
                from livery.workshop._release_store import ReleaseRegistry

                eco = str(res.data.get("ecosystem") or extension)
                return ReleaseRegistry(root, target=resolve_reg(root, eco))
            return _SdkRegistryAdapter(
                root=root,
                extension=extension,
                action_ref=action_ref,
                package_path=package.path,
                target_data=t_map,
            )

        return _reg_query

    if query_name == "publish.isolated":

        def _iso_query(package: Package) -> _SdkIsolatedPublisherAdapter | None:
            root = _subject_root(package)
            res = invoke_ecosystem_action(
                root,
                extension,
                action_ref,
                ActionRequest(action="publish.is-publishable", package=package.path),
                apply_writes=False,
            )
            if not res.data.get("has_reference", res.data.get("publishable", False)):
                return None
            eco = str(res.data.get("ecosystem") or extension)
            return _SdkIsolatedPublisherAdapter(extension, action_ref, ecosystem=eco)

        return _iso_query

    return None


@dataclass(frozen=True)
class EcosystemQueryAnswer:
    """Synthesized query answer backed by an extension's ``[ecosystem] action``."""

    action: Reference
    query: str


def invoke_ecosystem_query_answer(
    extension: str,
    spec: QuerySpec,
    answered: EcosystemQueryAnswer,
    subject: Package | Path,
) -> object:
    """Invoke a synthesized [EcosystemQueryAnswer][] for *subject*."""
    adapter = make_ecosystem_query_adapter(extension, answered.action, answered.query)
    if adapter is None:
        raise SdkError(
            f"unsupported ecosystem query adapter {answered.query!r}",
            code="invalid_payload",
        )
    raw = adapter(subject)
    return normalize_query_answer(spec.name, raw, subject=subject, extension=extension)


def make_ecosystem_cache_handler(
    root: Path | None,
    extension: str,
    action_ref: Reference,
    action_name: str,
) -> Callable[[Path], str]:
    """Build a ``prepare`` or ``prune`` CI cache callback via `ecosystem_action`."""
    from livery.workshop._extensions import workspace_root

    def _run(target: Path) -> str:
        ws_root = root or workspace_root(target) or workspace_root() or target
        res = invoke_ecosystem_action(
            ws_root,
            extension,
            action_ref,
            ActionRequest(
                action=action_name,
                package=".",
                payload={"target": str(target)},
            ),
            apply_writes=False,
        )
        return res.message

    return _run


def make_ecosystem_cache_pruner(
    root: Path | None,
    extension: str,
    action_ref: Reference,
    action_name: str,
) -> Callable[[Path], None]:
    """Build a ``prune`` CI cache callback returning ``None`` via `ecosystem_action`."""
    handler = make_ecosystem_cache_handler(root, extension, action_ref, action_name)

    def _prune(target: Path) -> None:
        handler(target)

    return _prune


@functools.cache
def _module_prefix_to_extension() -> Mapping[str, str]:
    """Map installed extension module roots to their registered extension names."""
    from livery.footman import installed_entry_points

    mapping: dict[str, str] = {}
    for ep in installed_entry_points("workshop.extensions"):
        mod = ep.value.partition(":")[0].strip()
        if mod:
            mapping[mod] = ep.name
    return mapping


def extension_for_task_handle(task_handle: Any) -> str:
    """The extension that ships the task of *task_handle*, or an empty string."""
    return extension_of_module(task_handle.mark("__module__") or "")


def extension_of_module(module: str) -> str:
    """The installed extension that ships *module*, or an empty string."""
    for prefix, name in sorted(
        _module_prefix_to_extension().items(), key=lambda item: -len(item[0])
    ):
        if module == prefix or module.startswith(f"{prefix}."):
            return name
    return ""


def call_bound(
    function: Callable[..., Any], module: str, *args: Any, **kwargs: Any
) -> Any:
    """Call *function* of an extension's *module* with a host bound for its workspace.

    The workspace is the one the first argument is about, as a path, a
    package or a record with a ``root``, and otherwise the one the
    process runs in. Outside every workspace no host is bound.
    """
    from livery.workshop._extensions import workspace_root
    from livery.workshop._packages import Package

    about = args[0] if args else None
    if isinstance(about, (Path, Package)):
        root: Path | None = _subject_root(about)
    else:
        named = getattr(about, "root", None)
        root = named if isinstance(named, Path) else workspace_root()
    if root is None:
        return function(*args, **kwargs)
    with bind_workshop_host(root, extension=extension_of_module(module)):
        return function(*args, **kwargs)


def call_reference(reference: Callable[..., _T], root: Path, *args: object) -> _T:
    """Call *reference*, a function an extension declares, with a host bound for it."""
    module = str(getattr(reference, "module", getattr(reference, "__module__", "")))
    with _bind_for_extension(root, extension_of_module(module)):
        return reference(*args)


@contextmanager
def bind_for_cli_task(task_handle: Any) -> Generator[None]:
    """Bind a host around a task that runs in a workspace.

    The task may use the series of the state store that its extension declares. It may
    run any tool, declared or not.
    """
    from livery.workshop._extensions import workspace_root

    if is_host_bound():
        yield
        return
    root = workspace_root()
    if root is None:
        yield
        return
    store_read, store_write = _extension_capabilities(
        extension_for_task_handle(task_handle)
    )
    with bind_host(
        WorkshopSdkHost(root), store_read=store_read, store_write=store_write
    ):
        yield
