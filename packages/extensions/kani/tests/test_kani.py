"""Tests and conformance suite for the ``kani`` extension."""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from importlib.metadata import distribution
from pathlib import Path

import pytest

from livery.extensions.kani import _steps
from livery.footman import Failed
from livery.toolroom import Home, Record, RecordError, Store, StoreError, resolve
from livery.workshop import Package, PhaseContext, store_home
from livery.workshop import _steps as registry
from livery.workshop._extensions import (
    declaration,
    mount_extensions,
    register_declared,
    shipping_distribution,
)
from livery.workshop._sdk_host import (
    WorkshopSdkHost,
    bind_workshop_host,
    invoke_step_body,
)
from livery.workshop._steps import StepRecord, steps_by_name, tools_for
from livery.workshop.testing import CLAUSES, Clause, Subject
from livery.workshop_sdk import ExecRequest, ExecResult, bind_host
from livery.workshop_sdk.testing import MemoryHost

REPO_ROOT = Path(__file__).resolve().parents[4]

CONTRACT = """\
[workspace]
name = "acme"
description = "Acme Rust workspace."
namespace = "acme"
authors = [{ name = "Acme", email = "dev@acme.test" }]
copyright-year = "2026"
"""


@pytest.fixture
def registered() -> Iterator[tuple[StepRecord, ...]]:
    """Register ``kani`` declared steps and restore the registry afterward."""
    state = registry.snapshot()
    found = declaration("kani")
    assert found is not None
    register_declared("kani", found.additions)
    try:
        yield tuple(
            record for record in steps_by_name().values() if record.extension == "kani"
        )
    finally:
        registry.restore(state)


def _try_provision_kani(root: Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    from livery.toolroom import Env, ToolReceipt

    repo_receipts = Env.for_project(REPO_ROOT).receipts()
    repo_kani = repo_receipts.get("kani")
    if repo_kani is not None and repo_kani.tool_dir:
        tool_dir = Path(repo_kani.tool_dir)
        if (tool_dir / "bin" / "cargo-kani").is_file():
            Env.for_project(root).write_receipts(
                {"kani": repo_kani}, host=repo_kani.host
            )
            monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
            return True
    home: Home = store_home()
    store = Store(home, offline=True)
    record = Record.load(
        REPO_ROOT / "packages" / "toolroom-registry" / "records" / "kani.jsonl"
    )
    try:
        deployment = resolve(record, "0.69.0", store.host)
    except RecordError:
        return False
    if deployment is None:
        return False
    try:
        ensured = store.supply("kani", record.kind, "0.69.0", deployment)
    except (StoreError, OSError):
        return False
    receipt = ToolReceipt(
        tool="kani",
        version="0.69.0",
        host=store.host,
        kind="download",
        mode="path",
        digest=str(deployment.digest()),
        tool_dir=str(ensured.tool_dir),
        paths=tuple(str(p) for p in ensured.paths),
        env=ensured.env,
        entry_points=tuple(deployment.entry_points),
        source="store",
        answered="",
        stamp=None,
    )
    Env.for_project(root).write_receipts({"kani": receipt}, host=store.host)
    monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
    return True


def _rust_member(root: Path, name: str = "core-rs", *, source: str = "") -> Package:
    pkg_dir = root / "packages" / name
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2024"\n'
        "[lints.rust]\n"
        "unexpected_cfgs = { level = \"warn\", check-cfg = ['cfg(kani)'] }\n",
        encoding="utf-8",
    )
    (pkg_dir / "src" / "lib.rs").write_text(
        source or "pub fn ok() -> i32 { 1 }\n", encoding="utf-8"
    )
    return Package(pkg_dir, f"packages/{name}", name, (), extensions=("rust",))


def test_distribution_metadata_and_declaration() -> None:
    found = {
        entry.name: entry.value
        for entry in distribution("livery-extensions-kani").entry_points
        if entry.group == "workshop.extensions"
    }
    assert found == {"kani": "livery.extensions.kani"}
    shipped = shipping_distribution("livery.extensions.kani")
    assert shipped is not None and shipped.name == "livery-extensions-kani"
    decl = declaration("kani")
    assert decl is not None
    assert decl.requires == ("rust",)
    assert decl.tools == ("kani@!windows",)


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_kani_conforms(clause: Clause, registered: tuple[StepRecord, ...]) -> None:
    assert {record.name for record in registered} == {"lint.kani"}
    subject = Subject(
        "livery.extensions.kani",
        sets=(("rust",),),
        steps=registered,
    )
    assert clause.judge(subject) == []


