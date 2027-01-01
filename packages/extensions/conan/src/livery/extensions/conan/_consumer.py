"""Shared Conan consumer installation, environment, and Rust/CMake helpers.

Both ``nanobind`` (``CMakeDeps`` / ``cmake-conan`` provider + Linux build
container) and ``rust`` (``PkgConfigDeps`` + ``pkgconf`` + target/CRT
validation) consume Conan packages through this module.
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import sys
import threading
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import livery.footman as footman
from livery.extensions.conan import _package
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    PackageInfo,
    SdkError,
    answer,
    exec_tool,
)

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


def _rel_target_for(root: Path) -> str:
    ws_dir = Path(str(answer("workshop.workspace-dir")))
    return root.resolve().relative_to(ws_dir.resolve()).as_posix() or "."


def _receipted_env(
    held: Mapping[str, Mapping[str, Any]], name: str, variable: str
) -> str:
    """The value *name*'s receipt records for *variable*, or empty."""
    receipt = held.get(name)
    if receipt is None:
        return ""
    env_map = receipt.get("env")
    return str(env_map.get(variable, "")) if isinstance(env_map, Mapping) else ""


def _receipted_path(held: Mapping[str, Mapping[str, Any]], name: str) -> str:
    """The directory *name*'s receipt puts on PATH, or empty."""
    receipt = held.get(name)
    if receipt is None:
        return ""
    paths = receipt.get("paths")
    return str(paths[0]) if isinstance(paths, (list, tuple)) and paths else ""


def _tool_receipts(root: Path) -> Mapping[str, Mapping[str, Any]]:
    """Read tool receipts from *root* via the bound SDK host, or empty."""
    raw = answer("workshop.tool-receipts", _rel_target_for(root))
    return raw if isinstance(raw, Mapping) else {}


def _try_deployed_tool(root: Path, tool_name: str) -> Path | None:
    """Resolve deployed *tool_name* under *root* via the bound SDK host."""
    raw = answer(f"workshop.tool-path:{tool_name}", _rel_target_for(root))
    return Path(raw) if isinstance(raw, str) and raw else None


