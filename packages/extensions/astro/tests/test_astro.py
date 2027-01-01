"""Astro workshop extension: refusals, idempotency, links, steps, and conformance."""

from __future__ import annotations

import os
import shutil
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from livery.extensions.astro import _answers, _links, _node, _steps
from livery.footman import Failed
from livery.workshop import Package, PhaseContext
from livery.workshop._sdk_host import (
    WorkshopSdkHost,
    bind_workshop_host,
    invoke_step_body,
)
from livery.workshop._steps import StepRecord, restore, snapshot, steps_by_name
from livery.workshop.testing import CLAUSES, Clause, Subject
from livery.workshop_sdk import (
    ExecRequest,
    ExecResult,
    PackageInfo,
    StepInput,
    bind_host,
)
from livery.workshop_sdk.testing import MemoryHost

CONTRACT = """\
[workspace]
name = "acme"
description = "The acme monorepo (virtual root)."
namespace = "acme"
authors = [{ name = "Acme", email = "dev@acme.test" }]
copyright-year = "2026"
extensions = []
"""


def _make_package(root: Path, rel: str = "packages/website") -> Package:
    pkg_dir = root / rel
    pkg_dir.mkdir(parents=True, exist_ok=True)
    return Package(
        directory=pkg_dir,
        path=rel,
        name="acme-website",
        depends=(),
        extensions=("astro",),
    )


def _install_fake_astro(pkg: Package) -> Path:
    script = pkg.directory / _node.ASTRO_ENTRY
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// fake astro\n", encoding="utf-8")
    return script


def _install_fake_node(tmp_path: Path, *, with_npm: bool = True) -> Path:
    node = tmp_path / "node-home" / "bin" / "node"
    node.parent.mkdir(parents=True, exist_ok=True)
    node.write_text("", encoding="utf-8")
    if with_npm:
        npm = (
            tmp_path
            / "node-home"
            / "lib"
            / "node_modules"
            / "npm"
            / "bin"
            / "npm-cli.js"
        )
        npm.parent.mkdir(parents=True, exist_ok=True)
        npm.write_text("", encoding="utf-8")
    return node.resolve()


@pytest.fixture
def registered() -> Iterator[tuple[StepRecord, ...]]:
    """Astro's steps registered, restored after the test."""
    from livery.workshop._extensions import declaration, register_declared

    state = snapshot()
    found = declaration("astro")
    assert found is not None
    register_declared("astro", found.additions)
    try:
        yield tuple(
            record for record in steps_by_name().values() if record.extension == "astro"
        )
    finally:
        restore(state)


# ---------------------------------------------------------------------------
# Distribution, composition, and conformance kit
# ---------------------------------------------------------------------------


def test_its_own_distribution_ships_astro() -> None:
    from importlib.metadata import distribution

    from livery.workshop._extensions import declaration, shipping_distribution

    found = {
        entry.name: entry.value
        for entry in distribution("livery-extensions-astro").entry_points
        if entry.group == "workshop.extensions"
    }
    assert found == {"astro": "livery.extensions.astro"}
    shipped = shipping_distribution("livery.extensions.astro")
    assert shipped is not None and shipped.name == "livery-extensions-astro"
    declared = declaration("astro")
    assert declared is not None
    assert declared.requires == ()


def test_a_member_listing_astro_composes_distribution_into_dev_group(
    tmp_path: Path,
) -> None:
    from livery.workshop._shipped_files import outputs

    root = tmp_path / "acme"
    member = root / "packages" / "web"
    member.mkdir(parents=True)
    (root / "workshop.toml").write_text(CONTRACT)

    def dev_group() -> list[str]:
        (composed,) = [o for o in outputs(root) if o.path == "pyproject.toml"]
        groups = tomllib.loads(composed.body.decode())["dependency-groups"]
        return list(groups["dev"])

    (member / "workshop.toml").write_text('name = "acme-web"\n')
    assert "livery-extensions-astro" not in dev_group()
    (root / "workshop.toml").write_text(
        CONTRACT.replace("extensions = []", 'extensions = ["astro"]')
    )
    assert "livery-extensions-astro" in dev_group()


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_astro_conforms(clause: Clause, registered: tuple[StepRecord, ...]) -> None:
    assert {record.name for record in registered} == {
        "sync.astro",
        "typecheck.astro",
        "build.astro",
        "lint.astro-links",
    }
    subject = Subject(
        "livery.extensions.astro",
        sets=(("astro",),),
        steps=registered,
    )
    assert clause.judge(subject) == []


