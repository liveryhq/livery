"""Shared Conan consumer installation, environment, and Rust/CMake helpers.

Both ``nanobind`` (``CMakeDeps`` / ``cmake-conan`` provider + Linux build
container) and ``rust`` (``PkgConfigDeps`` + ``pkgconf`` + target/CRT
validation) consume Conan packages through this module.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import livery.footman as footman
from livery.extensions.conan import _package
from livery.footman import fail

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from livery.workshop import ToolReceipt

#: Where a Linux build container keeps the conan it installs for itself.
CONTAINER_CONAN = "/opt/workshop-conan"

#: What a Linux build container runs as ``conan``: a script on every
#: build's PATH, in front of the container's own install.
CONTAINER_CONAN_COMMAND = "/usr/local/bin/conan"

#: Where a Linux build container finds the conan workspace file: beside
#: the package, which cibuildwheel copies to ``/project`` and builds
#: below it.
CONTAINER_WORKSPACE = "/project/conanws.yml"

#: Mapping from Rust target architecture prefixes to Conan ``arch`` values.
_RUST_ARCH_TO_CONAN: dict[str, str] = {
    "x86_64": "x86_64",
    "aarch64": "armv8",
    "i686": "x86",
    "i586": "x86",
    "x86": "x86",
    "armv7": "armv7",
    "armv7a": "armv7",
    "arm": "armv7",
}


def conan_home_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the active ``CONAN_HOME`` directory, creating it if missing."""
    source = os.environ if environ is None else environ
    raw = source.get("CONAN_HOME") or str(Path.home() / ".conan2")
    home = Path(raw)
    home.mkdir(parents=True, exist_ok=True)
    return home


def _receipted_env(held: Mapping[str, ToolReceipt], name: str, variable: str) -> str:
    """The value *name*'s receipt records for *variable*, or empty."""
    receipt = held.get(name)
    return receipt.env.get(variable, "") if receipt is not None else ""


def _resolved_dir(name: str) -> str:
    """The directory *name* runs from in this environment, or empty."""
    found = shutil.which(name)
    return str(Path(found).parent) if found else ""


def _receipted_path(held: Mapping[str, ToolReceipt], name: str) -> str:
    """The directory *name*'s receipt puts on PATH, or empty."""
    receipt = held.get(name)
    return receipt.paths[0] if receipt is not None and receipt.paths else ""


def _tool_receipts(root: Path) -> Mapping[str, ToolReceipt]:
    """Read tool receipts from *root*, returning empty on corrupt JSON."""
    from livery.workshop import tool_receipts

    try:
        return tool_receipts(root)
    except ValueError:
        return {}


def conan_tools(
    root: Path,
    *,
    require_provider: bool = True,
    caller: str = "nanobind",
) -> tuple[str, str, str]:
    """Resolve the cmake-conan provider file, conan's directory, and any gap message.

    Reads receipts from *root* first (pinned by ``toolroom.lock``) and falls
    back to the ambient environment / ``PATH``. When *require_provider* is
    False (as for ``PkgConfigDeps`` consumers such as ``rust``), only
    ``conan`` is required.
    """
    held = _tool_receipts(root)
    provider = (
        os.environ.get("CMAKE_CONAN_PROVIDER")
        or _receipted_env(held, "cmake_conan", "CMAKE_CONAN_PROVIDER")
        if require_provider
        else ""
    )
    conan = _receipted_path(held, "conan") or _resolved_dir("conan")
    checks = (
        (("the cmake-conan provider", provider), ("conan", conan))
        if require_provider
        else (("conan", conan),)
    )
    missing = [name for name, found in checks if not found]
    if not missing:
        return provider, conan, ""
    takes = "takes both" if require_provider else "takes it"
    return (
        provider,
        conan,
        f"{' and '.join(missing)} is not here: a {caller} build {takes}"
        f" from the store; `{footman.prog()} sync` supplies them, and an"
        " entered environment carries them",
    )


def conan_version(root: Path, conan: str) -> str:
    """The version of the conan a build uses: the receipt's, else the binary's own."""
    from livery.workshop import tool_receipts

    held = tool_receipts(root).get("conan")
    if held is not None and held.version:
        return held.version
    why = "a Linux build container installs conan at the host's version"
    remedy = f"`{footman.prog()} sync` writes the receipt that names it"
    try:
        result = footman.run([str(Path(conan) / "conan"), "--version"], nofail=True)
    except FileNotFoundError:
        fail(f"no conan at {conan}, and {why}; {remedy}")
    found = re.search(r"(\d+\.\d+\.\d+)", f"{result.stdout}{result.stderr}")
    if result.code != 0 or found is None:
        fail(
            f"conan at {conan} names no version (`conan --version` exited"
            f" {result.code}), and {why}; {remedy}"
        )
    return found.group(1)


def write_script(path: str, text: str) -> str:
    """The shell line that writes *text* to *path* as an executable script."""
    lines = " ".join(shlex.quote(line) for line in text.splitlines())
    target = shlex.quote(path)
    return f"rm -f {target} && printf '%s\\n' {lines} > {target} && chmod 755 {target}"


