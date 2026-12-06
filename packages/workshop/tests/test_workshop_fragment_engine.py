"""The fragment engine: composition, refusals, regions, receipts and withdrawal."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop import _fragment_engine as engine
from livery.workshop._fragment_engine import Fragment

ORDER = ("livery.workshop", "docs", "cpp", "repository")


def _plan(
    root: Path, *fragments: Fragment, **kwargs: object
) -> tuple[engine.Output, ...]:
    data = kwargs.pop("data", {"name": "acme"})
    return engine.plan(root, fragments, ORDER, data, **kwargs)  # type: ignore[arg-type]


# --- the refusals ---------------------------------------------------------------


def test_an_undeclared_clash_refuses_naming_both_owners(tmp_path: Path) -> None:
    base = Fragment("livery.workshop", "css", "docs/site.css", "a {}\n")
    docs = Fragment("docs", "css", "docs/site.css", "b {}\n")
    with pytest.raises(Failed) as refused:
        _plan(tmp_path, base, docs)
    assert str(refused.value) == (
        "docs/site.css has one owner, and livery.workshop:css and docs:css both"
        " render it; declare `replaces` or `deletes` with a reason on the later one"
    )
    # Declared, the upper one takes the file.
    docs = Fragment(
        "docs",
        "css",
        "docs/site.css",
        "b {}\n",
        replaces="livery.workshop:css",
        reason="the site's own palette",
    )
    (out,) = _plan(tmp_path, base, docs)
    assert out.body == b"b {}\n" and out.owners == ("docs:css",)
    # A JSON key two owners set to different values clashes the same way.
    one = Fragment("livery.workshop", "s", ".vscode/settings.json", '{"a": {"b": 1}}')
    two = Fragment("docs", "s", ".vscode/settings.json", '{"a": {"b": 2}}')
    with pytest.raises(
        Failed, match=r"a\.b is set by both livery.workshop:s and docs:s"
    ):
        _plan(tmp_path, one, two)
    # Tables that would define one table twice do not compose.
    one = Fragment("livery.workshop", "t", "pyproject.toml", "[tool.x]\na = 1\n")
    two = Fragment("docs", "t", "pyproject.toml", "[tool.x]\nb = 2\n")
    with pytest.raises(Failed, match=r"the tables of livery.workshop:t, docs:t do not"):
        _plan(tmp_path, one, two)


def test_a_replace_of_a_missing_fragment_refuses(tmp_path: Path) -> None:
    upper = Fragment(
        "docs", "css", "site.css", "b\n", replaces="livery.workshop:css", reason="x"
    )
    with pytest.raises(Failed) as refused:
        _plan(tmp_path, upper)
    assert str(refused.value) == (
        "fragment docs:css replaces livery.workshop:css, which no listed"
        " extension ships"
    )
    gone = Fragment(
        "docs", "drop", "site.css", deletes="livery.workshop:css", reason="x"
    )
    with pytest.raises(
        Failed, match=r"docs:drop deletes livery.workshop:css, which no"
    ):
        _plan(tmp_path, gone)
    # A declaration without its reason, one reaching upward, and an
    # owner that is not listed refuse too.
    base = Fragment("livery.workshop", "css", "site.css", "a\n")
    bare = Fragment("docs", "css", "site.css", "b\n", replaces="livery.workshop:css")
    with pytest.raises(Failed, match=r"replaces livery.workshop:css without a reason"):
        _plan(tmp_path, base, bare)
    upward = Fragment(
        "livery.workshop", "x", "site.css", "a\n", deletes="docs:css", reason="no"
    )
    with pytest.raises(Failed, match=r"a fragment deletes one that applies before it"):
        _plan(tmp_path, upward, Fragment("docs", "css", "other.css", "b\n"))
    with pytest.raises(Failed, match=r"rust is not a listed extension"):
        _plan(tmp_path, Fragment("rust", "x", "a.txt", "a\n"))
    with pytest.raises(Failed, match=r"docs:css is shipped twice"):
        _plan(
            tmp_path, Fragment("docs", "css", "a", ""), Fragment("docs", "css", "b", "")
        )


def test_an_error_kind_with_no_words_of_its_own_is_named_by_its_kind() -> None:
    from types import SimpleNamespace

    error = SimpleNamespace(kind="BadEscape", detail=None, line=3)
    fragment = Fragment("docs", "v", "c.txt", "")
    assert (
        engine._template_error(fragment, error) == "fragment docs:v, line 3: BadEscape"
    )


def test_a_template_that_does_not_render_refuses_naming_the_fragment(
    tmp_path: Path,
) -> None:
    # The engine's words come from the error's kind; minijinja's own
    # detail, which its releases reword, follows them where it has one.
    with pytest.raises(Failed) as refused:
        _plan(tmp_path, Fragment("docs", "t", "a.txt", "{{ missing.value }}\n"))
    assert str(refused.value).startswith(
        "fragment docs:t, line 1: the template uses a value its data does not have"
    )
    with pytest.raises(Failed) as refused:
        _plan(tmp_path, Fragment("docs", "u", "b.txt", "{% if %}\n"))
    assert str(refused.value).startswith(
        "fragment docs:u, line 1: the template does not parse"
    )


def test_a_withdrawn_extensions_edited_file_is_kept_and_named(tmp_path: Path) -> None:
    kept = Fragment("docs", "kept", "kept.txt", "{{ name }}\n")
    edited = Fragment("docs", "edited", "edited.txt", "edited\n")
    plain = Fragment("docs", "plain", "plain.txt", "plain\n")
    lines = engine.apply(tmp_path, _plan(tmp_path, kept, edited, plain))
    assert lines == ["  wrote edited.txt", "  wrote kept.txt", "  wrote plain.txt"]
    assert (tmp_path / "kept.txt").read_text() == "acme\n"
    (tmp_path / "edited.txt").write_text("mine\n")
    # docs is withdrawn but for one fragment: the unedited file goes, the
    # edited one stays as the repository's, and both receipts go.
    lines = engine.apply(tmp_path, _plan(tmp_path, kept))
    assert lines == [
        "  kept edited.txt: no listed extension renders it, and it was edited here,"
        " so it stays as the repository's own",
        "  removed plain.txt: no listed extension renders it",
    ]
    assert (tmp_path / "edited.txt").read_text() == "mine\n"
    assert not (tmp_path / "plain.txt").exists()
    assert engine.read_rendered(tmp_path) == {
        "kept.txt": engine._digest(b"acme\n")  # pyright: ignore[reportPrivateUsage]
    }
    # Nothing left: the receipt file goes with its last entry.
    engine.apply(tmp_path, ())
    assert not (tmp_path / engine.RENDERED_MANIFEST).exists()
    assert not (tmp_path / "kept.txt").exists()


def test_an_edited_file_is_kept_and_an_unedited_one_follows_the_render(
    tmp_path: Path,
) -> None:
    fragment = Fragment("docs", "a", "a.txt", "{{ name }}\n")
    engine.apply(tmp_path, _plan(tmp_path, fragment))
    # Unedited: a new render rewrites it.
    lines = engine.apply(tmp_path, _plan(tmp_path, fragment, data={"name": "beta"}))
    assert lines == ["  updated a.txt"]
    # Edited: kept and named, and the receipt still says what was written.
    (tmp_path / "a.txt").write_text("mine\n")
    lines = engine.apply(tmp_path, _plan(tmp_path, fragment, data={"name": "gamma"}))
    assert lines == [
        "  kept a.txt: edited here, so it is not rewritten; delete it to take the"
        " rendered file"
    ]
    assert (tmp_path / "a.txt").read_text() == "mine\n"
    # A file the engine never wrote: equal is adopted, different is kept.
    (tmp_path / "b.txt").write_text("b\n")
    (tmp_path / "c.txt").write_text("theirs\n")
    adopt = Fragment("docs", "b", "b.txt", "b\n")
    other = Fragment("docs", "c", "c.txt", "c\n")
    lines = engine.apply(tmp_path, _plan(tmp_path, adopt, other))
    assert lines[-1].startswith("  kept c.txt: edited here")
    assert "b.txt" in engine.read_rendered(tmp_path)
    assert "c.txt" not in engine.read_rendered(tmp_path)


def test_a_crlf_checkout_of_a_rendered_file_is_the_same_file(tmp_path: Path) -> None:
    """A Windows checkout's line endings are neither an edit nor drift."""
    fragment = Fragment("docs", "a", "a.txt", "one\ntwo\n")
    outputs = _plan(tmp_path, fragment)
    engine.apply(tmp_path, outputs)
    (tmp_path / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    assert engine.drift(tmp_path, outputs) == []
    assert engine.apply(tmp_path, outputs) == []
    # Unrendered, it is still unedited, so it goes.
    assert engine.apply(tmp_path, ()) == [
        "  removed a.txt: no listed extension renders it"
    ]


# --- composition ----------------------------------------------------------------


def test_a_template_that_reads_contributions_renders_when_none_came(
    tmp_path: Path,
) -> None:
    # The template carries comments, so composing it as a plain JSON part
    # would read them as broken JSON: it renders from an empty merge.
    template = '{\n  // the contributions\n{{ contributed_entries }}  "own": 1\n}\n'
    (output,) = _plan(
        tmp_path,
        Fragment("livery.workshop", "s", ".vscode/settings.json", template),
    )
    assert output.body == b'{\n  // the contributions\n  "own": 1\n}\n'


def test_each_target_type_composes_its_fragments_in_extension_order(
    tmp_path: Path,
) -> None:
    outputs = _plan(
        tmp_path,
        Fragment("docs", "t", "pyproject.toml", "[tool.docs]\nx = 1\n"),
        Fragment(
            "livery.workshop", "t", "pyproject.toml", "[project]\nname = '{{ name }}'\n"
        ),
        Fragment("repository", "i", ".gitignore", "# ours\n/build/\n"),
        Fragment("livery.workshop", "i", ".gitignore", "# base\n/build/\n.venv/\n"),
        Fragment(
            "cpp", "s", ".vscode/settings.json", '{"files": {"b": 2}, "x": [1, 2]}'
        ),
        Fragment(
            "livery.workshop",
            "s",
            ".vscode/settings.json",
            '{"files": {"a": 1}, "x": [1]}',
        ),
    )
    by_path = {output.path: output for output in outputs}
    assert by_path["pyproject.toml"].body == (
        b"[project]\nname = 'acme'\n\n[tool.docs]\nx = 1\n"
    )
    assert by_path["pyproject.toml"].owners == ("livery.workshop:t", "docs:t")
    assert by_path[".gitignore"].body == b"# base\n/build/\n.venv/\n# ours\n"
    assert json.loads(by_path[".vscode/settings.json"].body) == {
        "files": {"a": 1, "b": 2},
        "x": [1, 2],
    }


def test_a_package_target_renders_in_every_package_of_its_owner(tmp_path: Path) -> None:
    presets = Fragment(
        "cpp", "presets", "package/CMakePresets.json", '{"p": "{{ package }}"}'
    )
    outputs = _plan(
        tmp_path,
        presets,
        packages={
            "packages/b": ("cpp",),
            "packages/a": ("cpp", "docs"),
            "packages/c": (),
        },
    )
    assert [(o.path, json.loads(o.body)) for o in outputs] == [
        ("packages/a/CMakePresets.json", {"p": "packages/a"}),
        ("packages/b/CMakePresets.json", {"p": "packages/b"}),
    ]
    # Each package keeps its own receipts; the root keeps none.
    engine.apply(tmp_path, outputs, packages=("packages/a", "packages/b"))
    assert set(engine.read_rendered(tmp_path / "packages/a")) == {"CMakePresets.json"}
    assert not (tmp_path / engine.RENDERED_MANIFEST).exists()


def test_a_dynamic_fragment_returns_template_source_and_each_render_is_made_once(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def dynamic(data: object) -> str:
        calls.append("called")
        return "{{ name }} has {{ count }}\n"

    fragment = Fragment("docs", "d", "d.txt", dynamic=dynamic)
    engine._CACHE.clear()  # pyright: ignore[reportPrivateUsage]
    (out,) = _plan(tmp_path, fragment, data={"name": "acme", "count": 2})
    assert out.body == b"acme has 2\n"
    _plan(tmp_path, fragment, data={"name": "acme", "count": 2})
    _plan(tmp_path, fragment, data={"name": "acme", "count": 3})
    # The source is asked for every plan; a render is made once per
    # content and data.
    assert len(calls) == 3
    assert len(engine._CACHE) == 2  # pyright: ignore[reportPrivateUsage]
    # A file in the wheel renders the same way as a string.
    source = tmp_path / "content.txt"
    source.write_text("{{ name }}\n")
    (out,) = _plan(tmp_path, Fragment("docs", "f", "f.txt", source=source))
    assert out.body == b"acme\n"


def test_the_committed_regions_are_written_back_in_place(tmp_path: Path) -> None:
    template = (
        "[project]\nname = '{{ name }}'\n"
        "# -- workshop: region tables, yours to edit; the render keeps it --\n"
        "# -- workshop: end tables --\n"
        "[tool.after]\nx = 1\n"
    )
    fragment = Fragment("livery.workshop", "p", "pyproject.toml", template)
    (out,) = _plan(tmp_path, fragment)
    engine.apply(tmp_path, (out,))
    committed = (tmp_path / "pyproject.toml").read_text()
    edited = committed.replace(
        "yours to edit; the render keeps it --\n",
        "yours to edit; the render keeps it --\n[tool.mine]\ny = 2\n",
    )
    (tmp_path / "pyproject.toml").write_text(edited)
    (again,) = _plan(tmp_path, fragment, data={"name": "beta"})
    assert again.body.decode() == edited.replace("'acme'", "'beta'")
    # The region is the repository's, so the render matches the file
    # apart from what the render owns.
    assert engine.drift(tmp_path, _plan(tmp_path, fragment)) == []
    assert engine.drift(tmp_path, (again,)) == [
        "  pyproject.toml: differs from what livery.workshop:p render"
    ]


# --- receipts that two sides changed ---------------------------------------------


def test_receipts_merge_key_by_key_and_a_file_both_changed_reads_as_it_stands(
    tmp_path: Path,
) -> None:
    base = {"a.toml": "a0", "b.toml": "b0", "c.toml": "c0", "gone.toml": "g0"}
    ours = {"a.toml": "a1", "b.toml": "b1", "c.toml": "c0", "new.toml": "n1"}
    theirs = {"a.toml": "a0", "b.toml": "b2", "c.toml": "c2", "gone.toml": "g0"}
    # b.toml changed on both sides: its receipt is the digest of the file
    # the merge left, regions left out, so the next render rewrites it.
    (tmp_path / "b.toml").write_text("merged\n")
    merged = engine.merge_receipts(base, ours, theirs, beside=tmp_path)
    assert merged == {
        "a.toml": "a1",  # ours alone changed it
        "b.toml": engine.receipt_of(tmp_path / "b.toml"),
        "c.toml": "c2",  # theirs alone changed it
        "new.toml": "n1",  # ours alone added it
    }  # gone.toml: ours removed it, theirs left it alone
    # A file both changed that the merge left absent takes its receipt with it.
    (tmp_path / "b.toml").unlink()
    assert "b.toml" not in engine.merge_receipts(base, ours, theirs, beside=tmp_path)
    assert engine.receipt_of(tmp_path / "b.toml") is None


# --- receipt files are written only when they change -----------------------------

#: A modification time no write made during a test leaves behind.
_LONG_AGO = 1_000_000_000 * 10**9


def _aged(path: Path) -> Path:
    """*path* with its modification time set to `_LONG_AGO`, so a write shows."""
    os.utime(path, ns=(_LONG_AGO, _LONG_AGO))
    return path


def test_a_receipt_file_whose_receipts_changed_is_written(tmp_path: Path) -> None:
    engine.write_rendered(tmp_path, {"a.toml": "a0"})
    path = _aged(tmp_path / engine.RENDERED_MANIFEST)
    engine.write_rendered(tmp_path, {"a.toml": "a1"})
    assert engine.read_rendered(tmp_path) == {"a.toml": "a1"}
    assert path.stat().st_mtime_ns != _LONG_AGO


def test_a_receipt_file_with_no_receipts_left_is_removed(tmp_path: Path) -> None:
    engine.write_rendered(tmp_path, {"a.toml": "a0"})
    engine.write_rendered(tmp_path, {})
    assert not (tmp_path / engine.RENDERED_MANIFEST).exists()


def test_a_receipt_file_already_holding_its_receipts_is_left_alone(
    tmp_path: Path,
) -> None:
    engine.write_rendered(tmp_path, {"b.toml": "b0", "a.toml": "a0"})
    path = _aged(tmp_path / engine.RENDERED_MANIFEST)
    engine.write_rendered(tmp_path, {"a.toml": "a0", "b.toml": "b0"})
    assert path.stat().st_mtime_ns == _LONG_AGO


def test_a_crlf_checkout_of_a_receipt_file_is_left_alone(tmp_path: Path) -> None:
    """A Windows checkout's line endings are no change to the receipts."""
    engine.write_rendered(tmp_path, {"a.toml": "a0"})
    path = tmp_path / engine.RENDERED_MANIFEST
    crlf = path.read_bytes().replace(b"\n", b"\r\n")
    path.write_bytes(crlf)
    engine.write_rendered(tmp_path, {"a.toml": "a0"})
    assert path.read_bytes() == crlf


def test_the_local_receipt_is_written_only_when_its_receipts_change(
    tmp_path: Path,
) -> None:
    engine._write_local(tmp_path, {"a.toml": "a0"})  # pyright: ignore[reportPrivateUsage]
    path = _aged(tmp_path / engine.LOCAL_RECEIPT)
    engine._write_local(tmp_path, {"a.toml": "a0"})  # pyright: ignore[reportPrivateUsage]
    assert path.stat().st_mtime_ns == _LONG_AGO
    engine._write_local(tmp_path, {"a.toml": "a1"})  # pyright: ignore[reportPrivateUsage]
    assert path.stat().st_mtime_ns != _LONG_AGO
    assert json.loads(path.read_text("utf-8")) == {"a.toml": "a1"}


# --- written-once fragments, when guards, answers, and #1309 cleanup -------------


def test_written_once_fragment_is_delivered_once_and_stays_deleted(
    tmp_path: Path,
) -> None:
    starter = Fragment("docs", "readme", "README.md", "# {{ name }}\n", once=True)
    outputs = _plan(tmp_path, starter)
    assert len(outputs) == 1 and outputs[0].once is True
    # First sync writes the file and records it in $once (not kept rendered).
    assert engine.apply(tmp_path, outputs) == ["  wrote README.md"]
    assert (tmp_path / "README.md").read_text() == "# acme\n"
    assert engine.read_once(tmp_path) == {"README.md"}
    assert engine.read_rendered(tmp_path) == {}
    # Editing or deleting it never counts as drift and re-sync never recreates it.
    (tmp_path / "README.md").write_text("# mine\n")
    assert engine.drift(tmp_path, outputs) == []
    assert engine.apply(tmp_path, outputs) == []
    assert (tmp_path / "README.md").read_text() == "# mine\n"
    (tmp_path / "README.md").unlink()
    assert engine.drift(tmp_path, outputs) == []
    assert engine.apply(tmp_path, outputs) == []
    assert not (tmp_path / "README.md").exists()
    assert engine.read_once(tmp_path) == {"README.md"}


def test_written_once_fragment_adopts_preexisting_file_without_overwriting(
    tmp_path: Path,
) -> None:
    (tmp_path / "README.md").write_text("# preexisting\n")
    starter = Fragment("docs", "readme", "README.md", "# {{ name }}\n", once=True)
    outputs = _plan(tmp_path, starter)
    assert engine.apply(tmp_path, outputs) == []
    assert (tmp_path / "README.md").read_text() == "# preexisting\n"
    assert engine.read_once(tmp_path) == {"README.md"}


def test_when_guard_controls_delivery_and_receipt_recording(tmp_path: Path) -> None:
    cli = Fragment(
        "docs", "cli", "cli.py", "def main(): pass\n", once=True, when="command"
    )
    app = Fragment(
        "docs",
        "main",
        "main.cpp",
        "int main() {}\n",
        once=True,
        when='package_type == "application"',
    )
    impl = Fragment(
        "docs",
        "impl",
        "lib.cpp",
        "void f() {}\n",
        once=True,
        when='package_type != "header-library"',
    )
    # Guard false: skipped and NOT recorded in $once.
    outputs = _plan(
        tmp_path,
        cli,
        app,
        impl,
        data={"command": "", "package_type": "header-library"},
    )
    assert outputs == ()
    assert engine.apply(tmp_path, outputs) == []
    assert engine.read_once(tmp_path) == set()
    # Guard becomes true later (e.g. after re-answering): delivered and recorded.
    outputs = _plan(
        tmp_path,
        cli,
        app,
        impl,
        data={"command": "tool", "package_type": "application"},
    )
    assert [o.path for o in outputs] == ["cli.py", "lib.cpp", "main.cpp"]
    assert engine.apply(tmp_path, outputs) == [
        "  wrote cli.py",
        "  wrote lib.cpp",
        "  wrote main.cpp",
    ]
    assert engine.read_once(tmp_path) == {"cli.py", "lib.cpp", "main.cpp"}
    # Invalid when expression refuses naming the fragment.
    bad = Fragment("docs", "bad", "bad.txt", "x\n", once=True, when="1 +")
    with pytest.raises(Failed, match=r"fragment docs:bad: invalid `when` guard"):
        _plan(tmp_path, bad)


def test_withdrawn_nested_rendered_file_prunes_empty_parent_directory(
    tmp_path: Path,
) -> None:
    nested = Fragment("docs", "theme", "overrides/nested/main.html", "hi\n")
    assert engine.apply(tmp_path, _plan(tmp_path, nested)) == [
        "  wrote overrides/nested/main.html"
    ]
    assert (tmp_path / "overrides" / "nested" / "main.html").is_file()
    assert engine.apply(tmp_path, ()) == [
        "  removed overrides/nested/main.html: no listed extension renders it"
    ]
    assert not (tmp_path / "overrides").exists()


def test_merge_receipt_books_merges_rendered_once_and_answers(tmp_path: Path) -> None:
    base = engine.Receipts(
        rendered={"a.toml": "a0"},
        once={"README.md"},
        answers={"flavour": "lua", "count": 1},
    )
    ours = engine.Receipts(
        rendered={"a.toml": "a1"},
        once={"README.md", "LICENSE"},
        answers={"flavour": "luajit", "count": 1},
    )
    theirs = engine.Receipts(
        rendered={"a.toml": "a0", "b.toml": "b1"},
        once={"README.md", "CHANGELOG.md"},
        answers={"flavour": "lua", "count": 2},
    )
    merged = engine.merge_receipt_books(base, ours, theirs, beside=tmp_path)
    assert merged.rendered == {"a.toml": "a1", "b.toml": "b1"}
    assert merged.once == {"README.md", "LICENSE", "CHANGELOG.md"}
    assert merged.answers == {"flavour": "luajit", "count": 2}
