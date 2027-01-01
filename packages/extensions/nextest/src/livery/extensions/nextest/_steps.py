"""nextest gate step, JUnit timing parser, Rust coverage, and config renderer."""

from __future__ import annotations

import functools
import json
import os
import shutil
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, cast

import livery.extensions.rust as rust
import livery.footman as footman
from livery.extensions.coverage import (
    Reading,
    build_part,
    demangle,
    demangle_rust_symbol,
    from_llvm_json,
    relativise,
    remove_parts,
    stored_part,
    within,
    write_part,
)
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    ExecResult,
    StepInput,
    UnitResult,
    answer,
    generated_header,
)
from livery.workshop_sdk import (
    exec as sdk_exec,
)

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
class _RustPkg:
    directory: Path
    path: str
    name: str
    extensions: tuple[str, ...]
    root: Path
    member: str
    depends: tuple[Any, ...] = ()


def _pkg_from_data(root: Path, item: Mapping[str, Any]) -> _RustPkg:
    rel = str(item.get("path") or ".")
    pkg_dir = root if rel == "." else root / rel
    raw_exts = item.get("extensions")
    exts = (
        tuple(str(e) for e in raw_exts)
        if isinstance(raw_exts, (list, tuple))
        else ("rust",)
    )
    meta = item.get("metadata")
    member = (
        str(meta.get("member") or Path(rel).name)
        if isinstance(meta, Mapping)
        else Path(rel).name
    )
    return _RustPkg(
        directory=pkg_dir,
        path="" if rel == "." else rel,
        name=str(item.get("name") or member),
        extensions=exts,
        root=root,
        member=member,
    )


@dataclass(frozen=True)
class _TestSuite:
    """One compiled test executable reported by ``cargo nextest list``."""

    package: Any
    kind: str
    binary_name: str
    binary_path: Path
    testcases: tuple[str, ...]


def _exec_cmd(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    stdin: str | None = None,
) -> ExecResult:
    return sdk_exec(
        ExecRequest(
            tuple(argv),
            env=env or {},
            stdin=stdin.encode("utf-8") if stdin is not None else b"",
        )
    )


def _tool_versions() -> Mapping[str, str]:
    raw = cast("Mapping[str, object]", answer("workshop.tool-versions"))
    return {k: str(v) for k, v in raw.items()}


def _in_ci_run() -> bool:
    raw = answer("workshop.ci-context")
    return isinstance(raw, Mapping) and raw.get("run") is not None


def render_nextest_toml(root: Path) -> str:
    """Render ``.config/nextest.toml`` preserving its repository-owned config region."""
    del root
    header = generated_header("#")
    return f'{header}[profile.default.junit]\npath = "junit.xml"\n\n{CONFIG_REGION}'


def _resolve_cargo_nextest(root: Path) -> Path:
    del root
    found = answer("workshop.tool-path:cargo_nextest:cargo-nextest")
    if not isinstance(found, str) or not found:
        fail(f"cargo_nextest is not on PATH; run `{footman.prog()} sync`")
    return Path(found).resolve()


def _resolve_llvm_tool(
    root: Path, binary: str, *, required: bool = True
) -> Path | None:
    """Resolve *binary* strictly from the ``llvm_tools`` receipt."""
    del root
    found = answer(f"workshop.tool-path:llvm_tools:{binary}")
    if isinstance(found, str) and found:
        return Path(found).resolve()
    if required:
        fail(f"llvm_tools is not on PATH; run `{footman.prog()} sync`")
    return None


def _coverage_active(root: Path) -> bool:
    """Whether ``nextest`` contributes coverage measurement in *root*."""
    if not (root / "workshop.toml").is_file():
        return False
    contribs = answer("workshop.contributions-for:coverage")
    return isinstance(contribs, list) and "nextest" in contribs


def _append_flag(env: dict[str, str], var: str, flag: str) -> None:
    """Append *flag* to *var* in *env* unless already present."""
    existing = env.get(var, "").strip()
    if flag not in existing:
        env[var] = f"{existing} {flag}".strip()