def test_unlisted_does_nothing_and_listed_mounts_lint_kani(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as footman_registry

    root = tmp_path / "ws"
    _rust_member(root)
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["rust"]\n', encoding="utf-8"
    )
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )

    state = registry.snapshot()
    try:
        with footman_registry.capture():
            assert mount_extensions(root) == ("cpp", "rust")
        assert "lint.kani" not in steps_by_name()

        (root / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["kani"]\n', encoding="utf-8"
        )
        with footman_registry.capture():
            assert mount_extensions(root) == ("cpp", "rust", "kani")
        record = steps_by_name()["lint.kani"]
        assert record.extension == "kani"
        assert record.platform_independent is False
        assert "kani@!windows" in {t for t, _ in tools_for(("rust",))}
    finally:
        registry.restore(state)


def _run_kani_step(ctx: PhaseContext) -> None:
    record = steps_by_name()["lint.kani"]
    invoke_step_body(ctx, record, _steps.kani_check)


def test_kani_check_skips_windows_empty_and_proofless_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["kani"]\n', encoding="utf-8"
    )
    pkg_no_src = Package(
        root / "packages" / "nosrc", "packages/nosrc", "nosrc", (), extensions=("rust",)
    )
    pkg_no_src.directory.mkdir(parents=True, exist_ok=True)
    (pkg_no_src.directory / "Cargo.toml").write_text(
        '[package]\nname = "nosrc"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    pkg_plain = _rust_member(root, "plain-rs")
    unreadable = pkg_plain.directory / "src" / "unreadable.rs"
    unreadable.mkdir()

    assert _steps._on_windows() is (sys.platform == "win32")
    monkeypatch.setattr(_steps, "_on_windows", lambda: True)
    _run_kani_step(PhaseContext(root=root, packages=(pkg_plain,)))

    monkeypatch.setattr(_steps, "_ci_run", lambda: None)
    monkeypatch.setattr(_steps, "_on_windows", lambda: False)
    _run_kani_step(PhaseContext(root=root, packages=()))
    assert _steps._package_has_kani_proofs(pkg_no_src) is False
    _run_kani_step(PhaseContext(root=root, packages=(pkg_no_src, pkg_plain)))

    assert _steps._on_linux() is (sys.platform == "linux")
    non_linux_ci = {
        "run_id": "1",
        "event": "pull_request",
        "ref": "refs/pull/1/merge",
        "head_ref": "",
    }
    monkeypatch.setattr(_steps, "_ci_run", lambda: non_linux_ci)
    monkeypatch.setattr(_steps, "_on_linux", lambda: False)
    _run_kani_step(PhaseContext(root=root, packages=(pkg_plain,)))


def test_in_ci_false_skips_the_proofs_in_ci_and_not_on_a_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["kani"]\n', encoding="utf-8"
    )
    proof = "#[cfg(kani)]\n#[kani::proof]\nfn proves() {}\n"
    default = _rust_member(root, "default-rs", source=proof)
    off = dataclasses.replace(
        _rust_member(root, "off-rs", source=proof),
        step_options=(("phases.lint.kani", (("in-ci", False),)),),
    )
    proved: list[tuple[str, ...]] = []

    def record(packages: Sequence[_steps._RustPkg]) -> tuple[str, ...]:
        proved.append(tuple(package.name for package in packages))
        return ()

    monkeypatch.setattr(_steps, "_crates_with_proofs", record)
    monkeypatch.setattr(_steps, "_on_windows", lambda: False)
    monkeypatch.setattr(_steps, "_on_linux", lambda: True)
    in_ci = {"run_id": "1", "event": "pull_request", "ref": "refs/pull/1/merge"}
    monkeypatch.setattr(_steps, "_ci_run", lambda: in_ci)
    _run_kani_step(PhaseContext(root=root, packages=(off,)))
    assert proved == []
    _run_kani_step(PhaseContext(root=root, packages=(default, off)))
    assert proved == [("default-rs",)]

    monkeypatch.setattr(_steps, "_ci_run", lambda: None)
    _run_kani_step(PhaseContext(root=root, packages=(off,)))
    assert proved[1:] == [("off-rs",)]


