"""nextest gate step, JUnit timing parser, Rust coverage, and config renderer."""

from __future__ import annotations

import functools
import json
import os
import shutil
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import livery.extensions.rust as rust
import livery.footman as footman
from livery.extensions.coverage import (
    Reading,
    demangle,
    demangle_rust_symbol,
    from_llvm_json,
    relativise,
    remove_parts,
    within,
    write_part,
)
from livery.footman import fail
from livery.workshop import (
    Package,
    PhaseContext,
    ci_run,
    contributions_for,
    leave_leg_file,
    mark_unit_skipped,
    scoped_packages,
    tool_receipts,
    undeployed,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

#: Preserved repository-owned config region in ``.config/nextest.toml``.
CONFIG_REGION = (
    "# -- workshop: region config, yours to edit; the render keeps it --\n"
    "# -- workshop: end config --\n"
)

#: Relative path of the nextest JUnit XML report emitted by the default profile.
JUNIT_REL = Path("target") / "nextest" / "default" / "junit.xml"

#: Relative path of the parsed per-testcase timings output.
TIMINGS_REL = Path(".workshop") / "nextest" / "timings.json"

#: Leg spool filename folded across sharded CI legs via ``ci.fold``.
LEG_TIMINGS_FILE = "nextest-timings.json"

#: Workspace-relative directory where Rust coverage ``.profraw`` files land.
PROFRAW_REL = Path(".workshop") / "coverage" / "rust-profraw"


@dataclass(frozen=True)
class _TestSuite:
    """One compiled test executable reported by ``cargo nextest list``."""

    package: Package
    kind: str
    binary_name: str
    binary_path: Path
    testcases: tuple[str, ...]


def render_nextest_toml(root: Path) -> str:
    """Render ``.config/nextest.toml`` preserving its repository-owned config region."""
    from livery.workshop import generated_header

    del root
    header = generated_header("#")
    return f'{header}[profile.default.junit]\npath = "junit.xml"\n\n{CONFIG_REGION}'


def _resolve_cargo_nextest(root: Path) -> Path:
    exe_names = (
        ("cargo-nextest.exe", "cargo-nextest")
        if sys.platform == "win32"
        else ("cargo-nextest",)
    )
    try:
        receipt = tool_receipts(root).get("cargo_nextest")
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
    found = shutil.which("cargo-nextest")
    if found is None:
        undeployed("cargo_nextest")
    return Path(found).resolve()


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


def _coverage_active(root: Path) -> bool:
    """Whether ``nextest`` contributes coverage measurement in *root*."""
    if not (root / "workshop.toml").is_file():
        return False
    return "nextest" in contributions_for("coverage", root)


def _append_flag(env: dict[str, str], var: str, flag: str) -> None:
    """Append *flag* to *var* in *env* unless already present."""
    existing = env.get(var, "").strip()
    if flag not in existing:
        env[var] = f"{existing} {flag}".strip()


def _rust_and_llvm_versions(root: Path) -> tuple[str, str, str]:
    """Return ``(rust_ver, rust_llvm_ver, llvm_tools_ver)`` from receipts."""
    try:
        receipts = tool_receipts(root)
    except ValueError:
        receipts = {}
    tc = rust.read_toolchain_receipt(root)
    rust_receipt = receipts.get("rust")
    llvm_receipt = receipts.get("llvm_tools")
    rust_ver = (rust_receipt.version if rust_receipt is not None else "") or (
        tc.version if tc is not None else ""
    )
    rust_llvm_ver = tc.llvm_version if tc is not None else ""
    llvm_ver = llvm_receipt.version if llvm_receipt is not None else ""
    return rust_ver, rust_llvm_ver, llvm_ver


def _format_rust_desc(rust_ver: str, rust_llvm_ver: str) -> str:
    if rust_ver and rust_llvm_ver:
        return f"{rust_ver} (LLVM {rust_llvm_ver})"
    return rust_ver or "unknown"


def _check_llvm_rust_compatibility(root: Path) -> None:
    """Refuse when ``rust`` and ``llvm_tools`` receipts pin mismatched versions."""
    rust_ver, rust_llvm_ver, llvm_ver = _rust_and_llvm_versions(root)
    if rust_ver and llvm_ver and rust_ver != llvm_ver:
        rust_desc = _format_rust_desc(rust_ver, rust_llvm_ver)
        fail(
            f"LLVM / Rust version mismatch: rust toolchain is {rust_desc}"
            f" while llvm_tools is {llvm_ver}; pin both to the same version"
            f" in toolroom.lock and re-run `{footman.prog()} sync`"
        )


def _profdata_mismatch_refusal(root: Path, code: int, detail: str) -> NoReturn:
    """Fail naming both ``rust`` and ``llvm_tools`` versions when ``merge`` fails."""
    rust_ver, rust_llvm_ver, llvm_ver = _rust_and_llvm_versions(root)
    rust_desc = _format_rust_desc(rust_ver, rust_llvm_ver)
    llvm_desc = llvm_ver or "unknown"
    fail(
        f"llvm-profdata merge exited {code} (profile format or version mismatch"
        f" between rust {rust_desc} and llvm_tools {llvm_desc}):\n{detail}"
    )


def _parse_junit_timings(junit_path: Path) -> dict[str, Any]:
    """Parse JUnit XML testcases into sorted per-testcase durations in seconds."""
    tests: dict[str, float] = {}
    try:
        tree = ET.parse(junit_path)
    except (ET.ParseError, OSError):
        return {"total_seconds": 0.0, "tests": {}}
    root_el = tree.getroot()
    for case in root_el.iter("testcase"):
        name = case.attrib.get("name", "").strip()
        if not name:
            continue
        cls = case.attrib.get("classname", "").strip()
        key = f"{cls}::{name}" if cls else name
        raw_time = case.attrib.get("time", "0")
        try:
            seconds = max(0.0, float(raw_time))
        except ValueError:
            seconds = 0.0
        tests[key] = round(tests.get(key, 0.0) + seconds, 6)
    total = round(sum(tests.values()), 6)
    return {"total_seconds": total, "tests": dict(sorted(tests.items()))}


def fold_timings(shards: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Fold ``nextest-timings.json`` leg files across a platform's shards."""
    merged: dict[str, float] = {}
    for entry in shards:
        raw_tests = entry.get("tests")
        if isinstance(raw_tests, dict):
            for key, seconds in raw_tests.items():
                if isinstance(seconds, int | float) and not isinstance(seconds, bool):
                    merged[str(key)] = round(
                        merged.get(str(key), 0.0) + float(seconds), 6
                    )
    return {
        "total_seconds": round(sum(merged.values()), 6),
        "tests": dict(sorted(merged.items())),
    }


def fold_outputs(
    root: Path,
) -> dict[str, Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Any]]]:
    """Answer ``ci.fold`` for ``nextest-timings.json``."""
    del root
    return {LEG_TIMINGS_FILE: fold_timings}