def _rust_and_llvm_versions(root: Path) -> tuple[str, str, str]:
    """Return ``(rust_ver, rust_llvm_ver, llvm_tools_ver)`` from receipts."""
    versions = _tool_versions()
    tc = rust.read_toolchain_receipt(root)
    rust_ver = versions.get("rust", "") or (tc.version if tc is not None else "")
    rust_llvm_ver = tc.llvm_version if tc is not None else ""
    llvm_ver = versions.get("llvm_tools", "")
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


def _crates_for(packages: Sequence[Any]) -> tuple[str, ...]:
    """Resolve deduplicated Cargo crate names owned by *packages*."""
    found: list[str] = []
    for package in packages:
        found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def _lib_crates_for(root: Path, packages: Sequence[Any]) -> tuple[str, ...]:
    """Resolve Cargo crate names among *packages* that expose a library target."""
    found: list[str] = []
    for package in packages:
        crates_dir = package.directory / "crates"
        if crates_dir.is_dir() and not (package.directory / "Cargo.toml").is_file():
            for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
                if child.is_dir() and (child / "Cargo.toml").is_file():
                    sub_pkg = _RustPkg(
                        directory=child,
                        path=f"{package.path}/crates/{child.name}",
                        name=child.name,
                        extensions=("rust",),
                        root=root,
                        member=child.name,
                    )
                    if rust.has_lib_target(cast("Any", sub_pkg)):
                        found.append(rust.crate_name_of(cast("Any", sub_pkg)))
        elif rust.has_lib_target(package):
            found.extend(rust.crate_names_of(package))
    return tuple(dict.fromkeys(found))


def _crate_to_package(packages: Sequence[Any]) -> dict[str, Any]:
    """Map every Cargo crate name owned by *packages* back to its workshop package."""
    mapping: dict[str, Any] = {}
    for package in packages:
        for crate in rust.crate_names_of(package):
            mapping[crate] = package
    return mapping


def _testcase_selected(meta: Any) -> bool:
    """Whether a ``cargo nextest list`` testcase entry executes on this shard."""
    if not isinstance(meta, dict):
        return True
    if meta.get("ignored", False):
        return False
    fmatch = meta.get("filter-match")
    return not isinstance(fmatch, dict) or fmatch.get("status") == "matches"


def _list_test_suites(
    root: Path,
    cargo: Path,
    pkg_flags: Sequence[str],
    env: dict[str, str],
    crate_map: Mapping[str, Any],
    partition: Sequence[str] = (),
) -> list[_TestSuite]:
    """Collect compiled test suites via ``cargo nextest list``."""
    del root
    cmd = [
        str(cargo),
        "nextest",
        "list",
        "--locked",
        "--message-format",
        "json",
        *pkg_flags,
        *partition,
    ]
    res = _exec_cmd(cmd, env=env)
    if res.exit_code != 0:
        detail = f"{res.stdout_text}{res.stderr_text}".strip()
        fail(f"cargo nextest list exited {res.exit_code}:\n{detail}")
    try:
        data = json.loads(res.stdout_text or "{}")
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
            tuple(
                sorted(
                    str(name)
                    for name, meta in raw_cases.items()
                    if _testcase_selected(meta)
                )
            )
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
    res = _exec_cmd(cmd)
    if res.exit_code != 0:
        detail = f"{res.stdout_text}{res.stderr_text}".strip()
        _profdata_mismatch_refusal(root, res.exit_code, detail)
    return output


def _profdata_functions(
    root: Path, profdata_bin: Path, profdata_path: Path
) -> set[str]:
    """Return demangled function names recorded in *profdata_path*."""
    del root
    cmd = [str(profdata_bin), "show", "--all-functions", str(profdata_path)]
    res = _exec_cmd(cmd)
    if res.exit_code != 0:
        return set()
    names: set[str] = set()
    for line in res.stdout_text.splitlines():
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
    res = _exec_cmd([str(cxxfilt_bin), "-n"], stdin="\n".join(names) + "\n")
    if res.exit_code != 0:
        return names
    return list(res.stdout_text.splitlines())


