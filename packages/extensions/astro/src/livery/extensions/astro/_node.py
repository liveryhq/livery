"""Node and Astro command execution for the Astro workshop extension."""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol

import livery.footman as footman
from livery.footman import fail
from livery.workshop_sdk import (
    ExecRequest,
    answer,
    is_host_bound,
)
from livery.workshop_sdk import (
    exec as sdk_exec,
)

#: Relative path to Astro's CLI entrypoint inside a package's node_modules.
ASTRO_ENTRY = Path("node_modules") / "astro" / "astro.js"

#: Built site output directory inside an Astro package.
DIST_DIR = "dist"

#: Astro's generated cache directory inside an Astro package.
CACHE_DIR = ".astro"

#: Executables exposed by an Astro package under ``fm run``.
VALID_EXECUTABLES = ("dev", "preview")


class _PackageLike(Protocol):
    @property
    def directory(self) -> Path: ...

    @property
    def path(self) -> str: ...


def _npm_cli(node: Path) -> Path:
    """Return ``npm-cli.js`` shipped beside *node* in POSIX or Windows layout."""
    candidates = (
        node.parent.parent / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js",
        node.parent / "node_modules" / "npm" / "bin" / "npm-cli.js",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    fail(f"{node}: no npm beside it; looked for {candidates[0]} and {candidates[1]}")


def resolve_node(root: Path | None = None) -> Path:
    """Return the path to the pinned ``node`` executable strictly from receipts.

    Raises:
        Failed: when ``node`` is absent from ``.toolroom``, naming ``fm sync``.
    """
    del root
    if is_host_bound():
        found = answer("workshop.tool-path:node")
        if isinstance(found, str) and found:
            return Path(found).resolve()
    fail(f"node is not deployed in .toolroom; run `{footman.prog()} sync`")


def astro_script(package: _PackageLike) -> Path:
    """Return the Astro CLI script installed under *package*'s ``node_modules``.

    Raises:
        Failed: when ``node_modules/astro/astro.js`` is absent, naming
            ``fm sync``.
    """
    script = package.directory / ASTRO_ENTRY
    if not script.is_file():
        fail(
            f"{package.path}: {ASTRO_ENTRY.as_posix()} is missing;"
            f" run `{footman.prog()} sync` to install locked dependencies"
        )
    return script


def lock_stamp_path(root: Path, package: _PackageLike) -> Path:
    """Return the cache file storing the synced ``package-lock.json`` digest."""
    slug = package.path.replace("/", "__")
    return root / ".workshop" / ".cache" / "astro" / f"{slug}.lock-sha256"


def _node_env(node: Path) -> dict[str, str]:
    """Return an environment with *node*'s directory prepended to ``PATH``."""
    env = dict(os.environ)
    existing = env.get("PATH", "")
    node_dir = str(node.parent)
    env["PATH"] = f"{node_dir}{os.pathsep}{existing}" if existing else node_dir
    return env


def npm_cooldown_args(
    root: Path | None = None, *, now: datetime | None = None
) -> tuple[str, ...]:
    """Return npm ``--before`` flags matching ``[dependencies] exclude-newer``."""
    del root
    asked = {} if now is None else {"now": now.isoformat()}
    cutoff = str(answer("workshop.dependencies-cooldown-cutoff", payload=asked) or "")
    return ("--before", cutoff) if cutoff else ()


def _exec_node(
    argv: Sequence[str],
    *,
    pkg_rel: str,
    node: Path,
    nofail: bool = False,
) -> int:
    res = sdk_exec(
        ExecRequest(
            tuple(argv),
            cwd=pkg_rel or ".",
            env=_node_env(node),
        )
    )
    if res.exit_code != 0 and not nofail:
        detail = f"{res.stdout_text}{res.stderr_text}".strip()
        fail(f"{argv[0]} exited {res.exit_code}:\n{detail}")
    return res.exit_code


def sync_package(package: _PackageLike, root: Path) -> bool:
    """Install *package*'s locked npm dependencies via ``npm ci`` when needed."""
    lockfile = package.directory / "package-lock.json"
    if not lockfile.is_file():
        fail(
            f"{package.path}: package-lock.json is missing;"
            " commit a lockfile so `fm sync` runs `npm ci` instead of an"
            " unpinned `npm install`"
        )
    digest = hashlib.sha256(lockfile.read_bytes()).hexdigest()
    stamp = lock_stamp_path(root, package)
    installed = package.directory / ASTRO_ENTRY
    if (
        stamp.is_file()
        and installed.is_file()
        and stamp.read_text(encoding="utf-8").strip() == digest
    ):
        return False

    node = resolve_node(root)
    npm = _npm_cli(node)
    _exec_node(
        [str(node), str(npm), "ci", "--no-audit", "--no-fund"],
        pkg_rel=package.path,
        node=node,
    )
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(f"{digest}\n", encoding="utf-8")
    return True


def typecheck_package(
    package: _PackageLike,
    arguments: tuple[str, ...],
    *,
    root: Path | None = None,
) -> None:
    """Run ``astro check`` over *package* using the workspace's pinned Node."""
    node = resolve_node(root)
    script = astro_script(package)
    _exec_node(
        [str(node), str(script), "check", *arguments],
        pkg_rel=package.path,
        node=node,
    )


def build_package(
    package: _PackageLike,
    arguments: tuple[str, ...],
    *,
    root: Path | None = None,
) -> Path:
    """Run ``astro build`` for *package* and return its built ``dist/`` directory."""
    node = resolve_node(root)
    script = astro_script(package)
    _exec_node(
        [str(node), str(script), "build", *arguments],
        pkg_rel=package.path,
        node=node,
    )
    dist = package.directory / DIST_DIR
    if not dist.is_dir():
        fail(
            f"{package.path}: astro build produced no {DIST_DIR}/ directory;"
            " check outDir in astro.config.*"
        )
    return dist


def clean_package(package: _PackageLike) -> None:
    """Remove generated ``dist/`` and ``.astro/`` directories under *package*."""
    for name in (DIST_DIR, CACHE_DIR):
        target = package.directory / name
        if target.is_dir():
            shutil.rmtree(target)


def run_executable(
    package: _PackageLike,
    name: str,
    arguments: tuple[str, ...],
    *,
    root: Path | None = None,
) -> int:
    """Start ``astro dev`` or ``astro preview`` for *package*; return exit code."""
    if name not in VALID_EXECUTABLES:
        allowed = ", ".join(VALID_EXECUTABLES)
        fail(
            f"{package.path}: unknown Astro executable {name!r};"
            f" choose one of: {allowed}"
        )
    node = resolve_node(root)
    script = astro_script(package)
    return _exec_node(
        [str(node), str(script), name, *arguments],
        pkg_rel=package.path,
        node=node,
        nofail=True,
    )
