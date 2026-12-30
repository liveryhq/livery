"""Wheel ABI planning, ``abi3audit`` verification, and native wheel validation.

Shared by native Python extension wheel builders (``nanobind``,
``scikit-build-core``, and ``maturin``) and by ``python``'s isolated
wheel test runner.
"""

from __future__ import annotations

import os
import re
import sys
import sysconfig
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import livery.footman as footman
import livery.tools as tools
from livery.footman import fail

if TYPE_CHECKING:
    from livery.workshop import Package

#: Supported ``[wheels] abi`` modes.
WHEEL_ABIS: tuple[str, ...] = ("per-interpreter", "stable", "mixed")

#: Default ``[wheels] abi`` mode when undeclared.
DEFAULT_WHEEL_ABI: WheelAbi = "mixed"

#: Minimum manylinux container baseline for ``cibuildwheel`` glibc legs.
DEFAULT_MANYLINUX: str = "manylinux_2_28"

#: Minimum musllinux container baseline for ``cibuildwheel`` musl legs.
DEFAULT_MUSLLINUX: str = "musllinux_1_2"

WheelAbi = Literal["per-interpreter", "stable", "mixed"]
PassKind = Literal["abi3", "abi3t", "per-interpreter"]

_CIBW_CP_RE = re.compile(r"^cp(\d)(\d+)(t)?(?:-|$)")
_REQ_PY_RE = re.compile(r"(?:>=|~=|==)\s*(\d+)\.(\d+)")
_PY_VER_RE = re.compile(r"^(\d+)\.(\d+)(t)?$")


@dataclass(frozen=True)
class WheelPass:
    """One wheel-building pass planned for a native Python package.

    Attributes:
        kind: ``"abi3"``, ``"abi3t"``, or ``"per-interpreter"``.
        pythons: Target interpreter minor strings claimed by this pass
            (e.g. ``("3.12", "3.13", "3.14")`` or ``("3.14t",)``).
        build_python: Interpreter minor string used to compile the pass.
        py_api: PEP 427 stable ABI tag (e.g. ``"cp312"`` or ``"cp315t"``),
            empty for ``"per-interpreter"`` passes.
    """

    kind: PassKind
    pythons: tuple[str, ...]
    build_python: str
    py_api: str = ""


def _parse_python_version(version: str) -> tuple[int, int, bool]:
    """Parse ``"3.14"`` or ``"3.14t"`` into ``(major, minor, free_threaded)``."""
    match = _PY_VER_RE.fullmatch(version.strip())
    if match is None:
        fail(f"invalid Python version string {version!r}")
    return int(match.group(1)), int(match.group(2)), bool(match.group(3))


def running_interpreter() -> str:
    """The running Python minor string, suffixed with ``t`` when free-threaded."""
    is_ft = sysconfig.get_config_var("Py_GIL_DISABLED") == 1
    return f"{sys.version_info.major}.{sys.version_info.minor}{'t' if is_ft else ''}"


def cibw_build_set(pythons: Sequence[str]) -> str:
    """The cibuildwheel build identifiers for *pythons*, space-separated."""
    identifiers: list[str] = []
    for version in pythons:
        major, minor, is_ft = _parse_python_version(version)
        identifiers.append(f"cp{major}{minor}{'t' if is_ft else ''}-*")
    return " ".join(identifiers)


def parse_cibw_pythons(cibw_build: str) -> list[str]:
    """Extract ordered Python minor strings from a ``CIBW_BUILD`` specification.

    For example ``"cp312-* cp314t-*"`` yields ``["3.12", "3.14t"]``. Wildcard
    minor tokens such as ``"cp3*-*"`` cannot be enumerated and are skipped.
    """
    found: list[str] = []
    for token in cibw_build.split():
        match = _CIBW_CP_RE.match(token)
        if match is None:
            continue
        interp = f"{match.group(1)}.{match.group(2)}{match.group(3) or ''}"
        if interp not in found:
            found.append(interp)
    return found


def declared_wheel_abi(package: Package) -> WheelAbi:
    """The ``[wheels] abi`` declared for *package*, defaulting to ``"mixed"``."""
    from livery.workshop import effective_package_contract

    try:
        ws_root: Path | None = package.root
    except ValueError:
        ws_root = None
    contract = effective_package_contract(ws_root, package)
    raw_table: Any = contract.get("wheels")
    if not isinstance(raw_table, dict):
        return DEFAULT_WHEEL_ABI
    return cast("WheelAbi", raw_table.get("abi", DEFAULT_WHEEL_ABI))


