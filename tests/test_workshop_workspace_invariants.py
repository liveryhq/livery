"""Checkout-wide workshop invariants for this repository."""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from pathlib import Path

import pytest

from livery.workshop import (
    _prose,
    build_repository_graph,
    discover_packages,
)
from livery.workshop._dependencies import CORE_ECOSYSTEM_DISTS
from livery.workshop._extensions import (
    installed_declaration,
    workspace_names,
)
from livery.workshop._prose import AGENT, HUMAN
from livery.workshop._queries import EDITOR_EXTENSIONS, answer
from livery.workshop._security import security_findings

ROOT = Path(__file__).resolve().parents[1]
TAG_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")


def _this_checkout_or_skip(root: Path) -> None:
    import livery.workshop

    if not Path(livery.workshop.__file__).resolve().is_relative_to(root):
        pytest.skip("the test reads this checkout's listed extensions")


def test_this_workspace_composes_no_tool_table_from_the_base_s_records() -> None:
    from livery.workshop._identity import project_facts
    from livery.workshop._templates import render_injections

    _this_checkout_or_skip(ROOT)
    injected = render_injections(ROOT, project_facts(ROOT))
    assert injected["fragments"]["pyproject.toml"] == ""
    assert injected["extensions"] == list(answer(ROOT, EDITOR_EXTENSIONS))


def test_the_extension_ids_come_from_the_listed_extensions_and_are_well_formed() -> (
    None
):
    from livery.workshop._identity import project_facts
    from livery.workshop._templates import render_injections

    _this_checkout_or_skip(ROOT)
    ids = answer(ROOT, EDITOR_EXTENSIONS)
    assert ids, "this workspace lists extensions that recommend one"
    assert all(re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+", name) for name in ids)
    injected = render_injections(ROOT, project_facts(ROOT))
    assert injected["extensions"] == list(ids)
    assert json.dumps(list(ids))


def test_this_workspace_renders_its_dev_group_from_the_query() -> None:
    from livery.workshop._identity import project_facts
    from livery.workshop._templates import render_injections

    _this_checkout_or_skip(ROOT)
    injected = render_injections(ROOT, project_facts(ROOT))
    group = injected["queries"]["python.dev-group"]
    assert group, "this workspace lists extensions that ride the dev group"
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for requirement in group:
        assert f'    "{requirement}",\n' in text
    template = (
        ROOT / "packages/workshop/src/livery/workshop/content/root/pyproject.toml.jinja"
    ).read_text(encoding="utf-8")
    assert '"pytest-xdist>=3.6",' not in template
    assert "addopts" not in template


def test_this_repository_s_block_for_one_extension_matches_its_golden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import livery.footman as footman
    from goldens import FIXTURES, match
    from livery.workshop._capabilities import blocks, render_block, verbs_by_provider

    missing = [
        name for name in workspace_names(ROOT) if not installed_declaration(name)
    ]
    if missing:
        pytest.skip(f"not installed here: {', '.join(missing)}")
    if shutil.which("fm") is None:
        pytest.skip("no fm on PATH to list this repository's verbs")
    monkeypatch.setattr(footman, "prog", lambda: "fm")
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


def test_core_ecosystem_dists_covers_all_publishable_core_packages() -> None:
    if not (ROOT / "packages" / "ci" / "pyproject.toml").is_file():
        return
    missing: list[str] = []
    for pyproject in sorted((ROOT / "packages").glob("*/pyproject.toml")):
        contract = pyproject.parent / "workshop.toml"
        if contract.is_file():
            raw_contract = tomllib.loads(contract.read_text("utf-8"))
            release = raw_contract.get("release")
            if isinstance(release, dict) and release.get("publish") is False:
                continue
        raw_project = tomllib.loads(pyproject.read_text("utf-8"))
        dist_name = str(raw_project.get("project", {}).get("name") or "").strip()
        if dist_name and dist_name not in CORE_ECOSYSTEM_DISTS:
            missing.append(dist_name)
    assert missing == [], f"missing from CORE_ECOSYSTEM_DISTS: {missing}"


def test_all_official_extensions_have_valid_core_tags() -> None:
    core_tags: frozenset[str] = frozenset(
        {
            "python",
            "cpp",
            "rust",
            "web",
            "markdown",
            "linter",
            "formatter",
            "typechecker",
            "testing",
            "coverage",
            "build",
            "packaging",
            "bindings",
            "docs",
            "deploy",
            "workflow",
            "git",
            "ai",
            "dx",
        }
    )
    files = sorted((ROOT / "packages/extensions").glob("*/src/**/extension.toml"))
    assert len(files) >= 30
    for path in files:
        data = tomllib.loads(path.read_text("utf-8"))
        tags = data.get("extension", {}).get("tags", [])
        assert tags, f"{path} must declare non-empty [extension] tags"
        assert len(tags) == len(set(tags)), f"{path} has duplicate tags"
        for tag in tags:
            assert TAG_PATTERN.match(tag), f"{path} has invalid tag {tag!r}"
            assert tag in core_tags, (
                f"official extension {path} uses non-core tag {tag!r}"
            )


def test_live_monorepo_models_test_edges_without_cycles() -> None:
    live_tuple = discover_packages(ROOT)
    live_pkgs = {p.path: p for p in live_tuple}
    footman_edges = {(e.path, e.kind) for e in live_pkgs["packages/footman"].depends}
    git_edges = {(e.path, e.kind) for e in live_pkgs["packages/git"].depends}
    assert ("packages/toolroom", "test") in footman_edges
    assert ("packages/footman", "test") in git_edges
    assert build_repository_graph(ROOT, live_tuple).cycles() == ()


def test_this_repository_passes_offline_security_check() -> None:
    _this_checkout_or_skip(ROOT)
    findings = security_findings(ROOT, offline=True)
    assert [f for f in findings if f.found] == []
    assert any("solo/unprotected mode" in f.what for f in findings)
