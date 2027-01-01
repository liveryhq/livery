"""The python API reference: a page per module, and the nav block that lists them."""

from __future__ import annotations

import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from livery.extensions.docs import ALL_MEMBERS, MEMBERS
from livery.workshop_sdk import StepInput, UnitResult, answer, is_host_bound

#: The extension's step of the docs phase, whose ``paths`` option a
#: package sets in its contract's ``[phases.docs.mkdocstrings]`` table.
STEP = "docs.mkdocstrings"

#: The package's generated tree under its ``docs/``, which the docs
#: extension merges into the package's section on the site.
GENERATED_DIR = "_generated"

#: Where a package's API pages live in its generated tree.
API_DIR = "api"

#: The nav block that lists a package's API pages, emitted beside them.
NAV_BLOCK = "api"

#: The inventories cross-ecosystem references resolve against.
INVENTORIES = ("https://docs.python.org/3/objects.inv",)

#: The python handler's options.
OPTIONS: dict[str, object] = {
    "docstring_style": "google",
    "show_if_no_docstring": True,
    "show_root_heading": True,
    "show_root_full_path": True,
    "separate_signature": True,
    "show_signature_annotations": True,
    "signature_crossrefs": True,
    "members_order": "source",
    "merge_init_into_class": True,
    "summary": True,
    "heading_level": 2,
}


class _PackageLike(Protocol):
    @property
    def directory(self) -> Path: ...

    @property
    def path(self) -> str: ...

    @property
    def extensions(self) -> Sequence[str]: ...


@dataclass(frozen=True)
class _PkgView:
    directory: Path
    path: str
    member: str
    extensions: tuple[str, ...]


def documented(package: _PackageLike) -> bool:
    """Whether the reference documents *package*, by the extensions its set holds."""
    step_exts = answer(f"workshop.step-extensions:{STEP}")
    wanted = set(step_exts) if isinstance(step_exts, list) else {"python"}
    pkg_info = answer("workshop.package", package.path)
    exts = (
        pkg_info["extensions"]
        if isinstance(pkg_info, Mapping)
        and isinstance(pkg_info.get("extensions"), list)
        else package.extensions
    )
    return bool(wanted & {str(e) for e in exts})


def declines_api(package: _PackageLike) -> bool:
    """Whether *package* turns its reference off with ``[docs] api = false``."""
    eff = answer("workshop.effective-contract", package.path)
    table = eff.get("docs") if isinstance(eff, Mapping) else None
    return isinstance(table, Mapping) and table.get("api") is False


def _owned_root(package: _PackageLike, src: Path) -> Path | None:
    """The directory under *src* of the first module *package* owns; None for none."""
    raw_modules = answer("module-roots", package.path)
    modules = raw_modules if isinstance(raw_modules, list) else ()
    for module in modules:
        directory = src.joinpath(*str(module).split("."))
        if directory.is_dir():
            return directory
    return None


def roots(src: Path) -> list[Path]:
    """Importable roots under *src*: each topmost directory with ``__init__.py``."""
    found: list[Path] = []
    marks = sorted(src.rglob("__init__.py"), key=lambda path: (len(path.parts), path))
    for mark in marks:
        if not any(mark.parent.is_relative_to(root) for root in found):
            found.append(mark.parent)
    return found


def _include_private() -> bool:
    """Whether the workspace renders private API modules."""
    return bool(answer(MEMBERS.name) == ALL_MEMBERS)


def pages(package: _PackageLike) -> list[tuple[str, str]]:
    """(page path, dotted import path) per module of each root, public first."""
    if declines_api(package):
        return []
    src = package.directory / "src"
    if not src.is_dir():
        return []
    marked = roots(src)
    if not marked:
        owned = _owned_root(package, src)
        marked = [] if owned is None else [owned]
    include_private = _include_private()
    found: list[tuple[str, str]] = []
    for index, root in enumerate(marked):
        prefix = "" if index == 0 else ".".join(root.relative_to(src).parts) + "/"
        found += [
            (prefix + page, dotted)
            for page, dotted in _root_pages(src, root, include_private=include_private)
        ]
    return found