def requires_python_floor(package: Package) -> tuple[int, int] | None:
    """Lower-bound ``(major, minor)`` of *package*'s ``requires-python``, or None."""
    pyproject = package.directory / "pyproject.toml"
    if not pyproject.is_file():
        return None
    data = tomllib.loads(pyproject.read_text("utf-8"))
    project = data.get("project")
    if not isinstance(project, dict):
        return None
    spec = project.get("requires-python")
    if not isinstance(spec, str):
        return None
    match = _REQ_PY_RE.search(spec)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _matrix_for_package(package: Package, root: Path) -> list[str]:
    """Workspace ``python_matrix(root)`` filtered to *package*'s ``requires-python``."""
    from livery.workshop import python_matrix

    matrix = python_matrix(root)
    floor = requires_python_floor(package)
    if floor is None:
        return matrix
    kept = [v for v in matrix if _parse_python_version(v)[:2] >= floor]
    return kept or [running_interpreter()]


def _resolve_target_pythons(
    package: Package,
    root: Path,
    pythons: Sequence[str] | None,
) -> list[str]:
    """Resolve the ordered target Python minor list for building *package*."""
    if pythons is not None:
        targets = list(pythons)
    elif cibw_build := os.environ.get("CIBW_BUILD", "").strip():
        parsed = parse_cibw_pythons(cibw_build)
        if parsed:
            targets = parsed
        elif (root / "workshop.toml").is_file():
            targets = _matrix_for_package(package, root)
        else:
            targets = [running_interpreter()]
    elif (root / "workshop.toml").is_file():
        targets = _matrix_for_package(package, root)
    else:
        targets = [running_interpreter()]
    return targets or [running_interpreter()]


