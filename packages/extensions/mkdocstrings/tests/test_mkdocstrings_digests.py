"""Tests for mkdocstrings fine-grained source and AST public-API digests."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from livery.extensions.mkdocstrings import _config
from livery.extensions.mkdocstrings._digests import (
    _assigned_names,
    _iter_compound_stmts,
    _static_all,
    ast_public_surface,
    digester,
)
from livery.workshop import Package, discover_packages
from livery.workshop._sdk_host import bind_workshop_host
from livery.workshop_sdk import Edge


@pytest.fixture(autouse=True)
def _bound_host(tmp_path: Path) -> Iterator[None]:
    """Bind a host, as a verb or a step of the extension has one."""
    with bind_workshop_host(tmp_path, extension="mkdocstrings"):
        yield


def _pkg(
    root: Path,
    member: str,
    *,
    dist: str = "",
    depends: Sequence[str] = (),
    step_options: tuple[tuple[str, tuple[tuple[str, object], ...]], ...] = (),
) -> Package:
    directory = root / "packages" / member
    directory.mkdir(parents=True, exist_ok=True)
    return Package(
        directory=directory,
        path=f"packages/{member}",
        name=dist or f"acme-{member}",
        depends=tuple(
            Edge(path=f"packages/{dep}", kind="runtime", floor="0.1.0")
            for dep in depends
        ),
        step_options=step_options,
        extensions=("python",),
    )


def test_digester_tracks_reexports_raw_and_deps_by_ast_public_surface(
    tmp_path: Path,
) -> None:
    """Own re-exports hash raw bytes; transitive deps hash AST public surface only."""
    base = _pkg(tmp_path, "base", dist="acme-base")
    (base.directory / "src" / "acme" / "base").mkdir(parents=True)
    (base.directory / "src" / "acme" / "base" / "__init__.py").write_text(
        '"""Base package."""\n'
        "from ._impl import Widget, greet\n"
        '__all__ = ["Widget", "greet"]\n',
        encoding="utf-8",
    )
    base_impl = base.directory / "src" / "acme" / "base" / "_impl.py"
    base_impl.write_text(
        '"""Implementation."""\n'
        "def _private_helper(x: int) -> int:\n"
        "    return x * 2\n\n"
        "def greet(name: str) -> str:\n"
        '    """Greet someone."""\n'
        '    return f"hi {name}"\n\n'
        "class Widget:\n"
        '    """A base widget."""\n'
        "    def __init__(self, label: str) -> None:\n"
        '        """Initialise widget."""\n'
        "        self.label: str = label\n"
        '        """Display label."""\n'
        "        self._secret = 1\n"
        "        _computed = label.strip()\n",
        encoding="utf-8",
    )
    (base.directory / "src" / "acme" / "base" / "notes.txt").write_text("ignored\n")
    (base.directory / "src" / "acme" / "base" / "__pycache__").mkdir()
    (base.directory / "src" / "acme" / "base" / "__pycache__" / "x.py").write_text(
        "X = 1\n"
    )

    mid = _pkg(tmp_path, "mid", dist="acme-mid", depends=("base", "missing_dep"))
    (mid.directory / "src" / "acme" / "mid").mkdir(parents=True)
    (mid.directory / "src" / "acme" / "mid" / "__init__.py").write_text(
        "from acme.base import Widget\n"
        "class MidWidget(Widget):\n"
        '    """Mid widget."""\n'
        "    pass\n",
        encoding="utf-8",
    )

    leaf = _pkg(tmp_path, "leaf", dist="acme-leaf", depends=("mid",))
    (leaf.directory / "src" / "acme" / "leaf").mkdir(parents=True)
    (leaf.directory / "src" / "acme" / "leaf" / "__init__.py").write_text(
        "from ._api import LeafWidget\n__all__ = ['LeafWidget']\n",
        encoding="utf-8",
    )
    (leaf.directory / "src" / "acme" / "leaf" / "_api.py").write_text(
        "from acme.mid import MidWidget\n"
        "class LeafWidget(MidWidget):\n"
        '    """Leaf widget."""\n'
        "    def render(self) -> str:\n"
        '        """Render."""\n'
        '        return "ok"\n',
        encoding="utf-8",
    )

    other = _pkg(tmp_path, "other", dist="acme-other")
    (other.directory / "src" / "acme" / "other").mkdir(parents=True)
    (other.directory / "src" / "acme" / "other" / "__init__.py").write_text("D = 1\n")

    empty = _pkg(tmp_path, "empty", dist="acme-empty")  # no src/ dir

    packages = (base, mid, leaf, other, empty)
    factory = digester(tmp_path)
    d1 = factory(tmp_path, packages)

    # Plain prose has no directive -> empty digest.
    assert d1(leaf, "# Hello\n") == ""

    base_1 = d1(base, "::: acme.base\n")
    leaf_1 = d1(leaf, "::: acme.leaf\n")
    other_1 = d1(other, "::: acme.other\n")
    assert base_1 and leaf_1 and other_1
    # Repeat call hits caches and returns identical digest.
    assert d1(leaf, "::: acme.leaf\n") == leaf_1
    # Querying mid hits the already-cached base AST surface.
    assert d1(mid, "::: acme.mid\n")
    # Package absent from packages list resolves empty dep closure cleanly.
    stray = _pkg(tmp_path, "stray", dist="acme-stray")
    assert d1(stray, "::: acme.stray\n")

    # 1. Body-only + private-helper edit in base._impl:
    #    - base's own ::: acme.base MUST change (re-exported _impl raw bytes!)
    #    - leaf's transitive ::: acme.leaf MUST stay unchanged!
    #    - other MUST stay unchanged!
    base_impl.write_text(
        '"""Implementation."""\n'
        "def _private_helper(x: int) -> int:\n"
        "    # Private body and signature changed, line numbers shifted!\n"
        "    y = x + 10\n"
        "    return y * 3\n\n"
        "def greet(name: str) -> str:\n"
        '    """Greet someone."""\n'
        '    return f"hello {name.upper()}"\n\n'
        "class Widget:\n"
        '    """A base widget."""\n'
        "    def __init__(self, label: str) -> None:\n"
        '        """Initialise widget."""\n'
        "        self.label: str = label\n"
        '        """Display label."""\n'
        "        self._secret = 999\n"
        "        _computed = label.lower().strip()\n",
        encoding="utf-8",
    )
    d2 = factory(tmp_path, packages)
    assert d2(base, "::: acme.base\n") != base_1
    assert d2(leaf, "::: acme.leaf\n") == leaf_1
    assert d2(other, "::: acme.other\n") == other_1

    # 2. Public signature / docstring / attribute-docstring change in base._impl:
    #    - leaf's transitive digest MUST change!
    #    - other MUST still stay unchanged!
    base_impl.write_text(
        '"""Implementation."""\n'
        "def greet(name: str, excited: bool = False) -> str:\n"
        '    """Greet someone."""\n'
        '    return f"hello {name}"\n\n'
        "class Widget:\n"
        '    """A base widget."""\n'
        "    def __init__(self, label: str) -> None:\n"
        '        """Initialise widget."""\n'
        "        self.label: str = label\n"
        '        """Updated display label."""\n',
        encoding="utf-8",
    )
    d3 = factory(tmp_path, packages)
    assert d3(leaf, "::: acme.leaf\n") != leaf_1
    assert d3(other, "::: acme.other\n") == other_1


def test_ast_public_surface_captures_all_griffe_visible_constructs_and_fallbacks() -> (
    None
):
    """AST surface hashes every Griffe-visible detail and falls back on SyntaxError."""
    # SyntaxError falls back to raw bytes.
    bad_a = b"def broken(:\n    pass\n"
    bad_b = b"def broken(:\n    return 1\n"
    assert ast_public_surface(bad_a).startswith(b"RAW\0")
    assert ast_public_surface(bad_a) != ast_public_surface(bad_b)

    base = (
        b'"""Module doc."""\n'
        b"from __future__ import annotations\n"
        b"import json as json_mod\n"
        b"import json as _priv_json\n"
        b"from os import path as _priv_path\n"
        b"from typing import TYPE_CHECKING\n"
        b"if TYPE_CHECKING:\n"
        b"    from os import PathLike as PathLike\n"
        b"else:\n"
        b"    pass\n"
        b"try:\n"
        b"    with open('x') as _f:\n"
        b"        pass\n"
        b"except OSError:\n"
        b"    pass\n"
        b"else:\n"
        b"    pass\n"
        b"finally:\n"
        b"    pass\n"
        b"Alias: TypeAlias = list[T]\n"
        b'"""Alias doc."""\n'
        b"_PrivAlias: TypeAlias = int\n"
        b"CONST: int = 1\n"
        b'"""Const doc."""\n'
        b"_PRIV_ANN: int = 2\n"
        b"json_mod.attr: int = 3\n"
        b"A, B = 1, 2\n"
        b"_PRIV = 99\n"
        b"class _PrivClass:\n"
        b"    pass\n"
        b"__all__: list[str] = ['Alias', 'CONST', 'Box', 'fetch']\n"
        b"__all__ += ['A']\n"
        b"__all__.append('B')\n"
        b"__all__.extend([])\n"
        b"@staticmethod\n"
        b"async def fetch(x: T, y: int = 1) -> T:\n"
        b'    """Fetch doc."""\n'
        b"    return x\n"
        b"class Box(object, metaclass=type):\n"
        b'    """Box doc."""\n'
        b"    size: int = 0\n"
        b'    """Size doc."""\n'
        b"    def __init__(self, v: T) -> None:\n"
        b'        """Init doc."""\n'
        b"        if True:\n"
        b"            self.val = v\n"
        b'            """Val doc."""\n'
        b"        else:\n"
        b"            self.alt: int = 1\n"
        b"        try:\n"
        b"            with v:\n"
        b"                self._ignored = 0\n"
        b"        except Exception:\n"
        b"            pass\n"
        b"        else:\n"
        b"            pass\n"
        b"        finally:\n"
        b"            pass\n"
        b"    def _priv_method(self) -> None:\n"
        b"        pass\n"
        b"    class Inner:\n"
        b'        """Inner doc."""\n'
        b"        pass\n"
    )

    s0 = ast_public_surface(base)
    assert s0.startswith(b"AST\0")
    # Changing private constant / private method body / function body -> unchanged.
    same_surface = (
        base.replace(b"_PRIV = 99", b"_PRIV = 12345")
        .replace(b"return x", b"z = x\n    return z")
        .replace(b"self._ignored = 0", b"self._ignored = 999")
    )
    assert ast_public_surface(same_surface) == s0

    # Changing docstring, decorator, default, attr doc, __all__, or type alias changes.
    for old, new in [
        (b'"""Module doc."""', b'"""New module doc."""'),
        (b'"""Alias doc."""', b'"""New alias doc."""'),
        (b'"""Const doc."""', b'"""New const doc."""'),
        (b'"""Val doc."""', b'"""New val doc."""'),
        (b"y: int = 1", b"y: int = 2"),
        (b"-> T:", b"-> object:"),
        (b"__all__.append('B')", b"__all__.append('C')"),
        (b"class Box(object, metaclass=type):", b"class Box(object):"),
    ]:
        assert ast_public_surface(base.replace(old, new)) != s0

    # Member ordering matters (members_order = "source").
    order_a = b"def a() -> int:\n    return 1\ndef b() -> int:\n    return 2\n"
    order_b = b"def b() -> int:\n    return 2\ndef a() -> int:\n    return 1\n"
    assert ast_public_surface(order_a) != ast_public_surface(order_b)

    # Extra public symbol explicitly requested (e.g. re-exported private symbol).
    priv_src = b"def _impl(x: int) -> int:\n    return x\n"
    assert ast_public_surface(priv_src) != ast_public_surface(
        priv_src, extra_public=frozenset({"_impl"})
    )

    # Helper edge cases for _static_all, _assigned_names, _iter_compound_stmts.
    import ast

    assert _static_all(ast.parse("__all__ = ['a', 1]\n")) is None
    assert _static_all(ast.parse("__all__ = dyn()\n")) is None
    assert _static_all(ast.parse("__all__: list[str] = dyn()\n")) is None
    assert _static_all(ast.parse("__all__ += dyn()\n")) is None
    assert _static_all(ast.parse("__all__.extend(dyn())\n")) is None
    assert _static_all(ast.parse("__all__.clear()\n")) is None
    assert _static_all(
        ast.parse("__all__ = ('a',)\n__all__.append('b')\n")
    ) == frozenset({"a", "b"})
    assert _assigned_names(ast.parse("x[0] = 1").body[0].targets[0]) == []  # type: ignore[attr-defined]
    compound_tree = ast.parse(
        "if True:\n    x = 1\ntry:\n    y = 2\nexcept Exception:\n    z = 3\n"
        "else:\n    w = 4\nfinally:\n    q = 5\nwith ctx:\n    r = 6\n"
    )
    assert len(list(_iter_compound_stmts(compound_tree.body))) == 6


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason="PEP 695 type alias and type parameter syntax requires Python 3.12+",
)
def test_ast_public_surface_pep695_type_aliases_and_type_params() -> None:
    """PEP 695 type aliases and generic type parameters hash into AST surface."""
    pep695 = (
        b"type Alias[T] = list[T]\n"
        b'"""Alias doc."""\n'
        b"type _PrivAlias = int\n"
        b"async def fetch[T](x: T) -> T:\n"
        b"    return x\n"
        b"class Box[T]:\n"
        b"    pass\n"
    )
    s0 = ast_public_surface(pep695)
    assert s0.startswith(b"AST\0")
    assert ast_public_surface(pep695.replace(b"int", b"str")) == s0
    assert ast_public_surface(pep695.replace(b'"""Alias doc."""', b'"""New."""')) != s0
    assert ast_public_surface(pep695.replace(b"Box[T]", b"Box[U]")) != s0
    assert ast_public_surface(pep695.replace(b"fetch[T]", b"fetch[U]")) != s0


def test_digester_reexport_spellings_extra_paths_and_fallbacks(tmp_path: Path) -> None:
    """Star/relative/absolute/alias re-exports, stubs, cross-pkg targets, fallback."""
    dep = _pkg(tmp_path, "dep", dist="acme-dep")
    (dep.directory / "src" / "acme" / "dep").mkdir(parents=True)
    (dep.directory / "src" / "acme" / "dep" / "__init__.py").write_text(
        "from ._priv import _hidden as shown\n__all__ = ['shown']\n",
        encoding="utf-8",
    )
    (dep.directory / "src" / "acme" / "dep" / "_priv.py").write_text(
        "def _hidden(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    # Invalid syntax file in dep exercises SyntaxError skip in aliased export scan.
    (dep.directory / "src" / "acme" / "dep" / "_broken.py").write_text(
        "def bad(:\n", encoding="utf-8"
    )

    tools = _pkg(
        tmp_path,
        "tools",
        dist="acme-tools",
        depends=("dep",),
        step_options=(
            ("phases.docs.mkdocstrings", (("paths", ["stubs", "missing"]),)),
        ),
    )
    pkg_dir = tools.directory / "src" / "acme" / "tools"
    pkg_dir.mkdir(parents=True)
    # Package root using import, submodule, star, and out-of-range relative imports.
    (tools.directory / "src" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text(
        "import json\n"
        "import acme.tools._mod_imp as mod_imp\n"
        "from . import sub\n"
        "from ._star import *\n"
        "from external_pkg import *\n"
        "from ._skipped import secret as _secret\n"
        "from ....too_high import nope\n",
        encoding="utf-8",
    )
    (pkg_dir / "_mod_imp.py").write_text("M = 1\n", encoding="utf-8")
    (pkg_dir / "_star.py").write_text("S = 1\n", encoding="utf-8")
    (pkg_dir / "_skipped.py").write_text("secret = 1\n", encoding="utf-8")
    (pkg_dir / "sub.py").write_text(
        "from ._sub_helper import helper\n", encoding="utf-8"
    )
    (pkg_dir / "_sub_helper.py").write_text(
        "def helper(): return 1\n", encoding="utf-8"
    )
    (pkg_dir / "_syntax.py").write_text("def broken(:\n", encoding="utf-8")

    stubs = tools.directory / "stubs" / "tool_stubs"
    stubs.mkdir(parents=True)
    (stubs / "alpha.pyi").write_text("class Alpha: ...\n", encoding="utf-8")
    (stubs / "beta.py").write_text("class Beta: ...\n", encoding="utf-8")

    packages = (dep, tools)
    factory = digester(tmp_path)
    d1 = factory(tmp_path, packages)

    root_1 = d1(tools, "::: acme.tools\n")
    alpha_1 = d1(tools, "::: tool_stubs.alpha.Alpha\n")
    beta_1 = d1(tools, "::: tool_stubs.beta.Beta\n")
    cross_1 = d1(tools, "::: acme.dep\n")
    syntax_1 = d1(tools, "::: acme.tools._syntax\n")
    fallback_1 = d1(tools, "::: unknown.missing.Target\n")
    assert d1(tools, "::: another.missing.Target\n") == fallback_1

    # Editing transitively re-exported _sub_helper changes ::: acme.tools.
    (pkg_dir / "_sub_helper.py").write_text(
        "def helper(): return 2\n", encoding="utf-8"
    )
    d2 = factory(tmp_path, packages)
    assert d2(tools, "::: acme.tools\n") != root_1
    # Editing private unexposed _skipped does NOT change ::: acme.tools.
    root_2 = d2(tools, "::: acme.tools\n")
    (pkg_dir / "_skipped.py").write_text("secret = 999\n", encoding="utf-8")
    d3 = factory(tmp_path, packages)
    assert d3(tools, "::: acme.tools\n") == root_2

    # Editing alpha.pyi invalidates alpha and fallback, NOT beta or acme.tools!
    (stubs / "alpha.pyi").write_text("class Alpha:\n    '''updated'''\n")
    d4 = factory(tmp_path, packages)
    assert d4(tools, "::: tool_stubs.alpha.Alpha\n") != alpha_1
    assert d4(tools, "::: tool_stubs.beta.Beta\n") == beta_1
    assert d4(tools, "::: unknown.missing.Target\n") != fallback_1

    # Editing aliased private export signature in dep invalidates tools's dep surface.
    (dep.directory / "src" / "acme" / "dep" / "_priv.py").write_text(
        "def _hidden(x: str) -> str:\n    return x\n", encoding="utf-8"
    )
    d5 = factory(tmp_path, packages)
    assert d5(tools, "::: acme.tools\n") != root_2
    assert d5(tools, "::: acme.dep\n") != cross_1
    assert syntax_1

    # Outside-root package path fallback still hashes cleanly.
    outside = _pkg(tmp_path / "external", "ext", dist="acme-ext")
    (outside.directory / "src").mkdir(parents=True)
    (outside.directory / "src" / "ext.py").write_text("X = 1\n", encoding="utf-8")
    d_ext = factory(tmp_path / "ws_other", (outside,))
    assert d_ext(outside, "::: ext\n")


def test_differential_cold_vs_incremental_docs_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing a function body in base skips leaf and yields byte-identical HTML."""
    import importlib

    try:
        importlib.import_module("zensical")
        importlib.import_module("mkdocstrings_handlers.python")
    except ImportError:
        pytest.skip("zensical or mkdocstrings-python not installed")

    from livery.extensions.docs import _site
    from livery.footman import _registry as footman_registry
    from livery.workshop import _steps as registry
    from livery.workshop._extensions import mount_extensions

    root = tmp_path / "ws"
    (root / "docs").mkdir(parents=True)
    (root / "overrides").mkdir(parents=True)
    (root / "docs" / "index.md").write_text("# Home\n", encoding="utf-8")
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'description = "Acme docs"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
        'copyright-year = "2026"\n'
        'extensions = ["mkdocstrings", "python"]\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text('[project]\nname = "acme-ws"\n')

    # Base package
    base = root / "packages" / "base"
    (base / "src" / "acme" / "base").mkdir(parents=True)
    (base / "docs").mkdir()
    (base / "docs" / "index.md").write_text("# Base\n", encoding="utf-8")
    (base / "pyproject.toml").write_text('[project]\nname = "acme-base"\n')
    (base / "src" / "acme" / "base" / "__init__.py").write_text(
        '"""Base API."""\n'
        "from ._impl import BaseThing, compute\n"
        '__all__ = ["BaseThing", "compute"]\n',
        encoding="utf-8",
    )
    base_impl = base / "src" / "acme" / "base" / "_impl.py"
    base_impl.write_text(
        "def compute(x: int) -> int:\n"
        '    """Double a number."""\n'
        "    body_v1 = x * 2\n"
        "    return body_v1\n\n"
        "class BaseThing:\n"
        '    """Base thing."""\n'
        "    def __init__(self, value: int) -> None:\n"
        '        """Create thing."""\n'
        "        self.value: int = value\n"
        '        """Stored value."""\n',
        encoding="utf-8",
    )

    # Dependent leaf package
    leaf = root / "packages" / "leaf"
    (leaf / "src" / "acme" / "leaf").mkdir(parents=True)
    (leaf / "docs").mkdir()
    (leaf / "docs" / "index.md").write_text("# Leaf\n", encoding="utf-8")
    (leaf / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/base"\nkind = "runtime"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    (leaf / "pyproject.toml").write_text('[project]\nname = "acme-leaf"\n')
    (leaf / "src" / "acme" / "leaf" / "__init__.py").write_text(
        '"""Leaf API."""\n'
        "from acme.base import BaseThing\n\n"
        "class LeafThing(BaseThing):\n"
        '    """Leaf thing referencing [acme.base.compute][]."""\n'
        "    def describe(self) -> str:\n"
        '        """Describe this leaf."""\n'
        '        return "leaf"\n\n'
        '__all__ = ["LeafThing"]\n',
        encoding="utf-8",
    )

    # Keep build 100% offline (no inventory fetch) and skip git dev/release pages.
    monkeypatch.setattr(_config, "INVENTORIES", ())
    monkeypatch.setattr(_site, "_root", lambda: root)
    monkeypatch.setattr(_site, "generate_development_pages", lambda _r: [])
    monkeypatch.setattr(_site, "generate_release_pages", lambda _r: [])
    monkeypatch.setattr(_site, "development_nav_lines", lambda _r: [])
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )

    mounted_log: list[list[str]] = []
    orig_mount = _site.mount_package_docs

    def _spy_mount(ws_root: Path, *, full: bool = False) -> list[str]:
        res = orig_mount(ws_root, full=full)
        mounted_log.append(res)
        return res

    monkeypatch.setattr(_site, "mount_package_docs", _spy_mount)

    def _leaf_html_snapshot() -> dict[str, bytes]:
        leaf_site = root / "site" / "packages" / "leaf"
        return {
            p.relative_to(leaf_site).as_posix(): p.read_bytes()
            for p in sorted(leaf_site.rglob("*.html"), key=lambda p: p.as_posix())
        }

    state = registry.snapshot()
    try:
        with footman_registry.capture():
            mount_extensions(root)
        # Verify discover_packages reads the declared edge.
        pkgs = discover_packages(root)
        assert any(p.member == "leaf" and p.depends for p in pkgs)

        # Cold build #1
        _site.docs_build(full=True)
        assert set(mounted_log[-1]) == {"base", "leaf"}
        base_api_html = root / "site" / "packages" / "base" / "api" / "index.html"
        assert "body_v1" in base_api_html.read_text(encoding="utf-8")

        # Edit ONLY the function body inside base._impl.py
        base_impl.write_text(
            "def compute(x: int) -> int:\n"
            '    """Double a number."""\n'
            "    body_v2 = x + x\n"
            "    return body_v2\n\n"
            "class BaseThing:\n"
            '    """Base thing."""\n'
            "    def __init__(self, value: int) -> None:\n"
            '        """Create thing."""\n'
            "        self.value: int = value\n"
            '        """Stored value."""\n',
            encoding="utf-8",
        )

        # Incremental build #2: ONLY base re-mounts; leaf is skipped!
        _site.docs_build(full=False)
        assert mounted_log[-1] == ["base"]
        assert "body_v2" in base_api_html.read_text(encoding="utf-8")
        assert "body_v1" not in base_api_html.read_text(encoding="utf-8")
        incremental_leaf_html = _leaf_html_snapshot()
        assert incremental_leaf_html

        # Fresh cold build #3: wipe site + cache + mounts and rebuild from scratch
        shutil.rmtree(root / "site", ignore_errors=True)
        _site.docs_build(full=True)
        cold_leaf_html = _leaf_html_snapshot()

        # Dependent package HTML is byte-identical between incremental and cold builds!
        assert incremental_leaf_html == cold_leaf_html

        # Editing a public docstring in base invalidates leaf and re-mounts it.
        base_impl.write_text(
            "def compute(x: int) -> int:\n"
            '    """Double a number (updated)."""\n'
            "    result = x + x\n"
            "    return result\n\n"
            "class BaseThing:\n"
            '    """Base thing."""\n'
            "    def __init__(self, value: int) -> None:\n"
            '        """Create thing."""\n'
            "        self.value: int = value\n"
            '        """Stored value."""\n',
            encoding="utf-8",
        )
        _site.docs_build(full=False)
        assert set(mounted_log[-1]) == {"base", "leaf"}
    finally:
        registry.restore(state)