# ---------------------------------------------------------------------------
# Refusal paths (tested before happy paths)
# ---------------------------------------------------------------------------


def test_resolve_node_refuses_when_node_is_missing(
    tmp_path: Path,
) -> None:
    with pytest.raises(Failed, match="node"):
        _node.resolve_node()
    with (
        bind_workshop_host(tmp_path, extension="astro"),
        pytest.raises(Failed, match="node"),
    ):
        _node.resolve_node(tmp_path)


def test_sync_refuses_missing_package_lock(tmp_path: Path) -> None:
    pkg = _make_package(tmp_path)
    with pytest.raises(Failed, match=r"package-lock\.json is missing"):
        _node.sync_package(pkg, tmp_path)


def test_sync_refuses_node_without_bundled_npm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _make_package(tmp_path)
    (pkg.directory / "package-lock.json").write_text("{}", encoding="utf-8")
    node = _install_fake_node(tmp_path, with_npm=False)
    monkeypatch.setattr(_node, "resolve_node", lambda _root=None: node)
    with pytest.raises(Failed, match="no npm beside it"):
        _node.sync_package(pkg, tmp_path)


def test_astro_script_refuses_when_node_modules_absent(tmp_path: Path) -> None:
    pkg = _make_package(tmp_path)
    with pytest.raises(Failed, match="sync"):
        _node.astro_script(pkg)


def test_build_refuses_when_dist_directory_not_produced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _make_package(tmp_path)
    _install_fake_astro(pkg)
    node = _install_fake_node(tmp_path)
    monkeypatch.setattr(_node, "resolve_node", lambda _root=None: node)
    host = MemoryHost(exec_handler=lambda _req: ExecResult(0))
    with bind_host(host), pytest.raises(Failed, match="produced no dist/"):
        _node.build_package(pkg, ())
    err_host = MemoryHost(exec_handler=lambda _req: ExecResult(2, stderr=b"boom"))
    with bind_host(err_host), pytest.raises(Failed, match="exited 2"):
        _node.typecheck_package(pkg, ())


def test_run_refuses_unknown_executable(tmp_path: Path) -> None:
    pkg = _make_package(tmp_path)
    with pytest.raises(Failed, match="unknown Astro executable 'bogus'"):
        _node.run_executable(pkg, "bogus", ())


def test_check_html_links_refuses_missing_dir(tmp_path: Path) -> None:
    with pytest.raises(Failed, match="does not exist"):
        _links.check_html_links(tmp_path / "missing")


def test_check_html_links_refuses_dir_with_no_html(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "robots.txt").write_text("User-agent: *\n", encoding="utf-8")
    with pytest.raises(Failed, match="contains no HTML files"):
        _links.check_html_links(dist)


def test_check_html_links_reports_broken_targets_and_anchors(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "empty-dir").mkdir(parents=True)
    (dist / "other.html").write_text('<h1 id="present">Other</h1>', encoding="utf-8")
    (dist / "index.html").write_text(
        '<a href="#missing-local">bad local</a>'
        '<a href="/empty-dir">dir without index</a>'
        '<a href="/no-such-page">missing page</a>'
        '<a href="../../outside.txt">escape</a>'
        '<a href="/other.html#absent">bad cross</a>'
        '<img src="/assets/missing.svg" />',
        encoding="utf-8",
    )
    problems = _links.check_html_links(dist)
    assert problems == [
        "index.html: #missing-local: anchor does not exist",
        "index.html: ../../outside.txt: target does not exist",
        "index.html: /assets/missing.svg: target does not exist",
        "index.html: /empty-dir: target does not exist",
        "index.html: /no-such-page: target does not exist",
        "index.html: /other.html#absent: anchor #absent does not exist in other.html",
    ]


