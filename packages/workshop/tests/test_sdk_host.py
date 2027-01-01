"""Tests for Phase 4 WorkshopSdkHost bindings, declarative schemas, and layering."""

from __future__ import annotations

import contextvars
import json
import os
from pathlib import Path
from typing import Any, cast

import pytest

import livery.workshop_sdk as sdk
from livery import git
from livery.footman import Failed
from livery.workshop import _declaration, _packages, _queries, _roots, _sdk_host
from livery.workshop._declaration import (
    DeclarationError,
    DeclaredOutput,
    Reference,
)
from livery.workshop._destinations import DestinationProviderSpec, ResolvedDestination
from livery.workshop._graph import ManifestEdge, PartRule
from livery.workshop._packages import (
    Edge,
    Package,
    ReferencedName,
    SourceReferences,
    discover_packages,
    extension_imports_in_the_base,
    graph_problems,
)
from livery.workshop._phases import PhaseContext
from livery.workshop._queries import ManifestIdentity
from livery.workshop._steps import Option, StepRecord
from livery.workshop_sdk import (
    DeployOutcome,
    DeployTarget,
    ExecRequest,
    SdkError,
    StepInput,
    UnitResult,
)


def _write_fake_tool(directory: Path, stem: str, stdout_word: str = "") -> Path:
    if os.name == "nt":
        target = directory / f"{stem}.cmd"
        body = (
            f"@echo off\r\necho {stdout_word}\r\n"
            if stdout_word
            else "@echo off\r\nexit /b 0\r\n"
        )
        target.write_text(body, encoding="utf-8")
        return target
    target = directory / stem
    body = f"#!/bin/sh\necho {stdout_word}\n" if stdout_word else "#!/bin/sh\nexit 0\n"
    target.write_text(body, encoding="utf-8")
    target.chmod(0o755)
    return target


def _init_minimal_workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "packages" / "alpha" / "src").mkdir(parents=True)
    (root / "packages" / "alpha" / "src" / "main.c").write_text(
        "// comment\nint main(void) { return 0; }\n",
        encoding="utf-8",
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        "[phases.lint.demo]\nstrict = true\n",
        encoding="utf-8",
    )
    (root / "packages" / "alpha" / "workshop.toml").write_text(
        'name = "alpha"\ndescription = "Alpha pkg"\n',
        encoding="utf-8",
    )
    return root


def test_footprint_recorder_and_vfs_reads_listings_and_toml_sections(
    tmp_path: Path,
) -> None:
    root = _init_minimal_workspace(tmp_path)
    sub = root / "packages" / "alpha" / "bin"
    sub.mkdir()
    exe_name = "tool.cmd" if os.name == "nt" else "tool.sh"
    exe_file = _write_fake_tool(sub, "tool" if os.name == "nt" else "tool.sh", "ok")
    assert exe_file.name == exe_name
    sym = sub / "link.sh"
    sym.symlink_to(exe_name)

    with _sdk_host.bind_workshop_host(root, allowed_tools=("python3", "git")) as host:
        assert sdk.is_host_bound() is True
        with pytest.raises(SdkError) as root_err:
            sdk.read_file(".")
        assert root_err.value.code == "invalid_path"

        assert sdk.read_file("missing.txt") is None
        assert "missing.txt" in host.recorder.absent

        raw = sdk.read_text("packages/alpha/src/main.c")
        assert raw is not None and "int main" in raw
        assert "packages/alpha/src/main.c" in host.recorder.files

        entries = sdk.list_dir("packages/alpha/bin")
        by_name = {e.name: e for e in entries}
        assert by_name[exe_name].kind == "file"
        assert by_name[exe_name].executable is True
        assert by_name["link.sh"].kind == "symlink"
        assert "packages/alpha/bin" in host.recorder.dirs

        top_entries = sdk.list_dir(".")
        assert any(e.name == "packages" and e.kind == "dir" for e in top_entries)
        assert "" in host.recorder.dirs

        host.record_toml_section("workshop.toml", "workspace")
        host.record_toml_section("packages/alpha/workshop.toml", "name")
        host.record_toml_section("absent.toml", "sec")
        fp = host.recorder.to_footprint()
        assert ("workshop.toml", "workspace") in fp.pieces
        assert ("packages/alpha/workshop.toml", "name") in fp.pieces
        assert "absent.toml" in fp.absent


def test_sparse_vfs_read_file_and_list_dir(tmp_path: Path) -> None:
    root = _init_minimal_workspace(tmp_path)
    git.call(root, "init", "-b", "main")
    git.call(root, "config", "user.name", "Test")
    git.call(root, "config", "user.email", "test@example.com")
    git.call(root, "config", "commit.gpgsign", "false")
    (root / "packages" / "beta").mkdir(parents=True)
    (root / "packages" / "beta" / "hello.txt").write_text(
        "sparse-hello", encoding="utf-8"
    )
    exec_script = root / "packages" / "beta" / "run.sh"
    exec_script.write_text("#!/bin/sh\n", encoding="utf-8")
    exec_script.chmod(0o755)
    git.call(root, "add", ".")
    git.call(root, "update-index", "--chmod=+x", "packages/beta/run.sh")
    git.call(root, "commit", "-m", "initial")

    # Enable sparse checkout excluding packages/beta so files exist only in git HEAD.
    git.call(root, "sparse-checkout", "init", "--cone")
    git.call(root, "sparse-checkout", "set", "packages/alpha")
    assert not (root / "packages" / "beta" / "hello.txt").exists()

    with _sdk_host.bind_workshop_host(root) as host:
        assert sdk.read_text("packages/beta/hello.txt") == "sparse-hello"
        listed = sdk.list_dir("packages/beta")
        names = {e.name: e for e in listed}
        assert names["hello.txt"].kind == "file"
        assert names["run.sh"].executable is True
        assert "packages/beta/hello.txt" in host.recorder.files


def test_exec_tool_policy_timeout_and_logs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _init_minimal_workspace(tmp_path)
    with _sdk_host.bind_workshop_host(
        root,
        allowed_tools=("python3",),
    ) as host:
        with pytest.raises(SdkError) as denied:
            sdk.exec(ExecRequest(("undeclared-binary", "--version")))
        assert denied.value.code == "tool_denied"

        ok = sdk.exec(
            ExecRequest(
                ("python3", "-c", "import sys; sys.stdout.write('pong')"),
                env={"DEMO_FLAG": "1"},
            )
        )
        assert ok.exit_code == 0
        assert ok.stdout_text == "pong"
        assert "python3" in host.recorder.native_tools

        with pytest.raises(SdkError) as timed_out:
            sdk.exec(
                ExecRequest(
                    ("python3", "-c", "import time; time.sleep(2)"),
                    timeout=0.02,
                )
            )
        assert timed_out.value.code == "exec_timeout"

        sdk.log("info", "hello info")
        sdk.log("warning", "careful warning")

    with _sdk_host.bind_workshop_host(root, allowed_tools=None):
        with pytest.raises(SdkError) as bad_os:
            sdk.exec(ExecRequest(("/nonexistent/binary/xyz123",)))
        assert bad_os.value.code == "exec_failed"
        with pytest.raises(SdkError) as bad_bare:
            sdk.exec(ExecRequest(("nonexistent-bare-xyz123",)))
        assert bad_bare.value.code == "exec_failed"

    captured = capsys.readouterr()
    assert "hello info" in captured.out
    assert "[warning] careful warning" in captured.err


def test_capabilities_series_gating_and_round_trip(tmp_path: Path) -> None:
    root = _init_minimal_workspace(tmp_path)
    git.call(root, "init", "-b", "main")
    git.call(root, "config", "user.name", "Test")
    git.call(root, "config", "user.email", "test@example.com")
    git.call(root, "config", "commit.gpgsign", "false")
    git.call(root, "add", ".")
    git.call(root, "commit", "-m", "init")

    host = _sdk_host.WorkshopSdkHost(root, offline=True)
    with sdk.bind_host(
        host, store_read=("metrics",), store_write=("observatory/index",)
    ):
        with pytest.raises(SdkError) as deny_r:
            sdk.read_series("queue/state")
        assert deny_r.value.code == "capability_denied"

        with pytest.raises(SdkError) as deny_w:
            sdk.write_series("metrics", {"row": {"ok": True}}, message="nope")
        assert deny_w.value.code == "capability_denied"

        assert sdk.read_series("metrics") == ()
        sdk.write_series(
            "observatory/index",
            {"index.json": {"schema": 1, "generated_at": "2026-12-31T00:00:00Z"}},
            message="observatory snapshot",
        )
    with sdk.bind_host(host, store_read=("observatory/index",)):
        rows = sdk.read_series("observatory/index")
        assert len(rows) == 1
        assert rows[0]["schema"] == 1
        assert rows[0]["generated_at"] == "2026-12-31T00:00:00Z"


def test_builtin_host_queries_and_scoped_config(tmp_path: Path) -> None:
    root = _init_minimal_workspace(tmp_path)
    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
    )
    rec = StepRecord(
        phase="lint",
        step="demo",
        run=lambda _ctx: None,
        extension="demo",
        options=(Option(name="strict", kind="bool", default=False, doc="strict"),),
    )
    with _sdk_host.bind_workshop_host(root, offline=True) as host:
        cfg = host.scoped_config(package=pkg, record=rec, include_all_root=True)
        assert cfg["workspace"]["name"] == "demo"
        assert cfg["options"]["strict"] is True
        assert ("workshop.toml", "phases.lint.demo") in host.recorder.pieces

        assert sdk.answer("workshop.workspace-dir") == str(root)
        assert sdk.answer("workshop.contract")["workspace"]["name"] == "demo"
        assert sdk.answer("workshop.contract", "packages/alpha")["name"] == "alpha"
        assert sdk.answer("workshop.contract", "packages/missing") == {}
        assert (
            sdk.answer("workshop.effective-contract", "packages/alpha")["name"]
            == "alpha"
        )
        assert sdk.answer("workshop.effective-contract", "packages/missing") == {}
        pkgs = sdk.answer("workshop.packages")
        assert len(pkgs) == 1 and pkgs[0]["path"] == "packages/alpha"
        raw_pkgs = sdk.answer("workshop.raw-packages")
        assert len(raw_pkgs) == 1 and raw_pkgs[0]["name"] == "alpha"
        assert sdk.answer("workshop.package", "packages/alpha")["name"] == "alpha"
        assert sdk.answer("workshop.package", "packages/missing") is None
        assert isinstance(sdk.answer("workshop.contributing"), dict)
        assert isinstance(sdk.answer("workshop.tool-versions"), dict)
        assert sdk.answer("workshop.tool-path:nonexistent_tool") is None
        ci_ctx = sdk.answer("workshop.ci-context")
        assert "main_check_policy" in ci_ctx
        forge_info = sdk.answer("workshop.forge-info")
        assert forge_info["kind"] == "github"
        assert sdk.answer("workshop.destinations") == []
        assert sdk.answer("workshop.trace-refs") == {}
        assert sdk.answer("workshop.generated-header:#").startswith("#")
        assert isinstance(sdk.answer("workshop.store-home"), str)

        with pytest.raises(SdkError) as bad_q:
            sdk.answer("workshop.no-such-builtin")
        assert bad_q.value.code == "invalid_payload"