def plan_wheel_passes(
    package: Package,
    root: Path,
    *,
    abi3_min: tuple[int, int],
    abi3t_min: tuple[int, int] = (3, 15),
    pythons: Sequence[str] | None = None,
    one_host_wheel: bool = False,
) -> tuple[WheelPass, ...]:
    """Plan the wheel build passes for *package* under its declared ``[wheels] abi``.

    Args:
        package: Native Python package being built.
        root: Workspace root.
        abi3_min: Minimum GIL CPython ``(major, minor)`` supporting ``abi3``
            for this builder (e.g. ``(3, 12)`` for ``nanobind``).
        abi3t_min: Minimum free-threaded CPython ``(major, minor)`` supporting
            ``abi3t`` (defaults to ``(3, 15)``).
        pythons: Explicit target interpreter list; when None, read from
            ``CIBW_BUILD``, ``python_matrix(root)``, or the running interpreter.
        one_host_wheel: When True, emit a single ``per-interpreter`` pass for
            the running interpreter, or *package*'s minimum compatible target
            when the running interpreter is below ``requires-python``.

    Returns:
        Ordered tuple of `WheelPass` objects describing each build pass.

    Raises:
        Failed: When ``[wheels] abi = "stable"`` is incompatible with
            *package*'s ``requires-python`` or target interpreters.
    """
    if one_host_wheel:
        current = running_interpreter()
        req_floor = requires_python_floor(package)
        if req_floor is not None and _parse_python_version(current)[:2] < req_floor:
            targets = [
                v
                for v in _resolve_target_pythons(package, root, pythons)
                if _parse_python_version(v)[:2] >= req_floor
            ]
            current = targets[0] if targets else f"{req_floor[0]}.{req_floor[1]}"
        return (
            WheelPass(kind="per-interpreter", pythons=(current,), build_python=current),
        )

    targets = _resolve_target_pythons(package, root, pythons)
    mode = declared_wheel_abi(package)
    if mode == "per-interpreter":
        return (
            WheelPass(
                kind="per-interpreter",
                pythons=tuple(targets),
                build_python=targets[0],
            ),
        )

    req_floor = requires_python_floor(package)
    min_gil_str = f"{abi3_min[0]}.{abi3_min[1]}"
    min_ft_str = f"{abi3t_min[0]}.{abi3t_min[1]}t"

    if mode == "stable":
        if req_floor is None or req_floor < abi3_min:
            held = f">={req_floor[0]}.{req_floor[1]}" if req_floor else "unset"
            fail(
                f'{package.name}: [wheels] abi = "stable" requires'
                f" requires-python >= {min_gil_str} in pyproject.toml"
                f" (found {held}); raise requires-python or use"
                ' [wheels] abi = "mixed"'
            )
        for interp in targets:
            major, minor, is_ft = _parse_python_version(interp)
            if is_ft and (major, minor) < abi3t_min:
                fail(
                    f'{package.name}: [wheels] abi = "stable" cannot build'
                    f" free-threaded Python {interp} as stable ABI"
                    f" (abi3t requires >= {min_ft_str}); use"
                    ' [wheels] abi = "mixed"'
                )
            if not is_ft and (major, minor) < abi3_min:
                fail(
                    f'{package.name}: [wheels] abi = "stable" cannot build'
                    f" Python {interp} as stable ABI"
                    f" (abi3 requires >= {min_gil_str}); use"
                    ' [wheels] abi = "mixed"'
                )

    gil_stable = sorted(
        (
            v
            for v in targets
            if not _parse_python_version(v)[2]
            and _parse_python_version(v)[:2] >= abi3_min
        ),
        key=lambda v: _parse_python_version(v)[:2],
    )
    ft_stable = sorted(
        (
            v
            for v in targets
            if _parse_python_version(v)[2] and _parse_python_version(v)[:2] >= abi3t_min
        ),
        key=lambda v: _parse_python_version(v)[:2],
    )
    claimed = set(gil_stable) | set(ft_stable)
    per_interp = [v for v in targets if v not in claimed]

    passes: list[WheelPass] = []
    if gil_stable:
        abi_floor = max(req_floor, abi3_min) if req_floor is not None else abi3_min
        passes.append(
            WheelPass(
                kind="abi3",
                pythons=tuple(gil_stable),
                build_python=gil_stable[0],
                py_api=f"cp{abi_floor[0]}{abi_floor[1]}",
            )
        )
    if ft_stable:
        ft_floor = max(req_floor, abi3t_min) if req_floor is not None else abi3t_min
        passes.append(
            WheelPass(
                kind="abi3t",
                pythons=tuple(ft_stable),
                build_python=ft_stable[0],
                py_api=f"cp{ft_floor[0]}{ft_floor[1]}t",
            )
        )
    if per_interp:
        passes.append(
            WheelPass(
                kind="per-interpreter",
                pythons=tuple(per_interp),
                build_python=per_interp[0],
            )
        )
    return tuple(passes)


def _with_cmake_flag(env: dict[str, str], flag: str) -> None:
    """Append CMake define *flag* to ``CMAKE_ARGS`` in *env*."""
    existing = env.get("CMAKE_ARGS", "").strip()
    env["CMAKE_ARGS"] = f"{existing} {flag}".strip() if existing else flag


def _cmake_pass_env(wheel_pass: WheelPass, env: Mapping[str, str]) -> dict[str, str]:
    """Default ``SKBUILD_WHEEL_PY_API`` / ``CMAKE_ARGS`` pass environment."""
    pass_env = dict(env)
    if wheel_pass.kind in ("abi3", "abi3t"):
        pass_env["SKBUILD_WHEEL_PY_API"] = wheel_pass.py_api
        _with_cmake_flag(pass_env, "-DLIVERY_STABLE_ABI=ON")
    else:
        pass_env.pop("SKBUILD_WHEEL_PY_API", None)
        _with_cmake_flag(pass_env, "-DLIVERY_STABLE_ABI=OFF")
    return pass_env