def test_lint_links_step_fails_on_broken_links(tmp_path: Path) -> None:
    pkg = _make_package(tmp_path)
    dist = pkg.directory / "dist"
    dist.mkdir()
    (dist / "index.html").write_text('<a href="/gone">gone</a>', encoding="utf-8")
    with (
        bind_workshop_host(tmp_path, extension="astro"),
        pytest.raises(Failed, match="broken links in built Astro site"),
    ):
        _steps.lint_links(StepInput(target=pkg.path))


# ---------------------------------------------------------------------------
# Happy paths, idempotency, and step adapters
# ---------------------------------------------------------------------------


def test_sync_is_idempotent_and_reruns_on_lock_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = _make_package(tmp_path)
    lock = pkg.directory / "package-lock.json"
    lock.write_text('{"lockfileVersion": 3}', encoding="utf-8")
    node = _install_fake_node(tmp_path)
    monkeypatch.setattr(_node, "resolve_node", lambda _root=None: node)

    calls: list[list[str]] = []

    def fake_exec(req: ExecRequest) -> ExecResult:
        calls.append(list(req.argv))
        _install_fake_astro(pkg)
        return ExecResult(0)

    with bind_host(MemoryHost(exec_handler=fake_exec)):
        # First sync runs npm ci and records the lock digest.
        assert _node.sync_package(pkg, tmp_path) is True
        assert len(calls) == 1
        assert calls[0][0] == str(node)
        assert calls[0][2:] == ["ci", "--no-audit", "--no-fund"]

        # Second sync with unchanged lockfile is a no-op.
        assert _node.sync_package(pkg, tmp_path) is False
        assert len(calls) == 1

        # Changing the lockfile triggers npm ci again.
        lock.write_text('{"lockfileVersion": 3, "v": 2}', encoding="utf-8")
        assert _node.sync_package(pkg, tmp_path) is True
        assert len(calls) == 2


def test_resolve_node_and_node_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _install_fake_node(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda _name: str(node))

    # A root with no node receipt refuses (no ambient PATH fallback).
    with (
        bind_workshop_host(tmp_path, extension="astro"),
        pytest.raises(Failed, match="node"),
    ):
        _node.resolve_node(tmp_path)
    with pytest.raises(Failed, match="node"):
        _node.resolve_node()

    # A corrupt state.cbor refuses (no ambient PATH fallback).
    from livery.toolroom import Env, ToolReceipt

    env = Env.for_project(tmp_path)
    env.state_path.parent.mkdir(parents=True, exist_ok=True)
    env.state_path.write_bytes(b"\xff\xff\xff")
    with (
        bind_workshop_host(tmp_path, extension="astro"),
        pytest.raises(Failed, match="node"),
    ):
        _node.resolve_node(tmp_path)

    # A receipt whose paths contain no node binary also refuses.
    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()
    env.write_receipts(
        {
            "node": ToolReceipt(
                tool="node",
                version="22.0.0",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(empty_dir),),
            )
        },
        host="linux-x64",
    )
    with (
        bind_workshop_host(tmp_path, extension="astro"),
        pytest.raises(Failed, match="node"),
    ):
        _node.resolve_node(tmp_path)

    # A deployed receipt naming a directory with node takes precedence over PATH.
    deployed_dir = tmp_path / "deployed-node" / "bin"
    deployed_dir.mkdir(parents=True)
    deployed_node = deployed_dir / "node"
    deployed_node.write_text("", encoding="utf-8")
    env.write_receipts(
        {
            "node": ToolReceipt(
                tool="node",
                version="22.0.0",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(deployed_dir),),
            )
        },
        host="linux-x64",
    )
    with bind_workshop_host(tmp_path, extension="astro"):
        assert _node.resolve_node(tmp_path) == deployed_node.resolve()
        assert _node.resolve_node() == deployed_node.resolve()

    monkeypatch.setenv("PATH", "")
    assert _node._node_env(node)["PATH"] == str(node.parent)
    monkeypatch.setenv("PATH", "/usr/bin")
    assert _node._node_env(node)["PATH"] == f"{node.parent}{os.pathsep}/usr/bin"