def _crates_for(packages: Sequence[Package]) -> tuple[str, ...]:
    """Resolve deduplicated Cargo crate names owned by *packages*."""
    found: list[str] = []
    for package in packages:
        found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def _lib_crates_for(packages: Sequence[Package]) -> tuple[str, ...]:
    """Resolve Cargo crate names among *packages* that expose a library target."""
    found: list[str] = []
    for package in packages:
        crates_dir = package.directory / "crates"
        if crates_dir.is_dir() and not (package.directory / "Cargo.toml").is_file():
            for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
                if child.is_dir() and (child / "Cargo.toml").is_file():
                    sub_pkg = Package(
                        directory=child,
                        path=f"{package.path}/crates/{child.name}",
                        name=child.name,
                        depends=(),
                        extensions=("rust",),
                    )
                    if rust.has_lib_target(sub_pkg):
                        found.append(rust.crate_name_of(sub_pkg))
        elif rust.has_lib_target(package):
            found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def _crate_to_package(packages: Sequence[Package]) -> dict[str, Package]:
    """Map every Cargo crate name owned by *packages* back to its workshop package."""
    mapping: dict[str, Package] = {}
    for package in packages:
        for crate in rust.crate_names_of(package):
            mapping[crate] = package
    return mapping


def _list_test_suites(
    root: Path,
    cargo: Path,
    pkg_flags: Sequence[str],
    env: dict[str, str],
    crate_map: Mapping[str, Package],
) -> list[_TestSuite]:
    """Collect compiled test suites via ``cargo nextest list``."""
    cmd = [
        str(cargo),
        "nextest",
        "list",
        "--locked",
        "--message-format",
        "json",
        *pkg_flags,
    ]
    res = footman.run(cmd, cwd=root, env=env, nofail=True, recorded=False)
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo nextest list exited {res.code}:\n{detail}")
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError as error:
        fail(f"cargo nextest list printed invalid JSON ({error})")
    raw_suites = data.get("rust-suites") if isinstance(data, dict) else None
    if not isinstance(raw_suites, dict):
        return []
    suites: list[_TestSuite] = []
    for entry in raw_suites.values():
        if not isinstance(entry, dict):
            continue
        pkg_name = str(entry.get("package-name", ""))
        package = crate_map.get(pkg_name)
        bin_raw = str(entry.get("binary-path", ""))
        if package is None or not bin_raw:
            continue
        bin_path = Path(bin_raw)
        if not bin_path.is_file():
            continue
        raw_cases = entry.get("testcases")
        cases = (
            tuple(sorted(str(name) for name in raw_cases))
            if isinstance(raw_cases, dict)
            else ()
        )
        suites.append(
            _TestSuite(
                package=package,
                kind=str(entry.get("kind", "")),
                binary_name=str(entry.get("binary-name", "")),
                binary_path=bin_path,
                testcases=cases,
            )
        )
    return suites