def run_wheel_passes(
    package: Package,
    passes: Sequence[WheelPass],
    dist: Path,
    *,
    env: Mapping[str, str],
    builder: Literal["cibuildwheel", "host"],
    cibuildwheel: str = "cibuildwheel>=3.0,<4",
    cibw_skip: str = "",
    one_host_wheel: bool = False,
    pass_env_fn: Callable[[WheelPass, Mapping[str, str]], dict[str, str]] | None = None,
) -> dict[str, str]:
    """Execute planned *passes* via ``host`` or ``cibuildwheel`` into *dist*.

    Returns the environment dictionary used for the final pass so downstream
    ``uv build --sdist`` calls share the build environment.

    Raises:
        Failed: When ``uv build --wheel`` or ``cibuildwheel`` exits non-zero.
    """
    from livery.extensions.python._backend import module_docs

    dist.mkdir(parents=True, exist_ok=True)
    running = running_interpreter()
    raw_cibw = os.environ.get("CIBW_BUILD", "").strip()
    preserve_wildcard_cibw = (
        bool(raw_cibw)
        and not parse_cibw_pythons(raw_cibw)
        and len(passes) == 1
        and not one_host_wheel
    )

    configure_pass = _cmake_pass_env if pass_env_fn is None else pass_env_fn
    last_env = dict(env)
    with module_docs(package):
        for wheel_pass in passes:
            pass_env = configure_pass(wheel_pass, env)

            if builder == "host":
                py_targets = (
                    (wheel_pass.build_python,)
                    if wheel_pass.kind in ("abi3", "abi3t")
                    else wheel_pass.pythons
                )
                for py_ver in py_targets:
                    py_arg = sys.executable if py_ver == running else py_ver
                    result = tools.uv.opts(
                        cwd=package.directory,
                        env=pass_env,
                        nofail=True,
                        recorded=False,
                    )(
                        "build",
                        "--wheel",
                        "--python",
                        py_arg,
                        "--out-dir",
                        str(dist),
                    )
                    if result.code != 0:
                        fail(
                            f"uv build --wheel ({package.name}) exited"
                            f" {result.code}:\n"
                            f"{result.stdout[-20000:]}{result.stderr[-4000:]}"
                        )
            else:
                if one_host_wheel:
                    pass_env["CIBW_BUILD"] = cibw_build_set((wheel_pass.build_python,))
                    pass_env["CIBW_SKIP"] = cibw_skip
                    pass_env["CIBW_ARCHS"] = "native"
                else:
                    pass_env.setdefault("CIBW_SKIP", cibw_skip)
                    pass_env.setdefault("CIBW_ARCHS", "native")
                    if preserve_wildcard_cibw:
                        pass_env["CIBW_BUILD"] = raw_cibw
                    elif wheel_pass.kind in ("abi3", "abi3t"):
                        pass_env["CIBW_BUILD"] = cibw_build_set(
                            (wheel_pass.build_python,)
                        )
                    else:
                        pass_env["CIBW_BUILD"] = cibw_build_set(wheel_pass.pythons)
                for image_var in (
                    "CIBW_MANYLINUX_X86_64_IMAGE",
                    "CIBW_MANYLINUX_AARCH64_IMAGE",
                ):
                    pass_env.setdefault(image_var, DEFAULT_MANYLINUX)
                for image_var in (
                    "CIBW_MUSLLINUX_X86_64_IMAGE",
                    "CIBW_MUSLLINUX_AARCH64_IMAGE",
                ):
                    pass_env.setdefault(image_var, DEFAULT_MUSLLINUX)
                result = tools.uv.opts(
                    cwd=package.directory,
                    env=pass_env,
                    nofail=True,
                    recorded=False,
                )(
                    "tool",
                    "run",
                    "--from",
                    cibuildwheel,
                    "cibuildwheel",
                    "--output-dir",
                    str(dist),
                )
                if result.code != 0:
                    fail(
                        f"cibuildwheel ({package.name}) exited {result.code}:\n"
                        f"{result.stdout[-20000:]}{result.stderr[-4000:]}"
                    )
            last_env = pass_env
    return last_env


def _wheel_tags(wheel: Path) -> tuple[str, str, str]:
    """Return ``(python_tag, abi_tag, platform_tag)`` from a PEP 427 wheel path."""
    parts = wheel.stem.split("-")
    if len(parts) < 5:
        fail(f"invalid PEP 427 wheel filename: {wheel.name}")
    return parts[-3], parts[-2], parts[-1]


def _is_stable_wheel(wheel: Path) -> bool:
    """Whether *wheel* declares ``abi3`` or ``abi3t`` in its PEP 427 ABI tag."""
    _py, abi, _plat = _wheel_tags(wheel)
    segments = set(abi.split("."))
    return "abi3" in segments or "abi3t" in segments


def _resolve_abi3audit(root: Path) -> str:
    """Resolve the ``abi3audit`` executable strictly from tool receipts."""
    from livery.workshop import try_deployed_tool

    found = try_deployed_tool(root, "abi3audit")
    if found is not None:
        return str(found)
    fail(
        f"abi3audit is not available: `{footman.prog()} sync` materialises"
        " abi3audit from toolroom.lock before auditing stable-ABI wheels"
    )


