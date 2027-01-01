"""Nobody imports an extension but the extensions that require or cooperate with it.

The workshop mounts an extension through its entry point, which no
import names, and a package talks to an extension through data: the
contracts, and the files the extension reads. An extension imports
another only when its extension.toml requires it or declares a
``[for.<target>]`` cooperation table for it. A member's source is
held to that, the workshop's base among them; tests are exempt, as the
reach test exempts them.

An extension is the module a member's ``workshop.extensions`` entry
point names; its own modules are the ones under that module's
directory, and its name is the entry point's.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _extensions(root: Path) -> dict[str, tuple[str, Path, frozenset[str]]]:
    """Each extension's module, to its name, its directory and what it requires."""
    found: dict[str, tuple[str, Path, frozenset[str]]] = {}
    manifests = [*root.glob("packages/*/pyproject.toml")]
    manifests += root.glob("packages/*/*/pyproject.toml")
    for manifest in sorted(manifests):
        project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
        points = project.get("entry-points", {}).get("workshop.extensions", {})
        for name, module in points.items():
            directory = manifest.parent / "src" / Path(*str(module).split("."))
            declaration = directory / "extension.toml"
            requires: frozenset[str] = frozenset()
            if declaration.is_file():
                data = tomllib.loads(declaration.read_text(encoding="utf-8"))
                identity = data.get("extension", {})
                for_tables = data.get("for", {})
                targets = for_tables.keys() if isinstance(for_tables, dict) else ()
                requires = frozenset(
                    str(other) for other in (*identity.get("requires", ()), *targets)
                )
            found[str(module)] = (str(name), directory, requires)
    return found


def _statements(tree: ast.Module) -> Iterator[ast.AST]:
    """Every statement of *tree* at any depth, and no expression: where imports are."""
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        yield node
        for block in ("body", "orelse", "finalbody", "handlers", "cases"):
            pending += getattr(node, block, ())


def _imported(tree: ast.Module) -> list[tuple[str, int]]:
    """Every module path *tree* imports with its line: a module, each name from it."""
    found: list[tuple[str, int]] = []
    for node in _statements(tree):
        if isinstance(node, ast.Import):
            found += [(alias.name, node.lineno) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.module, node.lineno))
            found += [
                (f"{node.module}.{alias.name}", node.lineno) for alias in node.names
            ]
    return found


def _and_above(name: str) -> Iterator[str]:
    """The dotted *name*, then each package above it."""
    while name:
        yield name
        name = name.rpartition(".")[0]


def scan(root: Path) -> list[str]:
    """Each import of an extension from outside it that the rule refuses, by place."""
    extensions = _extensions(root)
    # An import of an extension spells its module, or takes its last name
    # from the package that holds it.
    modules = "|".join(map(re.escape, extensions))
    holders = "|".join({re.escape(module.rpartition(".")[0]) for module in extensions})
    spelled = re.compile(rf"{modules}|from[\s\\]+(?:{holders})[\s\\]+import")
    owners = {directory: module for module, (_, directory, _) in extensions.items()}
    sources = [*root.glob("packages/*/src"), *root.glob("packages/*/*/src")]
    problems: dict[tuple[str, int, str], str] = {}
    for src in sorted(sources):
        for path in sorted(src.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            importer = next(
                (owners[parent] for parent in path.parents if parent in owners), None
            )
            # An extension may name itself. Only a file naming another is parsed.
            others = (
                re.sub(rf"\b{re.escape(importer)}\b", "", text) if importer else text
            )
            if not spelled.search(others):
                continue
            try:
                tree = ast.parse(text, filename=str(path))
            except SyntaxError:
                continue  # the syntax gate names it; the scan reads what parses
            place = path.relative_to(root).as_posix()
            for name, line in _imported(tree):
                target = next(
                    (above for above in _and_above(name) if above in extensions), None
                )
                if target is None or target == importer:
                    continue
                wanted = extensions[target][0]
                if importer is not None and wanted in extensions[importer][2]:
                    continue
                problems[place, line, target] = (
                    f"{place}:{line}: imports the extension {wanted} ({target});"
                    " only the workshop mounts an extension, through its entry"
                    " point, and an extension imports another only when its"
                    " extension.toml requires it"
                )
    return [problems[key] for key in sorted(problems)]


def _member(
    root: Path,
    name: str,
    *,
    extension: str = "",
    requires: tuple[str, ...] = (),
    cooperates: tuple[str, ...] = (),
    files: dict[str, str],
) -> None:
    directory = root / "packages" / name
    directory.mkdir(parents=True)
    points = ""
    if extension:
        points = (
            f'\n[project.entry-points."workshop.extensions"]\n{name} = "{extension}"\n'
        )
        declaration = directory / "src" / Path(*extension.split(".")) / "extension.toml"
        declaration.parent.mkdir(parents=True)
        listed = ", ".join(f'"{other}"' for other in requires)
        for_lines = "".join(f"\n[for.{target}]\n" for target in cooperates)
        declaration.write_text(
            f"[extension]\napi-version = 1\nrequires = [{listed}]\n{for_lines}",
            encoding="utf-8",
        )
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "acme-{name}"\n{points}', encoding="utf-8"
    )
    for relative, text in files.items():
        path = directory / "src" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _workspace(root: Path) -> Path:
    _member(
        root,
        "site",
        extension="acme.extensions.site",
        files={
            "acme/extensions/site/_pages.py": "from acme.extensions.site import _x\n"
        },
    )
    _member(
        root,
        "theme",
        extension="acme.extensions.theme",
        requires=("site",),
        files={
            "acme/extensions/theme/_tasks.py": (
                "from acme.extensions.site._pages import pages\n"
            )
        },
    )
    _member(
        root,
        "lint",
        extension="acme.extensions.lint",
        files={
            "acme/extensions/lint/_steps.py": "import acme.extensions.site._pages\n"
        },
    )
    _member(
        root,
        "coop",
        extension="acme.extensions.coop",
        cooperates=("site",),
        files={"acme/extensions/coop/_hooks.py": "from acme.extensions import site\n"},
    )
    _member(
        root,
        "bench",
        files={
            "acme/bench/__init__.py": (
                "from acme.extensions import site\n"
                "from acme.extensions.site._pages import pages\n"
            )
        },
    )
    return root