def test_kani_check_command_env_and_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["kani"]\n', encoding="utf-8"
    )
    pkg = _rust_member(
        root,
        "proof-rs",
        source=(
            "pub fn add(a: u8, b: u8) -> u16 { u16::from(a) + u16::from(b) }\n"
            "#[cfg(kani)]\n"
            "mod proofs {\n"
            "    #[kani::proof]\n"
            "    fn check_add() { assert!(super::add(1, 2) == 3); }\n"
            "}\n"
        ),
    )

    monkeypatch.setattr(_steps, "_ci_run", lambda: None)
    monkeypatch.setattr(_steps, "_on_windows", lambda: False)
    with pytest.raises(Failed, match="kani"):
        _run_kani_step(PhaseContext(root=root, packages=(pkg,)))

    fake_tool_dir = tmp_path / "kani-tool"
    fake_top_cargo_kani = fake_tool_dir / "cargo-kani"
    fake_cargo_kani = fake_tool_dir / "bin" / "cargo-kani"
    with bind_host(
        MemoryHost(
            answers={
                ("workshop.tool-path:kani:cargo-kani", "."): str(fake_top_cargo_kani)
            }
        )
    ):
        assert _steps._resolve_kani_paths(root) == (fake_top_cargo_kani, fake_tool_dir)
    with bind_host(
        MemoryHost(
            answers={("workshop.tool-path:kani:cargo-kani", "."): str(fake_cargo_kani)}
        )
    ):
        assert _steps._resolve_kani_paths(root) == (fake_cargo_kani, fake_tool_dir)

    monkeypatch.setattr(
        "livery.workshop._tools.try_deployed_tool",
        lambda _r, tool, binary="": fake_cargo_kani if tool == "kani" else None,
    )
    monkeypatch.setenv("RUSTC", "/ambient/rustc")
    monkeypatch.setenv("CARGO", "/ambient/cargo")
    monkeypatch.setenv("RUSTDOC", "/ambient/rustdoc")
    monkeypatch.setenv("RUSTUP_HOME", "/ambient/rustup")
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "stable")
    monkeypatch.setenv("RUSTFLAGS", "-Zallow-features=")
    monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", "-Zallow-features=")
    monkeypatch.setenv("RUSTC_BOOTSTRAP", "1")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    seen_cmds: list[list[str]] = []
    seen_envs: list[dict[str, str]] = []

    def fake_subproc(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        seen_cmds.append(list(argv))
        env = kwargs.get("env")
        assert isinstance(env, dict)
        seen_envs.append(dict(env))
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_subproc)

    _run_kani_step(PhaseContext(root=root, packages=(pkg,)))
    assert seen_cmds[-1] == [
        str(fake_cargo_kani),
        "--target-dir",
        str(root / ".workshop" / ".cache" / "kani"),
        "--output-format=terse",
        "--jobs",
        "-p",
        "proof-rs",
    ]
    env = seen_envs[-1]
    expected_prefix = os.pathsep.join(
        (
            str(fake_tool_dir / "toolchain" / "bin"),
            str(fake_tool_dir / "bin"),
            str(fake_tool_dir),
            "",
        )
    )
    assert env["PATH"].startswith(expected_prefix)
    assert env["CARGO_NET_OFFLINE"] == "true"
    for var in (
        "RUSTC",
        "CARGO",
        "RUSTDOC",
        "RUSTUP_HOME",
        "RUSTUP_TOOLCHAIN",
        "RUSTFLAGS",
        "CARGO_ENCODED_RUSTFLAGS",
        "RUSTC_BOOTSTRAP",
    ):
        assert var not in env

    monkeypatch.setenv("PATH", "")
    env_no_path = _steps._kani_env(fake_tool_dir)
    assert env_no_path["PATH"] == os.pathsep.join(
        (
            str(fake_tool_dir / "toolchain" / "bin"),
            str(fake_tool_dir / "bin"),
            str(fake_tool_dir),
        )
    )

    _run_kani_step(
        PhaseContext(
            root=root,
            packages=(pkg,),
            arguments=(
                "--package=proof-rs",
                "--target-dir",
                str(tmp_path / "custom"),
                "--output-format=regular",
                "-j",
                "2",
            ),
        )
    )
    assert seen_cmds[-1] == [
        str(fake_cargo_kani),
        "--package=proof-rs",
        "--target-dir",
        str(tmp_path / "custom"),
        "--output-format=regular",
        "-j",
        "2",
    ]

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 1, stdout=b"", stderr=b"VERIFICATION:- FAILED"
        ),
    )
    with pytest.raises(Failed, match="cargo kani exited 1"):
        _run_kani_step(PhaseContext(root=root, packages=(pkg,)))