def container_conan_wrapper(conan: str = f"{CONTAINER_CONAN}/bin/conan") -> str:
    """The script a Linux build container runs as ``conan``: *conan*, then chown."""
    return "\n".join(
        (
            "#!/bin/sh",
            f'{conan} "$@"',
            "code=$?",
            'if [ -d "$CONAN_HOME" ]; then',
            '  chown -R "$(stat -c %u:%g "$CONAN_HOME")" "$CONAN_HOME"',
            "fi",
            'exit "$code"',
            "",
        )
    )


def container_conan_install(version: str) -> str:
    """The shell line a Linux build container runs before any wheel builds."""
    return (
        f"python -m venv {CONTAINER_CONAN}"
        f" && {CONTAINER_CONAN}/bin/pip install --quiet conan=={version}"
        f" && {write_script(CONTAINER_CONAN_COMMAND, container_conan_wrapper())}"
    )


def container_workspace(root: Path) -> Path | None:
    """The conan workspace file a Linux build container mounts; None without one."""
    if not (root / _package.WORKSPACE_FILE).is_file():
        return None
    path = root / ".workshop" / ".cache" / "conan" / _package.WORKSPACE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_package.workspace_file(root, absolute=True), encoding="utf-8")
    return path


def container_mounts(paths: Sequence[Path]) -> str:
    """The docker arguments that mount each of *paths* at its own path."""
    kept: list[Path] = []
    for path in paths:
        if not any(path == held or path.is_relative_to(held) for held in kept):
            kept = [held for held in kept if not held.is_relative_to(path)]
            kept.append(path)
    return " ".join(f"-v {path}:{path}" for path in kept)


def cmake_conan_environment(
    root: Path,
    *,
    tools_fn: Callable[[Path], tuple[str, str, str]] | None = None,
    version_fn: Callable[[Path, str], str] | None = None,
) -> dict[str, str]:
    """Build the ``cmake-conan`` + container environment for a CMake consumer."""
    from livery.workshop import store_home

    home = store_home()
    resolve_tools = conan_tools if tools_fn is None else tools_fn
    resolve_version = conan_version if version_fn is None else version_fn
    provider, conan, gap = resolve_tools(root)
    if gap:
        fail(gap)
    conan_home = conan_home_dir()
    env = {"CMAKE_CONAN_PROVIDER": provider, "CONAN_HOME": str(conan_home)}
    if sys.platform.startswith("linux"):
        mounts = container_mounts((root, home.root, conan_home, Path(provider).parent))
        workspace = container_workspace(root)
        if workspace is not None:
            mounts += f" -v {workspace}:{CONTAINER_WORKSPACE}:ro"
        env["CIBW_ENVIRONMENT_PASS_LINUX"] = (
            "CMAKE_CONAN_PROVIDER CONAN_HOME CONAN_INSTALL_ARGS"
            " SKBUILD_WHEEL_PY_API CMAKE_ARGS"
        )
        env["CIBW_CONTAINER_ENGINE"] = f"docker; create_args: {mounts}"
        env["CIBW_BEFORE_ALL_LINUX"] = container_conan_install(
            resolve_version(root, conan)
        )
    return env


def rust_crt_mode(rustflags: str) -> str:
    """Return ``"static"`` when *rustflags* has ``+crt-static``, else ``"dynamic"``."""
    mode = "dynamic"
    for token in rustflags.split():
        if "+crt-static" in token or "-crt-static" in token:
            last_plus = token.rfind("+crt-static")
            last_minus = token.rfind("-crt-static")
            mode = "static" if last_plus > last_minus else "dynamic"
    return mode


def _expected_os_arch(target_triple: str) -> tuple[str, str]:
    parts = [part.lower() for part in target_triple.strip().split("-") if part]
    if not parts:
        return "", ""
    arch = _RUST_ARCH_TO_CONAN.get(parts[0], parts[0])
    rest = "-".join(parts[1:])
    if "darwin" in rest or "apple" in rest:
        os_name = "Macos"
    elif "windows" in rest:
        os_name = "Windows"
    elif "linux" in rest:
        os_name = "Linux"
    else:
        os_name = ""
    return os_name, arch


def derive_conan_settings(
    target_triple: str,
    *,
    rustflags: str = "",
    build_type: str = "Release",
) -> dict[str, str]:
    """Derive Conan host settings from a Rust *target_triple* and *rustflags*."""
    os_name, arch = _expected_os_arch(target_triple)
    settings: dict[str, str] = {}
    if os_name:
        settings["os"] = os_name
    if arch:
        settings["arch"] = arch
    if build_type:
        settings["build_type"] = build_type
    if os_name == "Windows":
        if "gnu" in target_triple.lower():
            settings["compiler"] = "gcc"
        else:
            settings["compiler"] = "msvc"
            settings["compiler.runtime"] = rust_crt_mode(rustflags)
    return settings


