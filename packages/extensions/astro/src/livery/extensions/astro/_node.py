"""Node and Astro command execution for the Astro workshop extension.

Every command runs on the workspace's pinned Node binary (resolved from
``PATH``) and reaches npm through [livery.toolroom.env.npm_cli][]
rather than assuming a ``bin/npm`` wrapper beside Node.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import livery.footman as footman
from livery.footman import fail
from livery.toolroom.env import StoreError, npm_cli, parse_exclude_newer
from livery.workshop import dependencies_cooldown, tool_receipts, undeployed

if TYPE_CHECKING:
    from livery.workshop import Package

#: Relative path to Astro's CLI entrypoint inside a package's node_modules.
ASTRO_ENTRY = Path("node_modules") / "astro" / "astro.js"

#: Built site output directory inside an Astro package.
DIST_DIR = "dist"

#: Astro's generated cache directory inside an Astro package.
CACHE_DIR = ".astro"

#: Executables exposed by an Astro package under ``fm run``.
VALID_EXECUTABLES = ("dev", "preview")


def _receipt_node(root: Path) -> Path | None:
    """Return the ``node`` binary named by *root*'s toolroom receipt, if present."""
    try:
        receipt = tool_receipts(root).get("node")
    except ValueError:
        return None
    if receipt is None:
        return None
    for entry in receipt.paths:
        directory = Path(entry)
        for name in ("node", "node.exe"):
            candidate = directory / name
            if candidate.is_file():
                return candidate.resolve()
    return None


def resolve_node(root: Path | None = None) -> Path:
    """Return the path to the pinned ``node`` executable.

    When *root* is supplied, checks ``.toolenv/receipts/node.json`` first
    so the first ``fm sync`` in a fresh worktree finds the just-deployed
    pinned Node even before ``PATH`` includes its tool directory.

    Raises:
        Failed: when ``node`` is absent, naming ``fm sync``.
    """
    if root is not None:
        deployed = _receipt_node(root)
        if deployed is not None:
            return deployed
    found = shutil.which("node")
    if found is None:
        undeployed("node")
    return Path(found).resolve()


def astro_script(package: Package) -> Path:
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


def lock_stamp_path(root: Path, package: Package) -> Path:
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


def npm_cooldown_args(root: Path, *, now: datetime | None = None) -> tuple[str, ...]:
    """Return npm ``--before`` flags matching ``[dependencies] exclude-newer``."""
    raw = dependencies_cooldown(root)
    if not raw:
        return ()
    cutoff = parse_exclude_newer(raw, now=now)
    return ("--before", cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"))


def sync_package(package: Package, root: Path) -> bool:
    """Install *package*'s locked npm dependencies via ``npm ci`` when needed.

    Returns ``True`` when ``npm ci`` ran and ``False`` when the recorded
    lockfile digest and installed Astro entrypoint already match.

    Raises:
        Failed: when ``package-lock.json`` is missing, ``node`` is not
            deployed, or npm is missing beside ``node``.
    """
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
    try:
        npm = npm_cli(node)
    except StoreError as error:
        fail(str(error))

    footman.run(
        [str(node), str(npm), "ci", "--no-audit", "--no-fund"],
        cwd=package.directory,
        env=_node_env(node),
    )
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(f"{digest}\n", encoding="utf-8")
    return True


def typecheck_package(
    package: Package,
    arguments: tuple[str, ...],
    *,
    root: Path | None = None,
) -> None:
    """Run ``astro check`` over *package* using the workspace's pinned Node."""
    node = resolve_node(root)
    script = astro_script(package)
    footman.run(
        [str(node), str(script), "check", *arguments],
        cwd=package.directory,
        env=_node_env(node),
    )


def build_package(
    package: Package,
    arguments: tuple[str, ...],
    *,
    root: Path | None = None,
) -> Path:
    """Run ``astro build`` for *package* and return its built ``dist/`` directory.

    Raises:
        Failed: when ``dist/`` does not exist after the build completes.
    """
    node = resolve_node(root)
    script = astro_script(package)
    footman.run(
        [str(node), str(script), "build", *arguments],
        cwd=package.directory,
        env=_node_env(node),
    )
    dist = package.directory / DIST_DIR
    if not dist.is_dir():
        fail(
            f"{package.path}: astro build produced no {DIST_DIR}/ directory;"
            " check outDir in astro.config.*"
        )
    return dist


def clean_package(package: Package) -> None:
    """Remove generated ``dist/`` and ``.astro/`` directories under *package*."""
    for name in (DIST_DIR, CACHE_DIR):
        target = package.directory / name
        if target.is_dir():
            shutil.rmtree(target)


def run_executable(
    package: Package,
    name: str,
    arguments: tuple[str, ...],
    *,
    root: Path | None = None,
) -> int:
    """Start ``astro dev`` or ``astro preview`` for *package* and return its exit code.

    Raises:
        Failed: when *name* is not one of ``dev`` or ``preview``.
    """
    if name not in VALID_EXECUTABLES:
        allowed = ", ".join(VALID_EXECUTABLES)
        fail(
            f"{package.path}: unknown Astro executable {name!r};"
            f" choose one of: {allowed}"
        )
    node = resolve_node(root)
    script = astro_script(package)
    result = footman.run(
        [str(node), str(script), name, *arguments],
        cwd=package.directory,
        env=_node_env(node),
        capture=False,
        nofail=True,
    )
    return result.code