def conan_tools(
    root: Path,
    *,
    require_provider: bool = True,
    caller: str = "nanobind",
) -> tuple[str, str, str]:
    """Resolve the cmake-conan provider file, conan's directory, and any gap message.

    Reads receipts strictly from *root*'s ``.toolroom`` (pinned by
    ``toolroom.lock``) without falling back to ambient ``PATH``. Honours
    ``CMAKE_CONAN_PROVIDER`` for container builds. When *require_provider* is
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
    conan_bin = _try_deployed_tool(root, "conan")
    conan = str(conan_bin.parent) if conan_bin is not None else ""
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
    held = _tool_receipts(root).get("conan")
    if held is not None and held.get("version"):
        return str(held["version"])
    why = "a Linux build container installs conan at the host's version"
    remedy = f"`{footman.prog()} sync` writes the receipt that names it"
    exe = str(Path(conan) / "conan")
    try:
        res = exec_tool(ExecRequest(argv=(exe, "--version")))
    except SdkError:
        fail(f"no conan at {conan}, and {why}; {remedy}")
    code = res.exit_code
    combined = f"{res.stdout_text}{res.stderr_text}"
    found = re.search(r"(\d+\.\d+\.\d+)", combined)
    if code != 0 or found is None:
        fail(
            f"conan at {conan} names no version (`conan --version` exited"
            f" {code}), and {why}; {remedy}"
        )
    return found.group(1)


def write_script(path: str, text: str) -> str:
    """The shell line that writes *text* to *path* as an executable script."""
    lines = " ".join(shlex.quote(line) for line in text.splitlines())
    target = shlex.quote(path)
    return f"rm -f {target} && printf '%s\\n' {lines} > {target} && chmod 755 {target}"


def container_conan_wrapper(conan: str = f"{CONTAINER_CONAN}/bin/conan") -> str:
    """The script a Linux build container runs as ``conan``: *conan*, then chown."""
    bin_dir = shlex.quote(str(Path(conan).parent))
    return "\n".join(
        (
            "#!/bin/sh",
            f'PATH={bin_dir}:"$PATH"',
            "export PATH",
            f'{conan} "$@"',
            "code=$?",
            'if [ -d "$CONAN_HOME" ]; then',
            '  chown -R "$(stat -c %u:%g "$CONAN_HOME")" "$CONAN_HOME" || true',
            "fi",
            'exit "$code"',
            "",
        )
    )


def _linux_uv_cache_dir() -> Path:
    """Return the host ``uv`` cache directory to bind-mount into Linux containers."""
    if raw := os.environ.get("UV_CACHE_DIR"):
        return Path(raw)
    if xdg := os.environ.get("XDG_CACHE_HOME"):
        return Path(xdg) / "uv"
    return Path.home() / ".cache" / "uv"


def container_conan_install(version: str, *, uv: str = "uv") -> str:
    """The shell line a Linux build container runs before any wheel builds."""
    candidates = " ".join(dict.fromkeys((shlex.quote(uv), "uv")))
    return (
        f'_uv=""; for _cand in {candidates}; do'
        ' if "$_cand" --version >/dev/null 2>&1; then _uv="$_cand"; break; fi;'
        " done;"
        ' if [ -n "$_uv" ]; then'
        f' "$_uv" venv --python python {CONTAINER_CONAN}'
        f' && "$_uv" pip install --python {CONTAINER_CONAN}/bin/python'
        f" --link-mode=copy --quiet conan=={version} ninja;"
        " else"
        f" python -m venv {CONTAINER_CONAN}"
        f" && {CONTAINER_CONAN}/bin/pip install --no-cache-dir --quiet"
        f" conan=={version} ninja;"
        " fi"
        ' && if [ -n "${UV_CACHE_DIR:-}" ] && [ -d "$UV_CACHE_DIR" ]; then'
        ' chown -R "$(stat -c %u:%g "$UV_CACHE_DIR")" "$UV_CACHE_DIR" || true; fi'
        f" && ln -sf {CONTAINER_CONAN}/bin/ninja /usr/local/bin/ninja"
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


def _store_home_root() -> Path:
    return Path(str(answer("workshop.store-home")))


def cmake_conan_environment(
    root: Path,
    *,
    tools_fn: Callable[[Path], tuple[str, str, str]] | None = None,
    version_fn: Callable[[Path, str], str] | None = None,
) -> dict[str, str]:
    """Build the ``cmake-conan`` + container environment for a CMake consumer."""
    home_root = _store_home_root()
    resolve_tools = conan_tools if tools_fn is None else tools_fn
    resolve_version = conan_version if version_fn is None else version_fn
    provider, conan, gap = resolve_tools(root)
    if gap:
        fail(gap)
    conan_home = conan_home_dir()
    env = {"CMAKE_CONAN_PROVIDER": provider, "CONAN_HOME": str(conan_home)}
    if _workspace_has_rust(root):
        rust_env = rust_build_env(root)
        for key in ("PATH", "CARGO_HOME", "CC", "CXX"):
            if rust_env.get(key):
                env[key] = rust_env[key]
    if sys.platform.startswith("linux"):
        uv_cache = _linux_uv_cache_dir()
        uv_cache.mkdir(parents=True, exist_ok=True)
        uv_bin = _try_deployed_tool(root, "uv")
        mount_paths: tuple[Path, ...] = (
            root,
            home_root,
            conan_home,
            uv_cache,
            Path(provider).parent,
            *((uv_bin.parent,) if uv_bin is not None else ()),
        )
        mounts = container_mounts(mount_paths)
        workspace = container_workspace(root)
        if workspace is not None:
            mounts += f" -v {workspace}:{CONTAINER_WORKSPACE}:ro"
        env["UV_CACHE_DIR"] = str(uv_cache)
        env["CIBW_ENVIRONMENT_PASS_LINUX"] = (
            "CMAKE_CONAN_PROVIDER CONAN_HOME CONAN_INSTALL_ARGS"
            " SKBUILD_WHEEL_PY_API CMAKE_ARGS UV_CACHE_DIR"
        )
        env["CIBW_CONTAINER_ENGINE"] = f"docker; create_args: {mounts}"
        env["CIBW_BEFORE_ALL_LINUX"] = container_conan_install(
            resolve_version(root, conan),
            uv=str(uv_bin) if uv_bin is not None else "uv",
        )
    return env


def _discover_workspace_packages(root: Path) -> tuple[_package.ConanPackageView, ...]:
    return _package._discover_packages_at(root)


def _workspace_has_rust(root: Path) -> bool:
    """Return whether *root* is a workspace holding at least one ``rust`` member."""
    if not (root / "workshop.toml").is_file():
        return False
    return any("rust" in pkg.extensions for pkg in _discover_workspace_packages(root))


def rust_build_env(root: Path, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Merge pinned Rust ``PATH`` and host C/C++ environment into *base*."""
    if not _workspace_has_rust(root):
        return dict(os.environ if base is None else base)
    import livery.extensions.cpp as cpp

    tc = cpp.toolchain_env()
    if base is None:
        env = dict(tc)
    else:
        env = dict(base)
        for key, value in tc.items():
            env.setdefault(key, value)
    rust_dir = _receipted_path(_tool_receipts(root), "rust")
    if rust_dir:
        resolved = str(Path(rust_dir).resolve())
        existing = [part for part in env.get("PATH", "").split(os.pathsep) if part]
        if resolved not in existing:
            env["PATH"] = os.pathsep.join([resolved, *existing])
    return env


