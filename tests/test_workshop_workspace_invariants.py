"""Checkout-wide workshop invariants for this repository."""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from livery.workshop import _prose, discover_packages
from livery.workshop._dependencies import CORE_ECOSYSTEM_DISTS
from livery.workshop._extensions import (
    installed_declaration,
    workspace_names,
)
from livery.workshop._graph import build_repository_graph
from livery.workshop._prose import AGENT, HUMAN
from livery.workshop._queries import EDITOR_EXTENSIONS, answer
from livery.workshop._security import security_findings

ROOT = Path(__file__).resolve().parents[1]
TAG_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")


def _this_checkout_or_skip(root: Path) -> None:
    import livery.workshop

    if not Path(livery.workshop.__file__).resolve().is_relative_to(root):
        pytest.skip("the test reads this checkout's listed extensions")


@pytest.fixture(scope="module")
def injected() -> dict[str, Any]:
    """What the root templates are rendered with here, composed once."""
    from livery.workshop._identity import project_facts
    from livery.workshop._templates import render_injections

    _this_checkout_or_skip(ROOT)
    return render_injections(ROOT, project_facts(ROOT))


def test_this_workspace_composes_no_tool_table_from_the_base_s_records(
    injected: dict[str, Any],
) -> None:
    assert injected["fragments"]["pyproject.toml"] == ""
    assert injected["extensions"] == list(answer(ROOT, EDITOR_EXTENSIONS))