def test_live_kani_pass_and_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    if not _try_provision_kani(root, monkeypatch):
        pytest.skip("kani 0.69.0 is not cached in the offline toolroom store")

    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["kani"]\n', encoding="utf-8"
    )
    pkg = _rust_member(
        root,
        "proof-rs",
        source=(
            "pub fn double(x: u8) -> u16 { u16::from(x) * 2 }\n"
            "#[cfg(kani)]\n"
            "mod proofs {\n"
            "    #[kani::proof]\n"
            "    fn check_double() {\n"
            "        let x: u8 = kani::any();\n"
            "        assert!(super::double(x) <= 510);\n"
            "    }\n"
            "}\n"
        ),
    )
    (root / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = ["packages/proof-rs"]\n',
        encoding="utf-8",
    )
    ctx = PhaseContext(root=root, packages=(pkg,))
    monkeypatch.setattr(_steps, "_ci_run", lambda: None)
    _run_kani_step(ctx)

    (pkg.directory / "src" / "lib.rs").write_text(
        "pub fn double(x: u8) -> u16 { u16::from(x) * 2 }\n"
        "#[cfg(kani)]\n"
        "mod proofs {\n"
        "    #[kani::proof]\n"
        "    fn check_double() {\n"
        "        let x: u8 = kani::any();\n"
        "        assert!(super::double(x) < 100);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="cargo kani exited"):
        _run_kani_step(ctx)


def test_ci_changed_paths_and_crate_narrowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["kani"]\n', encoding="utf-8"
    )
    for var in ("GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_EVENT_NAME", "GITLAB_CI"):
        monkeypatch.delenv(var, raising=False)
    with bind_workshop_host(root, extension="kani"):
        assert _steps._ci_run() is None
        assert _steps._ci_changes() is None
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        assert _steps._ci_run() is None
        monkeypatch.setenv("GITHUB_RUN_ID", "42")
        found_run = _steps._ci_run()
        assert found_run is not None and found_run["run_id"] == "42"
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    base_pkg = _rust_member(root, "base-rs")
    other_pkg = _rust_member(root, "other-rs")
    proof_pkg = _rust_member(
        root,
        "proof-rs",
        source=(
            "pub fn add(a: u8, b: u8) -> u16 { u16::from(a) + u16::from(b) }\n"
            "#[cfg(kani)]\n"
            "mod proofs {\n"
            "    #[kani::proof]\n"
            "    fn check_add() { assert!(super::add(1, 2) == 3); }\n"
            "}\n"
        ),
    )
    (proof_pkg.directory / "Cargo.toml").write_text(
        '[package]\nname = "proof-rs"\nversion = "0.1.0"\nedition = "2024"\n'
        '[dependencies]\nbase-rs = { path = "../base-rs" }\n',
        encoding="utf-8",
    )
    packages = (base_pkg, other_pkg, proof_pkg)
    ctx = PhaseContext(root=root, packages=packages)

    pr_run = {
        "run_id": "10",
        "event": "pull_request",
        "ref": "refs/pull/10/merge",
        "head_ref": "",
    }
    queue_run = {
        "run_id": "11",
        "event": "push",
        "ref": "refs/heads/livery-queue/batch-1",
        "head_ref": "livery-queue/batch-1",
    }
    main_run = {
        "run_id": "12",
        "event": "push",
        "ref": "refs/heads/main",
        "head_ref": "",
    }
    dispatch_run = {
        "run_id": "13",
        "event": "workflow_dispatch",
        "ref": "refs/heads/main",
        "head_ref": "",
    }

    assert _steps._ci_changed_paths("", None) is None
    assert _steps._ci_changed_paths("audit", pr_run) is None
    assert _steps._ci_changed_paths("scheduled", pr_run) is None

    monkeypatch.setattr(
        _steps,
        "_ci_changes",
        lambda: ("packages/strongroom/a.py",),
    )
    assert _steps._ci_changed_paths("", pr_run) == ("packages/strongroom/a.py",)
    monkeypatch.setattr(_steps, "_ci_changes", lambda: None)
    assert _steps._ci_changed_paths("", pr_run) is None

    with bind_host(
        MemoryHost(answers={("workshop.ci-context", "."): {"is_queue_branch": False}})
    ):
        assert _steps._ci_changed_paths("", main_run) is None
        assert _steps._ci_changed_paths("", dispatch_run) is None

    with bind_host(
        MemoryHost(
            answers={("workshop.ci-context", "."): {"is_queue_branch": True}},
            exec_handler=lambda _req: ExecResult(1, stderr=b"offline"),
        )
    ):
        assert _steps._ci_changed_paths("", queue_run) is None

    with bind_host(
        MemoryHost(
            answers={("workshop.ci-context", "."): {"is_queue_branch": True}},
            exec_handler=lambda req: ExecResult(0 if req.argv[1] == "fetch" else 1),
        )
    ):
        assert _steps._ci_changed_paths("", queue_run) is None

    with bind_host(
        MemoryHost(
            answers={("workshop.ci-context", "."): {"is_queue_branch": True}},
            exec_handler=lambda req: ExecResult(
                0,
                stdout=(
                    b""
                    if req.argv[1] == "fetch"
                    else b".workshop/meta\npackages/foo/a.py\n\n"
                ),
            ),
        )
    ):
        assert _steps._ci_changed_paths("", queue_run) == ("packages/foo/a.py",)

    crates = ("proof-rs",)
    assert _steps._narrow_crates(root, packages, crates, ()) == ()
    assert _steps._narrow_crates(root, packages, crates, ("Cargo.lock",)) == crates
    assert (
        _steps._narrow_crates(
            root, packages, crates, ("packages/extensions/kani/src/x.py",)
        )
        == crates
    )
    empty_pkg = Package(
        root / "packages" / "no-cargo",
        "packages/no-cargo",
        "no-cargo",
        (),
        extensions=("rust",),
    )
    assert (
        _steps._narrow_crates(root, (empty_pkg,), crates, ("packages/x.py",)) == crates
    )
    assert (
        _steps._narrow_crates(
            root, packages, crates, ("packages/strongroom/src/x.py", "notes/plan.md")
        )
        == ()
    )
    assert (
        _steps._narrow_crates(root, packages, crates, ("packages/other-rs/src/lib.rs",))
        == ()
    )
    assert (
        _steps._narrow_crates(root, packages, crates, ("packages/base-rs/src/lib.rs",))
        == crates
    )
    assert (
        _steps._narrow_crates(root, packages, crates, ("packages/proof-rs",)) == crates
    )

    # End-to-end kani_check on Linux CI: skips on non-Rust diff, runs on Rust diff.
    fake_cargo_kani = tmp_path / "kani-tool" / "bin" / "cargo-kani"
    seen_cmds: list[list[str]] = []

    def _capture_exec(_self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        seen_cmds.append(list(req.argv))
        return ExecResult(0)

    monkeypatch.setattr(_steps, "_ci_run", lambda: pr_run)
    monkeypatch.setattr(_steps, "_on_windows", lambda: False)
    monkeypatch.setattr(_steps, "_on_linux", lambda: True)
    monkeypatch.setattr(
        "livery.workshop._tools.try_deployed_tool",
        lambda _r, tool, binary="": fake_cargo_kani if tool == "kani" else None,
    )
    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _capture_exec)

    monkeypatch.setattr(
        _steps,
        "_ci_changes",
        lambda: ("packages/strongroom/src/lib.py",),
    )
    _run_kani_step(ctx)
    assert seen_cmds == []

    monkeypatch.setattr(
        _steps,
        "_ci_changes",
        lambda: ("packages/proof-rs/src/lib.rs",),
    )
    _run_kani_step(ctx)
    assert seen_cmds == [
        [
            str(fake_cargo_kani),
            "--target-dir",
            str(root / ".workshop" / ".cache" / "kani"),
            "--output-format=terse",
            "--jobs",
            "-p",
            "proof-rs",
        ]
    ]
