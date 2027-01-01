"""Mount themed ``rustdoc`` API reference pages into the ``docs`` extension's site.

When both ``docs`` and ``rust`` are mounted, ``docs.rustdoc`` runs
``cargo doc --no-deps --locked`` across every Rust package that has not opted
out via ``[docs] api = false``, bridging Zensical's Material/Livery light and
dark palette and typography via ``--extend-css`` and ``--html-in-header``.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.footman as footman
from livery.extensions.rust._manifest import _read_cargo_toml
from livery.extensions.rust._toolchain import resolve_rust_tool, rust_env
from livery.extensions.rust._workspace import package_cargo_manifests
from livery.footman import fail
from livery.workshop_sdk import (
    StepInput,
    UnitResult,
    effective_package_contract,
    extension_set,
    judged,
    step_packages,
    workspace_dir,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from livery.workshop_sdk import Package

#: Extension name owning Rust packages.
EXTENSION = "rust"

#: Generated docs tree inside each package's ``docs/``.
GENERATED_DIR = "_generated"

#: Subdirectory inside ``docs/_generated/`` holding mounted API pages.
API_DIR = "api"

#: Emitted nav block name placed by ``docs/nav.toml`` or appended automatically.
NAV_BLOCK = "api"

#: Workspace-relative cache holding the bridge assets and Cargo doc target dir.
RUSTDOC_CACHE_DIR = Path(".workshop") / ".cache" / "rustdoc"

_BRIDGE_CSS = """\
/* Livery / Zensical theme bridge for rustdoc (Paper light & Slate dark). */

:root,
:root[data-theme="light"] {
  --main-background-color: #faf9f6;
  --main-color: #141413;
  --settings-input-color: #1d4ed8;
  --settings-input-border-color: #cbc6ba;
  --settings-button-color: #141413;
  --settings-button-border-focus: #1d4ed8;
  --sidebar-background-color: #f2f0ea;
  --sidebar-background-color-hover: #e8e5dc;
  --code-block-background-color: #f2f0ea;
  --scrollbar-track-background-color: #f2f0ea;
  --scrollbar-thumb-background-color: #cbc6ba;
  --scrollbar-color: #cbc6ba #f2f0ea;
  --headings-border-bottom-color: #e2dfd7;
  --border-color: #e2dfd7;
  --button-background-color: #ffffff;
  --right-side-color: #5a574f;
  --code-attribute-color: #5a574f;
  --toggles-color: #5a574f;
  --toggle-filter: none;
  --search-input-focused-border-color: #1d4ed8;
  --copy-path-button-color: #5a574f;
  --copy-path-img-filter: none;
  --codeblock-copy-button-bg: #ffffff;
  --codeblock-copy-button-border: #e2dfd7;
  --type-link-color: #1d4ed8;
  --trait-link-color: #1e40af;
  --assoc-item-link-color: #1d4ed8;
  --function-link-color: #1d4ed8;
  --macro-link-color: #1e40af;
  --keyword-link-color: #1d4ed8;
  --mod-link-color: #1d4ed8;
  --link-color: #1d4ed8;
  --font-family:
    system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  --font-family-code:
    ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono",
    monospace;
  --livery-bar-bg: #f2f0ea;
  --livery-bar-border: #e2dfd7;
  --livery-bar-fg: #141413;
  --livery-bar-muted: #5a574f;
  --livery-bar-accent: #1d4ed8;
}

:root[data-theme="dark"],
:root[data-theme="ayu"] {
  --main-background-color: #0e1014;
  --main-color: #eef1f6;
  --settings-input-color: #60a5fa;
  --settings-input-border-color: #373f52;
  --settings-button-color: #eef1f6;
  --settings-button-border-focus: #60a5fa;
  --sidebar-background-color: #151820;
  --sidebar-background-color-hover: #1b1f29;
  --code-block-background-color: #151820;
  --scrollbar-track-background-color: #151820;
  --scrollbar-thumb-background-color: #373f52;
  --scrollbar-color: #373f52 #151820;
  --headings-border-bottom-color: #262b38;
  --border-color: #262b38;
  --button-background-color: #151820;
  --right-side-color: #9aa3b5;
  --code-attribute-color: #9aa3b5;
  --toggles-color: #9aa3b5;
  --search-input-focused-border-color: #60a5fa;
  --copy-path-button-color: #9aa3b5;
  --codeblock-copy-button-bg: #1b1f29;
  --codeblock-copy-button-border: #262b38;
  --type-link-color: #60a5fa;
  --trait-link-color: #93c5fd;
  --assoc-item-link-color: #60a5fa;
  --function-link-color: #60a5fa;
  --macro-link-color: #93c5fd;
  --keyword-link-color: #60a5fa;
  --mod-link-color: #60a5fa;
  --link-color: #60a5fa;
  --font-family:
    system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  --font-family-code:
    ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono",
    monospace;
  --livery-bar-bg: #151820;
  --livery-bar-border: #262b38;
  --livery-bar-fg: #eef1f6;
  --livery-bar-muted: #9aa3b5;
  --livery-bar-accent: #60a5fa;
}