def _export_suite_readings(
    root: Path,
    cov_bin: Path,
    cxxfilt_bin: Path | None,
    suite: _TestSuite,
    profdata_path: Path,
) -> dict[str, Reading]:
    """Export one binary's coverage via ``llvm-cov export`` and attach its context."""
    del root
    cmd = [
        str(cov_bin),
        "export",
        "-format=text",
        f"-instr-profile={profdata_path}",
        str(suite.binary_path),
    ]
    res = _exec_cmd(cmd)
    if res.exit_code != 0:
        detail = f"{res.stdout_text}{res.stderr_text}".strip()
        fail(
            f"llvm-cov export exited {res.exit_code}"
            f" on {suite.binary_path.name}:\n{detail}"
        )
    readings = from_llvm_json(res.stdout_text, package=suite.package)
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
    scoped: Sequence[Any],
    cargo: Path,
    pkg_flags: Sequence[str],
    env: dict[str, str],
    profraw_dir: Path,
    doc_profraw_dir: Path,
    profdata_bin: Path,
    cov_bin: Path,
    cxxfilt_bin: Path | None,
    partition: Sequence[str] = (),
) -> dict[str, bytes]:
    """Merge ``.profraw`` files per binary, export via ``llvm-cov``, and write parts."""
    crate_map = _crate_to_package(scoped)
    suites = _list_test_suites(root, cargo, pkg_flags, env, crate_map, partition)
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
        empty_parts: dict[str, bytes] = {}
        for pkg in scoped:
            write_part(root, pkg.path, {}, "llvm")
            raw_empty = build_part(root, pkg.path, {}, "llvm")
            empty_parts[pkg.path] = stored_part(raw_empty, source=pkg.path)
            print(f"  {pkg.name}: coverage: 0 file(s) measured by llvm-cov")
        return empty_parts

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

    out_parts: dict[str, bytes] = {}
    for pkg in scoped:
        kept = within(relativise(pkg_readings.get(pkg.path, {}), root), pkg)
        write_part(root, pkg.path, kept, "llvm")
        raw_part = build_part(root, pkg.path, kept, "llvm")
        out_parts[pkg.path] = stored_part(raw_part, source=pkg.path)
        print(f"  {pkg.name}: coverage: {len(kept)} file(s) measured by llvm-cov")
    return out_parts


def _scoped_crates(root: Path, step: StepInput) -> tuple[_RustPkg, ...]:
    """Read the step's packages that own a crate.

    The workspace's own tests hold the root's extensions, so they are in
    the step's scope while the root lists rust, and they own no crate.
    """
    raw_scoped = step.config.get("scoped_packages")
    scoped = (
        _pkg_from_data(root, item)
        for item in (raw_scoped if isinstance(raw_scoped, list) else ())
        if isinstance(item, Mapping)
    )
    return tuple(
        pkg
        for pkg in scoped
        if (pkg.directory / "Cargo.toml").is_file()
        or any(pkg.directory.glob("crates/*/Cargo.toml"))
    )


def discover_nextest_units(step: StepInput) -> tuple[str, ...]:
    """Enumerate scoped Rust package suite units for ``test.nextest``."""
    root = Path(str(answer("workshop.workspace-dir")))
    scoped = _scoped_crates(root, step)
    return tuple(pkg.path for pkg in scoped if pkg.path)