def _root_pages(
    src: Path, root: Path, *, include_private: bool = False
) -> list[tuple[str, str]]:
    """(page path, dotted import path) per module under *root*, public first."""
    entries: list[tuple[tuple[tuple[bool, str], ...], str, str]] = []
    for path in root.rglob("*.py"):
        if path.name == "__main__.py" or "_docs" in path.parts:
            continue
        relative = path.relative_to(root).with_suffix("")
        parts = relative.parts
        if parts and parts[-1] == "__init__":
            parts = (*parts[:-1], "")
        if not include_private and any(part.startswith("_") for part in parts):
            continue
        key = tuple((part.startswith("_"), part) for part in parts)
        page = (
            "index.md"
            if relative.as_posix() == "__init__"
            else relative.with_suffix(".md")
            .as_posix()
            .replace("/__init__.md", "/index.md")
        )
        dotted = ".".join(path.relative_to(src).with_suffix("").parts)
        dotted = dotted.removesuffix(".__init__")
        entries.append((key, page, dotted))
    entries.sort()
    return [(page, dotted) for _key, page, dotted in entries]


def declared_paths(package: Any) -> list[str]:
    """The directories *package*'s ``paths`` option names, relative to the package."""
    step_opts = dict(getattr(package, "step_options", ()))
    for k, v in step_opts.get(f"phases.{STEP}", ()):
        if k == "paths" and isinstance(v, list):
            return [str(item) for item in v]
    if not is_host_bound():
        return []
    raw = answer(f"workshop.step-option:{STEP}:paths", package.path)
    return [str(item) for item in raw] if isinstance(raw, list) else []


def sources(package: _PackageLike) -> list[str]:
    """The handler's search paths for *package*, relative to the workspace root."""
    found = [f"{package.path}/src"] if pages(package) else []
    found += [f"{package.path}/{extra}" for extra in declared_paths(package)]
    return found


def write_reference(package: _PackageLike) -> list[str]:
    """Write *package*'s API pages and its nav block; the pages written."""
    generated = package.directory / "docs" / GENERATED_DIR
    base = generated / API_DIR
    block = generated / f"nav.{NAV_BLOCK}.toml"
    shutil.rmtree(base, ignore_errors=True)
    modules = pages(package)
    if not modules:
        block.unlink(missing_ok=True)
        return []
    for page, dotted in modules:
        target = base / page
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# `{dotted}`\n\n::: {dotted}\n", encoding="utf-8")
    entries = ['{ "API" = [']
    entries += [
        f'    {{ "{dotted}" = "{GENERATED_DIR}/{API_DIR}/{page}" }},'
        for page, dotted in modules
    ]
    entries.append("] },")
    body = "\n".join(entries)
    block.write_text(
        f"# The {NAV_BLOCK!r} nav block, emitted by its generator; the authored"
        f" nav.toml places it.\nnav = [\n{body}\n]\n",
        encoding="utf-8",
    )
    return [page for page, _dotted in modules]


def pages_run(step: StepInput) -> UnitResult:
    """Write the API reference of the package the run names: the docs phase's step."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    rel = step.target if step.target != "." else ""
    pkg_dir = ws_root / rel if rel else ws_root
    pkg_info = answer("workshop.package", step.target)
    raw_exts = pkg_info.get("extensions", ()) if isinstance(pkg_info, Mapping) else ()
    meta = pkg_info.get("metadata") if isinstance(pkg_info, Mapping) else None
    member = (
        str(meta.get("member") or Path(rel).name)
        if isinstance(meta, Mapping)
        else Path(rel).name
    )
    pkg = _PkgView(
        directory=pkg_dir,
        path=rel,
        member=member,
        extensions=tuple(str(e) for e in raw_exts),
    )
    written = write_reference(pkg)
    if written:
        print(f"  API pages for {pkg.member}: {len(written)}")
    return UnitResult(unit=step.target, status="ok")