body {
  font-family: var(--font-family);
  -webkit-font-smoothing: antialiased;
}

code,
pre,
.rustdoc .code-header,
.docblock code {
  font-family: var(--font-family-code);
}

.livery-rustdoc-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 14px;
  margin: 0 0 18px;
  background-color: var(--livery-bar-bg);
  border: 1px solid var(--livery-bar-border);
  border-radius: 6px;
  font-family: var(--font-family);
  font-size: 0.85rem;
  color: var(--livery-bar-muted);
}

.livery-rustdoc-bar a {
  color: var(--livery-bar-accent);
  text-decoration: none;
  font-weight: 500;
}

.livery-rustdoc-bar a:hover {
  text-decoration: underline;
}
"""

_BRIDGE_HEADER = """\
<script>
(() => {
  function zensicalTheme() {
    try {
      for (let i = 0; i < localStorage.length; i += 1) {
        const key = localStorage.key(i);
        if (key && (key === "__palette" || key.endsWith(".__palette"))) {
          const raw = localStorage.getItem(key);
          if (!raw) continue;
          const parsed = JSON.parse(raw);
          const color = parsed && parsed.color;
          if (color && color.scheme === "slate") return "dark";
          if (color && color.scheme === "default") return "light";
          if (color && color.media === "(prefers-color-scheme)") {
            return window.matchMedia("(prefers-color-scheme: dark)").matches
              ? "dark"
              : "light";
          }
        }
      }
    } catch (_) {}
    try {
      const m = document.cookie.match(
        /(?:^|;\\s*)livery-theme=(system|light|dark)(?:;|$)/
      );
      const mode = (m && m[1]) || localStorage.getItem("livery-theme");
      if (mode === "dark") return "dark";
      if (mode === "light") return "light";
      if (mode === "system") {
        return window.matchMedia("(prefers-color-scheme: dark)").matches
          ? "dark"
          : "light";
      }
    } catch (_) {}
    return null;
  }

  const synced = zensicalTheme();
  if (synced) {
    try {
      localStorage.setItem("rustdoc-theme", synced);
      localStorage.setItem("rustdoc-use-system-theme", "false");
    } catch (_) {}
    document.documentElement.dataset.theme = synced;
  }

  function insertBreadcrumb() {
    const target =
      document.getElementById("main-content") || document.querySelector("main");
    if (!target || document.querySelector(".livery-rustdoc-bar")) return;
    const vars = document.querySelector('meta[name="rustdoc-vars"]');
    const rootPath = (vars && vars.getAttribute("data-root-path")) || "../";
    const bar = document.createElement("nav");
    bar.className = "livery-rustdoc-bar";
    bar.setAttribute("aria-label", "Documentation navigation");
    const back = document.createElement("a");
    back.href = rootPath + "../index.html";
    back.textContent = "\\u2190 Package overview";
    const index = document.createElement("a");
    index.href = rootPath + "index.html";
    index.textContent = "API index";
    bar.appendChild(back);
    bar.appendChild(index);
    target.insertBefore(bar, target.firstChild);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", insertBreadcrumb);
  } else {
    insertBreadcrumb();
  }
})();
</script>
"""


def declines_api(package: Package) -> bool:
    """Whether *package* opts out of API docs via ``[docs] api = false``."""
    try:
        ws_root: Path | None = package.root
    except ValueError:
        ws_root = None
    table = effective_package_contract(ws_root, package).get("docs") or {}
    return isinstance(table, dict) and table.get("api") is False


def _bin_targets(
    crate_dir: Path, data: Mapping[str, Any], pkg_name: str
) -> tuple[str, ...]:
    """Return binary target names declared or auto-discovered in *crate_dir*."""
    pkg_tbl = data.get("package")
    autobins = (
        pkg_tbl.get("autobins", True) is not False
        if isinstance(pkg_tbl, dict)
        else True
    )
    bins: list[str] = []
    raw_bins = data.get("bin")
    if isinstance(raw_bins, list):
        for entry in raw_bins:
            if isinstance(entry, dict) and isinstance(bname := entry.get("name"), str):
                bins.append(bname)
    if not bins and autobins and (crate_dir / "src" / "main.rs").is_file():
        bins.append(pkg_name)
    return tuple(bins)


def _crate_doc_targets(
    root: Path, crate_dir: Path
) -> tuple[str, tuple[str, ...]] | None:
    """Return ``(cargo_pkg_name, doc_dir_names)`` for *crate_dir*, or ``None``."""
    data = _read_cargo_toml(root, crate_dir)
    pkg_tbl = data.get("package")
    if not isinstance(pkg_tbl, dict):
        return None
    raw_name = pkg_tbl.get("name")
    pkg_name = raw_name.strip() if isinstance(raw_name, str) and raw_name else ""
    if not pkg_name:
        return None

    doc_dirs: list[str] = []
    lib_tbl = data.get("lib")
    autolib = pkg_tbl.get("autolib", True) is not False
    if isinstance(lib_tbl, dict):
        lib_name = lib_tbl.get("name")
        resolved_lib = (
            lib_name.strip()
            if isinstance(lib_name, str) and lib_name.strip()
            else pkg_name
        )
        doc_dirs.append(resolved_lib.replace("-", "_"))
    elif autolib and (crate_dir / "src" / "lib.rs").is_file():
        doc_dirs.append(pkg_name.replace("-", "_"))

    if not doc_dirs:
        doc_dirs.extend(
            bname.replace("-", "_") for bname in _bin_targets(crate_dir, data, pkg_name)
        )

    if not doc_dirs:
        return None
    return pkg_name, tuple(dict.fromkeys(doc_dirs))


def _owns_api_docs(package: Package) -> bool:
    """Whether ``rustdoc`` owns *package*'s API pages (yields to ``python``)."""
    exts = extension_set(package)
    return EXTENSION in exts and "python" not in exts