# The refusals first: a package's import of an extension, and an
# extension's import of one it does not require.


def test_an_import_of_an_extension_from_outside_it_refuses_naming_its_place(
    tmp_path: Path,
) -> None:
    assert scan(_workspace(tmp_path)) == [
        "packages/bench/src/acme/bench/__init__.py:1: imports the extension site"
        " (acme.extensions.site); only the workshop mounts an extension, through"
        " its entry point, and an extension imports another only when its"
        " extension.toml requires it",
        "packages/bench/src/acme/bench/__init__.py:2: imports the extension site"
        " (acme.extensions.site); only the workshop mounts an extension, through"
        " its entry point, and an extension imports another only when its"
        " extension.toml requires it",
        "packages/lint/src/acme/extensions/lint/_steps.py:1: imports the extension"
        " site (acme.extensions.site); only the workshop mounts an extension,"
        " through its entry point, and an extension imports another only when its"
        " extension.toml requires it",
    ]


def test_an_extension_imports_its_own_modules_and_one_it_requires(
    tmp_path: Path,
) -> None:
    # site reads its own modules, theme requires site, coop declares [for.site].
    problems = scan(_workspace(tmp_path))
    assert not [
        line
        for line in problems
        if "/site/" in line or "/theme/" in line or "/coop/" in line
    ]


def test_no_member_imports_an_extension_it_may_not() -> None:
    assert scan(ROOT) == []


CONFIG_ONLY_EXTENSIONS: tuple[str, ...] = (
    "basedpyright",
    "clang-format",
    "clang-tidy",
    "clippy",
    "launchers",
    "mypy",
    "pages",
    "pyrefly",
    "ruff",
    "rumdl",
    "rustfmt",
    "ty",
    "typos",
)

PHASE_5_SDK_EXTENSIONS: tuple[str, ...] = (
    "agents",
    "astro",
    "changelog",
    "cloudflare",
    "cmake",
    "conan",
    "cpp",
    "kani",
    "lfs",
    "maturin",
    "mkdocstrings",
    "nanobind",
    "nextest",
    "observatory",
    "scikit-build-core",
    "ssh",
)

DECOUPLED_EXTENSIONS: tuple[str, ...] = (
    *CONFIG_ONLY_EXTENSIONS,
    *PHASE_5_SDK_EXTENSIONS,
)


def _req_dist_name(requirement: str) -> str:
    head = requirement.strip()
    for sep in (">=", "<=", "==", "!=", "~=", ">", "<", ";", "[", " ", "@"):
        if sep in head:
            head = head.split(sep, 1)[0].strip()
    return head.lower().replace("_", "-")


def test_twenty_nine_extensions_have_zero_workshop_runtime_deps_or_imports() -> None:
    """Pin that 29 of 37 extensions decouple completely from livery-workshop."""
    assert len(CONFIG_ONLY_EXTENSIONS) == 13
    assert len(PHASE_5_SDK_EXTENSIONS) == 16
    assert len(set(DECOUPLED_EXTENSIONS)) == 29

    problems: list[str] = []
    for ext in DECOUPLED_EXTENSIONS:
        pkg_dir = ROOT / "packages" / "extensions" / ext
        pyproject = tomllib.loads(
            (pkg_dir / "pyproject.toml").read_text(encoding="utf-8")
        )
        runtime_deps = pyproject.get("project", {}).get("dependencies", [])
        for req in runtime_deps:
            dist_name = _req_dist_name(str(req))
            if dist_name == "livery-workshop":
                problems.append(
                    f"packages/extensions/{ext}/pyproject.toml: runtime dependency"
                    f" on livery-workshop ({req!r})"
                )
            if ext in CONFIG_ONLY_EXTENSIONS and dist_name == "livery-workshop-sdk":
                problems.append(
                    f"packages/extensions/{ext}/pyproject.toml: config-only"
                    f" extension must not depend on livery-workshop-sdk ({req!r})"
                )

        ws_toml = pkg_dir / "workshop.toml"
        if ws_toml.is_file():
            ws_data = tomllib.loads(ws_toml.read_text(encoding="utf-8"))
            for edge in ws_data.get("depends", ()):
                if (
                    isinstance(edge, dict)
                    and edge.get("path") == "packages/workshop"
                    and edge.get("kind", "runtime") == "runtime"
                ):
                    problems.append(
                        f"packages/extensions/{ext}/workshop.toml: runtime"
                        " [[depends]] edge to packages/workshop"
                    )

        src_dir = pkg_dir / "src"
        if src_dir.is_dir():
            for py_file in sorted(src_dir.rglob("*.py")):
                rel = py_file.relative_to(ROOT).as_posix()
                tree = ast.parse(
                    py_file.read_text(encoding="utf-8"), filename=str(py_file)
                )
                for imported_mod, lineno in _imported(tree):
                    if imported_mod == "livery.workshop" or imported_mod.startswith(
                        "livery.workshop."
                    ):
                        problems.append(
                            f"{rel}:{lineno}: imports {imported_mod!r} under src/"
                        )
                    if imported_mod == "tomllib" or imported_mod.startswith("tomllib."):
                        problems.append(
                            f"{rel}:{lineno}: imports stdlib tomllib under src/"
                        )

    assert problems == []