def audit_stable_wheels(package: Package, root: Path, dist: Path) -> None:
    """Run ``abi3audit --strict`` over any ``abi3``/``abi3t`` wheels in *dist*.

    Per-interpreter wheels (with no ``abi3``/``abi3t`` ABI tag) are skipped.

    Raises:
        Failed: When ``abi3audit`` is unavailable or reports non-zero exit.
    """
    stable_wheels = [
        wheel
        for wheel in sorted(dist.glob("*.whl"), key=lambda p: p.as_posix())
        if _is_stable_wheel(wheel)
    ]
    if not stable_wheels:
        return
    abi3audit_bin = _resolve_abi3audit(root)
    result = footman.run(
        [abi3audit_bin, "--strict", *(str(w) for w in stable_wheels)],
        nofail=True,
        recorded=False,
    )
    if result.code != 0:
        fail(
            f"{package.name}: abi3audit --strict failed (exit {result.code}):\n"
            f"{result.stdout}{result.stderr}"
        )


def _min_cp_version(py_tag: str) -> tuple[int, int] | None:
    """Minimum ``(major, minor)`` CPython tag encoded in *py_tag*, or None."""
    versions: list[tuple[int, int]] = []
    for segment in py_tag.split("."):
        match = re.fullmatch(r"cp(\d)(\d+)t?", segment)
        if match is not None:
            versions.append((int(match.group(1)), int(match.group(2))))
    return min(versions) if versions else None


def _wheel_matches_interpreter(wheel: Path, interp: str) -> bool:
    """Whether *wheel*'s PEP 427 tags can be installed by *interp*."""
    py_tag, abi_tag, _plat = _wheel_tags(wheel)
    major, minor, is_ft = _parse_python_version(interp)
    abi_segments = set(abi_tag.split("."))
    if "abi3" in abi_segments or "abi3t" in abi_segments:
        floor = _min_cp_version(py_tag)
        if floor is None or (major, minor) < floor:
            return False
        if is_ft:
            return "abi3t" in abi_segments
        return "abi3" in abi_segments
    expected = f"cp{major}{minor}{'t' if is_ft else ''}"
    if any(segment.startswith("cp") for segment in abi_segments):
        return expected in abi_segments
    return expected in set(py_tag.split("."))


def _host_platform_match(plat_tag: str) -> bool:
    """Whether *plat_tag* matches the running host OS (and Linux libc)."""
    if sys.platform == "darwin":
        return "macosx" in plat_tag
    if sys.platform == "win32":
        return "win" in plat_tag
    if sys.platform.startswith("linux"):
        triple = str(sysconfig.get_config_var("HOST_GNU_TYPE") or "")
        is_musl = "musl" in triple or any(Path("/lib").glob("ld-musl-*.so.1"))
        if is_musl:
            return "musllinux" in plat_tag or (
                "linux" in plat_tag and "manylinux" not in plat_tag
            )
        return "manylinux" in plat_tag or (
            "linux" in plat_tag and "musllinux" not in plat_tag
        )
    return True  # pragma: no cover


def _pick_wheel(candidates: Sequence[Path]) -> Path:
    """Prefer a wheel matching the host platform when multiple match an interpreter."""
    if len(candidates) > 1:
        host_matched = [
            w for w in candidates if _host_platform_match(_wheel_tags(w)[2])
        ]
        if host_matched:
            return host_matched[0]
    return candidates[0]


def _interpreter_from_wheel(wheel: Path) -> str:
    """Infer a concrete interpreter minor string from a single wheel's tag."""
    py_tag, abi_tag, _plat = _wheel_tags(wheel)
    for segment in abi_tag.split("."):
        match = re.fullmatch(r"cp(\d)(\d+)(t)?", segment)
        if match is not None:
            return f"{match.group(1)}.{match.group(2)}{match.group(3) or ''}"
    floor = _min_cp_version(py_tag)
    if floor is not None:
        is_ft = "abi3t" in abi_tag.split(".")
        return f"{floor[0]}.{floor[1]}{'t' if is_ft else ''}"
    return running_interpreter()