def documented_crates(package: Package) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Return ``((cargo_pkg_name, doc_dir_names), ...)`` for *package*."""
    if not _owns_api_docs(package) or declines_api(package):
        return ()
    found: list[tuple[str, tuple[str, ...]]] = []
    for rel in package_cargo_manifests(package.root, package):
        target = _crate_doc_targets(package.root, package.root / rel)
        if target is not None:
            found.append(target)
    return tuple(found)


def _clear_package_api(package: Package) -> None:
    """Remove any stale generated API directory and ``nav.api.toml`` for *package*."""
    generated = package.directory / "docs" / GENERATED_DIR
    shutil.rmtree(generated / API_DIR, ignore_errors=True)
    (generated / f"nav.{NAV_BLOCK}.toml").unlink(missing_ok=True)


def _write_bridge_assets(cache_dir: Path) -> tuple[Path, Path]:
    """Materialise Zensical bridge CSS and header HTML under *cache_dir*."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    css_path = cache_dir / "zensical-bridge.css"
    header_path = cache_dir / "zensical-header.html"
    css_path.write_text(_BRIDGE_CSS, encoding="utf-8")
    header_path.write_text(_BRIDGE_HEADER, encoding="utf-8")
    return css_path, header_path


def _copy_crate_doc_tree(
    doc_root: Path,
    dest: Path,
    *,
    other_crate_dirs: frozenset[str],
) -> None:
    """Copy *doc_root* into *dest*, omitting crates owned by other packages."""
    src_root = doc_root / "src"

    def _ignore(directory: str, names: list[str]) -> list[str]:
        current = Path(directory)
        if current in (doc_root, src_root):
            return [name for name in names if name in other_crate_dirs]
        return []

    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(doc_root, dest, ignore=_ignore)


def _write_api_index_and_nav(
    package: Package,
    crate_entries: Sequence[tuple[str, str]],
) -> None:
    """Write ``docs/_generated/api/index.md`` and ``docs/_generated/nav.api.toml``."""
    generated = package.directory / "docs" / GENERATED_DIR
    api_dir = generated / API_DIR
    lines = [
        f"# `{package.name}` API Reference",
        "",
        "Rust crate documentation generated by `rustdoc`:",
        "",
    ]
    for crate_name, doc_dir in crate_entries:
        lines.append(f"- [`{crate_name}`]({doc_dir}/index.html)")
    lines.append("")
    (api_dir / "index.md").write_text("\n".join(lines), encoding="utf-8")

    label = crate_entries[0][0] if len(crate_entries) == 1 else package.name
    block = generated / f"nav.{NAV_BLOCK}.toml"
    block.write_text(
        f"# The {NAV_BLOCK!r} nav block, emitted by its generator; the authored"
        f" nav.toml places it.\n"
        "nav = [\n"
        '{ "API" = [\n'
        f'    {{ "{label}" = "{GENERATED_DIR}/{API_DIR}/index.md" }},\n'
        "] },\n"
        "]\n",
        encoding="utf-8",
    )


