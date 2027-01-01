"""Tests for docs_input_digest, single-pass build, and cache-hit coverage overlay."""

from __future__ import annotations

import importlib.metadata
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.tools as tools
from extensions_docs_host import (
    _bind_docs_sdk_host as _bind_docs_sdk_host,
)
from livery.extensions.docs import _digest, _site
from livery.extensions.docs._config import CONFIG
from livery.extensions.docs._digest import (
    _zensical_version,
    ast_api_surface,
    docs_input_digest,
)
from livery.workshop import PhaseContext, answer
from livery.workshop._steps import StepRecord, register_step


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def _workspace(tmp_path: Path, *, with_coverage: bool = True) -> Path:
    root = tmp_path / "ws"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "index.md").write_text("# Home\n", encoding="utf-8")
    (root / "README.md").write_text("# Acme\n", encoding="utf-8")
    (root / "overrides").mkdir()
    (root / "overrides" / "main.html").write_text(
        "{% extends 'base.html' %}\n", encoding="utf-8"
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["docs", "python"]\n\n'
        '[docs]\ntitle = "Acme Docs"\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text('[project]\nname = "acme"\n', encoding="utf-8")
    (root / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "zensical"\nversion = "0.0.50"\n',
        encoding="utf-8",
    )
    core = root / "packages" / "core"
    (core / "src" / "acme" / "core").mkdir(parents=True)
    (core / "src" / "acme" / "core" / "__init__.py").write_text(
        '"""Core package."""\n\n'
        "from acme.core.mod import greet\n\n"
        '__all__ = ["greet"]\n',
        encoding="utf-8",
    )
    (core / "src" / "acme" / "core" / "mod.py").write_text(
        '"""Core module."""\n\n'
        "def greet(name: str) -> str:\n"
        '    """Return a greeting."""\n'
        '    return f"hello {name}"\n',
        encoding="utf-8",
    )
    (core / "tests").mkdir()
    (core / "tests" / "test_mod.py").write_text(
        "def test_greet() -> None:\n    assert True\n", encoding="utf-8"
    )
    cov_line = (
        '\n[docs]\ncoverage = [{ label = "Python", path = "htmlcov" }]\n'
        if with_coverage
        else "\n[docs]\n"
    )
    (core / "workshop.toml").write_text(
        cov_line.lstrip("\n"),
        encoding="utf-8",
    )
    (core / "pyproject.toml").write_text(
        '[project]\nname = "acme-core"\n', encoding="utf-8"
    )
    (core / "docs").mkdir()
    (core / "docs" / "index.md").write_text("# Core\n", encoding="utf-8")
    (core / "docs" / "nav.toml").write_text(
        'nav = [\n    { "Index" = "index.md" },\n]\n', encoding="utf-8"
    )
    (core / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    return root


class _FakeZensical:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, dict[str, object]]] = []
        self._cwd = Path()

    def opts(self, **options: object) -> _FakeZensical:
        cwd = options["cwd"]
        assert isinstance(cwd, Path)
        self._cwd = cwd
        return self

    def build(self, **flags: object) -> SimpleNamespace:
        self.calls.append((self._cwd, flags))
        site = self._cwd / "site"
        site.mkdir(exist_ok=True)
        (site / "index.html").write_text("<h1>built</h1>\n", encoding="utf-8")
        # Mirror mounted coverage trees into site/ as Zensical does.
        mounted_cov = self._cwd / "docs" / "packages" / "core" / "coverage"
        if mounted_cov.is_dir():
            import shutil

            dest = site / "packages" / "core" / "coverage"
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(mounted_cov, dest)
        return SimpleNamespace(code=0, stdout="", stderr="")


