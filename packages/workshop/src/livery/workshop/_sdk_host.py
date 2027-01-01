"""Host capability bindings, Footprint recorder, and declarative SDK adapters."""

from __future__ import annotations

import ast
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
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from livery import git
from livery.footman import Failed, fail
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
    from livery.workshop._packages import Package
    from livery.workshop._phases import PhaseContext
    from livery.workshop._publish import Registry
    from livery.workshop._queries import QuerySpec
    from livery.workshop._registries import RegistryTarget
    from livery.workshop._steps import StepRecord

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
    from livery.workshop._extensions import installed_declaration

    if not extension:
        return frozenset(), frozenset()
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
    ) -> None:
        self.root: Path = root
        self.extension: str = extension
        self.recorder: FootprintRecorder = (
            recorder if recorder is not None else FootprintRecorder()
        )
        self.strict_tools: bool = strict_tools
        self.offline: bool = offline
        self.scoped_packages: tuple[Package, ...] = tuple(scoped_packages)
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
        from livery.workshop._toml import (
            extract_dotted_toml,
            open_toml,
            parse_toml_text,
        )
        from livery.workshop._toml import (
            read_toml_section as _host_read_toml_section,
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
            return _host_read_toml_section(disk_path, section, default=default)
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

    def answer(self, query: str, target: str = ".") -> Any:
        """Answer built-in ``workshop.*`` host queries or declared extension queries."""
        norm_target = normalize_relpath(target)
        if query.startswith("workshop."):
            return self._answer_builtin(query, norm_target)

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

    def _answer_builtin(self, query: str, target: str) -> Any:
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
            where = self.root if target == "." else self.root / target
            pkgs = (
                self._discovered_packages()
                if where == self.root
                else discover_packages(where)
            )
            return [package_to_info(where, p).to_data() for p in pkgs]
        if query == "workshop.raw-packages":
            where = self.root if target == "." else self.root / target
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
            where = self.root if target == "." else self.root / target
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
            from livery.workshop._tools import locked_tool_versions, try_deployed_tool

            where = self.root if target == "." else self.root / target
            spec = query.partition(":")[2]
            tool_name, _, binary = spec.partition(":")
            found = (
                try_deployed_tool(where, tool_name, binary)
                if binary
                else try_deployed_tool(where, tool_name)
            )
            if found is None:
                return None
            try:
                locked = locked_tool_versions(where)
            except OSError:
                locked = {}
            self.recorder.record_tool(tool_name, locked.get(tool_name, ""))
            self._resolved_tool_paths[str(found)] = tool_name
            return str(found)
        if query.startswith("workshop.materialise-tool:"):
            from livery.workshop._tools import materialise, try_deployed_tool

            where = self.root if target == "." else self.root / target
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
            import livery.workshop as _ws
            from livery.workshop._registries import resolve_registries

            resolve_fn = getattr(_ws, "resolve_registries", resolve_registries)
            where = self.root if target == "." else self.root / target
            ecosystem = query.partition(":")[2]
            return [_to_cbor_data(t, where) for t in resolve_fn(where, ecosystem)]
        if query == "workshop.release-plan" or query.startswith(
            "workshop.release-plan:"
        ):
            import livery.workshop as _ws
            from livery.workshop._publish import discover_release

            discover_fn = getattr(_ws, "discover_release", discover_release)
            where = self.root if target == "." else self.root / target
            if not (where / CONTRACT).is_file():
                where = self.root
            ref = query.partition(":")[2] or (
                "HEAD" if (target == "." or where != self.root) else target
            )
            plan = discover_fn(where, ref)
            return [
                {"package": package_to_info(where, pkg).to_data(), "version": ver}
                for pkg, ver in plan
            ]
        if query == "workshop.git-head-epoch":
            where = self.root if target == "." else self.root / target
            sha = git.head_sha(where)
            raw_ts = git.run(where, "log", "-1", "--format=%ct", sha).strip()
            return {"sha": sha, "epoch": int(raw_ts or "0")}
        if query == "workshop.python-matrix":
            from livery.workshop._pythons import python_matrix

            where = self.root if target == "." else self.root / target
            return list(python_matrix(where))
        if query == "workshop.dependencies-cooldown":
            from livery.workshop._dependencies import dependencies_cooldown

            return dependencies_cooldown(self.root)
        if query == "workshop.dependencies-cooldown-cutoff":
            from datetime import datetime

            from livery.toolroom import parse_exclude_newer
            from livery.workshop._dependencies import dependencies_cooldown

            raw_cd = dependencies_cooldown(self.root)
            if not raw_cd:
                return ""
            anchor = None if target == "." else datetime.fromisoformat(target)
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
        if query.startswith("workshop.generated-header:"):
            from livery.workshop._provenance import generated_header

            comment = query.partition(":")[2] or "#"
            return generated_header(comment)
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
            import livery.workshop as _ws
            from livery.workshop._tools import store_home

            store_home_fn = getattr(_ws, "store_home", store_home)
            return str(store_home_fn().root)
        if query == "workshop.tool-receipts":
            from livery.toolroom import EnvError
            from livery.workshop._tools import tool_receipts

            where = self.root if target == "." else self.root / target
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
        if query.startswith("workshop.release-assets:upload"):
            import base64

            from livery.workshop._packages import Package
            from livery.workshop._release_store import upload_release_assets

            b64_payload = query.split(":", 2)[2] if query.count(":") >= 2 else ""
            raw_json = (
                base64.urlsafe_b64decode(b64_payload).decode("utf-8")
                if b64_payload
                else target
            )
            where = self.root if target == "." else self.root / target
            spec_map = json.loads(raw_json)
            pkg_path = str(spec_map["package"])
            pkg_name = str(spec_map.get("package_name") or "")
            up_pkg = next(
                (p for p in discover_packages(where) if p.path == pkg_path),
                None,
            ) or Package(
                directory=where / pkg_path,
                path=pkg_path,
                name=pkg_name,
                depends=(),
            )
            return upload_release_assets(
                where,
                package=up_pkg,
                version=str(spec_map["version"]),
                files=[Path(f) for f in spec_map["files"]],
                body=str(spec_map.get("body") or ""),
                content_types={
                    str(k): str(v)
                    for k, v in (spec_map.get("content_types") or {}).items()
                },
            )
        if query.startswith("workshop.release-assets:restore"):
            import base64

            from livery.workshop._release_store import restore_release_assets

            b64_payload = query.split(":", 2)[2] if query.count(":") >= 2 else ""
            raw_json = (
                base64.urlsafe_b64decode(b64_payload).decode("utf-8")
                if b64_payload
                else target
            )
            where = self.root if target == "." else self.root / target
            spec_map = json.loads(raw_json)
            restored = restore_release_assets(
                where,
                kind=str(spec_map["kind"]),
                package_name=str(spec_map["package_name"]),
                version=str(spec_map["version"]),
                dest=Path(str(spec_map["dest"])),
                wanted_names=tuple(str(w) for w in spec_map["wanted_names"]),
            )
            return [str(p) for p in restored]
        if query.startswith("workshop.release-versions"):
            import base64

            from livery.workshop._registries import RegistryTarget
            from livery.workshop._release_store import ReleaseRegistry

            b64_payload = query.partition(":")[2]
            raw_json = (
                base64.urlsafe_b64decode(b64_payload).decode("utf-8")
                if b64_payload
                else target
            )
            where = self.root if target == "." else self.root / target
            spec_map = json.loads(raw_json)
            t_raw = spec_map["target"]
            reg_t = RegistryTarget(
                kind=str(t_raw["kind"]),
                url=str(t_raw.get("url") or ""),
                local=bool(t_raw.get("local", False)),
                releases=bool(t_raw.get("releases", False)),
                read_only=bool(t_raw.get("read_only", False)),
                token=str(t_raw.get("token") or ""),
                publish_url=str(t_raw.get("publish_url") or ""),
            )
            return list(
                ReleaseRegistry(where, target=reg_t).versions(str(spec_map["name"]))
            )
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
) -> Generator[WorkshopSdkHost]:
    """Bind a [WorkshopSdkHost][] in ``contextvars`` with declared capabilities."""
    store_read, store_write = _extension_capabilities(extension)
    host = WorkshopSdkHost(
        root,
        extension=extension,
        recorder=recorder,
        allowed_tools=allowed_tools,
        strict_tools=strict_tools,
        offline=offline,
        scoped_packages=scoped_packages,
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


def invoke_step_body(
    view: PhaseContext,
    record: StepRecord,
    body: Callable[..., Any],
    *,
    fixing: bool = False,
) -> Footprint:
    """Execute *body* under a bound [WorkshopSdkHost][] (SDK and legacy steps)."""
    from livery.workshop._metrics import leave_leg_file
    from livery.workshop._phases import mark_unit_skipped, record_target_verdicts
    from livery.workshop._steps import PACKAGE, scoped_packages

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

    allowed_tools = (
        _extension_allowed_tools(
            view.root, record.extension, record.tools, scoped_packages=scoped
        )
        if record.extension
        else None
    )
    with bind_workshop_host(
        view.root,
        extension=record.extension,
        allowed_tools=allowed_tools,
        offline=view.offline,
        scoped_packages=scoped,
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
            package_to_info(view.root, p).to_data() for p in scoped
        ]
        cfg["all_packages"] = [
            package_to_info(view.root, p).to_data() for p in view.packages
        ]

        phase_inputs: dict[str, Any] = {}
        for key in record.reads:
            phase_inputs[key] = _to_cbor_data(view.read(key), view.root)
        cfg["phase_inputs"] = phase_inputs

        files = (
            tuple(f"{view.package.path}/{s}" for s in view.selection)
            if view.package is not None and view.selection
            else view.files
        )
        units = tuple(p.path for p in scoped) if record.scope != PACKAGE else (target,)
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

        _apply_step_return(
            view,
            record,
            raw_res,
            mark_unit_skipped=mark_unit_skipped,
            record_target_verdicts=record_target_verdicts,
            leave_leg_file=leave_leg_file,
        )
        return host.recorder.to_footprint()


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


def _apply_step_return(
    view: PhaseContext,
    record: StepRecord,
    raw_res: Any,
    *,
    mark_unit_skipped: Callable[[], None],
    record_target_verdicts: Callable[[Mapping[str, str]], None],
    leave_leg_file: Callable[[Path, str, Mapping[str, Any]], Any],
) -> None:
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
        mark_unit_skipped()
        return

    verdicts: dict[str, str] = {}
    failures: list[str] = []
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
        if res.status == "skipped":
            verdicts[res.unit] = "skipped"
        elif res.status == "failed":
            all_skipped = False
            verdicts[res.unit] = "red"
            failures.append(res.message or f"{record.name} failed on {res.unit}")
        else:
            all_skipped = False
            verdicts[res.unit] = "green"

    if len(results) > 1 or (results[0].unit != "." and view.package is None):
        record_target_verdicts(verdicts)
    if failures:
        fail("\n".join(failures))
    if all_skipped:
        mark_unit_skipped()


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
    from livery.workshop._footprint import normalize_relpath as fp_norm

    del root, path
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return hashlib.sha256(content).hexdigest()
    if not isinstance(data, Mapping):
        return hashlib.sha256(content).hexdigest()

    packages = data.get("packages")
    if isinstance(packages, Mapping):
        norm_piece = fp_norm(piece)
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
                stack.append(fp_norm(entry["resolved"]))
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
        return value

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
                resolved_fold[str(fname)] = strat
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

    if query_name in ("requirement-writers", "test-requirement-writers") and isinstance(
        value, (list, tuple)
    ):
        wrapped_writers: list[Callable[..., Any]] = []
        for writer in value:
            if callable(writer):

                def _make_bound_writer(
                    fn: Callable[..., Any],
                ) -> Callable[..., Any]:
                    def _bound_writer(*args: Any, **kwargs: Any) -> Any:
                        if is_host_bound():
                            return fn(*args, **kwargs)
                        with bind_workshop_host(root, extension=extension):
                            return fn(*args, **kwargs)

                    return _bound_writer

                wrapped_writers.append(_make_bound_writer(writer))
        return tuple(wrapped_writers)

    if query_name == "docs.config" and callable(value):
        config_writer = cast("Callable[..., Any]", value)

        def _bound_config_writer(*args: Any, **kwargs: Any) -> Any:
            from livery.workshop._packages import discover_packages_cache

            # The writer asks the host about every package it writes for.
            with (
                discover_packages_cache(),
                bind_workshop_host(root, extension=extension),
            ):
                return config_writer(*args, **kwargs)

        return _bound_config_writer

    if (
        query_name == "registry"
        and value is not None
        and hasattr(value, "versions")
        and not isinstance(value, _SdkRegistryAdapter)
    ):
        inner_reg = cast("Any", value)

        class _BoundRegistryProxy:
            def versions(self, name: str) -> tuple[str, ...]:
                if is_host_bound():
                    return cast("tuple[str, ...]", inner_reg.versions(name))
                with bind_workshop_host(root, extension=extension):
                    return cast("tuple[str, ...]", inner_reg.versions(name))

        return _BoundRegistryProxy()

    return value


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


def extension_for_task_handle(task_handle: object) -> str:
    """Resolve the workshop extension name owning a Footman task handle, or ``""``."""
    fn = (
        getattr(task_handle, "fn", None)
        or getattr(task_handle, "func", None)
        or task_handle
    )
    mod = getattr(fn, "__module__", "") or ""
    if not mod:
        return ""
    for prefix, ext_name in sorted(
        _module_prefix_to_extension().items(),
        key=lambda item: -len(item[0]),
    ):
        if mod == prefix or mod.startswith(f"{prefix}."):
            return ext_name
    return ""


@contextmanager
def bind_for_cli_task(task_handle: object) -> Generator[None]:
    """Bind [WorkshopSdkHost][] around Footman CLI tasks in a workspace."""
    from livery.workshop._extensions import workspace_root

    if is_host_bound():
        yield
        return
    root = workspace_root()
    if root is None:
        yield
        return
    ext = extension_for_task_handle(task_handle)
    with bind_workshop_host(root, extension=ext):
        yield