def match_wheel_interpreters(
    package: Package,
    root: Path,
    wheels: Sequence[Path],
    *,
    wheels_dir: Path | None = None,
) -> tuple[tuple[str, Path], ...]:
    """Match platform/abi3 *wheels* to target interpreters for isolated testing.

    When *wheels_dir* is None and ``(root / "workshop.toml").is_file()``,
    matches against ``python_matrix(root)`` filtered to ``>= requires_python_floor``
    and fails if zero matrix interpreters match. Otherwise matches against the
    running interpreter or falls back to the single wheel's interpreter tag.
    """
    ordered = sorted(wheels, key=lambda p: p.as_posix())
    if wheels_dir is None and (root / "workshop.toml").is_file():
        matrix = _matrix_for_package(package, root)
        matched: list[tuple[str, Path]] = []
        for interp in matrix:
            candidates = [w for w in ordered if _wheel_matches_interpreter(w, interp)]
            if candidates:
                matched.append((interp, _pick_wheel(candidates)))
        if not matched:
            listed_wheels = ", ".join(w.name for w in ordered)
            listed_pythons = ", ".join(matrix)
            fail(
                f"{package.name}: none of the built wheels ({listed_wheels}) match"
                f" the target interpreters ({listed_pythons})"
            )
        return tuple(matched)

    current = running_interpreter()
    req_floor = requires_python_floor(package)
    if req_floor is None or _parse_python_version(current)[:2] >= req_floor:
        candidates = [w for w in ordered if _wheel_matches_interpreter(w, current)]
        if candidates:
            return ((current, _pick_wheel(candidates)),)
    if len(ordered) == 1:
        return ((_interpreter_from_wheel(ordered[0]), ordered[0]),)
    listed_wheels = ", ".join(w.name for w in ordered)
    fail(
        f"{package.name}: none of the wheels ({listed_wheels}) match the running"
        f" interpreter ({current})"
    )


def stubtest_modules(package: Package) -> tuple[str, ...]:
    """Dotted module names for ``src/**/*.pyi`` stub files in *package*."""
    src = package.directory / "src"
    if not src.is_dir():
        return ()
    modules: list[str] = []
    for path in sorted(src.rglob("*.pyi"), key=lambda p: p.as_posix()):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        parts = (
            rel.parts[:-1]
            if rel.name == "__init__.pyi"
            else (*rel.parts[:-1], rel.stem)
        )
        if parts:
            modules.append(".".join(parts))
    return tuple(dict.fromkeys(modules))