def test_check_html_links_accepts_valid_targets_and_skips_external(
    tmp_path: Path,
) -> None:
    dist = tmp_path / "dist"
    (dist / "about").mkdir(parents=True)
    (dist / "assets").mkdir()
    (dist / "assets" / "style.css").write_text("body{}", encoding="utf-8")
    (dist / "guide.html").write_text('<h2 id="install">Install</h2>', encoding="utf-8")
    (dist / "about" / "index.html").write_text(
        '<a href="../guide#install">Guide</a>', encoding="utf-8"
    )
    (dist / "index.html").write_text(
        '<link rel="stylesheet" href="/assets/style.css?v=1" />'
        '<h1 id="top">Home</h1>'
        '<a href="#top">Top</a>'
        '<a href="/about">About</a>'
        '<a href="guide.html#install">Guide</a>'
        '<a href="https://docs.livery.sh/">Docs</a>'
        '<a href="mailto:mail@willem.net">Mail</a>'
        '<a href="">Empty</a>'
        '<div data-x="1"></div>',
        encoding="utf-8",
    )
    assert _links.check_html_links(dist) == []


def test_steps_and_answers_wire_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: tuple[StepRecord, ...],
) -> None:
    from livery.workshop._phases import _Shared

    pkg = _make_package(tmp_path)
    (pkg.directory / "package-lock.json").write_text("{}", encoding="utf-8")
    node = _install_fake_node(tmp_path)
    monkeypatch.setattr(_node, "resolve_node", lambda _root=None: node)

    assert _answers.executables(pkg) == ("dev", "preview")

    seen: list[list[str]] = []

    def fake_exec(_self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        argv = list(req.argv)
        seen.append(argv)
        if "ci" in argv:
            _install_fake_astro(pkg)
        elif "build" in argv:
            dist = pkg.directory / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text('<h1 id="ok">Ok</h1>', encoding="utf-8")
            (pkg.directory / ".astro").mkdir(exist_ok=True)
        return ExecResult(0)

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", fake_exec)
    by_name = {record.name: record for record in registered}

    # sync step
    invoke_step_body(
        PhaseContext(root=tmp_path, package=pkg), by_name["sync.astro"], _steps.sync
    )

    # typecheck step
    invoke_step_body(
        PhaseContext(
            root=tmp_path, package=pkg, arguments=("--minimumSeverity", "error")
        ),
        by_name["typecheck.astro"],
        _steps.typecheck,
    )
    assert seen[-1][-3:] == ["check", "--minimumSeverity", "error"]

    # build step provides astro-site
    shared = _Shared()
    build_ctx = PhaseContext(
        root=tmp_path,
        package=pkg,
        step="build.astro",
        phase="build",
        _steps=by_name,
        _shared=shared,
    )
    invoke_step_body(build_ctx, by_name["build.astro"], _steps.build)
    assert build_ctx.result("astro-site") == pkg.directory / "dist"

    # lint_links step passes on built HTML
    invoke_step_body(
        PhaseContext(root=tmp_path, package=pkg),
        by_name["lint.astro-links"],
        _steps.lint_links,
    )

    from typing import cast

    # run step exits with child's code
    run_shared = _Shared()
    run_step = StepRecord(
        step="astro",
        phase="run",
        run=cast("Any", _steps.run),
        scope="package",
        extension="astro",
        reads=("executable",),
    )
    run_ctx = PhaseContext(
        root=tmp_path,
        package=pkg,
        arguments=("--port", "4321"),
        step="run.astro",
        phase="run",
        _steps={"run.astro": run_step},
        _given={"run": {"executable": "preview"}},
        _shared=run_shared,
    )
    invoke_step_body(run_ctx, run_step, _steps.run)
    assert run_shared.exit_code == 0
    assert seen[-1][-3:] == ["preview", "--port", "4321"]

    # clean step removes dist/ and .astro/, and tolerates running twice
    clean_step = StepRecord(
        step="astro",
        phase="clean",
        run=cast("Any", _steps.clean),
        scope="package",
        extension="astro",
    )
    invoke_step_body(PhaseContext(root=tmp_path, package=pkg), clean_step, _steps.clean)
    assert not (pkg.directory / "dist").exists()
    assert not (pkg.directory / ".astro").exists()
    invoke_step_body(PhaseContext(root=tmp_path, package=pkg), clean_step, _steps.clean)


def test_npm_cooldown_args_cascades_from_dependencies_exclude_newer(
    tmp_path: Path,
) -> None:
    """``npm_cooldown_args`` resolves ``[dependencies] exclude-newer``."""
    from datetime import UTC, datetime

    from livery.workshop._contract import forget_contracts

    forget_contracts()
    with bind_workshop_host(tmp_path, extension="astro"):
        assert _node.npm_cooldown_args(tmp_path) == ()

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["astro"]\n'
        '[dependencies]\nexclude-newer = "30d"\n',
        encoding="utf-8",
    )
    forget_contracts()
    anchor = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    with bind_workshop_host(tmp_path, extension="astro"):
        assert _node.npm_cooldown_args(tmp_path, now=anchor) == (
            "--before",
            "2026-11-14T12:00:00Z",
        )