def test_ast_api_surface_ignores_bodies_and_tracks_public_api() -> None:
    base = (
        b'"""Module doc."""\n'
        b"import os\n"
        b"import sys as _sys\n"
        b"from pathlib import Path as P\n"
        b"from pathlib import PurePath as _PP\n"
        b"__all__: list[str] = ['Greeter', 'run', 'VALUE']\n"
        b"VALUE: int = 1\n"
        b'"""Value doc."""\n'
        b"_HIDDEN: int = 0\n"
        b"class _Internal:\n"
        b"    pass\n"
        b"(A, B) = (1, 2)\n"
        b"if True:\n"
        b"    try:\n"
        b"        with open('x') as _f:\n"
        b"            pass\n"
        b"    except OSError:\n"
        b"        pass\n"
        b"    finally:\n"
        b"        pass\n"
        b"def _hidden() -> int:\n"
        b"    return 1\n"
        b"async def run(x: int) -> int:\n"
        b'    """Run it."""\n'
        b"    y = x + 1\n"
        b"    return y\n"
        b"class Greeter(object):\n"
        b'    """A greeter."""\n'
        b"    def __init__(self, who: str) -> None:\n"
        b"        self.who: str = who\n"
        b"        self.ready = True\n"
        b"        self._secret = 0\n"
        b"        pass\n"
        b"    def say(self) -> str:\n"
        b'        """Say hi."""\n'
        b"        return self.who\n"
        b"    def _priv(self) -> None:\n"
        b"        pass\n"
    )

    body_only_edit = base.replace(
        b"y = x + 1\n    return y", b"z = x * 2\n    return z"
    )
    body_only_edit = body_only_edit.replace(
        b"return self.who", b"return f'hi {self.who}'"
    )
    assert ast_api_surface(base) == ast_api_surface(body_only_edit)

    # Signature change moves surface.
    sig_edit = base.replace(
        b"async def run(x: int) -> int:",
        b"async def run(x: int, flag: bool = False) -> int:",
    )
    assert ast_api_surface(base) != ast_api_surface(sig_edit)

    # Docstring change moves surface.
    doc_edit = base.replace(b'"""Say hi."""', b'"""Say hello."""')
    assert ast_api_surface(base) != ast_api_surface(doc_edit)

    # Private members included only when include_private=True.
    priv_edit = base.replace(b"def _hidden() -> int:", b"def _hidden(z: int) -> int:")
    assert ast_api_surface(base) == ast_api_surface(priv_edit)
    assert ast_api_surface(base, include_private=True) != ast_api_surface(
        priv_edit, include_private=True
    )

    # Dynamic/non-literal __all__ fall back gracefully; syntax errors fall back to raw.
    dyn_all = b"__all__ = list(globals())\ndef pub() -> None:\n    pass\n"
    assert ast_api_surface(dyn_all).startswith(b"AST\0")
    dyn_ann = b"__all__: list[str] = [123]\ndef pub() -> None:\n    pass\n"
    assert ast_api_surface(dyn_ann).startswith(b"AST\0")
    non_list_ann = b"__all__: list[str] = get_all()\ndef pub() -> None:\n    pass\n"
    assert ast_api_surface(non_list_ann).startswith(b"AST\0")
    # Tuple unpacking and bare non-name target covered cleanly.
    attr_assign = b"obj.x = 1\n"
    assert ast_api_surface(attr_assign).startswith(b"AST\0")
    # SyntaxError falls back to raw bytes.
    bad = b"def broken(:\n"
    assert ast_api_surface(bad) == b"RAW\0" + bad