def _count_package_walks(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record each walk of the package roots, the unit of discovery work."""
    walks: list[Path] = []
    walk = _roots.package_directories

    def counted(root: Path, *args: Any, **kwargs: Any) -> Any:
        walks.append(root)
        return walk(root, *args, **kwargs)

    monkeypatch.setattr(_roots, "package_directories", counted)
    return walks


def test_a_copied_context_forgets_the_packages_once_their_scope_ends(
    tmp_path: Path,
) -> None:
    root = _init_minimal_workspace(tmp_path)
    with _packages.discover_packages_cache():
        assert len(discover_packages(root)) == 1
        kept = contextvars.copy_context()
    beta = root / "packages" / "beta"
    beta.mkdir()
    (beta / "workshop.toml").write_text('name = "beta"\n', encoding="utf-8")
    assert len(kept.run(discover_packages, root)) == 2
    assert len(kept.run(_packages.raw_packages, root)) == 2


def test_a_bound_host_sees_a_package_added_between_two_answers(tmp_path: Path) -> None:
    root = _init_minimal_workspace(tmp_path)
    with _sdk_host.bind_workshop_host(root):
        assert sdk.answer("workshop.package", "packages/beta") is None
        beta = root / "packages" / "beta"
        beta.mkdir()
        (beta / "workshop.toml").write_text('name = "beta"\n', encoding="utf-8")
        assert sdk.answer("workshop.package", "packages/beta")["name"] == "beta"


@pytest.mark.parametrize("family", ["workshop.unit-ops", "workshop.parts"])
def test_an_unknown_host_operation_refuses_without_its_payload(
    tmp_path: Path, family: str
) -> None:
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n', encoding="utf-8"
    )
    with (
        _sdk_host.bind_workshop_host(tmp_path),
        pytest.raises(SdkError, match=f"unknown {family} operation 'nothing'") as no,
    ):
        sdk.answer(f"{family}:nothing", payload={"env": {"TOKEN": "s3cret"}})
    assert "s3cret" not in str(no.value)


def test_a_query_discovers_once_however_many_packages_it_asks_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _init_minimal_workspace(tmp_path)
    paths = ["packages/alpha"]
    for index in range(4):
        extra = root / "packages" / f"extra-{index}"
        extra.mkdir()
        (extra / "workshop.toml").write_text(f'name = "x{index}"\n', encoding="utf-8")
        paths.append(f"packages/extra-{index}")

    def names() -> list[str]:
        return [sdk.answer("workshop.package", path)["name"] for path in paths]

    walks = _count_package_walks(monkeypatch)
    spec = _queries.QuerySpec(name="custom", level="workspace", combine="single")
    ref = cast("Reference", names)
    expected = ["alpha", "x0", "x1", "x2", "x3"]
    assert _sdk_host.invoke_query_reference("", spec, ref, root) == expected
    assert len(walks) == 1

    walks.clear()
    output = DeclaredOutput("names.txt", cast("Reference", lambda: "".join(names())))
    assert _sdk_host.invoke_fragment_render("", output, root) == "".join(expected)
    assert len(walks) == 1

    # A writer runs after its query ended, so each write discovers afresh, once.
    walks.clear()
    writer = _sdk_host.normalize_query_answer(
        "docs.config", lambda scope: f"{scope}{len(names())}", subject=root
    )
    assert callable(writer)
    assert writer("scope") == "scope5"
    assert len(walks) == 1
    assert writer("again") == "again5"
    assert len(walks) == 2


def test_invoke_step_body_sdk_and_legacy_forms(tmp_path: Path) -> None:
    root = _init_minimal_workspace(tmp_path)
    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
    )
    rec = StepRecord(
        phase="build",
        step="demo",
        run=lambda _ctx: None,
        provides=(("demo-artifact", "path"), ("demo-tags", "strs")),
    )
    ctx = PhaseContext(
        root=root,
        packages=(pkg,),
        package=pkg,
        phase="build",
        step="build.demo",
        _steps={"build.demo": rec},
    )

    def sdk_step(step: StepInput) -> UnitResult:
        assert step.target == "packages/alpha"
        _ = sdk.read_text("packages/alpha/src/main.c")
        return UnitResult(
            unit=step.target,
            status="ok",
            reads={
                "provides": {
                    "demo-artifact": "packages/alpha/out.bin",
                    "demo-tags": ["a", "b"],
                }
            },
        )

    fp = _sdk_host.invoke_step_body(ctx, rec, sdk_step)
    assert "packages/alpha/src/main.c" in fp.files
    assert ctx.result("demo-artifact") == root / "packages/alpha/out.bin"
    assert ctx.result("demo-tags") == ["a", "b"]

    # Failure and skipped UnitResult semantics
    def skip_step(step: StepInput) -> tuple[UnitResult, ...]:
        return (UnitResult(unit=step.target, status="skipped"),)

    _sdk_host.invoke_step_body(ctx, rec, skip_step)

    def fail_step(step: StepInput) -> UnitResult:
        return UnitResult(unit=step.target, status="failed", message="broken unit")

    with pytest.raises(Failed, match="broken unit"):
        _sdk_host.invoke_step_body(ctx, rec, fail_step)

    # Mapping return and legacy PhaseContext body
    def map_step() -> dict[str, Any]:
        return {"exit_code": 7, "status": "skipped"}

    _sdk_host.invoke_step_body(ctx, rec, map_step)
    assert ctx.exit_code == 7

    legacy_called: list[str] = []

    def legacy_step(view: PhaseContext) -> None:
        legacy_called.append(view.step)

    _sdk_host.invoke_step_body(ctx, rec, legacy_step)
    assert legacy_called == ["build.demo"]


def test_declarative_package_detect_fold_piece_digesters_and_query_normalization(
    tmp_path: Path,
) -> None:
    root = _init_minimal_workspace(tmp_path)
    cpp_dir = root / "packages" / "cpp_only"
    cpp_dir.mkdir(parents=True)
    (cpp_dir / "CMakeLists.txt").write_text("project(demo)\n", encoding="utf-8")

    nb_dir = root / "packages" / "nb_pkg"
    nb_dir.mkdir(parents=True)
    (nb_dir / "CMakeLists.txt").write_text("project(nb)\n", encoding="utf-8")
    (nb_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["scikit-build-core>=0.10", "nanobind>=2.0"]\n'
        'build-backend = "scikit_build_core.build"\n',
        encoding="utf-8",
    )

    sk_dir = root / "packages" / "sk_pkg"
    sk_dir.mkdir(parents=True)
    (sk_dir / "CMakeLists.txt").write_text("project(sk)\n", encoding="utf-8")
    (sk_dir / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["scikit-build-core>=0.10"]\n'
        'build-backend = "scikit_build_core.build"\n',
        encoding="utf-8",
    )

    astro_dir = root / "packages" / "site_pkg"
    astro_dir.mkdir(parents=True)
    (astro_dir / "package.json").write_text(
        json.dumps({"name": "docs-site", "devDependencies": {"astro": "^5.0.0"}}),
        encoding="utf-8",
    )

    cpp_pred = _sdk_host.compile_package_detector(
        root,
        {
            "all-files": ["CMakeLists.txt"],
            "none-files": ["pyproject.toml", "Cargo.toml"],
        },
    )
    assert cpp_pred(cpp_dir) is True
    assert cpp_pred(nb_dir) is False

    nb_pred = _sdk_host.compile_package_detector(
        root,
        {
            "all-files": ["CMakeLists.txt"],
            "build-manifest": "pyproject.toml",
            "build-requires": ["nanobind"],
        },
    )
    assert nb_pred(nb_dir) is True
    assert nb_pred(sk_dir) is False

    sk_pred = _sdk_host.compile_package_detector(
        root,
        {
            "all-files": ["CMakeLists.txt"],
            "build-manifest": "pyproject.toml",
            "build-requires": ["scikit-build-core"],
            "build-backend-prefixes": ["scikit_build_core.build"],
            "lacks-build-requires": ["nanobind"],
        },
    )
    assert sk_pred(sk_dir) is True
    assert sk_pred(nb_dir) is False

    astro_pred = _sdk_host.compile_package_detector(
        root,
        {
            "any-of": [
                {"any-files": ["astro.config.mjs", "astro.config.ts"]},
                {"json-has-key": ["package.json", "dependencies.astro"]},
                {"json-has-key": ["package.json", "devDependencies.astro"]},
            ]
        },
    )
    assert astro_pred(astro_dir) is True
    assert astro_pred(cpp_dir) is False

    # Builtin ci.fold strategies
    folds = _sdk_host.normalize_query_answer(
        "ci.fold",
        {
            "t.json": "timings",
            "u.json": "dict-union",
            "s.json": "sum-counts",
            "c.json": "concat-lists",
        },
        subject=root,
    )
    assert isinstance(folds, dict)
    assert folds["t.json"](
        [{"tests": {"a": 1.25}}, {"tests": {"a": 0.75, "b": 2.0}}]
    ) == {
        "total_seconds": 4.0,
        "tests": {"a": 2.0, "b": 2.0},
    }
    assert folds["u.json"]([{"k1": 1}, {"k2": 2}]) == {"k1": 1, "k2": 2}
    with pytest.raises(ValueError, match="conflicting"):
        folds["u.json"]([{"k1": 1}, {"k1": 2}])
    assert folds["s.json"]([{"pass": 2}, {"pass": 3}]) == {"pass": 5}
    assert folds["c.json"]([{"items": [1]}, {"items": [2, 3]}]) == {"items": [1, 2, 3]}
    with pytest.raises(ValueError, match=r"unknown declarative ci\.fold"):
        _sdk_host.normalize_query_answer("ci.fold", {"x.json": "bogus"}, subject=root)

    # Declarative graph.part-rules & store.series & piece-digesters
    part_rules = _sdk_host.normalize_query_answer(
        "graph.part-rules",
        [{"part": "interface", "directories": ["include"], "precedence": 35}],
        subject=root,
    )
    assert part_rules == (
        PartRule(
            part="interface", directories=("include",), patterns=(), precedence=35
        ),
    )

    series_items = _sdk_host.normalize_query_answer(
        "store.series",
        [
            {"name": "observatory/index", "window": 1, "ci-only": False},
            {"name": "queue/state", "keyed": True},
        ],
        subject=root,
    )
    assert isinstance(series_items, tuple) and len(series_items) == 2
    assert isinstance(series_items[0], git.Series)
    assert isinstance(series_items[1], git.Keyed)

    digesters = _sdk_host.normalize_query_answer(
        "graph.piece-digesters",
        {
            ".c": "c-source",
            ".h": "c-header",
            "package.json": "npm-package-json",
            "package-lock.json": "npm-package-lock",
            "conan.lock": "conan-lock",
            "conanfile.py": "conanfile-py",
        },
        subject=root,
    )
    assert isinstance(digesters, dict)
    assert digesters[".c"](root, "a.c", "interface", b"// c1\nint x = 1;") == digesters[
        ".c"
    ](root, "a.c", "interface", b"int x = 2;")
    assert digesters[".h"](
        root, "a.h", "interface", b"/* doc */\nint api(void); // note\n"
    ) == digesters[".h"](root, "a.h", "interface", b"/* changed */\nint api(void);\n")
    assert digesters["package.json"](
        root,
        "package.json",
        "dependency-names",
        b'{"dependencies":{"astro":"^5.0.0"}}',
    ) == digesters["package.json"](
        root,
        "package.json",
        "dependency-names",
        b'{"dependencies":{"astro":"^5.1.0"}}',
    )
    lock_v2 = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "root", "version": "1.0.0"},
                "node_modules/astro": {
                    "version": "5.1.0",
                    "dependencies": {"vite": "^6"},
                },
                "node_modules/vite": {"version": "6.0.0"},
            },
        }
    ).encode("utf-8")
    assert (
        len(digesters["package-lock.json"](root, "package-lock.json", "astro", lock_v2))
        == 64
    )
    conan_lock = json.dumps(
        {
            "version": "0.5",
            "graph_lock": {
                "nodes": {
                    "0": {"ref": "app/0.1.0", "requires": ["1"]},
                    "1": {"ref": "zlib/1.3.1#rev1"},
                }
            },
        }
    ).encode("utf-8")
    assert len(digesters["conan.lock"](root, "conan.lock", "zlib", conan_lock)) == 64
    cf1 = b'class Pkg:\n    version = "0.1.0"\n    requires = "zlib/1.3.1"\n'
    cf2 = b'class Pkg:\n    version = "0.9.0"\n    requires = "zlib/1.3.2"\n'
    assert digesters["conanfile.py"](
        root, "conanfile.py", "interface", cf1
    ) == digesters["conanfile.py"](root, "conanfile.py", "interface", cf2)

    pkg_obj = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
    )
    ident = _sdk_host.normalize_query_answer(
        "package.identity",
        {"name": "alpha-js", "description": "JS", "publish": False},
        subject=pkg_obj,
    )
    assert ident == ManifestIdentity(name="alpha-js", description="JS", publish=False)
    edges = _sdk_host.normalize_query_answer(
        "graph.manifest-edges",
        [{"target": "packages/core", "kind": "runtime", "floor": "0.1.0"}],
        subject=pkg_obj,
    )
    assert edges == (
        ManifestEdge(target="packages/core", kind="runtime", floor="0.1.0"),
    )


def test_render_tree_deploy_provider_and_declaration_capabilities_and_ecosystem(
    tmp_path: Path,
) -> None:
    root = _init_minimal_workspace(tmp_path)

    # Deploy provider bridging SDK DeployTarget -> DeployOutcome
    item = ResolvedDestination(
        name="site",
        kind="static-site",
        path="dist",
        declared_provider="demo-cdn",
        effective_provider="demo-cdn",
        mode="normal",
        preview_url="https://preview.example.com",
    )
    spec = DestinationProviderSpec(
        name="demo-cdn",
        kind="static-site",
        extension="demo",
        main="demo:deploy",
    )

    def sdk_deploy(target: DeployTarget, *, dry_run: bool = False) -> DeployOutcome:
        assert target.name == "site"
        assert target.path == "dist"
        assert dry_run is True
        return DeployOutcome(
            target=target.name,
            url="https://cdn.example.com",
            uploaded=5,
            skipped=2,
            message="destination=cdn://bucket;deleted=1",
        )

    res = _sdk_host.invoke_deploy_provider(root, item, spec, sdk_deploy, dry_run=True)
    assert res.destination == "cdn://bucket"
    assert res.preview_url == "https://cdn.example.com"
    assert res.files_written == 5
    assert res.files_skipped == 2
    assert res.files_deleted == 1

    # Declaration validation of [capabilities] and [ecosystem]
    bad_cap_path = tmp_path / "bad_cap.toml"
    with pytest.raises(DeclarationError, match="store-read"):
        _declaration._parse_capabilities(
            {"capabilities": {"store-read": ["../escape"]}},
            bad_cap_path,
        )
    sr, sw = _declaration._parse_capabilities(
        {
            "capabilities": {
                "store-read": ["metrics", "queue/state", "metrics"],
                "store-write": ["observatory/index"],
            }
        },
        bad_cap_path,
    )
    assert sr == ("metrics", "queue/state")
    assert sw == ("observatory/index",)


def test_workshop_sdk_downward_only_layering_rules(tmp_path: Path) -> None:
    clean_sdk = SourceReferences(
        path="packages/workshop-sdk/src/livery/workshop_sdk/_host.py",
        module="livery.workshop_sdk._host",
        references=(
            ReferencedName("contextvars"),
            ReferencedName("livery.workshop_sdk._errors"),
        ),
    )
    bad_sdk_base = SourceReferences(
        path="packages/workshop-sdk/src/livery/workshop_sdk/_bad.py",
        module="livery.workshop_sdk._bad",
        references=(
            ReferencedName("livery.workshop._phases"),
            ReferencedName("livery.extensions.python"),
            ReferencedName("livery.strongroom"),
        ),
    )
    assert extension_imports_in_the_base((clean_sdk,)) == []
    violations = extension_imports_in_the_base((bad_sdk_base,))
    assert len(violations) == 3
    assert all("stdlib-only downward-only" in v for v in violations)

    # graph_problems refuses non-test workspace edges from packages/workshop-sdk
    ws = tmp_path / "graph_ws"
    (ws / "packages" / "workshop-sdk").mkdir(parents=True)
    (ws / "packages" / "other").mkdir(parents=True)
    (ws / "workshop.toml").write_text('[workspace]\nname = "g"\n', encoding="utf-8")
    sdk_pkg = Package(
        directory=ws / "packages" / "workshop-sdk",
        path="packages/workshop-sdk",
        name="livery-workshop-sdk",
        depends=(Edge(path="packages/other", kind="runtime", floor="0.1.0"),),
    )
    other_pkg = Package(
        directory=ws / "packages" / "other",
        path="packages/other",
        name="livery-other",
        depends=(),
    )
    probs = graph_problems(ws, (sdk_pkg, other_pkg))
    assert any(
        "livery-workshop-sdk is zero-dependency downward-only" in p for p in probs
    )


def test_ecosystem_action_adapters_and_cache_handlers(tmp_path: Path) -> None:
    from typing import cast

    from livery.workshop._declaration import DeclaredOutput
    from livery.workshop._queries import QuerySpec
    from livery.workshop._registries import RegistryTarget
    from livery.workshop_sdk import ActionRequest, ActionResult, PackageInfo

    root = _init_minimal_workspace(tmp_path)
    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
    )
    dep = Package(
        directory=root / "packages" / "dep",
        path="packages/dep",
        name="dep",
        depends=(),
    )
    (root / "packages" / "dep").mkdir(parents=True)

    def eco_handler(req: ActionRequest) -> ActionResult:
        if req.action == "release-notes.entry":
            return ActionResult(ok=True, data={"entry": f"## {req.payload['version']}"})
        if req.action == "release-notes.record":
            return ActionResult(
                ok=True,
                data={"changed": ["packages/alpha/CHANGELOG.md"]},
                files_written={"packages/alpha/CHANGELOG.md": b"# Changelog\n"},
            )
        if req.action == "release-notes.verify":
            return ActionResult(ok=True, data={"problems": []})
        if req.action in ("requirement.write", "test-requirement.write"):
            return ActionResult(
                ok=True,
                files_written={"packages/alpha/manifest.txt": b"dep>=0.2.0\n"},
            )
        if req.action == "registry.probe":
            return ActionResult(
                ok=True,
                data={"active": True, "ecosystem": "demo", "target": {"url": "u"}},
            )
        if req.action == "registry.versions":
            return ActionResult(ok=True, data={"versions": ["0.2.0", "0.1.0"]})
        if req.action == "publish.is-publishable":
            return ActionResult(
                ok=True,
                data={
                    "has_reference": True,
                    "publishable": True,
                    "ecosystem": "demo",
                },
            )
        if req.action == "publish.validate-wave":
            return ActionResult(ok=True)
        if req.action == "publish.upload":
            return ActionResult(ok=True, data={"uploaded": True})
        if req.action in ("cache.prepare", "cache.prune"):
            return ActionResult(ok=True, message=f"did {req.action}")
        return ActionResult(ok=False, message="bad action")

    action_ref = cast("Reference", eco_handler)

    notes_ans = _sdk_host.EcosystemQueryAnswer(action=action_ref, query="release-notes")
    ws_spec = QuerySpec(name="release-notes", level="workspace", combine="single")
    notes = cast(
        "Any", _sdk_host.invoke_ecosystem_query_answer("", ws_spec, notes_ans, root)
    )
    assert notes.entry(root, pkg, "1.2.0", offline=True) == "## 1.2.0"
    assert notes.record(pkg, "1.2.0", "## 1.2.0") == ["packages/alpha/CHANGELOG.md"]
    assert (root / "packages" / "alpha" / "CHANGELOG.md").is_file()
    assert notes.verify(pkg, "1.2.0") == []

    for qname in ("requirement-writers", "test-requirement-writers"):
        q_spec = QuerySpec(name=qname, level="package", combine="concat")
        writers = cast(
            "Any",
            _sdk_host.invoke_ecosystem_query_answer(
                "",
                q_spec,
                _sdk_host.EcosystemQueryAnswer(action=action_ref, query=qname),
                pkg,
            ),
        )
        written = writers[0](pkg, dep, "0.2.0")
        assert written == root / "packages/alpha/manifest.txt"

    reg_spec = QuerySpec(name="registry", level="package", combine="single")
    reg_probe = cast(
        "Any",
        _sdk_host.invoke_ecosystem_query_answer(
            "",
            reg_spec,
            _sdk_host.EcosystemQueryAnswer(action=action_ref, query="registry"),
            pkg,
        ),
    )
    assert reg_probe.versions("alpha") == ("0.1.0", "0.2.0")

    iso_spec = QuerySpec(name="publish.isolated", level="package", combine="single")
    iso_pub = cast(
        "Any",
        _sdk_host.invoke_ecosystem_query_answer(
            "",
            iso_spec,
            _sdk_host.EcosystemQueryAnswer(action=action_ref, query="publish.isolated"),
            pkg,
        ),
    )
    assert iso_pub.is_publishable(pkg) is True
    t1 = RegistryTarget(
        kind="demo",
        url="https://r1.test",
        publish_url="https://r1.test",
    )
    t2 = RegistryTarget(
        kind="demo",
        url="https://r2.test",
        publish_url="https://r2.test",
        read_only=True,
    )
    comp_reg = iso_pub.registry_for(root, pkg, (t1, t2))
    assert comp_reg.versions("alpha")
    iso_pub.validate_wave(root, (pkg,), (t1,), {"alpha": "0.3.0"})
    assert iso_pub.upload(pkg, root, version="0.3.0", target=t1) is True
    assert iso_pub.upload(pkg, root, version="0.3.0", target=t2) is False
    with pytest.raises(Failed):
        iso_pub.registry_for(root, pkg, ())

    with pytest.raises(Failed, match="bad action"):
        _sdk_host.invoke_ecosystem_action(
            root, "", action_ref, ActionRequest(action="unknown")
        )
    with pytest.raises(SdkError):
        _sdk_host.invoke_ecosystem_action(
            root,
            "",
            cast("Reference", lambda _req: "not-an-action-result"),
            ActionRequest(action="x"),
        )
    with pytest.raises(SdkError):
        _sdk_host.invoke_ecosystem_query_answer(
            "",
            ws_spec,
            _sdk_host.EcosystemQueryAnswer(action=action_ref, query="bogus"),
            root,
        )

    prep = _sdk_host.make_ecosystem_cache_handler(root, "", action_ref, "cache.prepare")
    assert prep(root) == "did cache.prepare"
    pruner = _sdk_host.make_ecosystem_cache_pruner(root, "", action_ref, "cache.prune")
    assert pruner(root) is None

    # invoke_fragment_render, invoke_root_hook, invoke_query_reference, normalizers
    f_bytes = DeclaredOutput("out.txt", cast("Reference", lambda: b"hello\n"))
    assert _sdk_host.invoke_fragment_render("", f_bytes, root) == "hello\n"
    f_tree = DeclaredOutput(
        "dir/",
        cast(
            "Reference",
            lambda config: {
                "a.txt": b"A",
                "sym": {"link": str(root / "workshop.toml")},
            },
        ),
    )
    rendered_tree = cast(
        "dict[str, Any]", _sdk_host.invoke_fragment_render("", f_tree, root)
    )
    assert rendered_tree["a.txt"] == "A"
    assert rendered_tree["sym"] == root / "workshop.toml"

    assert _sdk_host.invoke_root_hook("", lambda: "ok0", root) == "ok0"
    assert (
        _sdk_host.invoke_root_hook("", lambda config: isinstance(config, dict), root)
        is True
    )
    assert _sdk_host.invoke_root_hook("", lambda r: r == root, root) is True

    pkg_q_spec = QuerySpec(name="version-files", level="package", combine="concat")
    v_files = _sdk_host.invoke_query_reference(
        "",
        pkg_q_spec,
        cast(
            "Reference",
            lambda info: (
                ["pyproject.toml", f"{info.path}/ver.txt"]
                if isinstance(info, PackageInfo)
                else []
            ),
        ),
        pkg,
    )
    assert v_files == (
        root / "packages/alpha/pyproject.toml",
        root / "packages/alpha/ver.txt",
    )
    cc_spec = QuerySpec(name="compile-commands", level="package", combine="single")
    assert (
        _sdk_host.invoke_query_reference(
            "",
            cc_spec,
            cast("Reference", lambda pkg_info: "build/compile_commands.json"),
            pkg,
        )
        == root / "packages/alpha/build/compile_commands.json"
    )
    assert _sdk_host.normalize_query_answer(
        "distributions", [["alpha", "0.1.0"]], subject=pkg
    ) == (("alpha", "0.1.0"),)
    det_fn = cast(
        "Any",
        _sdk_host.normalize_query_answer(
            "package.detect",
            lambda relpath: sdk.read_text(f"{relpath}/src/main.c") is not None,
            subject=root,
        ),
    )
    assert det_fn(pkg.directory) is True
    p_dig = cast(
        "dict[str, Any]",
        _sdk_host.normalize_query_answer(
            "graph.piece-digesters",
            {".custom": lambda path, piece, content: f"{path}:{piece}:{len(content)}"},
            subject=root,
        ),
    )
    assert p_dig[".custom"](root, "f.custom", "p", b"abc") == "f.custom:p:3"


def test_remaining_host_queries_digesters_step_returns_and_cli_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from typing import cast

    from livery.forge import RateLimited

    root = _init_minimal_workspace(tmp_path)
    bare_origin = tmp_path / "origin.git"
    git.call(tmp_path, "init", "--bare", str(bare_origin))
    git.call(root, "init", "-b", "main")
    git.call(root, "config", "user.name", "Test")
    git.call(root, "config", "user.email", "test@example.com")
    git.call(root, "config", "commit.gpgsign", "false")
    git.call(root, "remote", "add", "origin", str(bare_origin))
    git.call(root, "add", ".")
    git.call(root, "commit", "-m", "init")
    git.call(root, "push", "-u", "origin", "main")

    # _to_cbor_data edge cases
    assert _sdk_host._to_cbor_data({1, 2}, root) == [1, 2]
    assert _sdk_host._to_cbor_data(Path("/outside/xyz"), root) == "/outside/xyz"
    assert _sdk_host._to_cbor_data(object(), root).startswith("<object")

    # Remote read_series / write_series + trace-refs
    live_host = _sdk_host.WorkshopSdkHost(root, offline=False)
    with sdk.bind_host(
        live_host,
        store_read=("observatory/index",),
        store_write=("observatory/index",),
    ):
        sdk.write_series(
            "observatory/index",
            {"index.json": {"ok": True}},
            message="remote write",
        )
        remote_rows = sdk.read_series("observatory/index")
        assert len(remote_rows) == 1 and remote_rows[0]["ok"] is True
        assert sdk.answer("workshop.trace-refs") == {}

    # Additional _answer_builtin queries and mocked tool receipts
    fake_bin_dir = tmp_path / "fake_tool" / "bin"
    fake_bin_dir.mkdir(parents=True)
    fake_tool_exe = _write_fake_tool(fake_bin_dir, "demo-bin", "tool-ok")
    fake_receipt = SimpleNamespace(
        version="1.2.3",
        entry_points=("demo-bin",),
        paths=(str(fake_bin_dir),),
        tool_dir=str(fake_bin_dir.parent),
    )
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _r: {"demo_tool": fake_receipt},
    )
    monkeypatch.setattr(
        "livery.workshop._tools.try_deployed_tool",
        lambda _r, t, b="": fake_tool_exe if t == "demo_tool" else None,
    )
    monkeypatch.setattr(
        "livery.workshop._tools.locked_tool_versions",
        lambda _r: {"demo_tool": "1.2.3"},
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository",
        lambda _r: SimpleNamespace(
            pr=SimpleNamespace(
                get=lambda _n: (_ for _ in ()).throw(
                    RateLimited("limit", reset_at=1700000000)
                )
            )
        ),
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/livery-queue/main/1")

    with _sdk_host.bind_workshop_host(
        root, allowed_tools=("demo_tool", "python3"), offline=True
    ) as host:
        assert sdk.answer("workshop.contract-unjudged")["workspace"]["name"] == "demo"
        assert (
            sdk.answer("workshop.contract-unjudged", "packages/alpha")["name"]
            == "alpha"
        )
        assert sdk.answer("workshop.contributions-for:coverage") == []
        assert sdk.answer("workshop.tool-versions")["demo_tool"] == "1.2.3"
        tpath = sdk.answer("workshop.tool-path:demo_tool:demo-bin")
        assert tpath == str(fake_tool_exe)
        res_exec = sdk.exec(ExecRequest((tpath,)))
        assert res_exec.exit_code == 0 and "tool-ok" in res_exec.stdout_text
        assert "demo_tool" in host.recorder.native_tools
        ci_info = sdk.answer("workshop.ci-context")
        assert ci_info["run"] is not None
        f_probe = sdk.answer("workshop.forge-info", "probe-rate-limit")
        assert (
            f_probe["rate_limited"] is True and f_probe["rate_reset_at"] == 1700000000
        )
        assert isinstance(sdk.answer("workshop.registries:python"), list)
        assert isinstance(sdk.answer("workshop.python-matrix"), list)
        assert sdk.answer("workshop.dependencies-cooldown") == ""
        assert isinstance(sdk.answer("workshop.guidance:agent"), list)
        assert isinstance(sdk.answer("workshop.guidance:human"), list)
        assert isinstance(sdk.answer("workshop.shipped-content"), list)
        assert isinstance(sdk.answer("workshop.venv-python"), str)
        assert sdk.answer("current-version", "packages/missing") is None

    # Piece digester & detect rule extra branches
    rule_pred = _sdk_host.compile_package_detector(
        root,
        {
            "all-of": [
                {"any-files": ["src/main.c"]},
                {"toml-equals": ["workshop.toml", "name", "alpha"]},
            ]
        },
    )
    assert rule_pred(root / "packages" / "alpha") is True
    assert (
        _sdk_host.compile_package_detector(
            root, {"json-has-key": ["workshop.toml", "bad"]}
        )(root / "packages" / "alpha")
        is False
    )

    digs = cast(
        "dict[str, Any]",
        _sdk_host.normalize_query_answer(
            "graph.piece-digesters",
            {
                ".c": "c-source",
                ".h": "c-header",
                "package.json": "npm-package-json",
                "package-lock.json": "npm-package-lock",
                "conan.lock": "conan-lock",
                "conanfile.py": "conanfile-py",
            },
            subject=root,
        ),
    )
    assert len(digs[".c"](root, "a.c", "impl", b"int x;")) == 64
    assert len(digs[".h"](root, "a.h", "impl", b"int x;")) == 64
    assert (
        len(digs["package.json"](root, "package.json", "name", b'{"name":"a"}')) == 64
    )
    assert (
        len(digs["package.json"](root, "package.json", "dependency-names", b"{bad"))
        == 64
    )
    v1_npm = json.dumps(
        {
            "lockfileVersion": 1,
            "dependencies": {
                "a": {"version": "1", "requires": {"b": "1"}},
                "b": {"version": "1"},
            },
        }
    ).encode("utf-8")
    assert len(digs["package-lock.json"](root, "package-lock.json", "a", v1_npm)) == 64
    assert (
        len(digs["package-lock.json"](root, "package-lock.json", "missing", v1_npm))
        == 64
    )
    v1_conan = json.dumps({"requires": ["fmt/10.2.1"], "extra": {"k": 1}}).encode(
        "utf-8"
    )
    assert len(digs["conan.lock"](root, "conan.lock", "fmt", v1_conan)) == 64
    assert len(digs["conan.lock"](root, "conan.lock", "extra", v1_conan)) == 64
    assert len(digs["conan.lock"](root, "conan.lock", "absent", v1_conan)) == 64
    cf_call = (
        b"class P:\n"
        b"    def requirements(self):\n"
        b'        self.requires(["fmt/10.1", "zlib/1.3"])\n'
    )
    assert len(digs["conanfile.py"](root, "conanfile.py", "interface", cf_call)) == 64
    assert len(digs["conanfile.py"](root, "conanfile.py", "impl", cf_call)) == 64
    assert (
        len(digs["conanfile.py"](root, "conanfile.py", "interface", b"def (broken:"))
        == 64
    )

    # invoke_step_body multi-unit, paths provides, leg_files, SdkError, deploy skipped
    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
    )
    rec = StepRecord(
        phase="test",
        step="demo",
        run=lambda _ctx: None,
        scope="workspace",
        provides=(("out-paths", "paths"),),
    )
    ctx = PhaseContext(
        root=root,
        packages=(pkg,),
        phase="test",
        step="test.demo",
        _steps={"test.demo": rec},
    )
    _sdk_host.invoke_step_body(
        ctx,
        rec,
        lambda step: (
            UnitResult(
                unit="packages/alpha",
                status="ok",
                reads={
                    "provides": {"out-paths": ["packages/alpha/a.txt"]},
                    "exit_code": 0,
                    "leg_files": {"timings.json": {"tests": {"t": 0.1}}},
                },
            ),
        ),
    )
    assert ctx.result("out-paths") == (root / "packages/alpha/a.txt",)
    _sdk_host.invoke_step_body(ctx, rec, lambda step: ())
    with pytest.raises(Failed):
        _sdk_host.invoke_step_body(
            ctx,
            rec,
            lambda step: (_ for _ in ()).throw(SdkError("boom", code="exec_failed")),
        )

    item = ResolvedDestination(
        name="s",
        kind="static-site",
        path="dist",
        declared_provider="p",
        effective_provider="p",
        mode="normal",
    )
    spec = DestinationProviderSpec(
        name="p", kind="static-site", extension="", main="m:f"
    )
    skip_res = _sdk_host.invoke_deploy_provider(
        root,
        item,
        spec,
        lambda t, *, dry_run=False: DeployOutcome(
            target=t.name, message="skipped: disabled"
        ),
    )
    assert skip_res.mode == "skipped" and skip_res.skip_reason == "disabled"

    # extension_for_task_handle & bind_for_cli_task
    monkeypatch.chdir(root)
    assert isinstance(_sdk_host.extension_for_task_handle(lambda: None), str)
    with _sdk_host.bind_for_cli_task(lambda: None):
        assert sdk.is_host_bound() is True
        with _sdk_host.bind_for_cli_task(lambda: None):
            assert sdk.is_host_bound() is True


def test_sdk_host_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from typing import cast

    from livery.workshop._queries import QuerySpec
    from livery.workshop_sdk import ActionResult

    root = _init_minimal_workspace(tmp_path)
    outside = tmp_path / "no_ws"
    outside.mkdir()
    monkeypatch.chdir(outside)
    with _sdk_host.bind_for_cli_task(lambda: None):
        assert sdk.is_host_bound() is False

    fake_fn = SimpleNamespace(__module__="livery.extensions.ssh._tasks")
    assert _sdk_host.extension_for_task_handle(SimpleNamespace(fn=fake_fn)) in (
        "ssh",
        "",
    )

    fake_decl = SimpleNamespace(
        requires=(),
        tools=("demo_tool>=1.0",),
        target_tools={"cov": ("sub_tool",)},
        phases={"lint": (SimpleNamespace(tools=("step_tool",)),)},
        store_read=("local/s",),
        store_write=("local/s",),
        tables={
            "capabilities": {"binaries": ["extra-bin"]},
            "contract": {
                "root": {"forge": {}},
                "package": {"name": {}},
            },
        },
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.installed_declaration",
        lambda name: fake_decl if name == "demo_ext" else None,
    )

    fake_bin_dir = tmp_path / "tbin"
    fake_bin_dir.mkdir()
    fake_exe = _write_fake_tool(fake_bin_dir, "demo-bin", "bare-ok")
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _r: {
            "demo_tool": SimpleNamespace(
                version="2.0",
                entry_points=("demo-bin",),
                paths=(str(fake_bin_dir),),
                tool_dir="",
            )
        },
    )
    monkeypatch.setattr(
        "livery.workshop._tools.try_deployed_tool",
        lambda _r, t, b="": fake_exe if t == "demo_tool" else None,
    )
    monkeypatch.setattr(
        "livery.workshop._tools.materialise",
        lambda _r, _names: None,
    )
    monkeypatch.setattr(
        "livery.workshop._quality.fix_files",
        lambda _paths, safe=True: None,
    )

    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(Edge(path="packages/dep", kind="runtime", floor="0.1.0"),),
    )
    rec = StepRecord(
        phase="build",
        step="demo",
        run=lambda _ctx: None,
        extension="demo_ext",
        reads=("isolated",),
        provides=(("out-p", "path"),),
        options=(Option(name="strict", kind="bool", default=False, doc="strict"),),
    )

    local_s = git.Series("local/s", window=5, ci_only=False, local=True)
    ci_only_s = git.Series("ci/s", window=5, ci_only=True, local=False)
    git.call(root, "init", "-b", "main")
    monkeypatch.setattr(
        "livery.workshop._series.declared",
        lambda _r: (local_s, ci_only_s),
    )

    with _sdk_host.bind_workshop_host(
        root, extension="demo_ext", scoped_packages=(pkg,), offline=True
    ) as host:
        assert host.allowed_tools is not None and "extra-bin" in host.allowed_tools
        assert "demo-bin" in host.allowed_tools
        cfg = host.scoped_config(package=pkg, record=rec, include_all_root=False)
        assert cfg["forge"]["kind"] == "github"
        assert cfg["package"]["name"] == "alpha"
        res_bare = sdk.exec(ExecRequest(("demo-bin",)))
        assert res_bare.exit_code == 0
        assert sdk.answer("workshop.materialise-tool:demo_tool") == str(fake_exe)
        assert sdk.answer("workshop.materialise-tool:missing") is None
        assert sdk.answer("workshop.fix-files", "packages/alpha/src/main.c") is True
        sdk.write_series("local/s", {"r": {"v": 9}}, message="local put")
        assert sdk.read_series("local/s")[0]["v"] == 9

    with sdk.bind_host(host, store_write=("ci/s",)):
        bare = tmp_path / "ci_origin.git"
        git.call(tmp_path, "init", "--bare", str(bare))
        git.call(root, "remote", "add", "origin", str(bare))
        host.offline = False
        monkeypatch.setattr("livery.workshop._series.declared", lambda _r: (ci_only_s,))
        monkeypatch.setattr(
            "livery.workshop._ci_context.state_store",
            lambda _r: git.StateStore(
                root, in_ci=False, identity=("T", "t@e"), snapshot_variable="S"
            ),
        )
        with pytest.raises(SdkError):
            sdk.write_series("ci/s", {"r": {"v": 1}}, message="refused ci_only")

    ctx = PhaseContext(
        root=root,
        packages=(pkg,),
        package=pkg,
        phase="build",
        step="build.demo",
        selection=("src/main.c",),
        _given={"build": {"isolated": True}},
        _steps={"build.demo": rec},
    )
    _sdk_host.invoke_step_body(
        ctx,
        rec,
        lambda step: {
            "provides": {"out-p": "packages/alpha/p.txt"},
            "leg_files": {"l.json": {"a": 1}},
        },
    )
    assert ctx.result("out-p") == root / "packages/alpha/p.txt"
    with pytest.raises(Failed, match="map fail"):
        _sdk_host.invoke_step_body(
            ctx, rec, lambda step: {"status": "failed", "message": "map fail"}
        )

    # Inactive registry/publisher ecosystem answers and link/local piece branches
    inactive_ref = cast(
        "Reference", lambda _req: ActionResult(ok=True, data={"active": False})
    )
    reg_s = QuerySpec(name="registry", level="package", combine="single")
    assert (
        _sdk_host.invoke_ecosystem_query_answer(
            "",
            reg_s,
            _sdk_host.EcosystemQueryAnswer(action=inactive_ref, query="registry"),
            pkg,
        )
        is None
    )
    iso_s = QuerySpec(name="publish.isolated", level="package", combine="single")
    assert (
        _sdk_host.invoke_ecosystem_query_answer(
            "",
            iso_s,
            _sdk_host.EcosystemQueryAnswer(
                action=inactive_ref, query="publish.isolated"
            ),
            pkg,
        )
        is None
    )

    lock_link = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "packages/web": {
                    "name": "@acme/web",
                    "version": "1.2.3",
                    "link": True,
                    "resolved": "packages/web-target",
                },
                "packages/web-target": {
                    "version": "1.2.3",
                    "dependencies": {" sub ": "1"},
                },
            },
        }
    ).encode("utf-8")
    assert (
        len(
            _sdk_host._digest_npm_package_lock(
                root, "package-lock.json", "@acme/web", lock_link
            )
        )
        == 64
    )
    conan_local = json.dumps(
        {
            "graph_lock": {
                "nodes": {
                    "0": {"ref": "mylib/1.2.3#abc", "path": "conanfile.py"},
                }
            }
        }
    ).encode("utf-8")
    assert (
        len(_sdk_host._digest_conan_lock(root, "conan.lock", "mylib", conan_local))
        == 64
    )
    assert (
        len(_sdk_host._digest_conan_lock(root, "conan.lock", "absent", conan_local))
        == 64
    )


def test_sdk_host_cbor_package_info_tools_and_exec_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import dataclass
    from types import SimpleNamespace

    @dataclass
    class _SampleDC:
        label: str
        _hidden: str = "secret"

    root = _init_minimal_workspace(tmp_path)
    assert _sdk_host._to_cbor_data(_SampleDC("hi"), root) == {"label": "hi"}
    assert _sdk_host._to_cbor_data(SimpleNamespace(a=1, _priv=2), root) == {"a": 1}

    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
        extensions=("python",),
    )
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda subject, q: "1.2.3" if not isinstance(subject, Path) else ("cc",),
    )
    info = _sdk_host.package_to_info(root, pkg, include_version=True)
    assert info.version == "1.2.3"

    # Reentrant guard and exception fallbacks in package_to_info
    _sdk_host._PKG_INFO_GUARD.active = {(str(root), "packages/alpha")}
    try:
        re_info = _sdk_host.package_to_info(root, pkg, include_version=True)
        assert re_info.version == ""
        assert re_info.extensions == ("python",)
    finally:
        _sdk_host._PKG_INFO_GUARD.active.clear()

    def _boom(*_a: object, **_kw: object) -> object:
        raise OSError("boom")

    monkeypatch.setattr("livery.workshop._composition.extension_set", _boom)
    monkeypatch.setattr("livery.workshop._queries.answer", _boom)
    fb_info = _sdk_host.package_to_info(root, pkg, include_version=True)
    assert fb_info.extensions == ("python",)
    assert fb_info.version == ""

    # _extension_declared_contract_keys, _extension_capabilities, _binary_to_tool_name
    assert _sdk_host._extension_declared_contract_keys("") == (
        frozenset(),
        frozenset(),
    )
    assert _sdk_host._extension_declared_contract_keys("nonexistent_xyz") == (
        frozenset(),
        frozenset(),
    )
    assert _sdk_host._extension_capabilities("nonexistent_xyz") == (
        frozenset(),
        frozenset(),
    )
    assert _sdk_host._extension_allowed_tools(root, "", ()) is None
    assert _sdk_host._binary_to_tool_name("my-tool.exe", {"my_tool"}, {}) == "my_tool"
    assert _sdk_host._binary_to_tool_name("my-tool", {"my-tool"}, {}) == "my-tool"
    assert (
        _sdk_host._binary_to_tool_name("sub-bin", {"suite"}, {"suite": ("sub-bin",)})
        == "suite"
    )
    assert _sdk_host._binary_to_tool_name("unknown", set(), {}) == "unknown"

    monkeypatch.setattr("livery.workshop._tools.tool_receipts", _boom)
    assert _sdk_host._receipt_binaries_map(root) == {}
    allowed = _sdk_host._extension_allowed_tools(
        root, "unknown_ext", ("bad requirement @ 1.0",), scoped_packages=(pkg,)
    )
    assert allowed is not None and "bad requirement" in allowed


def test_sdk_host_builtin_queries_release_assets_and_exec_tool_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import base64
    from types import SimpleNamespace

    from livery.forge import ForgeError

    root = _init_minimal_workspace(tmp_path)
    git.call(root, "init", "-b", "main")
    git.call(root, "config", "user.name", "Test")
    git.call(root, "config", "user.email", "test@example.com")
    git.call(root, "config", "commit.gpgsign", "false")
    git.call(root, "add", ".")
    git.call(root, "commit", "-m", "init")

    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
    )

    monkeypatch.setattr(
        "livery.workshop._publish.discover_release",
        lambda _where, _ref: [(pkg, "0.4.0")],
    )
    monkeypatch.setattr(
        "livery.workshop._dependencies.dependencies_cooldown",
        lambda _r: "7d",
    )
    content_dir = tmp_path / "shipped_ext"
    (content_dir / "skills" / "demo-skill").mkdir(parents=True)
    (content_dir / "skills" / ".hidden").mkdir()
    (content_dir / "hooks").mkdir()
    (content_dir / "hooks" / "hook.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (content_dir / "settings.json").write_text('{"ok": true}\n', encoding="utf-8")
    (content_dir / "hooks.json").write_text('{"hooks": []}\n', encoding="utf-8")
    monkeypatch.setattr(
        "livery.workshop._extensions.shipped_content",
        lambda _r: (("demo", content_dir),),
    )
    monkeypatch.setattr(
        "livery.workshop._steps.step_extensions",
        lambda _s: ("python",),
    )
    monkeypatch.setattr(
        "livery.workshop._steps.step_option",
        lambda _s, _p, _o: ["extra"],
    )
    monkeypatch.setattr(
        "livery.workshop._lifecycle.build_release",
        lambda p, _w, epoch=0: p.directory / f"dist-{epoch}",
    )
    monkeypatch.setattr(
        "livery.workshop._release_store.upload_release_assets",
        lambda *_a, **_kw: True,
    )
    monkeypatch.setattr(
        "livery.workshop._release_store.restore_release_assets",
        lambda *_a, **_kw: [tmp_path / "restored.tgz"],
    )
    monkeypatch.setattr(
        "livery.workshop._release_store.ReleaseRegistry",
        lambda *_a, **_kw: SimpleNamespace(versions=lambda _n: ("0.1.0", "0.2.0")),
    )
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _r: {
            "python3": SimpleNamespace(
                version="3.14",
                kind="store",
                source="store",
                stamped_path="",
                mode="copy",
                paths=(),
                env={"K": "V"},
                tool_dir="",
                entry_points=(),
            )
        },
    )
    monkeypatch.setattr(
        "livery.workshop._tools.locked_tool_versions",
        lambda _r: {"git": "2.45.0"},
    )
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda _s, _q: {"python3": lambda _root, _pkgs: {"INJECTED_VAR": "hello-env"}},
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge",
        lambda _r: SimpleNamespace(token="lane-tok-123"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository",
        lambda _r: SimpleNamespace(
            pr=SimpleNamespace(
                get=lambda _n: (_ for _ in ()).throw(ForgeError("not found"))
            )
        ),
    )

    with _sdk_host.bind_workshop_host(
        root, scoped_packages=(pkg,), allowed_tools=("python3", "git"), offline=True
    ) as host:
        host.log("error", "fatal msg")
        res = sdk.exec(
            ExecRequest(
                (
                    "python3",
                    "-c",
                    (
                        "import os, sys; sys.stdout.write("
                        "os.environ.get('INJECTED_VAR','') + ':' + "
                        "os.environ.get('DROP_ME','gone'))"
                    ),
                ),
                cwd="packages/alpha",
                env={"DROP_ME": "\x00"},
            )
        )
        assert res.stdout_text == "hello-env:gone"
        git_res = sdk.exec(ExecRequest(("git", "status", "--porcelain")))
        assert git_res.exit_code == 0
        assert host.recorder.native_tool_versions.get("git") == "2.45.0"

        assert sdk.answer("workshop.contract", "packages/alpha")["name"] == "alpha"
        f_info = sdk.answer("workshop.forge-info", "probe-rate-limit")
        assert f_info["rate_limited"] is False
        plan = sdk.answer("workshop.release-plan:HEAD")
        assert len(plan) == 1 and plan[0]["version"] == "0.4.0"
        epoch_info = sdk.answer("workshop.git-head-epoch")
        assert len(epoch_info["sha"]) == 40 and epoch_info["epoch"] > 0
        cutoff = sdk.answer(
            "workshop.dependencies-cooldown-cutoff", "2026-12-31T12:00:00+00:00"
        )
        assert cutoff.endswith("Z")
        shipped = sdk.answer("workshop.shipped-content")
        assert shipped[0]["skills"][0]["name"] == "demo-skill"
        assert "settings.json" in shipped[0]["config_files"]
        assert sdk.answer("workshop.step-extensions:docs.mkdocstrings") == ["python"]
        assert sdk.answer(
            "workshop.step-option:docs.mkdocstrings:paths", "packages/alpha"
        ) == ["extra"]
        assert (
            sdk.answer("workshop.step-option:docs.mkdocstrings:paths", "packages/none")
            is None
        )
        recs = sdk.answer("workshop.tool-receipts")
        assert recs["python3"]["version"] == "3.14"
        assert sdk.answer("workshop.build-release:99", "packages/missing") == ""
        assert sdk.answer("workshop.build-release:99", "packages/alpha").endswith(
            "dist-99"
        )

        up_b64 = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "package": "packages/alpha",
                    "package_name": "alpha",
                    "version": "0.1.0",
                    "files": [str(tmp_path / "a.tgz")],
                    "body": "notes",
                    "content_types": {"a.tgz": "application/gzip"},
                }
            ).encode("utf-8")
        ).decode("ascii")
        assert sdk.answer(f"workshop.release-assets:upload:{up_b64}") is True

        res_b64 = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "kind": "conan",
                    "package_name": "alpha",
                    "version": "0.1.0",
                    "dest": str(tmp_path),
                    "wanted_names": ["a.tgz"],
                }
            ).encode("utf-8")
        ).decode("ascii")
        assert sdk.answer(f"workshop.release-assets:restore:{res_b64}") == [
            str(tmp_path / "restored.tgz")
        ]

        ver_b64 = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "name": "alpha",
                    "target": {"kind": "conan", "releases": True},
                }
            ).encode("utf-8")
        ).decode("ascii")
        assert sdk.answer(f"workshop.release-versions:{ver_b64}") == [
            "0.1.0",
            "0.2.0",
        ]
        with pytest.raises(Failed):
            sdk.answer("workshop.undeployed:missing_xyz")

    assert "[error] fatal msg" in capsys.readouterr().err


def test_sdk_host_normalizers_detect_rules_proxies_and_ecosystem_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from typing import cast

    from livery.workshop._declaration import DeclaredOutput
    from livery.workshop._destinations import DeployResult
    from livery.workshop._queries import QuerySpec
    from livery.workshop_sdk import ActionRequest, ActionResult

    root = _init_minimal_workspace(tmp_path)
    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
        publish=False,
    )

    # _extract_dotted and _eval_detect_rule negative & composite branches
    assert _sdk_host._extract_dotted({"a.b": {"c": 7}}, "a.b.c") == (True, 7)
    assert _sdk_host._extract_dotted({"a": 1}, "a.b") == (False, None)
    assert _sdk_host._extract_dotted({"a": {"x": 1}}, "a.y.z") == (False, None)

    empty_dir = tmp_path / "empty_pkg"
    empty_dir.mkdir()
    for bad_rule in (
        {"json-has-key": ["missing.json", "k"]},
        {"toml-equals": ["missing.toml", "k", "v"]},
        {"build-requires": ["x"]},
        {"build-manifest": "missing.toml", "build-requires": ["x"]},
        {"build-manifest": "pyproject.toml", "build-backend-prefixes": ["sk"]},
    ):
        assert _sdk_host.compile_package_detector(root, bad_rule)(empty_dir) is False

    (empty_dir / "arr.json").write_text("[1, 2]", encoding="utf-8")
    (empty_dir / "bad.toml").write_text("x = [\n", encoding="utf-8")
    (empty_dir / "no_bs.toml").write_text('[project]\nname = "p"\n', encoding="utf-8")
    assert (
        _sdk_host.compile_package_detector(root, {"json-has-key": ["arr.json", "k"]})(
            empty_dir
        )
        is False
    )
    assert (
        _sdk_host.compile_package_detector(
            root, {"toml-equals": ["bad.toml", "k", "v"]}
        )(empty_dir)
        is False
    )
    assert (
        _sdk_host.compile_package_detector(
            root, {"toml-equals": ["no_bs.toml", "project.name", "other"]}
        )(empty_dir)
        is False
    )
    assert (
        _sdk_host.compile_package_detector(
            root, {"build-manifest": "bad.toml", "build-requires": ["x"]}
        )(empty_dir)
        is False
    )
    assert (
        _sdk_host.compile_package_detector(
            root, {"build-manifest": "no_bs.toml", "build-requires": ["x"]}
        )(empty_dir)
        is False
    )

    # Fold error branches and strip_c_comments escapes / char literals / multiline
    with pytest.raises(ValueError, match="non-numeric"):
        _sdk_host._fold_sum_counts_builtin([{"k": True}])
    with pytest.raises(ValueError, match="expected list"):
        _sdk_host._fold_concat_lists_builtin([{"k": "not-list"}])
    with pytest.raises(ValueError, match=r"unknown declarative graph\.piece-digesters"):
        _sdk_host.normalize_query_answer(
            "graph.piece-digesters", {".x": "bogus"}, subject=root
        )
    stripped = _sdk_host.strip_c_comments(
        b'const char *s = "a\\"//not-comment"; char c = \'/\'; /* multi\nline */\n'
    )
    assert b"//not-comment" in stripped and b"multi" not in stripped

    # normalize_query_answer proxies and passthroughs
    pr = PartRule(part="tests", directories=("tests",))
    assert _sdk_host.normalize_query_answer("graph.part-rules", [pr], subject=root) == (
        pr,
    )
    custom_fold = lambda shards: {"n": len(shards)}  # noqa: E731
    assert cast(
        "dict[str, Any]",
        _sdk_host.normalize_query_answer(
            "ci.fold", {"f.json": custom_fold}, subject=root
        ),
    )["f.json"]([{}, {}]) == {"n": 2}
    s_inst = git.Series("m", window=1, ci_only=False)
    s_norm = cast(
        "tuple[Any, ...]",
        _sdk_host.normalize_query_answer(
            "store.series",
            [s_inst, {"name": "k", "keyed": True, "keys": ["a", "b"]}],
            subject=root,
        ),
    )
    assert s_norm[0] is s_inst and isinstance(s_norm[1], git.Keyed)
    assert (
        _sdk_host.normalize_query_answer(
            "package.identity", {"name": "  "}, subject=pkg
        )
        is None
    )
    me = ManifestEdge(target="packages/x", kind="runtime")
    assert _sdk_host.normalize_query_answer(
        "graph.manifest-edges", [me], subject=pkg
    ) == (me,)
    assert _sdk_host.normalize_query_answer("compile-commands", "", subject=pkg) is None
    abs_cc = tmp_path / "cc.json"
    assert (
        _sdk_host.normalize_query_answer("compile-commands", str(abs_cc), subject=pkg)
        == abs_cc
    )
    assert (
        _sdk_host.normalize_query_answer(
            "compile-commands", "packages/alpha/cc.json", subject=pkg
        )
        == root / "packages/alpha/cc.json"
    )
    assert _sdk_host.normalize_query_answer(
        "version-files", [abs_cc, str(abs_cc)], subject=pkg
    ) == (abs_cc, abs_cc)

    det_outside = cast(
        "Any",
        _sdk_host.normalize_query_answer(
            "package.detect", lambda relpath: relpath == "empty_pkg", subject=root
        ),
    )
    assert det_outside(empty_dir) is True

    # Bound writer and registry proxies (both unbound and bound invocations)
    writers = cast(
        "tuple[Any, ...]",
        _sdk_host.normalize_query_answer(
            "requirement-writers",
            [lambda: sdk.is_host_bound()],
            subject=pkg,
        ),
    )
    assert writers[0]() is True
    with _sdk_host.bind_workshop_host(root):
        assert writers[0]() is True

    reg_proxy = cast(
        "Any",
        _sdk_host.normalize_query_answer(
            "registry",
            SimpleNamespace(versions=lambda name: (name, str(sdk.is_host_bound()))),
            subject=pkg,
        ),
    )
    assert reg_proxy.versions("p") == ("p", "True")
    with _sdk_host.bind_workshop_host(root):
        assert reg_proxy.versions("p") == ("p", "True")

    # invoke_query_reference 0-arg, config-arg, target-arg, legacy root-arg
    ws_q = QuerySpec(name="custom", level="workspace", combine="single")
    assert (
        _sdk_host.invoke_query_reference("", ws_q, cast("Reference", lambda: 42), root)
        == 42
    )
    assert isinstance(
        _sdk_host.invoke_query_reference(
            "", ws_q, cast("Reference", lambda config: config), root
        ),
        dict,
    )
    assert (
        _sdk_host.invoke_query_reference(
            "", ws_q, cast("Reference", lambda target: target), root
        )
        == "."
    )
    assert (
        _sdk_host.invoke_query_reference(
            "", ws_q, cast("Reference", lambda ws_root: ws_root == root), root
        )
        is True
    )

    # invoke_fragment_render str/root & invoke_deploy_provider legacy 2-arg + fallback
    f_str = DeclaredOutput("s.txt", cast("Reference", lambda r: f"root={r.name}"))
    assert _sdk_host.invoke_fragment_render("", f_str, root) == f"root={root.name}"
    f_map_str = DeclaredOutput("d/", cast("Reference", lambda: {"x.txt": "plain"}))
    assert _sdk_host.invoke_fragment_render("", f_map_str, root) == {"x.txt": "plain"}

    item = ResolvedDestination(
        name="s",
        kind="site",
        path="dist",
        declared_provider="p",
        effective_provider="p",
        mode="normal",
    )
    spec = DestinationProviderSpec(name="p", kind="site", extension="", main="m:f")
    direct_dr = DeployResult(target_name="s", kind="site", provider="p", mode="normal")
    assert (
        _sdk_host.invoke_deploy_provider(
            root, item, spec, lambda _r, _i, *, dry_run=False: direct_dr
        )
        is direct_dr
    )
    fb_dr = _sdk_host.invoke_deploy_provider(
        root, item, spec, lambda _t, *, dry_run=False: None
    )
    assert fb_dr.target_name == "s"

    # Ecosystem adapters: publish=False, written relpath, None written, releases reg
    monkeypatch.setattr(
        "livery.workshop._registries.registry",
        lambda _r, _e: SimpleNamespace(kind="demo", releases=True),
    )
    monkeypatch.setattr(
        "livery.workshop._release_store.ReleaseRegistry",
        lambda _r, target: SimpleNamespace(versions=lambda _n: ("9.9.9",)),
    )

    mode = {"step": "written"}

    def _eco(req: ActionRequest) -> ActionResult:
        if req.action == "requirement.write":
            if mode["step"] == "written":
                return ActionResult(ok=True, data={"written": "packages/alpha/w.txt"})
            return ActionResult(ok=True)
        if req.action == "registry.probe":
            return ActionResult(
                ok=True,
                data={
                    "active": True,
                    "ecosystem": "demo",
                    "target": {"releases": True},
                },
            )
        return ActionResult(ok=True, data={"has_reference": True, "publishable": True})

    eco_ref = cast("Reference", _eco)
    rw_fn = _sdk_host.make_ecosystem_query_adapter("", eco_ref, "requirement-writers")
    assert rw_fn is not None
    (w_cb,) = rw_fn(pkg)
    assert w_cb(pkg, pkg, "0.1.0") == root / "packages/alpha/w.txt"
    mode["step"] = "none"
    assert w_cb(pkg, pkg, "0.1.0") is None

    reg_fn = _sdk_host.make_ecosystem_query_adapter("", eco_ref, "registry")
    assert reg_fn is not None
    rel_reg = reg_fn(pkg)
    assert rel_reg is not None and rel_reg.versions("alpha") == ("9.9.9",)

    iso_fn = _sdk_host.make_ecosystem_query_adapter("", eco_ref, "publish.isolated")
    assert iso_fn is not None
    iso_adapter = iso_fn(pkg)
    assert iso_adapter is not None and iso_adapter.is_publishable(pkg) is False


def test_sdk_host_remaining_error_and_digester_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from livery.forge import ForgeError

    root = _init_minimal_workspace(tmp_path)
    git.call(root, "init", "-b", "main")
    git.call(root, "config", "user.name", "Test")
    git.call(root, "config", "user.email", "test@example.com")
    git.call(root, "config", "commit.gpgsign", "false")
    git.call(root, "add", ".")
    git.call(root, "commit", "-m", "init")

    fake_exe = _write_fake_tool(tmp_path, "demo-bin")

    host = _sdk_host.WorkshopSdkHost(
        root=root,
        extension="",
        allowed_tools=None,
        offline=False,
    )

    # Sparse checkout ls-tree parsing in list_dir (tree, symlink, blob, malformed)
    monkeypatch.setattr("livery.workshop._packages.is_sparse_checkout", lambda _r: True)
    ls_out = (
        "badline\n"
        "040000 short\tbad\n"
        "040000 tree deadbeef -\tsparsedir\n"
        "120000 blob deadbeef 12\tsparselink\n"
        "100755 blob deadbeef 42\tsparsebin\n"
    )
    orig_git_call = git.call
    monkeypatch.setattr(
        git,
        "call",
        lambda cwd, *args, **kw: (
            SimpleNamespace(code=0, stdout=ls_out, stderr="")
            if args and args[0] == "ls-tree"
            else orig_git_call(cwd, *args, **kw)
        ),
    )
    with sdk.bind_host(host):
        listed = {e.name: e for e in sdk.list_dir(".")}
        assert listed["sparsedir"].kind == "dir"
        assert listed["sparselink"].kind == "symlink"
        assert listed["sparsebin"].executable is True

    # read_series exception fallbacks across remote_snapshot, fetched_snapshot, local
    remote_s = git.Series("rem/s", window=10, ci_only=False)
    monkeypatch.setattr("livery.workshop._series.declared", lambda _r: (remote_s,))
    monkeypatch.setattr(git, "has_remote", lambda _r, _n: True)

    def _raise_rt(*_a: object, **_kw: object) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(git, "remote_snapshot", _raise_rt)
    with sdk.bind_host(host, store_read=("rem/s",)):
        assert sdk.read_series("rem/s") == ()
        host.offline = True
        monkeypatch.setattr(git, "fetched_snapshot", _raise_rt)
        monkeypatch.setattr(git.Series, "rows", _raise_rt)
        assert sdk.read_series("rem/s") == ()

    # Builtin query error / contractless branches
    pkg = Package(
        directory=root / "packages" / "alpha",
        path="packages/alpha",
        name="alpha",
        depends=(),
    )
    monkeypatch.setattr(
        "livery.workshop._publish.discover_release", lambda _w, _ref: [(pkg, "1.0.0")]
    )
    monkeypatch.setattr(
        "livery.workshop.discover_release",
        lambda _w, _ref: [(pkg, "1.0.0")],
        raising=False,
    )
    monkeypatch.setattr(
        "livery.workshop._tools.try_deployed_tool", lambda *_a: fake_exe
    )

    def _raise_os(*_a: object, **_kw: object) -> Any:
        raise OSError("locked err")

    monkeypatch.setattr("livery.workshop._tools.locked_tool_versions", _raise_os)
    monkeypatch.setattr("livery.workshop._tools.tool_receipts", _raise_os)
    monkeypatch.setattr("livery.workshop._tokens.forge_token", lambda _k, _u: ("", ""))
    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_forge",
        lambda _r: (_ for _ in ()).throw(ForgeError("no forge")),
    )
    monkeypatch.setattr(git, "list_refs", _raise_rt)

    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\n[forge]\nkind = "github"\n', encoding="utf-8"
    )
    host.offline = False
    with sdk.bind_host(host):
        assert sdk.answer("workshop.tool-versions") == {}
        assert sdk.answer("workshop.tool-path:demo") == str(fake_exe)
        assert sdk.answer("workshop.forge-info")["lane_token"] == ""
        assert sdk.answer("workshop.trace-refs") == {}
        assert len(sdk.answer("workshop.release-plan", "packages/nocontract")) == 1
        (root / "workshop.toml").unlink()
        assert sdk.answer("workshop.contract") == {}
        assert sdk.answer("workshop.destinations") == []

    # Digesters: malformed, non-mapping, nested/top node_modules, v1 cycle, conan edges
    assert (
        len(
            _sdk_host._digest_npm_package_json(
                root, "package.json", "dependency-names", b"[]"
            )
        )
        == 64
    )
    assert (
        len(_sdk_host._digest_npm_package_lock(root, "package-lock.json", "x", b"{bad"))
        == 64
    )
    assert (
        len(_sdk_host._digest_npm_package_lock(root, "package-lock.json", "x", b"[]"))
        == 64
    )
    v3_lock = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "node_modules/foo": {
                    "version": "1.0.0",
                    "dependencies": {"bar": "1", "baz": "1", "bad": "1"},
                },
                "node_modules/foo/node_modules/bar": {
                    "version": "1.0.0",
                    "dependencies": {"foo": "1"},
                },
                "node_modules/baz": {"version": "2.0.0"},
                "node_modules/bad": "not-a-dict",
            },
        }
    ).encode("utf-8")
    assert (
        len(
            _sdk_host._digest_npm_package_lock(
                root, "package-lock.json", "foo", v3_lock
            )
        )
        == 64
    )
    assert (
        len(
            _sdk_host._digest_npm_package_lock(
                root, "package-lock.json", "nope", v3_lock
            )
        )
        == 64
    )
    v1_cycle = json.dumps(
        {
            "lockfileVersion": 1,
            "dependencies": {
                "a": {"version": "1", "requires": {"b": "1"}},
                "b": {"version": "1", "requires": {"a": "1"}},
            },
        }
    ).encode("utf-8")
    assert (
        len(
            _sdk_host._digest_npm_package_lock(root, "package-lock.json", "a", v1_cycle)
        )
        == 64
    )
    assert len(_sdk_host._digest_conan_lock(root, "conan.lock", "x", b"{bad")) == 64
    assert len(_sdk_host._digest_conan_lock(root, "conan.lock", "x", b"[]")) == 64
    conan_graph = json.dumps(
        {
            "graph_lock": {
                "nodes": {
                    "0": {
                        "ref": "pkg/1.0",
                        "path": "conanfile.py",
                        "requires": ["1", "2"],
                        "build_requires": ["0"],
                    },
                    "1": {"ref": "dep/2.0#rev"},
                    "2": "not-a-dict",
                }
            }
        }
    ).encode("utf-8")
    assert (
        len(_sdk_host._digest_conan_lock(root, "conan.lock", "pkg", conan_graph)) == 64
    )

    # Additional _sdk_host branches and _declaration per-host parsing
    monkeypatch.setattr(
        "livery.workshop._dependencies.dependencies_cooldown", lambda _r: ""
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\n', encoding="utf-8"
    )
    with sdk.bind_host(host):
        assert sdk.answer("workshop.dependencies-cooldown-cutoff") == ""
        assert host.exec_tool(ExecRequest((str(fake_exe),))).exit_code == 0

    assert _sdk_host._extension_allowed_tools(root, "", ("@1.0", "demo")) == frozenset(
        {"uv", *_sdk_host._BUILTIN_HOST_TOOLS, "demo"}
    )
    assert _sdk_host._extract_dotted({"a": 1}, "") == (True, {"a": 1})
    assert _sdk_host.extension_for_task_handle(object()) == ""
    assert _sdk_host.normalize_query_answer("package.detect", 123, subject=root) == 123

    ctx_dummy = PhaseContext(
        root=root, packages=(pkg,), package=pkg, phase="lint", step="lint.demo"
    )
    rec_dummy = StepRecord(
        phase="lint", step="demo", run=lambda _c: None, extension="demo"
    )
    _sdk_host._apply_step_return(
        ctx_dummy,
        rec_dummy,
        None,
        mark_unit_skipped=lambda: None,
        record_target_verdicts=lambda _v: None,
        leave_leg_file=lambda *_a: None,
    )
    _sdk_host._apply_step_return(
        ctx_dummy,
        rec_dummy,
        "unexpected",
        mark_unit_skipped=lambda: None,
        record_target_verdicts=lambda _v: None,
        leave_leg_file=lambda *_a: None,
    )

    direct_lock = json.dumps(
        {
            "lockfileVersion": 3,
            "packages": {
                "direct": {"version": "1.0.0"},
                "packages/sub": {"version": "1.0.0"},
            },
        }
    ).encode("utf-8")
    assert (
        len(
            _sdk_host._digest_npm_package_lock(
                root, "package-lock.json", "direct", direct_lock
            )
        )
        == 64
    )
    assert (
        len(
            _sdk_host._digest_npm_package_lock(
                root, "package-lock.json", "sub", direct_lock
            )
        )
        == 64
    )

    reader = _declaration._Reader(
        "demo",
        "livery.extensions.demo",
        tmp_path / "extension.toml",
        verify_symbols=False,
    )
    jc = reader.job(
        "pull-request",
        "demo-job",
        {
            "entries": ["echo hi"],
            "per-host": {
                "github-actions": {
                    "permissions": {"contents": "read"},
                    "artifact-paths": ["dist/**"],
                    "steps": [
                        {
                            "id": "s1",
                            "name": "Step 1",
                            "uses": "actions/checkout@v4",
                            "with": {"fetch-depth": "1"},
                            "env": {"K": "V"},
                        }
                    ],
                },
                "gitlab-ci": {"steps": [{"run": "true"}]},
                "gitea-actions": {"steps": [{"run": "true"}]},
            },
        },
        ("ci", "jobs"),
    )
    assert len(jc.job.per_host) == 3
    with pytest.raises(DeclarationError, match="unknown CI host"):
        reader.job(
            "pull-request",
            "bad-host",
            {"per-host": {"bogus-ci": {}}},
            ("ci", "jobs"),
        )
    jc_conc = reader.job(
        "pull-request",
        "conc-job",
        {
            "entries": ["echo hi"],
            "concurrency": {"group": "g1", "cancel-in-progress": True},
        },
        ("ci", "jobs"),
    )
    assert jc_conc.job.concurrency is not None
    with pytest.raises(DeclarationError, match="access"):
        reader.job("pull-request", "bad-acc", {"access": "bogus"}, ("ci", "jobs"))
    with pytest.raises(DeclarationError, match="unknown CI host"):
        reader.job("pull-request", "bad-hlist", {"hosts": ["bogus"]}, ("ci", "jobs"))
    with pytest.raises(DeclarationError, match="non-empty"):
        reader.job(
            "pull-request", "bad-conc", {"concurrency": {"group": ""}}, ("ci", "jobs")
        )
    decl_path = tmp_path / "extension.toml"
    with pytest.raises(DeclarationError, match="values"):
        _declaration._keys(
            "root", {"k": {"types": ["str"], "values": "bad"}}, (), decl_path
        )
    with pytest.raises(DeclarationError, match="inheritable is a bool"):
        _declaration._keys(
            "package", {"k": {"types": ["str"], "inheritable": "bad"}}, (), decl_path
        )
    with pytest.raises(DeclarationError, match="applies only"):
        _declaration._keys(
            "root", {"k": {"types": ["str"], "inheritable": True}}, (), decl_path
        )
    with pytest.raises(DeclarationError, match="not a key"):
        _declaration._keys("root", {"k": "bad"}, (), decl_path)