def test_astro_site_preset_does_not_emit_docs_table() -> None:
    """``astro-site`` works in workspaces that do not list the ``docs`` extension."""
    from importlib.resources import files

    raw = (files("livery.extensions.astro") / "extension.toml").read_text("utf-8")
    parsed = tomllib.loads(raw)
    preset = parsed["presets"]["astro-site"]
    assert "[docs]" not in preset.get("workshop", "")
    assert "docs" not in preset.get("extensions", [])


def test_astro_steps_declare_source_inputs_for_targeted_runs(
    tmp_path: Path, registered: tuple[StepRecord, ...]
) -> None:
    """``fm build <pkg>`` / ``typecheck`` / ``lint`` run on a named Astro package."""
    from livery.workshop import PhaseContext
    from livery.workshop._steps import reads_files

    pkg = _make_package(tmp_path)
    (pkg.directory / "src" / "pages").mkdir(parents=True)
    (pkg.directory / "src" / "pages" / "index.astro").write_text("<h1>Hi</h1>", "utf-8")
    ctx = PhaseContext(
        root=tmp_path,
        packages=(pkg,),
        files=(f"{pkg.path}/src/pages/index.astro",),
        catalogue={pkg.path: (("src/pages/index.astro", "source"),)},
    )
    by_name = {record.name: record for record in registered}
    for step_name in ("typecheck.astro", "build.astro", "lint.astro-links"):
        assert reads_files(by_name[step_name], ctx) is True


def test_astro_steps_declare_platform_independence_and_node_tool(
    registered: tuple[StepRecord, ...],
) -> None:
    """Astro check/build vary over nothing and Node steps declare ``node``."""
    by_name = {record.name: record for record in registered}
    for step_name in ("sync.astro", "typecheck.astro", "build.astro"):
        assert by_name[step_name].tools == ("node",)
    assert by_name["lint.astro-links"].tools == ()
    assert by_name["sync.astro"].variants == ("os", "python")
    for step_name in ("typecheck.astro", "build.astro", "lint.astro-links"):
        assert by_name[step_name].variants == ()


