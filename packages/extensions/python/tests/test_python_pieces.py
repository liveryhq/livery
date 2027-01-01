"""Tests for Python piece digesters (pyproject, uv.lock, .py, .pyi)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from livery.extensions.python import _answers, _interface, _pieces
from livery.workshop._footprint import digest_piece, workspace_piece_digesters


def test_pyproject_piece_ignores_version_and_floor_bumps(tmp_path: Path) -> None:
    v1 = (
        b'[build-system]\nrequires = ["uv_build>=0.11,<0.14"]\n'
        b"[project]\n"
        b'name = "acme-demo"\n'
        b'version = "0.1.0"\n'
        b'dependencies = ["acme-base>=0.1.0,<0.2.0a0",'
        b" \"click[extra]>=8.0; python_version>='3.11'\"]\n"
        b'[project.optional-dependencies]\ntest = ["pytest>=8.0"]\n'
        b'[project.entry-points.pytest11]\ndemo = "acme.demo._plugin"\n'
        b'[project.entry-points."footman.test_guards"]\n'
        b'demo = "acme.demo._guard:guard"\n'
        b'[tool.uv.build-backend]\nmodule-name = "acme.demo"\n'
    )
    v2_stamped = (
        b'[build-system]\nrequires = ["uv_build>=0.12,<0.15"]\n'
        b"[project]\n"
        b'name = "acme-demo"\n'
        b'version = "0.2.0"\n'
        b'dependencies = ["acme-base>=0.2.0,<0.3.0a0",'
        b" \"click[extra]>=8.1; python_version>='3.11'\"]\n"
        b'[project.optional-dependencies]\ntest = ["pytest>=9.0"]\n'
        b'[project.entry-points.pytest11]\ndemo = "acme.demo._plugin"\n'
        b'[project.entry-points."footman.test_guards"]\n'
        b'demo = "acme.demo._guard:guard"\n'
        b'[tool.uv.build-backend]\nmodule-name = "acme.demo"\n'
    )
    v3_added_dep = v2_stamped.replace(
        b'test = ["pytest>=9.0"]', b'test = ["pytest>=9.0", "httpx>=0.27"]'
    )
    v4_dep_group = (
        v2_stamped + b'\n[dependency-groups]\ntest = ["livery-extensions-python"]\n'
    )
    dig = _pieces.piece_digesters(tmp_path)
    assert set(dig) == {"pyproject.toml", "uv.lock", ".py", ".pyi"}
    assert _answers.piece_digesters(tmp_path).keys() == dig.keys()

    for piece in (
        "interface",
        "dependency-names",
        "project.entry-points.pytest11",
        "project.entry-points.footman.test_guards",
    ):
        assert digest_piece(
            tmp_path, "packages/demo/pyproject.toml", piece, content=v1, digesters=dig
        ) == digest_piece(
            tmp_path,
            "packages/demo/pyproject.toml",
            piece,
            content=v2_stamped,
            digesters=dig,
        )

    assert digest_piece(
        tmp_path,
        "packages/demo/pyproject.toml",
        "dependency-names",
        content=v2_stamped,
        digesters=dig,
    ) != digest_piece(
        tmp_path,
        "packages/demo/pyproject.toml",
        "dependency-names",
        content=v3_added_dep,
        digesters=dig,
    )
    assert digest_piece(
        tmp_path,
        "packages/demo/pyproject.toml",
        "dependency-names",
        content=v2_stamped,
        digesters=dig,
    ) != digest_piece(
        tmp_path,
        "packages/demo/pyproject.toml",
        "dependency-names",
        content=v4_dep_group,
        digesters=dig,
    )

    # Bad TOML and non-UTF-8 fall back to raw SHA-256.
    bad = b"[broken"
    assert digest_piece(
        tmp_path, "pyproject.toml", "dependency-names", content=bad, digesters=dig
    ) == digest_piece(tmp_path, "pyproject.toml", "", content=bad, digesters=dig)


def test_uv_lock_piece_scopes_member_closure_and_strips_local_versions(
    tmp_path: Path,
) -> None:
    lock_v1 = (
        b'version = 1\nrequires-python = ">=3.11"\n'
        b'[[package]]\nname = "acme-a"\nversion = "0.1.0"\n'
        b'source = { editable = "packages/a" }\n'
        b'dependencies = [{ name = "acme-shared" }, { name = "alpha" }]\n'
        b'[[package]]\nname = "acme-b"\nversion = "0.1.0"\n'
        b'source = { editable = "packages/b" }\n'
        b'dependencies = [{ name = "beta" }]\n'
        b'[[package]]\nname = "acme-shared"\nversion = "0.1.0"\n'
        b'source = { editable = "packages/shared" }\n'
        b'[[package]]\nname = "alpha"\nversion = "1.0.0"\n'
        b'source = { registry = "https://pypi.org/simple" }\n'
        b'[[package]]\nname = "beta"\nversion = "1.0.0"\n'
        b'source = { registry = "https://pypi.org/simple" }\n'
    )
    # Bumping local member versions and unrelated third-party beta must not move acme-a.
    lock_v2 = (
        lock_v1.decode()
        .replace(
            'name = "acme-a"\nversion = "0.1.0"', 'name = "acme-a"\nversion = "0.2.0"'
        )
        .replace(
            'name = "acme-shared"\nversion = "0.1.0"',
            'name = "acme-shared"\nversion = "0.2.0"',
        )
        .replace('name = "beta"\nversion = "1.0.0"', 'name = "beta"\nversion = "2.0.0"')
        .encode()
    )
    lock_v3 = (
        lock_v2.decode()
        .replace(
            'name = "alpha"\nversion = "1.0.0"', 'name = "alpha"\nversion = "1.1.0"'
        )
        .encode()
    )

    dig = _pieces.piece_digesters(tmp_path)
    assert digest_piece(
        tmp_path, "uv.lock", "packages/a", content=lock_v1, digesters=dig
    ) == digest_piece(tmp_path, "uv.lock", "packages/a", content=lock_v2, digesters=dig)
    assert digest_piece(
        tmp_path, "uv.lock", "packages/a", content=lock_v2, digesters=dig
    ) != digest_piece(tmp_path, "uv.lock", "packages/a", content=lock_v3, digesters=dig)
    # Dist-name lookup and absent piece.
    assert digest_piece(
        tmp_path, "uv.lock", "acme-a", content=lock_v1, digesters=dig
    ) == digest_piece(tmp_path, "uv.lock", "packages/a", content=lock_v1, digesters=dig)
    assert digest_piece(
        tmp_path, "uv.lock", "missing-pkg", content=lock_v1, digesters=dig
    ) != digest_piece(tmp_path, "uv.lock", "packages/a", content=lock_v1, digesters=dig)
    # Invalid UTF-8 and invalid TOML fall back to raw digest.
    assert digest_piece(
        tmp_path, "uv.lock", "packages/a", content=b"\xff\xfe", digesters=dig
    ) == digest_piece(tmp_path, "uv.lock", "", content=b"\xff\xfe", digesters=dig)
    assert digest_piece(
        tmp_path, "uv.lock", "packages/a", content=b"[bad", digesters=dig
    ) == digest_piece(tmp_path, "uv.lock", "", content=b"[bad", digesters=dig)


def test_python_interface_piece_ignores_bodies_and_tracks_public_surface(
    tmp_path: Path,
) -> None:
    src_dir = tmp_path / "packages" / "demo" / "src" / "acme" / "demo"
    src_dir.mkdir(parents=True)
    init_file = src_dir / "__init__.py"
    init_file.write_text(
        '"""Package docs."""\n'
        "TYPE_CHECKING = False\n"
        "if TYPE_CHECKING:\n"
        "    from acme.demo._impl import _Hidden as PublicAlias\n"
        '__all__ = ["PublicAlias"]\n'
        "def __getattr__(name: str) -> object:\n"
        "    raise AttributeError(name)\n",
        encoding="utf-8",
    )
    mod_v1 = (
        b'"""Module doc v1."""\n'
        b"import os\n"
        b"from typing import Any\n"
        + (
            b"type Alias = int | str\n"
            if sys.version_info >= (3, 12)
            else b"Alias = int | str\n"
        )
        + b"CONST: int = 1\n"
        b'"""Const doc v1."""\n'
        b"A, B = 1, 2\n"
        b"__all__: list[str] = ['greet']\n"
        b"__all__ += ['Widget']\n"
        b"__all__.extend(['Alias'])\n"
        b"__all__.append('CONST')\n"
        b"def _private(x: int) -> int:\n"
        b"    return x + 1\n"
        b"def greet(name: str = 'world') -> str:\n"
        b'    """Greet doc v1."""\n'
        b"    msg = f'hi {name}'\n"
        b"    return msg\n"
        b"async def fetch(url: str) -> bytes:\n"
        b"    return b''\n"
        b"class _Hidden:\n"
        b"    def run(self) -> int:\n"
        b"        return 1\n"
        b"class Widget:\n"
        b'    """Widget doc v1."""\n'
        b"    def __init__(self, label: str) -> None:\n"
        b"        self.label: str = label\n"
        b'        """Label doc."""\n'
        b"        self.flag = True\n"
        b"        self._secret = 1\n"
        b"        try:\n"
        b"            self.ready = True\n"
        b"        except Exception:\n"
        b"            self.ready = False\n"
        b"        else:\n"
        b"            pass\n"
        b"        finally:\n"
        b"            pass\n"
        b"        if label:\n"
        b"            self.nonempty = True\n"
        b"        else:\n"
        b"            self.nonempty = False\n"
        b"        with open('/dev/null'):\n"
        b"            pass\n"
        b"    def render(self) -> str:\n"
        b"        return self.label\n"
    )
    mod_v2_body_and_doc = (
        mod_v1.decode()
        .replace("return x + 1", "return x * 99")
        .replace("msg = f'hi {name}'", "msg = f'hello {name}!'")
        .replace("return b''", "return b'data'")
        .replace("return self.label", "return self.label.upper()")
        .replace("Module doc v1.", "Module doc v2.")
        .replace("Greet doc v1.", "Greet doc v2.")
        .replace("Widget doc v1.", "Widget doc v2.")
        .replace("Const doc v1.", "Const doc v2.")
        .encode()
    )
    mod_v3_sig = (
        mod_v1.decode()
        .replace(
            "def greet(name: str = 'world') -> str:",
            "def greet(name: str = 'earth') -> str:",
        )
        .encode()
    )
    mod_v4_aliased_priv = (
        mod_v1.decode()
        .replace(
            "def run(self) -> int:\n        return 1",
            "def run(self) -> str:\n        return 'x'",
        )
        .encode()
    )
    mod_v5_stub = b"def greet(name: str) -> str: ...\n"

    dig = _pieces.piece_digesters(tmp_path)
    rel = "packages/demo/src/acme/demo/_impl.py"
    # Private body + docstring edits leave `interface` unchanged,
    # while `interface:docs` changes.
    assert digest_piece(
        tmp_path, rel, "interface", content=mod_v1, digesters=dig
    ) == digest_piece(
        tmp_path, rel, "interface", content=mod_v2_body_and_doc, digesters=dig
    )
    assert digest_piece(
        tmp_path, rel, "interface:docs", content=mod_v1, digesters=dig
    ) != digest_piece(
        tmp_path, rel, "interface:docs", content=mod_v2_body_and_doc, digesters=dig
    )
    # Public signature default change invalidates `interface`.
    assert digest_piece(
        tmp_path, rel, "interface", content=mod_v1, digesters=dig
    ) != digest_piece(tmp_path, rel, "interface", content=mod_v3_sig, digesters=dig)
    # Private class re-exported via public alias in __init__.py TYPE_CHECKING block.
    assert digest_piece(
        tmp_path, rel, "interface", content=mod_v1, digesters=dig
    ) != digest_piece(
        tmp_path, rel, "interface", content=mod_v4_aliased_priv, digesters=dig
    )
    # Non-interface piece hashes raw bytes.
    assert digest_piece(
        tmp_path, rel, "other", content=mod_v1, digesters=dig
    ) == digest_piece(tmp_path, rel, "", content=mod_v1, digesters=dig)
    # `.pyi` stub changes work too.
    assert digest_piece(
        tmp_path,
        "packages/demo/src/acme/demo/_impl.pyi",
        "interface",
        content=mod_v5_stub,
        digesters=dig,
    ) != digest_piece(
        tmp_path,
        "packages/demo/src/acme/demo/_impl.pyi",
        "interface",
        content=b"def greet(name: int) -> str: ...\n",
        digesters=dig,
    )
    # Dynamic __all__, syntax error fallback, and workspace_piece_digesters.
    import ast

    assert _interface.static_all(ast.parse("__all__ = list(x)\n")) is None
    assert _interface.static_all(ast.parse("__all__ = [1]\n")) is None
    assert _interface.static_all(ast.parse("__all__ += x\n")) is None
    assert _interface.static_all(ast.parse("__all__.extend(x)\n")) is None
    assert _interface.static_all(ast.parse("__all__.clear()\n")) is None
    assert _interface.ast_public_surface(b"def broken(").startswith(b"RAW\0")
    assert _interface.digest_python_source_piece(
        tmp_path, "outside.py", "interface", b"X = 1\n"
    )
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n', encoding="utf-8"
    )
    ws_dig = workspace_piece_digesters(tmp_path)
    assert "workshop.toml" in ws_dig
    assert "toolroom.lock" in ws_dig


def test_part_rules_classifies_livery_test_harness_entry_point(tmp_path: Path) -> None:
    """`[project.entry-points."livery.test_harness"]` maps to `test-harness`."""
    from livery.extensions.python import _backend
    from livery.workshop_sdk import (
        PART_TEST_HARNESS,
        Package,
    )

    pkg_dir = tmp_path / "packages" / "pytest_ext"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "fake-pytest"\n'
        '[project.entry-points."livery.test_harness"]\n'
        'observer = "acme.pytest._observer"\n'
        '[project.entry-points."footman.test_guards"]\n'
        'guard = "acme.guard._hook:guard"\n'
        "[project.entry-points.pytest11]\n"
        'plugin = "acme.plugin._ext"\n',
        encoding="utf-8",
    )
    pkg = Package(pkg_dir, "packages/pytest_ext", "fake-pytest", ())
    rules = _backend.part_rules(pkg)
    assert len(rules) == 1
    assert rules[0].part == PART_TEST_HARNESS
    assert "src/acme/pytest/_observer.py" in rules[0].patterns
    assert "src/acme/guard/_hook.py" in rules[0].patterns
    assert "src/acme/plugin/_ext.py" in rules[0].patterns


def test_python_interface_and_pieces_compound_and_error_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover compound scopes, non-Name targets, invalid lock source JSON, cache."""
    from livery.extensions.python import _interface, _pieces
    from livery.workshop._footprint import digest_piece

    compound_src = (
        b"if True:\n"
        b"    import sys as _priv_sys\n"
        b"    import json\n"
        b"    from os import path as _priv_path\n"
        b"    from os import sep\n"
        b"else:\n"
        b"    x_else: int = 1\n"
        b"try:\n"
        b"    with open('x') as _f:\n"
        b"        json.attr = 1\n"
        b"        _priv_var: int = 2\n"
        b"        _priv_plain = 3\n"
        b"except OSError:\n"
        b"    pass\n"
        b"else:\n"
        b"    pass\n"
        b"finally:\n"
        b"    pass\n"
        b"def _helper(a: int) -> None:\n"
        b"    return None\n"
        b"class _PrivCls:\n"
        b"    pass\n"
        + (
            b"type _PrivType = int\n"
            if sys.version_info >= (3, 12)
            else b"_PrivType = int\n"
        )
        + b"json.ann_attr: int = 1\n"
        b"__all__ = ['sep']\n"
    )
    surface = _interface.ast_public_surface(compound_src, include_docstrings=True)
    assert surface.startswith(b"AST\0")
    assert b"IMP:json:" in surface
    assert b"FROM:0:os:sep:" in surface
    assert b"ANN:x_else:" in surface

    # aliased_private_exports_for_dir: OSError on stat, SyntaxError, cache clear.
    src_dir = tmp_path / "pkg" / "src" / "m"
    src_dir.mkdir(parents=True)
    (src_dir / "__init__.py").write_text(
        "from ._p import _a as pub\nfrom ._p import x\n", encoding="utf-8"
    )
    bad = src_dir / "_broken.py"
    bad.write_text("from . import _b as b\ndef broken(:\n", encoding="utf-8")
    gone = src_dir / "_gone.py"
    gone.write_text("X = 1\n", encoding="utf-8")
    orig_stat = Path.stat

    seen_gone = 0

    def _flaky_stat(self: Path, *args: object, **kwargs: object) -> object:
        nonlocal seen_gone
        if self == gone:
            seen_gone += 1
            if sys.version_info >= (3, 12) or seen_gone > 1:
                raise OSError("vanished")
        return orig_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", _flaky_stat)
    _interface._ALIASED_CACHE.clear()
    for i in range(65):
        _interface._ALIASED_CACHE[(f"fake-{i}", ())] = frozenset()
    found = _interface.aliased_private_exports_for_dir(tmp_path / "pkg" / "src")
    assert found == frozenset({"_a"})
    assert len(_interface._ALIASED_CACHE) == 1
    monkeypatch.setattr(Path, "stat", orig_stat)

    # _pieces: non-list extra/group values and non-dict optional-dependencies.
    dig = _pieces.piece_digesters(tmp_path)
    py_nondict = b'[project]\nname = "a"\noptional-dependencies = "nope"\n'
    py_nonlist = (
        b'[project.optional-dependencies]\nextra = "nope"\n'
        b'[dependency-groups]\ntest = "nope"\n'
    )
    assert digest_piece(
        tmp_path,
        "pyproject.toml",
        "dependency-names",
        content=py_nondict,
        digesters=dig,
    )
    assert digest_piece(
        tmp_path,
        "pyproject.toml",
        "dependency-names",
        content=py_nonlist,
        digesters=dig,
    )

    # digest_uv_lock_piece handles invalid JSON source strings safely.
    from types import SimpleNamespace

    import livery.workshop_sdk as sdk

    _ = sdk.parse_lock_closures
    monkeypatch.setattr(
        sdk,
        "parse_lock_closures",
        lambda _t: SimpleNamespace(
            settings={},
            members={"packages/a": [("acme-a", "1.0.0", "{bad-json")]},
            dist_closure=lambda _d: None,
        ),
    )
    assert digest_piece(
        tmp_path,
        "uv.lock",
        "packages/a",
        content=b"ok",
        digesters=dig,
    )

    # _backend.run_test empty-tuple selection records skipped and exits cleanly.
    from livery.extensions.python import _backend
    from livery.workshop_sdk import (
        Package,
    )

    monkeypatch.chdir(tmp_path)
    empty_pkg_dir = tmp_path / "packages" / "empty_sel"
    (empty_pkg_dir / "tests").mkdir(parents=True)
    (empty_pkg_dir / "tests" / "test_one.py").write_text(
        "def test_one() -> None:\n    assert True\n", encoding="utf-8"
    )
    empty_pkg = Package(empty_pkg_dir, "packages/empty_sel", "empty-sel", ())
    pytest_calls: list[tuple[str, ...]] = []

    class _StubPytest:
        def opts(self, **_kw: object) -> object:
            def _call(*args: object) -> object:
                pytest_calls.append(tuple(str(a) for a in args))
                return SimpleNamespace(code=0, stdout="", stderr="")

            return _call

    monkeypatch.setattr(_backend, "pytest", _StubPytest())
    _backend.run_test(
        "--as-livery",
        "-n",
        "0",
        packages=(empty_pkg,),
        root=tmp_path,
        selection={"packages/empty_sel": ()},
    )
    assert pytest_calls == []
    # Unlisted selection package defaults to its own tests/ directory.
    _backend.run_test(
        "--as-livery",
        "-n",
        "0",
        packages=(empty_pkg,),
        root=tmp_path,
        selection={"packages/empty_sel": ("packages/empty_sel/tests/test_one.py",)},
    )
    assert any("test_one.py" in arg for arg in pytest_calls[-1])