def build_rustdoc_pages(root: Path, packages: Sequence[Package]) -> list[str]:
    """Generate themed ``rustdoc`` API pages for documented Rust *packages*."""
    documented: list[tuple[Package, tuple[tuple[str, tuple[str, ...]], ...]]] = []
    for package in packages:
        if not _owns_api_docs(package):
            continue
        targets = documented_crates(package)
        if not targets:
            _clear_package_api(package)
            continue
        documented.append((package, targets))

    if not documented:
        return []

    cache_dir = root / RUSTDOC_CACHE_DIR
    css_path, header_path = _write_bridge_assets(cache_dir)
    target_dir = cache_dir / "target"
    doc_root = target_dir / "doc"
    shutil.rmtree(doc_root, ignore_errors=True)

    crate_names = tuple(
        dict.fromkeys(
            crate_name for _pkg, targets in documented for crate_name, _dirs in targets
        )
    )
    cargo = resolve_rust_tool(root, "cargo")
    documented_pkgs = tuple(pkg for pkg, _targets in documented)
    env = rust_env(root, packages=documented_pkgs)
    rel_css = css_path.relative_to(root).as_posix()
    rel_header = header_path.relative_to(root).as_posix()
    extra_flags = f"--extend-css {rel_css} --html-in-header {rel_header}"
    existing_flags = env.get("RUSTDOCFLAGS", "").strip()
    env["RUSTDOCFLAGS"] = (
        f"{existing_flags} {extra_flags}".strip() if existing_flags else extra_flags
    )

    pkg_flags = [arg for crate in crate_names for arg in ("-p", crate)]
    cmd = [
        str(cargo),
        "doc",
        "--no-deps",
        "--locked",
        "--target-dir",
        str(target_dir),
        *pkg_flags,
    ]
    res = footman.run(cmd, cwd=root, env=env, nofail=True, recorded=False)
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"cargo doc exited {res.code}:\n{detail}")

    all_doc_dirs = {
        doc_dir
        for _pkg, targets in documented
        for _crate, dirs in targets
        for doc_dir in dirs
    }
    written: list[str] = []
    for package, targets in documented:
        own_dirs = {doc_dir for _crate, dirs in targets for doc_dir in dirs}
        crate_entries: list[tuple[str, str]] = []
        for crate_name, dirs in targets:
            for doc_dir in dirs:
                if (doc_root / doc_dir / "index.html").is_file():
                    crate_entries.append((crate_name, doc_dir))
                    break
        if not crate_entries:
            _clear_package_api(package)
            continue
        api_dir = package.directory / "docs" / GENERATED_DIR / API_DIR
        _copy_crate_doc_tree(
            doc_root,
            api_dir,
            other_crate_dirs=frozenset(all_doc_dirs - own_dirs),
        )
        _write_api_index_and_nav(package, crate_entries)
        written.append(package.member)
    return written


def rustdoc_run(step: StepInput) -> UnitResult:
    """Run ``docs.rustdoc`` across the workspace's documented Rust packages."""
    root = workspace_dir()
    written = build_rustdoc_pages(root, step_packages())
    if written:
        print(f"  rustdoc API pages for {', '.join(written)}")
    return judged(step)


def _rust_package_digest(package: Package) -> str:
    """Return deterministic SHA-256 of Cargo manifests and sources for *package*."""
    if not _owns_api_docs(package) or declines_api(package):
        return ""
    manifests = package_cargo_manifests(package.root, package)
    if not manifests:
        return ""
    digest = hashlib.sha256()
    for rel_crate in manifests:
        crate_dir = package.root / rel_crate
        for filename in ("Cargo.toml", "build.rs"):
            candidate = crate_dir / filename
            if candidate.is_file():
                digest.update(f"{rel_crate}/{filename}".encode() + b"\0")
                digest.update(candidate.read_bytes())
                digest.update(b"\n")
        src = crate_dir / "src"
        if src.is_dir():
            for path in sorted(
                (p for p in src.rglob("*.rs") if p.is_file()),
                key=lambda p: p.as_posix(),
            ):
                rel = path.relative_to(src).as_posix()
                digest.update(f"{rel_crate}/src/{rel}".encode() + b"\0")
                digest.update(path.read_bytes())
                digest.update(b"\n")
    return digest.hexdigest()


def build_package_digester(
    root: Path, packages: Sequence[Package]
) -> Callable[[Package], str]:
    """Build a per-package Rust API source digester for *packages* under *root*."""
    del root, packages
    return _rust_package_digest


def package_digester(
    root: Path,
) -> Callable[[Path, Sequence[Package]], Callable[[Package], str]]:
    """Answer ``docs.package-digests`` with the Rust API source digester factory."""
    del root
    return build_package_digester