def validate_rust_profile(
    profile_settings: Mapping[str, str],
    target_triple: str,
    *,
    rustflags: str = "",
) -> None:
    """Validate Conan *profile_settings* against a Rust *target_triple* and CRT mode.

    Raises:
        Failed: Naming both the Conan profile setting and the Rust target
            triple / CRT mode when ``os``, ``arch``, Windows ``compiler``,
            or Windows ``compiler.runtime`` disagrees.
    """
    expected_os, expected_arch = _expected_os_arch(target_triple)
    actual_os = profile_settings.get("os", "")
    if expected_os and actual_os and actual_os != expected_os:
        fail(
            f"conan profile os={actual_os} does not match Rust target"
            f" {target_triple} (expected os={expected_os})"
        )
    actual_arch = profile_settings.get("arch", "")
    if expected_arch and actual_arch and actual_arch != expected_arch:
        fail(
            f"conan profile arch={actual_arch} does not match Rust target"
            f" {target_triple} (expected arch={expected_arch})"
        )
    if expected_os == "Windows":
        lower_triple = target_triple.lower()
        compiler = profile_settings.get("compiler", "")
        if "gnu" in lower_triple:
            if compiler == "msvc":
                fail(
                    f"conan profile compiler={compiler} does not match Rust"
                    f" target {target_triple} (windows-gnu requires GNU/MinGW,"
                    " not compiler=msvc)"
                )
            return
        if compiler == "gcc":
            fail(
                f"conan profile compiler={compiler} does not match Rust target"
                f" {target_triple} (windows-msvc requires MSVC, not compiler=gcc)"
            )
        rust_crt = rust_crt_mode(rustflags)
        conan_runtime = profile_settings.get("compiler.runtime", "")
        if conan_runtime and conan_runtime != rust_crt:
            rust_flag = (
                "+crt-static" if rust_crt == "static" else "dynamic (-crt-static)"
            )
            fail(
                f"conan profile compiler.runtime={conan_runtime} does not match"
                f" Rust target {target_triple} CRT mode {rust_flag}"
            )


def verify_pkgconfig_outputs(conanfile: Path, output_dir: Path) -> None:
    """Refuse by name when any requirement in *conanfile* lacks a ``.pc`` file."""
    if not conanfile.is_file():
        return
    declared = _package.conan_requirements(conanfile)
    for requirement in declared:
        expected = output_dir / f"{requirement}.pc"
        if not expected.is_file():
            fail(
                f"{conanfile}: conan install did not produce pkg-config metadata"
                f" for required package {requirement!r} (missing {expected.name})"
            )


def _ninja_available(root: Path, env: Mapping[str, str]) -> bool:
    if _tool_receipts(root).get("ninja") is not None:
        return True
    return shutil.which("ninja", path=env.get("PATH")) is not None


def install_consumer(
    package_dir: Path,
    root: Path,
    *,
    generators: Sequence[str] = ("PkgConfigDeps",),
    output_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    build_modes: Sequence[str] = ("missing", "editable"),
    extra_args: Sequence[str] = (),
    target_triple: str = "",
    rustflags: str = "",
) -> dict[str, str]:
    """Run ``conan install`` for a consumer recipe under *package_dir*.

    Honours ``CONAN_HOME`` and workspace ``conanws.yml`` (passing
    ``--build=editable`` when present alongside ``--build=missing``),
    ensures and optionally validates the active Conan profile against a
    Rust *target_triple* and *rustflags*, and verifies generated ``.pc``
    files when ``PkgConfigDeps`` is active.

    Returns:
        The host Conan profile settings mapping from ``conan profile show``.
    """
    child_env = dict(os.environ if env is None else env)
    child_env["CONAN_HOME"] = str(conan_home_dir(child_env))
    _, conan_dir, _ = conan_tools(root, require_provider=False, caller="conan consumer")
    if conan_dir:
        current_path = child_env.get("PATH", "")
        parts = [part for part in current_path.split(os.pathsep) if part]
        if conan_dir not in parts:
            child_env["PATH"] = os.pathsep.join([conan_dir, *parts])

    for line in _package.ensure_profile(package_dir, env=child_env):
        print(line)
    settings = _package._host_settings(package_dir, env=child_env)
    if target_triple:
        validate_rust_profile(settings, target_triple, rustflags=rustflags)

    args = ["install", str(package_dir)]
    for gen in generators:
        args.extend(["-g", gen])
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        args.extend(["--output-folder", str(output_dir)])
    has_workspace = (root / _package.WORKSPACE_FILE).is_file()
    for mode in build_modes:
        if mode == "editable" and not has_workspace:
            continue
        args.append(f"--build={mode}")
    if _ninja_available(root, child_env) and not any(
        "tools.cmake.cmaketoolchain:generator=" in arg for arg in extra_args
    ):
        args.extend(["-c", "tools.cmake.cmaketoolchain:generator=Ninja"])
    args.extend(extra_args)

    result = _package._conan(package_dir, *args, env=child_env)
    if result.code != 0:
        fail(
            f"conan install ({package_dir.name}) exited {result.code}:\n"
            f"{result.stdout[-4000:]}{result.stderr[-2000:]}"
        )
    if "PkgConfigDeps" in generators and output_dir is not None:
        verify_pkgconfig_outputs(package_dir / _package.RECIPE_FILE, output_dir)
    return settings
