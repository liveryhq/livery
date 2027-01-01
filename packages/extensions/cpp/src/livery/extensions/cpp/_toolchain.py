"""Host C/C++ compiler and linker environment discovery, including Windows MSVC.

Shared by extensions whose toolchains link native binaries through the
platform C toolchain (`cc` on Linux and macOS, Visual Studio's MSVC
`cl.exe` / `link.exe` environment on Windows).
"""

from __future__ import annotations

import functools
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from livery.workshop_sdk import (
    ExecRequest,
    PackageInfo,
    SdkError,
    is_host_bound,
)
from livery.workshop_sdk import (
    exec as sdk_exec,
)

#: Windows command shell used to evaluate Visual Studio's `vcvars` batch file.
SHELL = "cmd.exe"

#: Stable Microsoft-documented location of `vswhere.exe` under 32-bit Program Files.
VSWHERE = ("Microsoft Visual Studio", "Installer", "vswhere.exe")

#: Per host architecture, the Visual Studio C++ component and its vcvars batch file.
MSVC_TOOLS = {
    "ARM64": ("Microsoft.VisualStudio.Component.VC.Tools.ARM64", "vcvarsarm64.bat"),
}

#: Default x64 Visual Studio C++ component and vcvars batch file.
MSVC_TOOLS_X64 = ("Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "vcvars64.bat")


def toolchain_env() -> dict[str, str]:
    """Return a copy of the process environment entered into MSVC on Windows.

    On POSIX (or on Windows when ``CXX`` is already set), returns a copy
    of ``os.environ`` unchanged. On Windows without ``CXX`` or ``cl`` on
    ``PATH``, locates the latest Visual Studio installation carrying the
    host architecture's C++ build tools via ``vswhere.exe`` and captures
    the environment left by its ``vcvars*.bat`` script.

    Raises:
        Failed: On Windows when no compiler is chosen and no Visual Studio
            C++ build tools installation can be entered.
    """
    env = dict(os.environ)
    if not _on_windows() or env.get("CXX"):
        return env
    if not shutil.which("cl", path=env.get("PATH", "")):
        msvc_vars, msvc_paths = _cached_msvc_env(str(vswhere_path(env)))
        env.update(msvc_vars)
        if msvc_paths:
            current = [p for p in env.get("PATH", "").split(os.pathsep) if p]
            seen = {p.lower() for p in current}
            extra = [p for p in msvc_paths if p.lower() not in seen]
            env["PATH"] = os.pathsep.join([*extra, *current])
    return {**env, "CC": env.get("CC") or "cl", "CXX": "cl"}


@functools.cache
def _cached_msvc_env(vswhere_str: str) -> tuple[dict[str, str], tuple[str, ...]]:
    return _msvc_environment(Path(vswhere_str))


def _on_windows() -> bool:
    return sys.platform == "win32"


def cxx_stdlib(target: str = "", *, libcxx: str = "") -> str:
    """Return the C++ standard library link name for *target* and *libcxx*.

    Returns ``"c++"`` on Apple/Darwin targets or when Conan's
    ``compiler.libcxx`` names ``libc++*``; ``"stdc++"`` on Linux or
    MinGW/GNU targets or when ``compiler.libcxx`` names
    ``libstdc++*``; and ``""`` on Windows MSVC where the CRT supplies
    the C++ standard library without a separate link flag.
    """
    chosen_libcxx = libcxx.strip().lower()
    if chosen_libcxx.startswith("libc++"):
        return "c++"
    if chosen_libcxx.startswith("libstdc++"):
        return "stdc++"

    triple = target.strip().lower()
    if not triple:
        if sys.platform == "darwin":
            return "c++"
        if _on_windows():
            return ""
        if sys.platform.startswith("linux"):
            return "stdc++"
        return ""
    if "apple" in triple or "darwin" in triple:
        return "c++"
    if "windows" in triple:
        return "stdc++" if "gnu" in triple else ""
    if "linux" in triple:
        return "stdc++"
    return ""


def vswhere_path(env: dict[str, str] | None = None) -> Path:
    """Return the expected path to ``vswhere.exe`` on Windows from *env*."""
    variables = dict(os.environ) if env is None else env
    program_files = (
        variables.get("PROGRAMFILES(X86)")
        or variables.get("ProgramFiles(x86)")
        or r"C:\Program Files (x86)"
    )
    return Path(program_files).joinpath(*VSWHERE)


def _run_probe(argv: list[str], *, timeout: int = 30) -> tuple[int, str]:
    """Execute *argv* via the bound SDK host or stdlib subprocess fallback."""
    if is_host_bound():
        try:
            res = sdk_exec(ExecRequest(tuple(argv), timeout=timeout))
        except SdkError:
            return 1, ""
        return res.exit_code, res.stdout.decode("utf-8", errors="replace")
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return proc.returncode, proc.stdout or ""


def _first_line(argv: list[str]) -> str:
    """Return the first stdout line printed by *argv*, or empty on failure."""
    code, stdout = _run_probe(argv, timeout=30)
    lines = stdout.strip().splitlines()
    return lines[0] if code == 0 and lines else ""


def toolchain_arguments() -> tuple[list[str], str]:
    """Return ``(extra_args, skip_reason)`` for standalone clang tools on this host."""
    resources = _first_line(["clang", "-print-resource-dir"]) or _first_line(
        ["cc", "-print-file-name=include"]
    )
    if not resources:
        return [], "no compiler here answers where its builtin headers are"
    arguments = [f"--extra-arg=-resource-dir={resources.removesuffix('/include')}"]
    if sys.platform == "darwin":
        sdk = _first_line(["xcrun", "--show-sdk-path"])
        if not sdk:
            return [], "xcrun names no SDK, where this platform keeps its headers"
        arguments.append(f"--extra-arg=-isysroot{sdk}")
    return arguments, ""


def clang_extra_args(pkg_info: PackageInfo) -> tuple[str, ...] | None:
    """Answer ``cpp.clang-extra-args`` for *pkg_info*, or print a skip line."""
    arguments, reason = toolchain_arguments()
    if reason:
        print(f"  {pkg_info.name}: skips, {reason}")
        return None
    return tuple(arguments)


def _asked(argv: list[str]) -> str:
    code, stdout = _run_probe(argv, timeout=30)
    return stdout.strip() if code == 0 else ""


def _raise_toolchain_error(message: str) -> None:
    raise SdkError(message, code="exec_failed")


def _msvc_environment(vswhere: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    if not vswhere.is_file():
        _raise_toolchain_error(
            "no C++ compiler is on PATH and Visual Studio's installer is not at"
            f" {vswhere}; install the Build Tools with the C++ workload, or set"
            " CXX to the compiler to build with"
        )
    component, batch = MSVC_TOOLS.get(platform.machine().upper(), MSVC_TOOLS_X64)
    installation = _asked(
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-requires",
            component,
            "-property",
            "installationPath",
        ]
    )
    if not installation:
        _raise_toolchain_error(
            "no C++ compiler is on PATH and no Visual Studio installation has the"
            f" C++ build tools ({component}); install the workload, or set CXX to"
            " the compiler to build with"
        )
    script = Path(installation) / "VC" / "Auxiliary" / "Build" / batch
    baseline = {k.upper(): v for k, v in os.environ.items()}
    entered = _from_set_output(_shell_set(f'@call "{script}" >nul\n@set\n'))
    if "VCTOOLSINSTALLDIR" not in entered:
        _raise_toolchain_error(
            f"{script} left no VCToolsInstallDir in the environment, so the C++"
            f" build tools of {installation} cannot be entered; repair the"
            " installation, or set CXX to the compiler to build with"
        )
    base_path_lower = {
        p.lower() for p in baseline.get("PATH", "").split(os.pathsep) if p
    }
    msvc_paths = tuple(
        p
        for p in entered.get("PATH", "").split(os.pathsep)
        if p and p.lower() not in base_path_lower
    )
    msvc_vars = {
        k: v for k, v in entered.items() if k != "PATH" and baseline.get(k) != v
    }
    return msvc_vars, msvc_paths


def _shell_set(script: str) -> str:
    with tempfile.TemporaryDirectory(prefix="workshop-msvc-") as home:
        batch = Path(home) / "enter.cmd"
        batch.write_text(script, encoding="utf-8")
        code, stdout = _run_probe([SHELL, "/d", "/c", str(batch)], timeout=120)
    return stdout if code == 0 else ""


def _from_set_output(text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key:
            parsed[key.upper()] = value
    return parsed