def test_zensical_version_resolution_and_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "uv.lock").write_text(
        '[[package]]\nname = "zensical"\nversion = "0.0.99"\n', encoding="utf-8"
    )
    assert _zensical_version(root) == "0.0.99"

    # Malformed uv.lock or lock without zensical falls back to importlib.metadata.
    (root / "uv.lock").write_text(
        '[[package]]\nname = "other"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.0.77")
    assert _zensical_version(root) == "0.0.77"
    (root / "uv.lock").write_text("not = [valid\n", encoding="utf-8")
    assert _zensical_version(root) == "0.0.77"

    # Missing package returns empty string.
    def _missing(name: str) -> str:
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", _missing)
    (root / "uv.lock").unlink()
    assert _zensical_version(root) == ""


def test_docs_input_digest_invariance_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _workspace(tmp_path)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "dev@acme.test")
    _git(root, "config", "user.name", "Acme")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "chore: seed")

    monkeypatch.setattr(_site, "human_guidance", lambda _r: ())
    # Avoid invoking external digesters unless explicitly tested below.
    monkeypatch.setattr(_digest, "page_digesters", lambda _r, _p: ())

    base = docs_input_digest(root)
    assert len(base) == 64

    # 1. Function-body-only edit leaves digest identical.
    mod = root / "packages" / "core" / "src" / "acme" / "core" / "mod.py"
    mod.write_text(
        '"""Core module."""\n\n'
        "def greet(name: str) -> str:\n"
        '    """Return a greeting."""\n'
        '    out = f"hi {name}!"\n'
        "    return out\n",
        encoding="utf-8",
    )
    assert docs_input_digest(root) == base

    # 2. Test-only edit leaves digest identical.
    (root / "packages" / "core" / "tests" / "test_mod.py").write_text(
        "def test_greet() -> None:\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    assert docs_input_digest(root) == base

    # 3. Runtime coverage HTML & generated scratch leave digest identical.
    htmlcov = root / "packages" / "core" / "htmlcov"
    htmlcov.mkdir()
    (htmlcov / "index.html").write_text("<p>98% coverage</p>\n", encoding="utf-8")
    gen = root / "packages" / "core" / "docs" / "_generated"
    gen.mkdir()
    (gen / "coverage.md").write_text("# Coverage\n", encoding="utf-8")
    pycache = root / "packages" / "core" / "src" / "acme" / "core" / "__pycache__"
    pycache.mkdir()
    (pycache / "mod.cpython-314.pyc").write_bytes(b"pyc")
    assert docs_input_digest(root) == base

    # 4. Public API signature change invalidates digest.
    mod.write_text(
        '"""Core module."""\n\n'
        "def greet(name: str, excited: bool = False) -> str:\n"
        '    """Return a greeting."""\n'
        '    return f"hi {name}"\n',
        encoding="utf-8",
    )
    after_sig = docs_input_digest(root)
    assert after_sig != base

    # 5. Public docstring change invalidates digest.
    mod.write_text(
        '"""Core module."""\n\n'
        "def greet(name: str, excited: bool = False) -> str:\n"
        '    """Return a friendly greeting."""\n'
        '    return f"hi {name}"\n',
        encoding="utf-8",
    )
    after_doc = docs_input_digest(root)
    assert after_doc != after_sig

    # 6. Authored docs, snippets, and page-digests answers invalidate digest.
    snip = root / "sample.txt"
    snip.write_text("v1\n", encoding="utf-8")
    pkg_snip = root / "pkg_snip.txt"
    pkg_snip.write_text("pkg-v1\n", encoding="utf-8")
    (root / "docs" / "index.md").write_text(
        '# Home\n\n--8<-- "sample.txt"\n', encoding="utf-8"
    )
    (root / "docs" / "about.md").write_text(
        '# About\n\n--8<-- "sample.txt"\n', encoding="utf-8"
    )
    after_root_doc = docs_input_digest(root)
    assert after_root_doc != after_doc

    (root / "packages" / "core" / "docs" / "index.md").write_text(
        '# Core\n\n--8<-- "sample.txt"\n--8<-- "pkg_snip.txt"\n', encoding="utf-8"
    )
    after_pkg_doc = docs_input_digest(root)
    assert after_pkg_doc != after_root_doc

    snip.write_text("v2\n", encoding="utf-8")
    after_snip = docs_input_digest(root)
    assert after_snip != after_pkg_doc

    monkeypatch.setattr(
        _digest,
        "page_digesters",
        lambda _r, _p: (
            lambda _pkg, _text: "ext-digest-1",
            lambda _pkg, _text: "",
        ),
    )
    after_ext_digest = docs_input_digest(root)
    assert after_ext_digest != after_snip

    # Custom docs.config writer is folded into digest (empty writer adds nothing).
    from livery.extensions.docs._config import joined

    orig_answer = answer
    monkeypatch.setattr(
        _digest,
        "ask",
        lambda r, q: (
            (
                ("empty", lambda _scope: ""),
                ("ext", lambda _scope: "[extra]\nk = 1\n"),
            )
            if q == CONFIG
            else orig_answer(r, q)
        ),
    )
    after_cfg = docs_input_digest(root)
    assert after_cfg != after_ext_digest
    monkeypatch.setattr(_digest, "ask", orig_answer)

    from livery.extensions.docs import _config as docs_config
    from livery.extensions.docs._config import Scope

    monkeypatch.setattr(
        docs_config,
        "ask",
        lambda _r, _q: (("empty", lambda _scope: "\n"),),
    )
    assert (
        joined("[project]\nname = 'x'\n", Scope(root, ())) == "[project]\nname = 'x'\n"
    )
    monkeypatch.setattr(docs_config, "ask", orig_answer)

    # 7. Cutting a release receipt tag invalidates digest.
    _git(root, "tag", "packages/core/v0.2.0")
    after_tag = docs_input_digest(root)
    assert after_tag != after_ext_digest

    # 8. CLI task docs.input-digest prints digest and writes $GITHUB_OUTPUT.
    gh_out = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.chdir(root)
    returned = _site.docs_input_digest_task(write_github_output="digest")
    assert returned == after_tag
    assert capsys.readouterr().out.strip() == after_tag
    assert gh_out.read_text(encoding="utf-8") == f"digest={after_tag}\n"

    # 9. Package without src/ directory and workspace without README.md hash cleanly.
    (root / "README.md").unlink()
    bare = root / "packages" / "bare"
    bare.mkdir()
    (bare / "workshop.toml").write_text('name = "acme-bare"\n', encoding="utf-8")
    no_api = root / "packages" / "no-api"
    no_api.mkdir()
    (no_api / "workshop.toml").write_text(
        'name = "acme-no-api"\n[docs]\napi = false\n',
        encoding="utf-8",
    )
    assert len(docs_input_digest(root)) == 64

    # 10. Active docs.package-digests answers invalidate digest cleanly.
    pkg_digest_val = "pkg-digest-v1"
    monkeypatch.setattr(
        _digest,
        "package_digesters",
        lambda _r, _p: (lambda pkg: pkg_digest_val if pkg.member == "core" else "",),
    )
    pkg_digest_base = docs_input_digest(root)
    assert pkg_digest_base != after_tag
    pkg_digest_val = "pkg-digest-v2"
    assert docs_input_digest(root) != pkg_digest_base


def test_prepare_site_fast_path_overlay_vs_single_pass_with_coverage_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _workspace(tmp_path)
    fake = _FakeZensical()
    monkeypatch.setattr(tools, "zensical", fake)
    monkeypatch.setattr("livery.workshop._ci_context.ci_run", lambda: None)
    monkeypatch.setattr(_site, "human_guidance", lambda _r: ())
    monkeypatch.chdir(root)

    events: list[str] = []
    cov_html = {"body": "<h1>cov v1</h1>\n"}

    def _fake_docs_step(ctx: PhaseContext) -> None:
        events.append("docs")

    def _fake_deploy_step(ctx: PhaseContext) -> None:
        events.append("deploy")
        if cov_html["body"]:
            out = ctx.root / "packages" / "core" / "htmlcov"
            out.mkdir(parents=True, exist_ok=True)
            (out / "index.html").write_text(cov_html["body"], encoding="utf-8")

    register_step(StepRecord("fake-docs", "docs", _fake_docs_step, extension="acme.d"))
    register_step(
        StepRecord("fake-deploy", "deploy", _fake_deploy_step, extension="acme.dep")
    )

    # 1. Cache miss (site/index.html absent): single-pass build with coverage record.
    _site.docs_prepare_site()
    assert len(fake.calls) == 1
    assert events == ["docs", "deploy"]
    cov_page = (
        root / "site" / "packages" / "core" / "coverage" / "python" / "index.html"
    )
    assert cov_page.read_text(encoding="utf-8") == "<h1>cov v1</h1>\n"
    mounted_md = (
        root / "packages" / "core" / "docs" / "_generated" / "coverage.md"
    ).read_text(encoding="utf-8")
    assert '<iframe src="coverage/python/index.html"' in mounted_md

    # 2. Cache hit (site/index.html present): overlay fresh coverage, zero Zensical!
    fake.calls.clear()
    events.clear()
    cov_html["body"] = "<h1>cov v2</h1>\n"
    _site.docs_prepare_site()
    assert fake.calls == []
    assert events == ["deploy"]
    assert cov_page.read_text(encoding="utf-8") == "<h1>cov v2</h1>\n"
    assert "site coverage overlaid for core" in capsys.readouterr().out

    # 3. Single-pass build without coverage data still embeds iframe + placeholder.
    import shutil

    shutil.rmtree(root / "site")
    shutil.rmtree(root / "packages" / "core" / "htmlcov")
    cov_html["body"] = ""
    fake.calls.clear()
    events.clear()
    _site.docs_build(with_coverage_record=True)
    assert len(fake.calls) == 1
    assert events == ["docs", "deploy"]
    assert "No measured data for core (Python)" in cov_page.read_text(encoding="utf-8")

    # 4. docs.publish --prepared skips re-running deploy phase.
    events.clear()
    _site.docs_publish(prepared=True)
    assert events == []

    # 5. Fast-path cache hit on workspace with no coverage reports declared.
    root_nocov = _workspace(tmp_path / "nocov", with_coverage=False)
    (root_nocov / "site").mkdir()
    (root_nocov / "site" / "index.html").write_text("<h1>cached</h1>\n")
    monkeypatch.chdir(root_nocov)
    fake.calls.clear()
    _site.docs_prepare_site()
    assert fake.calls == []

    # 6. docs.input-digest without write_github_output and without GITHUB_OUTPUT set.
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    d1 = _site.docs_input_digest_task()
    d2 = _site.docs_input_digest_task(write_github_output="digest")
    assert d1 == d2 and len(d1) == 64
    assert "cached site ready (no coverage reports declared)" in capsys.readouterr().out