def test_the_extension_ids_come_from_the_listed_extensions_and_are_well_formed(
    injected: dict[str, Any],
) -> None:
    ids = answer(ROOT, EDITOR_EXTENSIONS)
    assert ids, "this workspace lists extensions that recommend one"
    assert all(re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+", name) for name in ids)
    assert injected["extensions"] == list(ids)
    assert json.dumps(list(ids))


def test_this_workspace_renders_its_dev_group_from_the_query(
    injected: dict[str, Any],
) -> None:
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
    for pyproject in sorted(
        [
            *(ROOT / "packages").glob("*/pyproject.toml"),
            *(ROOT / "packages/python").glob("*/pyproject.toml"),
        ]
    ):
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


def test_every_contract_of_this_repository_loads() -> None:
    from livery.workshop import _contract

    for path in _contract.contract_paths(ROOT):
        _contract.load_contract(path)


def test_this_workspace_lists_its_extensions_and_never_the_base() -> None:
    from livery.workshop import workspace_root
    from livery.workshop._extensions import extension_names

    assert workspace_root(ROOT / "packages") == ROOT
    assert extension_names(ROOT) == (
        "agents",
        "astro",
        "basedpyright",
        "benchmarks",
        "changelog",
        "cloudflare",
        "coverage",
        "cpp",
        "docs",
        "mkdocstrings",
        "mypy",
        "observatory",
        "pages",
        "pyrefly",
        "pytest",
        "python",
        "queue",
        "ruff",
        "rust",
        "clippy",
        "criterion",
        "kani",
        "maturin",
        "nextest",
        "rustfmt",
        "toolroom-registry",
        "ty",
        "workflow",
        "issues",
    )


def test_this_repository_takes_docker_from_the_forge_plugin() -> None:
    from livery.workshop._tools import plugin_tools, requirements

    assert plugin_tools(ROOT)["livery.forge"] == ("docker?",)
    docker = [r for r in requirements(ROOT) if r.name == "docker"]
    assert [(r.site, r.optional) for r in docker] == [("plugin livery.forge", True)]


@pytest.fixture(scope="module")
def one_scan() -> Generator[None]:
    """One scan of this workspace, rendering its workflows once for the tests."""
    from livery.workshop import _provenance

    with _provenance._workspace_scan_cache(ROOT):
        yield


def test_explain_prints_category_channel_sets_and_steps_for_a_path(
    one_scan: None,
) -> None:
    from livery.workshop import _provenance

    with _provenance._workspace_scan_cache(ROOT):
        lines = _provenance.describe(ROOT, Path("tasks.py"))
        joined = "\n".join(lines)
        assert "category: configuration" in joined
        assert "channel: composed" in joined
        assert "sets: tasks" in joined
        assert "drift.check" in joined
        assert "layering.base-imports-no-extension" in joined

        lock_lines = "\n".join(_provenance.describe(ROOT, Path("toolroom.lock")))
        assert "channel: toolchain" in lock_lines

        contract_lines = "\n".join(_provenance.describe(ROOT, Path("workshop.toml")))
        assert "channel: contract" in contract_lines
        assert "sets: graph" in contract_lines
        assert "layering.graph" in contract_lines


def test_set_based_inputs_select_expected_files_on_this_workspace(
    one_scan: None,
) -> None:
    from livery.workshop import _influence, _provenance, _steps
    from livery.workshop._influence import Changes, InputEntry, Inputs, select
    from livery.workshop._triggers import triggers

    for name, record in _steps.steps_by_name().items():
        if record.inputs is not None:
            assert all(isinstance(e, InputEntry) for e in record.inputs.reads), name
            assert all(isinstance(e, InputEntry) for e in record.inputs.widens), name
    for point in triggers(ROOT):
        for job in point.jobs:
            if job.inputs is not None:
                assert all(isinstance(e, InputEntry) for e in job.inputs.reads), (
                    f"{point.name}/{job.name}"
                )
    with _provenance._workspace_scan_cache(ROOT):
        if "lint.doclinks" in _steps.steps_by_name():
            doclinks = _steps.step_for("lint.doclinks")
            assert doclinks.inputs is not None
            assert not select(
                doclinks.inputs, Changes(ROOT, ("packages/extensions/docs/README.md",))
            ).runs
        base_rule = _steps.step_for("layering.base-imports-no-extension")
        assert base_rule.inputs is not None
        assert select(base_rule.inputs, Changes(ROOT, ("tasks.py",))).files == (
            "tasks.py",
        )
        assert not select(
            base_rule.inputs, Changes(ROOT, ("packages/footman/docs/examples/ci.py",))
        ).runs
        prov = _steps.step_for("provenance.check")
        assert prov.inputs is not None
        sample = "packages/workshop/src/livery/workshop/content/root/.taplo.toml"
        assert _provenance.classify(ROOT, Path(sample)).channel == "extension-content"
        assert select(prov.inputs, Changes(ROOT, (sample,))).files == (sample,)
    assert isinstance(Inputs(reads=(InputEntry(set="graph"),)), Inputs)
    assert "graph" in _influence.NAMED_SETS


def test_repo_ci_yml_satisfies_phase_p5_contracts_and_subset_hash_invariance() -> None:
    """Generated repository ci.yml meets every Phase P5 caching contract."""
    from dataclasses import replace

    import yaml

    from livery.toolroom import CACHE_DIRS, Lock
    from livery.workshop import _triggers
    from livery.workshop._ci_generate import _subset_lock_hash, generate
    from livery.workshop._extensions import declaration, register_jobs

    state = _triggers.snapshot()
    try:
        for ext_name in ("docs", "workflow", "coverage", "maturin"):
            decl = declaration(ext_name)
            if decl is not None and decl.additions.jobs:
                register_jobs(ext_name, decl.additions.jobs)
        rendered = generate(ROOT)
    finally:
        _triggers.restore(state)
    ci_text = rendered[".github/workflows/ci.yml"]
    doc = yaml.safe_load(ci_text)

    assert doc["concurrency"] == {
        "group": "ci-${{ (github.event.pull_request.number || github.ref) }}",
        "cancel-in-progress": True,
    }
    assert "${{ runner.temp }}/footman/toolroom/tools" not in ci_text
    extension_caches: list[tuple[str, object, object]] = []
    for job_name, job in doc["jobs"].items():
        for step in job["steps"]:
            uses = str(step.get("uses", ""))
            assert not uses.startswith("actions/cache/save@"), (
                f"PR/queue job {job_name} must not save caches"
            )
            if uses.startswith("actions/cache@"):
                extension_caches.append(
                    (job_name, step.get("name"), step.get("with", {}).get("key"))
                )
    assert extension_caches == [
        (
            "legs",
            "Cache cargo",
            "cargo-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('Cargo.lock') }}",
        )
    ]

    warm_doc = yaml.safe_load(rendered[".github/workflows/warm-cache.yml"])
    warm = warm_doc["jobs"]["warm-cache"]
    assert [entry["os"] for entry in warm["strategy"]["matrix"]["include"]] == [
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
    ]
    assert any(s.get("run") == "fm ci.cache.prepare" for s in warm["steps"])

    leg_steps = doc["jobs"]["legs"]["steps"]
    zensical_restore = next(
        s
        for s in leg_steps
        if str(s.get("uses", "")).startswith("actions/cache/restore@")
        and s.get("with", {}).get("path") == ".workshop/.cache/zensical"
    )
    # Only the leg that builds the docs restores their cache.
    assert zensical_restore["if"] == "matrix.builds_docs == '1'"
    assert zensical_restore["with"]["key"] == (
        "docs-${{ runner.os }}-${{ runner.arch }}"
        "-${{ hashFiles('uv.lock') }}-${{ github.sha }}"
    )
    assert zensical_restore["with"]["restore-keys"] == (
        "docs-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('uv.lock') }}-"
    )

    for cp in ("plan", "gate"):
        cp_steps = doc["jobs"][cp]["steps"]
        assert not any(
            "footman/toolroom" in str(s.get("with", {}).get("path", ""))
            for s in cp_steps
        )
        enter = next(s for s in cp_steps if s.get("name") == "Enter the workspace")
        assert str(enter["env"]["WORKSHOP_SKIP_TOOLS"]) == "1"
    govern_doc = yaml.safe_load(rendered[".github/workflows/govern.yml"])
    assert not any(
        "actions/cache" in str(s.get("uses", ""))
        for s in govern_doc["jobs"]["govern"]["steps"]
    )

    expected_store_paths = [
        f"${{{{ runner.temp }}}}/footman/toolroom/{name}" for name in CACHE_DIRS
    ]
    for wf_name in (
        ".github/workflows/deploy-extensions-site.yml",
        ".github/workflows/deploy-tools-site.yml",
        ".github/workflows/deploy-website.yml",
    ):
        wf_doc = yaml.safe_load(rendered[wf_name])
        steps = wf_doc["jobs"]["build"]["steps"]
        enter = next(s for s in steps if s.get("name") == "Enter the workspace")
        assert enter["env"]["WORKSHOP_SYNC_TOOLS"] == "node"
        assert str(enter["env"]["WORKSHOP_SKIP_NATIVE_SYNC"]) == "1"
        tool_step = next(
            s
            for s in steps
            if str(s.get("uses", "")).startswith("actions/cache/restore@")
            and "footman/toolroom" in str(s.get("with", {}).get("path", ""))
        )
        assert tool_step["with"]["path"].strip().splitlines() == expected_store_paths
        assert tool_step["with"]["key"].startswith(
            "toolroom-v1-sub-node-${{ runner.os }}-${{ runner.arch }}-"
        )

    lock = Lock.load(ROOT / "toolroom.lock")
    base_node_hash = _subset_lock_hash(lock, ("node",))
    mutated_tools = dict(lock.tools)
    mutated_tools["ruff"] = replace(mutated_tools["ruff"], version="99.99.99")
    mutated_lock = Lock(hosts=lock.hosts, tools=mutated_tools)
    assert _subset_lock_hash(mutated_lock, ("node",)) == base_node_hash
    mutated_tools["node"] = replace(mutated_tools["node"], version="99.99.99")
    changed_lock = Lock(hosts=lock.hosts, tools=mutated_tools)
    assert _subset_lock_hash(changed_lock, ("node",)) != base_node_hash
