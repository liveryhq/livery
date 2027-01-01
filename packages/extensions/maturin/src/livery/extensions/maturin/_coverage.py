"""Combined LLVM coverage collection for ``maturin`` modules under ``pytest``."""

from __future__ import annotations

import contextvars
import functools
import json
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn, cast

import livery.extensions.coverage as coverage
from livery.extensions.maturin import _ci
from livery.extensions.maturin._ci import holds_maturin
from livery.extensions.maturin._editable import compiled_extensions
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    answer,
    exec_tool,
    is_host_bound,
)

#: Workspace-relative dir where ``maturin`` ``.profraw`` files land under ``pytest``.
PROFRAW_REL = Path(".workshop") / "coverage" / "maturin-profraw"

#: Per-item pytest coverage directory (mirrors ``pytest._coverage.ITEM_COVERAGE_ROOT``).
ITEM_COVERAGE_ROOT = Path(".workshop") / "coverage" / "items"


def _item_slug(item: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", item)


def _rel_target_for(root: Path) -> str:
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    return root.resolve().relative_to(ws_dir.resolve()).as_posix() or "."


def _resolve_llvm_tool(
    root: Path, binary: str, *, required: bool = True
) -> Path | None:
    """Resolve *binary* strictly from the ``llvm_tools`` receipt."""
    rel = _rel_target_for(root)
    raw = answer(f"workshop.tool-path:llvm_tools:{binary}", rel)
    if isinstance(raw, str) and raw:
        return Path(raw).resolve()
    if required:
        return cast("NoReturn", answer("workshop.undeployed:llvm_tools"))
    return None


def test_env(root: Path, packages: tuple[Any, ...], measured: bool) -> dict[str, str]:
    """Arm ``LLVM_PROFILE_FILE`` for measured ``pytest`` with ``maturin``."""
    if not measured:
        return {}
    has_maturin = any(holds_maturin(pkg) for pkg in packages) or (
        (root / "workshop.toml").is_file()
        and any(holds_maturin(pkg) for pkg in _ci.discover_packages_shim(root))
    )
    if not has_maturin:
        return {}
    profraw_dir = root / PROFRAW_REL
    shutil.rmtree(profraw_dir, ignore_errors=True)
    profraw_dir.mkdir(parents=True, exist_ok=True)
    return {"LLVM_PROFILE_FILE": str(profraw_dir / "%p-%m.profraw")}


def test_env_provider(
    root: Path | str = ".",
) -> tuple[Callable[[Path, tuple[Any, ...], bool], Mapping[str, str]], ...]:
    """Answer ``python.test.env`` with `test_env`."""
    del root
    saved_ctx = contextvars.copy_context()

    def _bound_test_env(
        r: Path, pkgs: tuple[Any, ...], measured: bool
    ) -> dict[str, str]:
        if is_host_bound():
            return test_env(r, pkgs, measured)
        return saved_ctx.run(test_env, r, pkgs, measured)

    return (_bound_test_env,)


def _run_cxxfilt(cxxfilt_bin: Path, names: list[str]) -> list[str]:
    payload = ("\n".join(names) + "\n").encode("utf-8")
    res = exec_tool(ExecRequest(argv=(str(cxxfilt_bin), "-n"), stdin=payload))
    if res.exit_code != 0:
        return names
    return list(res.stdout_text.splitlines())


def _is_pyo3_pymethod_stub(function: Mapping[str, Any]) -> bool:
    """Whether *function* is an uninstantiated PyO3 ``#[pymethods]`` generic stub."""
    if (
        "__pymethod_" not in str(function.get("name", ""))
        or int(function.get("count", 0)) != 0
    ):
        return False
    regions = [r for r in (function.get("regions") or []) if len(r) >= 8]
    return bool(regions) and all(
        int(r[0]) == int(r[2]) and int(r[3]) == int(r[1]) + 1 for r in regions
    )


def _record_function_extents(
    function: Mapping[str, Any], target: dict[str, set[tuple[int, int, int, int]]]
) -> None:
    """Collect 4-tuple region extents of *function* keyed by filename."""
    fnames = [str(name) for name in function.get("filenames") or []]
    for r in function.get("regions") or []:
        if len(r) >= 8 and int(r[5]) < len(fnames):
            target.setdefault(fnames[int(r[5])], set()).add(
                (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
            )


def _filter_stub_segments(
    segments: Sequence[Any], dead: set[tuple[int, int, int, int]]
) -> list[Any]:
    """Drop zero-count start/end segments belonging solely to *dead* stub extents."""
    dead_starts = {(e[0], e[1]) for e in dead}
    dead_ends = {(e[2], e[3]) for e in dead}
    return [
        s
        for s in segments
        if not (
            len(s) >= 6
            and (
                (
                    (int(s[0]), int(s[1])) in dead_starts
                    and int(s[2]) == 0
                    and bool(s[3])
                    and bool(s[4])
                )
                or (
                    (int(s[0]), int(s[1])) in dead_ends
                    and not bool(s[3])
                    and not bool(s[4])
                )
            )
        )
    ]


def _strip_pyo3_pymethod_stubs(text: str) -> str:
    """Omit uninstantiated PyO3 ``#[pymethods]`` 1-char zero-count stub spans."""
    if "__pymethod_" not in text:
        return text
    try:
        document = json.loads(text)
    except ValueError:
        return text
    changed = False
    for export in document.get("data") or []:
        kept_functions: list[dict[str, Any]] = []
        stub_extents: dict[str, set[tuple[int, int, int, int]]] = {}
        live_extents: dict[str, set[tuple[int, int, int, int]]] = {}
        for function in export.get("functions") or []:
            if _is_pyo3_pymethod_stub(function):
                _record_function_extents(function, stub_extents)
                changed = True
            else:
                kept_functions.append(function)
                _record_function_extents(function, live_extents)
        if stub_extents:
            export["functions"] = kept_functions
            for entry in export.get("files") or []:
                fname = str(entry.get("filename", ""))
                dead = stub_extents.get(fname, set()) - live_extents.get(fname, set())
                if dead:
                    entry["segments"] = _filter_stub_segments(
                        entry.get("segments") or [], dead
                    )
    return json.dumps(document) if changed else text


def _merge_and_export(
    root: Path,
    profdata_bin: Path,
    cov_bin: Path,
    cxxfilt_bin: Path | None,
    raws: Sequence[Path],
    binaries: Sequence[Path],
    context_name: str = "",
) -> dict[str, coverage.Reading]:
    """Merge *raws*, run ``llvm-cov export`` over *binaries*, and relativise."""
    if not raws or not binaries:
        return {}
    rel_cwd = _rel_target_for(root)
    with tempfile.TemporaryDirectory(prefix="livery-maturin-cov-") as tmp_dir:
        profdata = Path(tmp_dir) / "merged.profdata"
        merge_res = exec_tool(
            ExecRequest(
                argv=(
                    str(profdata_bin),
                    "merge",
                    "-sparse",
                    *(str(p) for p in raws),
                    "-o",
                    str(profdata),
                ),
                cwd=rel_cwd,
            )
        )
        if merge_res.exit_code != 0:
            detail = f"{merge_res.stdout_text}{merge_res.stderr_text}".strip()
            fail(f"llvm-profdata merge exited {merge_res.exit_code}:\n{detail}")

        demangler = (
            functools.partial(_run_cxxfilt, cxxfilt_bin)
            if cxxfilt_bin is not None
            else None
        )
        combined: dict[str, coverage.Reading] = {}
        for binary in binaries:
            exp_res = exec_tool(
                ExecRequest(
                    argv=(
                        str(cov_bin),
                        "export",
                        "-format=text",
                        f"-instr-profile={profdata}",
                        str(binary),
                    ),
                    cwd=rel_cwd,
                )
            )
            if exp_res.exit_code != 0:
                detail = f"{exp_res.stdout_text}{exp_res.stderr_text}".strip()
                if "no coverage data found" in detail:
                    continue
                fail(f"llvm-cov export exited {exp_res.exit_code}:\n{detail}")
            readings = coverage.from_llvm_json(
                _strip_pyo3_pymethod_stubs(exp_res.stdout_text)
            )
            coverage.demangle(readings, demangler)
            for name, rd in coverage.relativise(readings, root).items():
                if context_name:
                    rd.add_context(context_name)
                combined.setdefault(name, coverage.Reading()).add(rd)
    return combined


def _maturin_binaries(root: Path) -> dict[str, tuple[Path, ...]]:
    """Map each ``maturin`` package path in *root* to its compiled binaries."""
    if not (root / "workshop.toml").is_file():
        return {}
    out: dict[str, tuple[Path, ...]] = {}
    for pkg in _ci.discover_packages_shim(root):
        if holds_maturin(pkg):
            bins = compiled_extensions(pkg)
            if bins:
                out[pkg.path] = bins
    return out


class MaturinLlvm:
    """Reduce ``maturin`` LLVM ``.profraw`` traces under ``pytest`` into parts."""

    def __init__(self, saved_ctx: contextvars.Context | None = None) -> None:
        self._ctx = saved_ctx

    def leg(
        self, root: Path, units: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Reduce check-leg ``.profraw`` files to one part per requested *unit*."""
        if not is_host_bound() and self._ctx is not None:
            return self._ctx.run(self._leg_impl, root, units)
        return self._leg_impl(root, units)

    def _leg_impl(
        self, root: Path, units: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        binaries_by_pkg = _maturin_binaries(root)
        flat_raws = (
            sorted((root / PROFRAW_REL).glob("*.profraw"), key=lambda p: p.as_posix())
            if (root / PROFRAW_REL).is_dir()
            else []
        )
        items_root = root / ITEM_COVERAGE_ROOT
        item_raws: dict[str, list[Path]] = {}
        if items_root.is_dir():
            for path in sorted(
                items_root.glob("*/rust-*.profraw"), key=lambda p: p.as_posix()
            ):
                item_raws.setdefault(path.parent.name, []).append(path)

        has_any_raws = bool(flat_raws or item_raws)
        profdata_bin: Path | None = None
        cov_bin: Path | None = None
        cxxfilt_bin: Path | None = None
        if has_any_raws and binaries_by_pkg:
            profdata_bin = _resolve_llvm_tool(root, "llvm-profdata", required=True)
            cov_bin = _resolve_llvm_tool(root, "llvm-cov", required=True)
            cxxfilt_bin = _resolve_llvm_tool(root, "llvm-cxxfilt", required=False)

        parts: list[dict[str, Any]] = []
        for entry in units:
            unit_name = str(entry.get("unit") or "")
            within_raw = entry.get("within") or ()
            within_prefixes = tuple(str(w).rstrip("/") + "/" for w in within_raw)
            matching_bins = [
                binary
                for pkg_path, bins in binaries_by_pkg.items()
                if not within_prefixes
                or any(
                    f"{pkg_path}/".startswith(prefix)
                    or prefix.startswith(f"{pkg_path}/")
                    for prefix in within_prefixes
                )
                for binary in bins
            ]
            if not matching_bins or not has_any_raws:
                parts.append(coverage.build_part(root, unit_name, {}, "llvm"))
                continue
            assert profdata_bin is not None and cov_bin is not None
            per_item = item_raws.get(_item_slug(unit_name), [])
            if per_item:
                raws = per_item
                ctx_name = unit_name
            else:
                prefix_slug = _item_slug(str(entry.get("tests", f"{unit_name}/")))
                matched_item_raws = [
                    path
                    for slug, paths in item_raws.items()
                    if slug.startswith(prefix_slug)
                    for path in paths
                ]
                raws = [*flat_raws, *matched_item_raws]
                ctx_name = unit_name
            readings = _merge_and_export(
                root,
                profdata_bin,
                cov_bin,
                cxxfilt_bin,
                raws,
                matching_bins,
                context_name=ctx_name,
            )
            kept = (
                {
                    name: rd
                    for name, rd in readings.items()
                    if name.startswith(within_prefixes)
                }
                if within_prefixes
                else readings
            )
            parts.append(coverage.build_part(root, unit_name, kept, "llvm"))
        return parts

    def left(self, root: Path) -> list[dict[str, Any]]:
        """Reduce local ``.profraw`` files left by ``pytest`` into one part."""
        if not is_host_bound() and self._ctx is not None:
            return self._ctx.run(self._left_impl, root)
        return self._left_impl(root)

    def _left_impl(self, root: Path) -> list[dict[str, Any]]:
        binaries = [
            binary for bins in _maturin_binaries(root).values() for binary in bins
        ]
        if not binaries:
            return []
        flat_raws = (
            sorted((root / PROFRAW_REL).glob("*.profraw"), key=lambda p: p.as_posix())
            if (root / PROFRAW_REL).is_dir()
            else []
        )
        items_root = root / ITEM_COVERAGE_ROOT
        item_groups: list[tuple[str, list[Path]]] = []
        if items_root.is_dir():
            by_dir: dict[Path, list[Path]] = {}
            for path in sorted(
                items_root.glob("*/rust-*.profraw"), key=lambda p: p.as_posix()
            ):
                by_dir.setdefault(path.parent, []).append(path)
            for cov_dir, paths in by_dir.items():
                marker = cov_dir / "item.txt"
                ctx = marker.read_text("utf-8").strip() if marker.is_file() else ""
                item_groups.append((ctx, paths))
        if not flat_raws and not item_groups:
            return []

        profdata_bin = _resolve_llvm_tool(root, "llvm-profdata", required=True)
        cov_bin = _resolve_llvm_tool(root, "llvm-cov", required=True)
        cxxfilt_bin = _resolve_llvm_tool(root, "llvm-cxxfilt", required=False)
        assert profdata_bin is not None and cov_bin is not None

        combined: dict[str, coverage.Reading] = {}
        if flat_raws:
            for name, rd in _merge_and_export(
                root, profdata_bin, cov_bin, cxxfilt_bin, flat_raws, binaries
            ).items():
                combined.setdefault(name, coverage.Reading()).add(rd)
        for ctx, paths in item_groups:
            for name, rd in _merge_and_export(
                root,
                profdata_bin,
                cov_bin,
                cxxfilt_bin,
                paths,
                binaries,
                context_name=ctx,
            ).items():
                combined.setdefault(name, coverage.Reading()).add(rd)
        return [coverage.build_part(root, ".", combined, "llvm")]


def llvm_filters(package: Any) -> tuple[Callable[[str], str], ...]:
    """Answer ``coverage.llvm-filters`` with `_strip_pyo3_pymethod_stubs`."""
    del package
    return (_strip_pyo3_pymethod_stubs,)


def measurers(root: Path | str = ".") -> dict[str, MaturinLlvm]:
    """Answer ``coverage.measurers`` with `MaturinLlvm`."""
    del root
    return {"maturin": MaturinLlvm(contextvars.copy_context())}