def _parse_bool_option(raw: str) -> bool | None:
    lowered = raw.strip().lower()
    if lowered in ("true", "1"):
        return True
    if lowered in ("false", "0"):
        return False
    return None


def _record_shared_option(target: dict[str, bool], expr: str) -> None:
    key, sep, val = expr.partition("=")
    if not sep:
        return
    parsed = _parse_bool_option(val)
    if parsed is None:
        return
    pkg_part, colon, opt = key.strip().rpartition(":")
    if not colon or opt.strip() != "shared":
        return
    target[pkg_part.strip()] = parsed


def _cli_shared_overrides(tokens: Sequence[str]) -> dict[str, bool]:
    overrides: dict[str, bool] = {}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in ("-o", "--options", "-o:h", "-o:a", "--options:h", "--options:a"):
            if idx + 1 < len(tokens):
                _record_shared_option(overrides, tokens[idx + 1])
                idx += 2
                continue
        elif tok.startswith(("-o=", "--options=", "-o:h=", "-o:a=")):
            _record_shared_option(overrides, tok.split("=", 1)[1])
        idx += 1
    return overrides


def _recipe_shared_options(recipe: Path) -> tuple[str, dict[str, bool]]:
    """Read ``package_type`` and ``shared`` option defaults from *recipe* AST."""
    package_type = ""
    defaults: dict[str, bool] = {}
    try:
        tree = ast.parse(recipe.read_text("utf-8"))
    except (OSError, SyntaxError):
        return package_type, defaults

    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Name)
                and target.id == "package_type"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                package_type = node.value.value
            elif (
                isinstance(target, ast.Name)
                and target.id == "default_options"
                and isinstance(node.value, ast.Dict)
            ):
                for key_node, val_node in zip(
                    node.value.keys, node.value.values, strict=False
                ):
                    if (
                        isinstance(key_node, ast.Constant)
                        and isinstance(key_node.value, str)
                        and isinstance(val_node, ast.Constant)
                        and isinstance(val_node.value, bool)
                    ):
                        pkg_part, colon, opt = key_node.value.rpartition(":")
                        if opt.strip() == "shared":
                            defaults[pkg_part.strip() if colon else "shared"] = (
                                val_node.value
                            )
            elif (
                isinstance(target, ast.Attribute)
                and target.attr == "shared"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, bool)
                and isinstance(target.value, ast.Subscript)
                and isinstance(target.value.slice, ast.Constant)
                and isinstance(target.value.slice.value, str)
            ):
                defaults[target.value.slice.value.strip()] = node.value.value
    return package_type, defaults


def _match_shared_override(overrides: Mapping[str, bool], name: str) -> bool | None:
    for pattern in (name, f"{name}/*"):
        if pattern in overrides:
            return overrides[pattern]
    for pattern, value in overrides.items():
        if pattern.startswith(f"{name}/"):
            return value
    return overrides.get("*")


def _is_shared_rust_package(
    pkg: _package.ConanPackageView,
    *,
    cli_overrides: Mapping[str, bool],
    other_recipes: Sequence[Path],
) -> bool:
    cli_val = _match_shared_override(cli_overrides, pkg.name)
    if cli_val is not None:
        return cli_val
    for recipe in other_recipes:
        _, opts = _recipe_shared_options(recipe)
        val = _match_shared_override(opts, pkg.name)
        if val is not None:
            return val
    own_recipe = pkg.directory / _package.RECIPE_FILE
    pkg_type, own_opts = _recipe_shared_options(own_recipe)
    if pkg_type == "shared-library":
        return True
    own_val = _match_shared_override(own_opts, pkg.name)
    if own_val is not None:
        return own_val
    return own_opts.get("shared", False)