def verify_free_threaded_import(
    python_executable: Path | str,
    modules: Sequence[str],
    *,
    dist_name: str = "",
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Import *modules* in a free-threaded Python and assert the GIL stays disabled.

    Also imports any ``.so``/``.pyd`` extension modules shipped by *dist_name*
    when provided so lazy native submodules cannot hide a missing
    ``Py_MOD_GIL_NOT_USED`` declaration.

    Raises:
        Failed: When importing re-enables the GIL or exits non-zero.
    """
    probe = (
        "import importlib, importlib.metadata, json, sys, sysconfig\n"
        "if sysconfig.get_config_var('Py_GIL_DISABLED') == 1:\n"
        "    targets = list(json.loads(sys.argv[1]))\n"
        "    dist = sys.argv[2]\n"
        "    if dist:\n"
        "        for entry in importlib.metadata.distribution(dist).files or ():\n"
        "            if entry.suffix in ('.so', '.pyd'):\n"
        "                parts = list(entry.parts)\n"
        "                parts[-1] = entry.name.split('.', 1)[0]\n"
        "                if all(p.isidentifier() for p in parts):\n"
        "                    mod = '.'.join(parts)\n"
        "                    if mod not in targets:\n"
        "                        targets.append(mod)\n"
        "    for mod in targets:\n"
        "        importlib.import_module(mod)\n"
        "    if hasattr(sys, '_is_gil_enabled') and sys._is_gil_enabled():\n"
        "        raise SystemExit(\n"
        "            f'GIL was re-enabled after importing {targets} '\n"
        "            '(extension module must declare Py_MOD_GIL_NOT_USED)'\n"
        "        )\n"
    )
    import json

    run_cwd = cwd if cwd is not None else Path.cwd()
    run_env = dict(env) if env is not None else dict(os.environ)
    result = footman.run(
        [str(python_executable), "-c", probe, json.dumps(list(modules)), dist_name],
        cwd=run_cwd,
        env=run_env,
        nofail=True,
        recorded=False,
    )
    if result.code != 0:
        label = dist_name or ", ".join(modules)
        fail(
            f"{label}: free-threaded GIL check failed (exit {result.code}):\n"
            f"{result.stdout}{result.stderr}"
        )


_STUBTEST_RUNNER = """\
import ast, inspect, sys
import mypy.stubtest as _st

_orig_is_fn = _st.is_probably_a_function
_orig_sig = inspect.signature
_DEFAULT = object()

def _nb_sig_str(obj):
    raw = getattr(obj, "__nb_signature__", None)
    if (
        isinstance(raw, tuple)
        and len(raw) == 1
        and isinstance(raw[0], tuple)
        and raw[0]
    ):
        text = raw[0][0]
        if isinstance(text, str):
            return text
    return None

def _is_fn(runtime):
    if _nb_sig_str(runtime) is not None:
        return True
    return _orig_is_fn(runtime)

def _sig(obj, *args, **kwargs):
    text = _nb_sig_str(obj)
    if text is not None:
        node = ast.parse(text + ":\\n    ...", mode="exec").body[0]
        a = node.args
        params = []
        pos = list(a.posonlyargs) + list(a.args)
        dstart = len(pos) - len(a.defaults)
        for i, arg in enumerate(pos):
            kind = (
                inspect.Parameter.POSITIONAL_ONLY
                if i < len(a.posonlyargs)
                else inspect.Parameter.POSITIONAL_OR_KEYWORD
            )
            default = inspect.Parameter.empty if i < dstart else _DEFAULT
            params.append(inspect.Parameter(arg.arg, kind, default=default))
        if a.vararg is not None:
            var_kind = inspect.Parameter.VAR_POSITIONAL
            params.append(inspect.Parameter(a.vararg.arg, var_kind))
        for arg, d in zip(a.kwonlyargs, a.kw_defaults):
            default = inspect.Parameter.empty if d is None else _DEFAULT
            kw_kind = inspect.Parameter.KEYWORD_ONLY
            params.append(inspect.Parameter(arg.arg, kw_kind, default=default))
        if a.kwarg is not None:
            params.append(inspect.Parameter(a.kwarg.arg, inspect.Parameter.VAR_KEYWORD))
        return inspect.Signature(params)
    return _orig_sig(obj, *args, **kwargs)

_st.is_probably_a_function = _is_fn
inspect.signature = _sig
sys.exit(_st.main())
"""


def verify_native_stubs(
    package: Package,
    root: Path,
    *,
    python_executable: Path | str,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    install_mypy: bool = True,
) -> None:
    """Verify *package*'s ``.pyi`` stubs against compiled modules via ``mypy.stubtest``.

    Raises:
        Failed: When ``mypy`` cannot be installed or ``mypy.stubtest`` fails.
    """
    modules = stubtest_modules(package)
    if not modules:
        return
    py = str(python_executable)
    run_cwd = cwd if cwd is not None else package.directory
    run_env = dict(env) if env is not None else dict(os.environ)
    run_env["MYPYPATH"] = os.pathsep.join(
        filter(None, (str(package.directory / "src"), run_env.get("MYPYPATH", "")))
    )
    if install_mypy:
        probe = footman.run(
            [py, "-c", "import mypy.stubtest"],
            cwd=run_cwd,
            env=run_env,
            nofail=True,
            recorded=False,
        )
        if probe.code != 0:
            from livery.extensions.python._backend import _index_args

            install = tools.uv.opts(cwd=run_cwd, nofail=True, recorded=False)(
                "pip",
                "install",
                "--python",
                py,
                *_index_args(root),
                "mypy>=1.14",
            )
            if install.code != 0:
                fail(
                    f"{package.name}: installing mypy for stubtest exited"
                    f" {install.code}:\n{install.stdout}{install.stderr}"
                )
    result = footman.run(
        [py, "-c", _STUBTEST_RUNNER, *modules, "--concise"],
        cwd=run_cwd,
        env=run_env,
        nofail=True,
        recorded=False,
    )
    if result.code != 0:
        fail(
            f"{package.name}: mypy.stubtest failed for {', '.join(modules)}"
            f" (exit {result.code}):\n{result.stdout}{result.stderr}"
        )
