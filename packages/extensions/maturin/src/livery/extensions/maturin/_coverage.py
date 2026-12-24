"""Combined LLVM coverage collection for ``maturin`` modules under ``pytest``."""

from __future__ import annotations

import functools
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import livery.extensions.coverage as coverage
import livery.footman as footman
from livery.extensions.maturin._ci import holds_maturin
from livery.extensions.maturin._editable import compiled_extensions
from livery.footman import fail
from livery.workshop import (
    Package,
    discover_packages,
    tool_receipts,
    undeployed,
)

#: Workspace-relative dir where ``maturin`` ``.profraw`` files land under ``pytest``.
PROFRAW_REL = Path(".workshop") / "coverage" / "maturin-profraw"

#: Per-item pytest coverage directory (mirrors ``pytest._coverage.ITEM_COVERAGE_ROOT``).
ITEM_COVERAGE_ROOT = Path(".workshop") / "coverage" / "items"


def _item_slug(item: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", item)


def _resolve_llvm_tool(
    root: Path, binary: str, *, required: bool = True
) -> Path | None:
    """Resolve *binary* from the ``llvm_tools`` receipt or ``PATH``."""
    exe_names = (f"{binary}.exe", binary) if sys.platform == "win32" else (binary,)
    try:
        receipt = tool_receipts(root).get("llvm_tools")
    except ValueError:
        receipt = None
    if receipt is not None:
        search_dirs = [
            *(Path(entry) for entry in receipt.paths),
            Path(receipt.tool_dir),
            Path(receipt.tool_dir) / "bin",
        ]
        for directory in search_dirs:
            for name in exe_names:
                candidate = directory / name
                if candidate.is_file():
                    return candidate.resolve()
    found = shutil.which(binary)
    if found is not None:
        return Path(found).resolve()
    if required:
        undeployed("llvm_tools")
    return None


def test_env(
    root: Path, packages: tuple[Package, ...], measured: bool
) -> dict[str, str]:
    """Arm ``LLVM_PROFILE_FILE`` for measured ``pytest`` with ``maturin``."""
    if not measured:
        return {}
    has_maturin = any(holds_maturin(pkg) for pkg in packages) or (
        (root / "workshop.toml").is_file()
        and any(holds_maturin(pkg) for pkg in discover_packages(root))
    )
    if not has_maturin:
        return {}
    profraw_dir = root / PROFRAW_REL
    shutil.rmtree(profraw_dir, ignore_errors=True)
    profraw_dir.mkdir(parents=True, exist_ok=True)
    return {"LLVM_PROFILE_FILE": str(profraw_dir / "%p-%m.profraw")}


def test_env_provider(
    root: Path,
) -> tuple[Callable[[Path, tuple[Package, ...], bool], Mapping[str, str]], ...]:
    """Answer ``python.test.env`` with `test_env`."""
    del root
    return (test_env,)


def _run_cxxfilt(cxxfilt_bin: Path, names: list[str]) -> list[str]:
    res = footman.run(
        [str(cxxfilt_bin), "-n"],
        input="\n".join(names) + "\n",
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        return names
    return list((res.stdout or "").splitlines())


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
    with tempfile.TemporaryDirectory(prefix="livery-maturin-cov-") as tmp_dir:
        profdata = Path(tmp_dir) / "merged.profdata"
        merge_res = footman.run(
            [
                str(profdata_bin),
                "merge",
                "-sparse",
                *(str(p) for p in raws),
                "-o",
                str(profdata),
            ],
            cwd=root,
            nofail=True,
            recorded=False,
        )
        if merge_res.code != 0:
            detail = f"{merge_res.stdout or ''}{merge_res.stderr or ''}".strip()
            fail(f"llvm-profdata merge exited {merge_res.code}:\n{detail}")

        cmd = [
            str(cov_bin),
            "export",
            "-format=text",
            f"-instr-profile={profdata}",
            str(binaries[0]),
            *(arg for extra in binaries[1:] for arg in ("-object", str(extra))),
        ]
        exp_res = footman.run(cmd, cwd=root, nofail=True, recorded=False)
        if exp_res.code != 0:
            detail = f"{exp_res.stdout or ''}{exp_res.stderr or ''}".strip()
            fail(f"llvm-cov export exited {exp_res.code}:\n{detail}")

    readings = coverage.from_llvm_json(exp_res.stdout or "")
    demangler = (
        functools.partial(_run_cxxfilt, cxxfilt_bin)
        if cxxfilt_bin is not None
        else None
    )
    coverage.demangle(readings, demangler)
    rel = coverage.relativise(readings, root)
    if context_name:
        for reading in rel.values():
            reading.add_context(context_name)
    return rel


def _maturin_binaries(root: Path) -> dict[str, tuple[Path, ...]]:
    """Map each ``maturin`` package path in *root* to its compiled binaries."""
    if not (root / "workshop.toml").is_file():
        return {}
    out: dict[str, tuple[Path, ...]] = {}
    for pkg in discover_packages(root):
        if holds_maturin(pkg):
            bins = compiled_extensions(pkg)
            if bins:
                out[pkg.path] = bins
    return out


class MaturinLlvm:
    """Reduce ``maturin`` LLVM ``.profraw`` traces under ``pytest`` into parts."""

    def leg(
        self, root: Path, units: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        """Reduce check-leg ``.profraw`` files to one part per requested *unit*."""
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


def measurers(root: Path) -> dict[str, MaturinLlvm]:
    """Answer ``coverage.measurers`` with `MaturinLlvm`."""
    del root
    return {"maturin": MaturinLlvm()}