def check_rust_staticlib_closure(
    package_dir: Path,
    root: Path,
    *,
    extra_args: Sequence[str] = (),
) -> None:
    """Refuse before compilation when 2+ Rust ``staticlib`` packages enter a closure.

    Two Rust ``staticlib`` archives linked into one C/C++ or ``nanobind``
    binary collide on unmangled ``libstd`` symbols (``rust-lang/rust#73632``).
    Inspects the transitive dependency closure from *package_dir* under
    *root*, naming all colliding Rust ``staticlib`` Conan packages and
    teaching both ``shared=True`` and a single C-ABI facade crate.
    """
    if (
        not (root / "workshop.toml").is_file()
        or not (package_dir / _package.RECIPE_FILE).is_file()
    ):
        return
    packages = _discover_workspace_packages(root)
    by_name = {pkg.name: pkg for pkg in packages}
    by_path = {pkg.path: pkg for pkg in packages}
    by_dir = {pkg.directory.resolve(): pkg for pkg in packages}

    resolved_target = package_dir.resolve()
    target = by_dir.get(resolved_target)

    queue: deque[Path] = deque([resolved_target])
    visited_dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    closure: dict[str, _package.ConanPackageView] = {}
    if target is not None:
        closure[target.name] = target

    while queue:
        cur_dir = queue.popleft().resolve()
        if cur_dir in seen_dirs:
            continue
        seen_dirs.add(cur_dir)
        visited_dirs.append(cur_dir)
        cur_pkg = by_dir.get(cur_dir)
        next_pkgs: list[_package.ConanPackageView] = []
        recipe = cur_dir / _package.RECIPE_FILE
        if recipe.is_file():
            for req_name in _package.conan_requirements(recipe):
                if req_name in by_name:
                    next_pkgs.append(by_name[req_name])
        if cur_pkg is not None:
            for dep_path, dep_kind in cur_pkg.depends:
                if dep_kind != "test" and dep_path in by_path:
                    next_pkgs.append(by_path[dep_path])
        for nxt in next_pkgs:
            closure[nxt.name] = nxt
            queue.append(nxt.directory)

    rust_conan = sorted(
        (
            pkg
            for pkg in closure.values()
            if "rust" in pkg.extensions and _package.is_conan_package(pkg)
        ),
        key=lambda pkg: pkg.name,
    )
    if len(rust_conan) < 2:
        return

    cli_tokens = [
        *shlex.split(os.environ.get("CONAN_INSTALL_ARGS", "")),
        *extra_args,
    ]
    cli_overrides = _cli_shared_overrides(cli_tokens)
    staticlibs: list[str] = []
    for rpkg in rust_conan:
        own_dir = rpkg.directory.resolve()
        other_recipes = [
            d / _package.RECIPE_FILE
            for d in visited_dirs
            if d != own_dir and (d / _package.RECIPE_FILE).is_file()
        ]
        if not _is_shared_rust_package(
            rpkg, cli_overrides=cli_overrides, other_recipes=other_recipes
        ):
            staticlibs.append(rpkg.name)

    if len(staticlibs) >= 2:
        target_name = target.path if target is not None else package_dir.name
        listed = ", ".join(staticlibs)
        fail(
            f"{target_name}: link closure pulls in multiple Rust staticlib Conan"
            f" packages ({listed}), which collide on unmangled libstd runtime"
            " symbols (rust-lang/rust#73632). Build all but one with shared=True"
            f' (cdylib, e.g. default_options = {{"{staticlibs[0]}/*:shared":'
            " True}) or combine them behind a single C-ABI facade crate"
            " (rust-c-library)."
        )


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
    del env
    return _try_deployed_tool(root, "ninja") is not None


#: Serializes concurrent ``conan install`` runs sharing ``CONAN_HOME`` and
#: editable sibling build directories across parallel build threads.
_INSTALL_LOCK = threading.Lock()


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
    with _INSTALL_LOCK:
        check_rust_staticlib_closure(package_dir, root, extra_args=extra_args)
        child_env = rust_build_env(root, env)
        child_env["CONAN_HOME"] = str(conan_home_dir(child_env))
        _, conan_dir, _ = conan_tools(
            root, require_provider=False, caller="conan consumer"
        )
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


__all__ = [
    "CONTAINER_CONAN",
    "CONTAINER_CONAN_COMMAND",
    "CONTAINER_WORKSPACE",
    "PackageInfo",
    "check_rust_staticlib_closure",
    "cmake_conan_environment",
    "conan_home_dir",
    "conan_tools",
    "conan_version",
    "container_conan_install",
    "container_conan_wrapper",
    "container_mounts",
    "container_workspace",
    "derive_conan_settings",
    "install_consumer",
    "rust_build_env",
    "rust_crt_mode",
    "validate_rust_profile",
    "verify_pkgconfig_outputs",
    "write_script",
]
