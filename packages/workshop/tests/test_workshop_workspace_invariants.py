"""Checkout-wide workshop invariants for this repository.

Kept separate from the isolated ``tmp_path`` unit tests in
``test_workshop_fragments.py``, ``test_workshop_queries.py``, and
``test_workshop_prose.py`` so scanning this workspace's packages,
listed extensions, and rendered config does not drag those unit
suites into every package's narrowed run.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from livery.workshop import _prose
from livery.workshop._prose import AGENT, HUMAN
from livery.workshop._queries import EDITOR_EXTENSIONS, answer
from workshop_installed import skip_unless_installed

#: The root of this repository, whose own block the golden pins.
ROOT = Path(__file__).resolve().parents[3]


def _this_checkout_or_skip(root: Path) -> None:
    """Skip unless the workshop under test is this checkout's, with its dev group.

    The release train's isolated leg installs the workshop's wheel alone,
    beside no extension, so a test that answers this workspace's listed
    extensions has nothing to answer there.
    """
    import livery.workshop

    if not Path(livery.workshop.__file__).resolve().is_relative_to(root):
        pytest.skip("the test reads this checkout's listed extensions")


# From test_workshop_fragments.py


def test_this_workspace_composes_no_tool_table_from_the_base_s_records() -> None:
    from livery.workshop._identity import project_facts
    from livery.workshop._templates import render_injections

    skip_unless_installed("docs")

    root = Path(__file__).resolve().parents[3]
    injected = render_injections(root, project_facts(root))
    # Each tool's configuration is a file of its extension's own, and no
    # extension is mounted here: the base's records add no table to the
    # project file. The recommendations are the listed extensions'
    # answers, read from their declarations, mounted or not.
    assert injected["fragments"]["pyproject.toml"] == ""
    assert injected["extensions"] == list(answer(root, EDITOR_EXTENSIONS))


def test_the_extension_ids_come_from_the_listed_extensions_and_are_well_formed() -> (
    None
):
    import re

    root = Path(__file__).resolve().parents[3]
    _this_checkout_or_skip(root)
    ids = answer(root, EDITOR_EXTENSIONS)
    assert ids, "this workspace lists extensions that recommend one"
    assert all(re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+", name) for name in ids)
    rendered = (root / ".vscode" / "extensions.json").read_text()
    assert all(f'"{name}",' in rendered for name in ids)
    assert json.dumps(list(ids))  # what the rendered list carries


# From test_workshop_queries.py


def test_this_workspace_renders_its_dev_group_from_the_query() -> None:
    from livery.workshop._identity import project_facts
    from livery.workshop._templates import render_injections

    root = Path(__file__).resolve().parents[3]
    _this_checkout_or_skip(root)
    injected = render_injections(root, project_facts(root))
    group = injected["queries"]["python.dev-group"]
    assert group, "this workspace lists extensions that ride the dev group"
    text = (root / "pyproject.toml").read_text()
    for requirement in group:
        assert f'    "{requirement}",\n' in text
    # The template spells no tool's line: the extensions' answers do.
    template = (
        root / "packages/workshop/src/livery/workshop/content/root/pyproject.toml.jinja"
    ).read_text()
    assert '"pytest-xdist>=3.6",' not in template
    assert "addopts" not in template


# From test_workshop_prose.py


def test_this_repository_s_block_for_one_extension_matches_its_golden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    import livery.footman as footman
    from livery.workshop._capabilities import blocks, render_block, verbs_by_provider
    from livery.workshop._extensions import installed_declaration, workspace_names
    from workshop_goldens import FIXTURES, match

    missing = [
        name for name in workspace_names(ROOT) if not installed_declaration(name)
    ]
    if missing:
        pytest.skip(f"not installed here: {', '.join(missing)}")
    if shutil.which("fm") is None:
        pytest.skip("no fm on PATH to list this repository's verbs")
    monkeypatch.setattr(footman, "prog", lambda: "fm")
    # The listing of this repository's own runner, never this process's.
    monkeypatch.setattr(_prose, "_own_root", lambda: None)
    _prose.forget_trees()
    tree = _prose.composed_tree(ROOT)
    assert tree is not None
    found, _rest = blocks(ROOT, verbs_by_provider(tree))
    (python,) = [block for block in found if block.extension == "python"]
    rendered = {
        f"python.{audience}.md": "\n".join(render_block(python, audience))
        for audience in (AGENT, HUMAN)
    }
    match(
        rendered, FIXTURES / "capability-block", tmp_path / "render", suffix=".golden"
    )