def test_manifest_edges_extracts_file_workspace_and_semver_deps(
    tmp_path: Path,
) -> None:
    """Astro manifest_edges extracts runtime/peer/dev sibling edges."""
    import json

    from livery.extensions.astro._answers import manifest_edges
    from livery.workshop import discover_packages
    from livery.workshop_sdk import ManifestEdge

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "astro-ws"\nextensions = ["astro"]\n',
        encoding="utf-8",
    )
    for name, pkg_json in (
        ("ui", {"name": "@acme/ui", "version": "1.2.0"}),
        ("tokens", {"name": "@acme/tokens", "version": "0.5.0"}),
        ("fixtures", {"name": "@acme/fixtures", "version": "0.1.0"}),
        (
            "site",
            {
                "name": "@acme/site",
                "version": "1.0.0",
                "dependencies": {"@acme/ui": "^1.2.0"},
                "peerDependencies": {"@acme/tokens": "workspace:*"},
                "devDependencies": {"local-fix": "file:../fixtures"},
            },
        ),
    ):
        d = tmp_path / "packages" / name
        d.mkdir(parents=True)
        raw_deps = pkg_json.get("dependencies")
        deps = dict(raw_deps) if isinstance(raw_deps, dict) else {}
        (d / "package.json").write_text(
            json.dumps({**pkg_json, "dependencies": {**deps, "astro": "^5.0.0"}}),
            encoding="utf-8",
        )

    by_name = {pkg.name: pkg for pkg in discover_packages(tmp_path)}
    from livery.workshop._queries import GRAPH_MANIFEST_EDGES
    from livery.workshop._queries import answer as ws_answer

    assert ws_answer(by_name["@acme/site"], GRAPH_MANIFEST_EDGES) == (
        ManifestEdge(target="packages/ui", kind="runtime", floor="1.2.0"),
        ManifestEdge(target="packages/tokens", kind="runtime", floor=""),
        ManifestEdge(target="packages/fixtures", kind="test", floor=""),
    )
    del manifest_edges


def test_astro_manifest_edges_edge_cases(
    tmp_path: Path,
) -> None:
    """Cover sparse reads, JSON errors, empty names, and dedupe."""
    import json

    from livery.extensions.astro._answers import _read_package_json_rel, manifest_edges
    from livery.workshop import Package
    from livery.workshop._queries import GRAPH_MANIFEST_EDGES
    from livery.workshop._queries import answer as ws_answer
    from livery.workshop_sdk import ManifestEdge

    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "astro-ws"\nextensions = ["astro"]\n',
        encoding="utf-8",
    )
    ui = tmp_path / "packages" / "ui"
    ui.mkdir(parents=True)
    (ui / "package.json").write_text(
        json.dumps(
            {
                "name": "@acme/ui",
                "version": "1.0.0",
                "dependencies": {"astro": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    site = tmp_path / "packages" / "site"
    site.mkdir(parents=True)
    # Duplicate runtime edge via both dependencies and peerDependencies, plus non-str.
    (site / "package.json").write_text(
        json.dumps(
            {
                "name": "@acme/site",
                "dependencies": {
                    "@acme/ui": "^1.0.0",
                    "astro": "^5.0.0",
                    "bad": 123,
                },
                "peerDependencies": {"@acme/ui": "^1.0.0"},
            }
        ),
        encoding="utf-8",
    )
    site_pkg = Package(site, "packages/site", "acme-site", (), extensions=("astro",))
    assert ws_answer(site_pkg, GRAPH_MANIFEST_EDGES) == (
        ManifestEdge(target="packages/ui", kind="runtime", floor="1.0.0"),
    )

    # Sparse / VFS reads, invalid JSON, non-dict JSON, and raw-packages error.
    mem = MemoryHost(
        files={
            "packages/ghost/package.json": b'{"name": "ghost"}',
            "packages/bad/package.json": b"{bad json",
            "packages/arr/package.json": b"[]",
            "packages/site/package.json": b'{"name": "s", "dependencies": "nope"}',
        },
        answers={
            ("workshop.raw-packages", "."): [
                "not-a-mapping",
                {"path": "packages/unnamed"},
            ]
        },
    )
    with bind_host(mem):
        assert _read_package_json_rel("packages/missing") == {}
        assert _read_package_json_rel("packages/ghost") == {"name": "ghost"}
        assert _read_package_json_rel("packages/bad") == {}
        assert _read_package_json_rel("packages/arr") == {}
        assert (
            manifest_edges(PackageInfo(path="packages/site", name="s", version="0.0.0"))
            == []
        )

    err_host = MemoryHost(files={"packages/site/package.json": b'{"name": "s"}'})
    with bind_host(err_host):
        assert (
            manifest_edges(PackageInfo(path="packages/site", name="s", version="0.0.0"))
            == []
        )