def _merge_profraws(
    root: Path,
    profdata_bin: Path,
    raws: Sequence[Path],
    output: Path,
) -> Path:
    """Merge *raws* into *output* via ``llvm-profdata merge -sparse``."""
    cmd = [
        str(profdata_bin),
        "merge",
        "-sparse",
        *(str(path) for path in raws),
        "-o",
        str(output),
    ]
    res = footman.run(cmd, cwd=root, nofail=True, recorded=False)
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        _profdata_mismatch_refusal(root, res.code, detail)
    return output


def _profdata_functions(
    root: Path, profdata_bin: Path, profdata_path: Path
) -> set[str]:
    """Return demangled function names recorded in *profdata_path*."""
    cmd = [str(profdata_bin), "show", "--all-functions", str(profdata_path)]
    res = footman.run(cmd, cwd=root, nofail=True, recorded=False)
    if res.code != 0:
        return set()
    names: set[str] = set()
    for line in (res.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped.endswith(":") or stripped == "Counters:":
            continue
        raw_name = stripped[:-1].strip()
        if ":" in raw_name and "::" not in raw_name:
            raw_name = raw_name.rpartition(":")[2]
        if raw_name:
            names.add(demangle_rust_symbol(raw_name))
    return names


def _match_profdatas_to_suites(
    root: Path,
    profdata_bin: Path,
    profdatas: Sequence[Path],
    suites: Sequence[_TestSuite],
) -> list[tuple[_TestSuite, Path]]:
    """Pair each merged ``.profdata`` with the test executable that produced it."""
    if not profdatas or not suites:
        return []
    if len(profdatas) == 1 and len(suites) == 1:
        return [(suites[0], profdatas[0])]

    fn_sets = {
        path: _profdata_functions(root, profdata_bin, path) for path in profdatas
    }
    scored: list[tuple[tuple[int, int], int, int]] = []
    for p_idx, path in enumerate(profdatas):
        funcs = fn_sets[path]
        for s_idx, suite in enumerate(suites):
            crate_ident = suite.binary_name.replace("-", "_")
            prefix = f"{crate_ident}::"
            tc_hits = sum(
                1
                for tc in suite.testcases
                if f"{prefix}{tc}" in funcs
                or any(fn.startswith(prefix) and fn.endswith(f"::{tc}") for fn in funcs)
            )
            prefix_hits = sum(1 for fn in funcs if fn.startswith(prefix))
            scored.append(((tc_hits, prefix_hits), p_idx, s_idx))
    scored.sort(key=lambda item: (-item[0][0], -item[0][1], item[1], item[2]))
    used_p: set[int] = set()
    used_s: set[int] = set()
    matched: list[tuple[_TestSuite, Path]] = []
    for _, p_idx, s_idx in scored:
        if p_idx in used_p or s_idx in used_s:
            continue
        used_p.add(p_idx)
        used_s.add(s_idx)
        matched.append((suites[s_idx], profdatas[p_idx]))
    return matched


def _run_cxxfilt(cxxfilt_bin: Path, names: list[str]) -> list[str]:
    """Demangle *names* via ``llvm-cxxfilt -n`` on stdin."""
    res = footman.run(
        [str(cxxfilt_bin), "-n"],
        input="\n".join(names) + "\n",
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        return names
    return list((res.stdout or "").splitlines())


def _export_suite_readings(
    root: Path,
    cov_bin: Path,
    cxxfilt_bin: Path | None,
    suite: _TestSuite,
    profdata_path: Path,
) -> dict[str, Reading]:
    """Export one binary's coverage via ``llvm-cov export`` and attach its context."""
    cmd = [
        str(cov_bin),
        "export",
        "-format=text",
        f"-instr-profile={profdata_path}",
        str(suite.binary_path),
    ]
    res = footman.run(cmd, cwd=root, nofail=True, recorded=False)
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(
            f"llvm-cov export exited {res.code} on {suite.binary_path.name}:\n{detail}"
        )
    readings = from_llvm_json(res.stdout or "")
    demangler = (
        functools.partial(_run_cxxfilt, cxxfilt_bin)
        if cxxfilt_bin is not None
        else None
    )
    demangle(readings, demangler)
    if suite.kind == "test":
        context_name = f"tests/{suite.binary_name}"
        for reading in readings.values():
            reading.add_context(context_name)
    return readings


def _collect_rust_coverage(
    root: Path,
    scoped: Sequence[Package],
    cargo: Path,
    pkg_flags: Sequence[str],
    env: dict[str, str],
    profraw_dir: Path,
    doc_profraw_dir: Path,
    profdata_bin: Path,
    cov_bin: Path,
    cxxfilt_bin: Path | None,
) -> None:
    """Merge ``.profraw`` files per binary, export via ``llvm-cov``, and write parts."""
    crate_map = _crate_to_package(scoped)
    suites = _list_test_suites(root, cargo, pkg_flags, env, crate_map)
    raws = sorted(profraw_dir.glob("*.profraw"))
    doc_raws = (
        sorted(doc_profraw_dir.glob("*.profraw")) if doc_profraw_dir.is_dir() else []
    )

    by_sig: dict[str, list[Path]] = {}
    for raw in raws:
        sig = raw.stem.rpartition("-")[2] if "-" in raw.stem else raw.stem
        by_sig.setdefault(sig, []).append(raw)

    profdatas = [
        _merge_profraws(root, profdata_bin, files, profraw_dir / f"{sig}.profdata")
        for sig, files in sorted(by_sig.items())
    ]

    if not profdatas and not doc_raws:
        if any(suite.testcases for suite in suites):
            fail(
                "cargo nextest run left no .profraw under"
                f" {PROFRAW_REL.as_posix()}; verify -C instrument-coverage is active"
            )
        for pkg in scoped:
            write_part(root, pkg.path, {}, "llvm")
            print(f"  {pkg.name}: coverage: 0 file(s) measured by llvm-cov")
        return

    matched = _match_profdatas_to_suites(root, profdata_bin, profdatas, suites)
    if doc_raws:
        matched_lib_pkgs = {
            suite.package.path for suite, _ in matched if suite.kind == "lib"
        }
        updated: list[tuple[_TestSuite, Path]] = []
        for suite, profdata_path in matched:
            if suite.kind == "lib":
                combined = profdata_path.with_name(
                    f"{profdata_path.stem}-with-doc.profdata"
                )
                _merge_profraws(
                    root, profdata_bin, [profdata_path, *doc_raws], combined
                )
                updated.append((suite, combined))
            else:
                updated.append((suite, profdata_path))
        for suite in suites:
            if suite.kind == "lib" and suite.package.path not in matched_lib_pkgs:
                doc_profdata = profraw_dir / f"doctests-{suite.binary_name}.profdata"
                _merge_profraws(root, profdata_bin, doc_raws, doc_profdata)
                updated.append((suite, doc_profdata))
        matched = updated

    pkg_readings: dict[str, dict[str, Reading]] = {}
    for suite, profdata_path in matched:
        readings = _export_suite_readings(
            root, cov_bin, cxxfilt_bin, suite, profdata_path
        )
        bucket = pkg_readings.setdefault(suite.package.path, {})
        for filename, reading in readings.items():
            bucket.setdefault(filename, Reading()).add(reading)

    for pkg in scoped:
        kept = within(relativise(pkg_readings.get(pkg.path, {}), root), pkg)
        write_part(root, pkg.path, kept, "llvm")
        print(f"  {pkg.name}: coverage: {len(kept)} file(s) measured by llvm-cov")


def run_nextest(ctx: PhaseContext) -> None:
    """Run ``cargo nextest run --locked`` and library doctests over scoped packages."""
    scoped = scoped_packages(ctx, "test.nextest")
    if not scoped:
        mark_unit_skipped()
        return
    crates = _crates_for(scoped)
    cargo = rust.resolve_rust_tool(ctx.root, "cargo")
    nextest_bin = _resolve_cargo_nextest(ctx.root)
    env = rust.rust_env(ctx.root)
    nextest_dir = str(nextest_bin.parent)
    current_path = env.get("PATH", "")
    path_parts = [part for part in current_path.split(os.pathsep) if part]
    if nextest_dir not in path_parts:
        env["PATH"] = os.pathsep.join([nextest_dir, *path_parts])

    measured = _coverage_active(ctx.root)
    profraw_dir = ctx.root / PROFRAW_REL
    doc_profraw_dir = profraw_dir / "doctests"
    profdata_bin: Path | None = None
    cov_bin: Path | None = None
    cxxfilt_bin: Path | None = None
    if measured:
        _check_llvm_rust_compatibility(ctx.root)
        profdata_bin = _resolve_llvm_tool(ctx.root, "llvm-profdata", required=True)
        cov_bin = _resolve_llvm_tool(ctx.root, "llvm-cov", required=True)
        cxxfilt_bin = _resolve_llvm_tool(ctx.root, "llvm-cxxfilt", required=False)
        for pkg in scoped:
            remove_parts(ctx.root, pkg.path)
        shutil.rmtree(profraw_dir, ignore_errors=True)
        profraw_dir.mkdir(parents=True, exist_ok=True)
        _append_flag(env, "RUSTFLAGS", "-C instrument-coverage")
        env["LLVM_PROFILE_FILE"] = str(profraw_dir / "%p-%m.profraw")

    pkg_flags = [arg for crate in crates for arg in ("-p", crate)]
    unstable = rust.cargo_unstable_cli_args(ctx.root)
    partition = (
        ("--partition", f"hash:{ctx.shard.index}/{ctx.shard.count}")
        if ctx.shard.count > 1
        else ()
    )
    cmd = [
        str(cargo),
        *unstable,
        "nextest",
        "run",
        "--locked",
        "--no-tests=pass",
        *pkg_flags,
        *partition,
        *ctx.arguments,
    ]
    res = footman.run(
        cmd,
        cwd=ctx.root,
        env=env,
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo nextest run exited {res.code}:\n{detail}")

    junit_path = ctx.root / JUNIT_REL
    timings_payload: dict[str, Any] = {"total_seconds": 0.0, "tests": {}}
    if junit_path.is_file():
        timings_payload = _parse_junit_timings(junit_path)
        timings_dest = ctx.root / TIMINGS_REL
        timings_dest.parent.mkdir(parents=True, exist_ok=True)
        timings_dest.write_text(
            json.dumps(timings_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    if ci_run() is not None:
        leave_leg_file(ctx.root, LEG_TIMINGS_FILE, timings_payload)

    if ctx.shard.index == 1:
        lib_crates = _lib_crates_for(scoped)
        if lib_crates:
            doc_flags = [arg for crate in lib_crates for arg in ("-p", crate)]
            doc_cmd = [str(cargo), *unstable, "test", "--doc", "--locked", *doc_flags]
            doc_env = dict(env)
            if measured:
                doc_profraw_dir.mkdir(parents=True, exist_ok=True)
                _append_flag(doc_env, "RUSTDOCFLAGS", "-C instrument-coverage")
                doc_env["LLVM_PROFILE_FILE"] = str(doc_profraw_dir / "%p-%m.profraw")
            doc_res = footman.run(
                doc_cmd,
                cwd=ctx.root,
                env=doc_env,
                nofail=True,
                recorded=False,
            )
            if doc_res.code != 0:
                doc_detail = f"{doc_res.stdout or ''}{doc_res.stderr or ''}".strip()
                fail(f"cargo test --doc exited {doc_res.code}:\n{doc_detail}")

    if measured:
        assert profdata_bin is not None and cov_bin is not None
        _collect_rust_coverage(
            ctx.root,
            scoped,
            cargo,
            pkg_flags,
            env,
            profraw_dir,
            doc_profraw_dir,
            profdata_bin,
            cov_bin,
            cxxfilt_bin,
        )