def run_nextest(step: StepInput) -> tuple[UnitResult, ...] | UnitResult:
    """Run ``cargo nextest run --locked`` and library doctests over scoped packages."""
    root = Path(str(answer("workshop.workspace-dir")))
    scoped = _scoped_crates(root, step)
    if not scoped:
        return UnitResult(unit=step.target, status="skipped")

    raw_args = step.config.get("arguments")
    arguments = (
        tuple(str(a) for a in raw_args) if isinstance(raw_args, (list, tuple)) else ()
    )
    raw_shard = step.config.get("shard")
    shard_idx = int(raw_shard.get("index", 1)) if isinstance(raw_shard, Mapping) else 1
    shard_cnt = int(raw_shard.get("count", 1)) if isinstance(raw_shard, Mapping) else 1

    crates = _crates_for(scoped)
    cargo = rust.resolve_rust_tool(root, "cargo")
    nextest_bin = _resolve_cargo_nextest(root)
    env = rust.rust_env(root, packages=cast("Any", scoped))
    nextest_dir = str(nextest_bin.parent)
    current_path = env.get("PATH", "")
    path_parts = [part for part in current_path.split(os.pathsep) if part]
    if nextest_dir not in path_parts:
        env["PATH"] = os.pathsep.join([nextest_dir, *path_parts])

    measured = _coverage_active(root)
    profraw_dir = root / PROFRAW_REL
    doc_profraw_dir = profraw_dir / "doctests"
    profdata_bin: Path | None = None
    cov_bin: Path | None = None
    cxxfilt_bin: Path | None = None
    if measured:
        _check_llvm_rust_compatibility(root)
        profdata_bin = _resolve_llvm_tool(root, "llvm-profdata", required=True)
        cov_bin = _resolve_llvm_tool(root, "llvm-cov", required=True)
        cxxfilt_bin = _resolve_llvm_tool(root, "llvm-cxxfilt", required=False)
        for pkg in scoped:
            remove_parts(root, pkg.path)
        shutil.rmtree(profraw_dir, ignore_errors=True)
        profraw_dir.mkdir(parents=True, exist_ok=True)
        rust.apply_coverage_env(root, env, arguments)
        env["LLVM_PROFILE_FILE"] = str(profraw_dir / "%p-%m.profraw")

    pkg_flags = [arg for crate in crates for arg in ("-p", crate)]
    unstable = rust.cargo_unstable_cli_args(root)
    partition = (
        ("--partition", f"hash:{shard_idx}/{shard_cnt}") if shard_cnt > 1 else ()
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
        *arguments,
    ]
    res = _exec_cmd(cmd, env=env)
    if res.exit_code != 0:
        detail = f"{res.stdout_text}{res.stderr_text}".strip()
        fail(f"cargo nextest run exited {res.exit_code}:\n{detail}")

    junit_path = root / JUNIT_REL
    timings_payload: dict[str, Any] = {"total_seconds": 0.0, "tests": {}}
    if junit_path.is_file():
        timings_payload = _parse_junit_timings(junit_path)
        timings_dest = root / TIMINGS_REL
        timings_dest.parent.mkdir(parents=True, exist_ok=True)
        timings_dest.write_text(
            json.dumps(timings_payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    reads_meta: dict[str, Any] = {}
    if _in_ci_run():
        reads_meta["leg_files"] = {LEG_TIMINGS_FILE: timings_payload}

    if shard_idx == 1:
        lib_crates = _lib_crates_for(root, scoped)
        if lib_crates:
            doc_flags = [arg for crate in lib_crates for arg in ("-p", crate)]
            doc_cmd = [str(cargo), *unstable, "test", "--doc", "--locked", *doc_flags]
            doc_env = dict(env)
            if measured:
                doc_profraw_dir.mkdir(parents=True, exist_ok=True)
                _append_flag(doc_env, "RUSTDOCFLAGS", "-C instrument-coverage")
                doc_env["LLVM_PROFILE_FILE"] = str(doc_profraw_dir / "%p-%m.profraw")
            doc_res = _exec_cmd(doc_cmd, env=doc_env)
            if doc_res.exit_code != 0:
                doc_detail = f"{doc_res.stdout_text}{doc_res.stderr_text}".strip()
                fail(f"cargo test --doc exited {doc_res.exit_code}:\n{doc_detail}")

    cov_parts: dict[str, bytes] = {}
    if measured:
        assert profdata_bin is not None and cov_bin is not None
        cov_parts = _collect_rust_coverage(
            root,
            scoped,
            cargo,
            pkg_flags,
            env,
            profraw_dir,
            doc_profraw_dir,
            profdata_bin,
            cov_bin,
            cxxfilt_bin,
            partition,
        )
    results: list[UnitResult] = []
    for idx, pkg in enumerate(scoped):
        unit_name = pkg.path or step.target
        parts_map = {"coverage": cov_parts[pkg.path]} if pkg.path in cov_parts else {}
        results.append(
            UnitResult(
                unit=unit_name,
                status="ok",
                reads=reads_meta if idx == 0 else {},
                parts=parts_map,
            )
        )
    return tuple(results)