@pytest.mark.parametrize(
    "source",
    [
        "from ._p import _a as pub\n",
        "from ._p import (\n    x,\n    _a  # private\n    # and why\n    as pub,\n)\n",
        "from ._p import _a \\\n  as pub\n",
        "from ._p import x,_a\tas pub\n",
        "if True:\r\n    from ._p import (_a\r\n        as pub)\r\n",
    ],
)
def test_a_private_name_is_found_under_every_spelling_of_its_alias(
    tmp_path: Path, source: str
) -> None:
    (tmp_path / "m.py").write_bytes(source.encode())
    assert _interface.aliased_private_exports_for_dir(tmp_path) == {"_a"}


def test_only_a_source_that_can_alias_a_private_name_is_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "plain.py").write_bytes(
        b"from a import b as _c\nfrom a import _d\nimport x_y as z\n"
    )
    (tmp_path / "aliases.py").write_bytes(b"from a import _e as f\n")
    parsed: list[bytes] = []
    parse = ast.parse

    def counted(source: bytes) -> object:
        parsed.append(source)
        return parse(source)

    # pytest parses a test's own source to report a failure, so the
    # stand-in goes before anything is judged.
    with monkeypatch.context() as patched:
        patched.setattr(ast, "parse", counted)
        found = _interface.aliased_private_exports_for_dir(tmp_path)
    assert found == {"_e"}
    assert parsed == [b"from a import _e as f\n"]
