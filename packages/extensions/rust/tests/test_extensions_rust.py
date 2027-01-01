"""The rust extension: refusals first, then conformance, categories, and receipts."""

from __future__ import annotations

import importlib.metadata
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.rust as rust
import livery.footman as footman
from extensions_rust_host import (
    _bind_rust_sdk_host as _bind_rust_sdk_host,
)
from extensions_rust_host import (
    run_step,
)
from livery.extensions.rust import _toolchain
from livery.footman import Failed
from livery.workshop import PhaseContext
from livery.workshop.testing import CLAUSES, Clause
from livery.workshop_sdk import (
    Package,
)

ROOT_CONTRACT = (
    '[workspace]\nname = "acme"\nnamespace = "acme"\nextensions = ["rust"]\n'
)

SAMPLE_RUSTC_VV = (
    "rustc 1.100.1 (20ddd0171 2026-11-25)\n"
    "unstructured banner line\n"
    "binary: rustc\n"
    "commit-hash: 20ddd0171abcdef\n"
    "commit-date: 2026-11-25\n"
    "host: aarch64-apple-darwin\n"
    "release: 1.100.1\n"
    "LLVM version: 21.1.5\n"
)


def _floor_cut(requirement: str) -> str:
    return re.sub(r">=\s*\d[^\s,;]*(?:,\s*<\s*\d[^\s,;]*)?", ">=<floor>", requirement)


def _workspace(root: Path, members: dict[str, str], *, extra_root: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(ROOT_CONTRACT + extra_root, encoding="utf-8")
    for member, contract in members.items():
        pkg_dir = root / "packages" / member
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "workshop.toml").write_text(contract, encoding="utf-8")
    return root


def _package(directory: Path, name: str, *extensions: str) -> Package:
    return Package(
        directory=directory,
        path=f"packages/{directory.name}",
        name=name,
        depends=(),
        extensions=extensions,
    )


def _mount(root: Path) -> tuple[str, ...]:
    from livery.footman import _registry as registry
    from livery.workshop._extensions import mount_extensions

    with registry.capture():
        return mount_extensions(root)


# --- refusals first ------------------------------------------------------------


@pytest.mark.parametrize("filename", ["rust-toolchain.toml", "rust-toolchain"])
@pytest.mark.parametrize("in_member", [False, True])
def test_rust_toolchain_override_files_are_refused_by_name(
    tmp_path: Path, filename: str, in_member: bool
) -> None:
    """Any `rust-toolchain.toml` or `rust-toolchain` at root or member refuses."""
    root = _workspace(
        tmp_path / "ws",
        {"core": 'name = "acme-core"\n'},
    )
    target_dir = (root / "packages" / "core") if in_member else root
    (target_dir / filename).write_text('[toolchain]\nchannel = "nightly"\n')
    with pytest.raises(Failed, match=re.escape(filename)) as caught:
        rust.check_no_rustup_files(root)
    assert "toolroom.lock" in str(caught.value)
    assert "[toolchain.rust]" in str(caught.value)


def test_missing_host_linker_or_missing_rust_binary_or_broken_probe_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing `cc` linker, undeployed `rustc`, or failing `rustc -vV` refuses."""
    root = _workspace(
        tmp_path / "ws",
        {"core": 'name = "acme-core"\n'},
    )

    # 1. Missing host linker refuses naming the linker and fm doctor.
    monkeypatch.setattr(_toolchain, "_cpp_toolchain_env", lambda: {"PATH": ""})
    monkeypatch.setattr(_toolchain, "_on_windows", lambda: False)
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: None)
    with pytest.raises(Failed, match=r"host C linker \(cc\)"):
        rust.ensure_toolchain_receipt(root)

    # Windows default linker refusal branch (`cl`).
    monkeypatch.setattr(_toolchain, "_on_windows", lambda: True)
    with pytest.raises(Failed, match=r"host C linker \(cl\)"):
        rust.ensure_toolchain_receipt(root)

    # Explicit CC file path resolves directly; undeployed rustc refuses.
    fake_cc = tmp_path / "fake-cc"
    fake_cc.write_text("", encoding="utf-8")
    monkeypatch.setattr(_toolchain, "_on_windows", lambda: False)
    monkeypatch.setattr(
        _toolchain, "_cpp_toolchain_env", lambda: {"CC": str(fake_cc), "PATH": ""}
    )
    with pytest.raises(Failed, match=r"rust"):
        rust.ensure_toolchain_receipt(root)

    # Fake rustc & cargo binaries in a receipted .toolroom; test probe failure modes.
    from livery.toolroom import Env
    from livery.workshop._tools import ToolReceipt

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    rustc_bin = bin_dir / ("rustc.exe" if sys.platform == "win32" else "rustc")
    cargo_bin = bin_dir / ("cargo.exe" if sys.platform == "win32" else "cargo")
    rustc_bin.write_text("", encoding="utf-8")
    cargo_bin.write_text("", encoding="utf-8")
    Env.for_project(root).write_receipts(
        {
            "rust": ToolReceipt(
                tool="rust",
                version="1.100.1",
                host="linux-x64",
                kind="download",
                mode="path",
                paths=(str(bin_dir),),
            )
        },
        host="linux-x64",
    )

    # 2. Non-zero rustc -vV exit.
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=1, stdout="", stderr="dyld error"),
    )
    with pytest.raises(Failed, match="rustc -vV exited with code 1: dyld error"):
        rust.ensure_toolchain_receipt(root)

    # 3. Malformed rustc -vV output lacking release/host.
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=0, stdout="rustc broken\n", stderr=""),
    )
    with pytest.raises(Failed, match="did not report both 'release:' and 'host:'"):
        rust.ensure_toolchain_receipt(root)

    # 4. Non-zero cargo -V exit.
    def fail_cargo(argv: list[str], **_k: object) -> object:
        if "rustc" in argv[0]:
            return SimpleNamespace(code=0, stdout=SAMPLE_RUSTC_VV, stderr="")
        return SimpleNamespace(code=2, stdout="", stderr="cargo broken")

    monkeypatch.setattr(footman, "run", fail_cargo)
    with pytest.raises(Failed, match="cargo -V exited with code 2: cargo broken"):
        rust.ensure_toolchain_receipt(root)

    # 5. Unexpected cargo -V output format.
    def bad_cargo_out(argv: list[str], **_k: object) -> object:
        if "rustc" in argv[0]:
            return SimpleNamespace(code=0, stdout=SAMPLE_RUSTC_VV, stderr="")
        return SimpleNamespace(code=0, stdout="not-cargo\n", stderr="")

    monkeypatch.setattr(footman, "run", bad_cargo_out)
    with pytest.raises(Failed, match="unexpected version output"):
        rust.ensure_toolchain_receipt(root)


# --- distribution, conformance, categories, and receipt -----------------------


def test_distribution_exports_and_extension_declaration() -> None:
    """`livery-extensions-rust` ships `rust` requiring `cpp` and toolroom `rust`."""
    from livery.workshop._extensions import declaration, shipping_distribution

    assert rust.__version__ == importlib.metadata.version("livery-extensions-rust")
    assert not hasattr(rust, "nope")

    ours = {
        (entry.group, entry.name, entry.value)
        for entry in importlib.metadata.distribution(
            "livery-extensions-rust"
        ).entry_points
    }
    assert ours == {("workshop.extensions", "rust", "livery.extensions.rust")}
    shipped = shipping_distribution("livery.extensions.rust")
    assert shipped is not None and shipped.name == "livery-extensions-rust"
    required = importlib.metadata.requires("livery-extensions-rust") or []
    assert sorted(_floor_cut(line) for line in required) == [
        "livery-extensions-cmake>=<floor> ; extra == 'test'",
        "livery-extensions-conan>=<floor>",
        "livery-extensions-cpp>=<floor>",
        "livery-extensions-docs>=<floor> ; extra == 'test'",
        "livery-extensions-workflow>=<floor> ; extra == 'test'",
        "livery-footman>=<floor>",
        "livery-forge>=<floor>",
        "livery-git>=<floor>",
        "livery-toolroom-registry>=<floor> ; extra == 'test'",
        "livery-toolroom>=<floor> ; extra == 'test'",
        "livery-workshop-sdk>=<floor>",
        "livery-workshop>=<floor> ; extra == 'test'",
    ]
    declared = declaration("rust")
    assert declared is not None
    assert declared.requires == ("cpp",)


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_rust_conforms(clause: Clause, tmp_path: Path) -> None:
    from livery.workshop.testing import Subject

    (tmp_path / "workshop.toml").write_text('[workspace]\nextensions = ["rust"]\n')
    assert _mount(tmp_path) == ("cpp", "rust")
    subject = Subject(
        "livery.extensions.rust",
        sets=(("cpp", "rust"), ("cpp", "conan", "rust")),
    )
    assert clause.judge(subject) == []


def test_rust_categories_queries_and_toolchain_receipt_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sync.rust` resolves `.toolroom/state.cbor` and writes the receipt."""
    from livery.workshop import _lifecycle
    from livery.workshop._categories import (
        CONFIGURATION,
        SOURCE,
        TEST,
        TEST_SUPPORT,
        category_of,
    )
    from livery.workshop._queries import PUBLIC_MODULES, answer

    pkg = _package(tmp_path / "packages" / "core", "acme-core", "cpp", "rust")
    assert _lifecycle.module_roots(pkg) == ()
    assert answer(pkg, PUBLIC_MODULES) == ()
    assert category_of(pkg, "src/lib.rs").name == SOURCE
    assert category_of(pkg, "build.rs").name == SOURCE
    assert category_of(pkg, "tests/integration.rs").name == TEST
    assert category_of(pkg, "benches/throughput.rs").name == TEST
    assert category_of(pkg, "tests/fixtures/data.json").name == TEST_SUPPORT
    assert category_of(pkg, "Cargo.toml").name == CONFIGURATION

    # Receipt resolution from .toolroom/state.cbor + [toolchain.rust] targets.
    root = _workspace(
        tmp_path / "ws",
        {"core": 'name = "acme-core"\n'},
        extra_root='\n[toolchain.rust]\ntargets = ["wasm32-wasip2"]\n',
    )
    assert rust.read_toolchain_receipt(root) is None

    # Corrupt or incomplete receipt file returns None cleanly.
    receipt_file = root / rust.RECEIPT_REL
    receipt_file.parent.mkdir(parents=True, exist_ok=True)
    receipt_file.write_text("{bad json", encoding="utf-8")
    assert rust.read_toolchain_receipt(root) is None
    receipt_file.write_text('{"only": 1}', encoding="utf-8")
    assert rust.read_toolchain_receipt(root) is None

    # Invalid toolroom state.cbor falls back cleanly in _receipt_bin_dir.
    from livery.toolroom import Env, ToolReceipt

    env = Env.for_project(root)
    env.state_path.parent.mkdir(parents=True, exist_ok=True)
    env.state_path.write_bytes(b"\xff\xff\xff")
    assert _toolchain._receipt_bin_dir(root) is None

    # Valid toolroom receipt whose paths do not exist returns None in _receipt_bin_dir.
    env.write_receipts(
        {
            "rust": ToolReceipt(
                tool="rust",
                version="1.100.1",
                host="macos-arm64",
                kind="download",
                mode="path",
                paths=(str(tmp_path / "still-missing"),),
            )
        },
        host="macos-arm64",
    )
    assert _toolchain._receipt_bin_dir(root) is None

    # Valid toolroom receipt with an empty directory falls back to shutil.which.
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir(parents=True)
    env.write_receipts(
        {
            "rust": ToolReceipt(
                tool="rust",
                version="1.100.1",
                host="macos-arm64",
                kind="download",
                mode="path",
                paths=(str(empty_bin),),
            )
        },
        host="macos-arm64",
    )
    fallback_rustc = tmp_path / "fallback-rustc"
    fallback_rustc.write_text("", encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda _name: str(fallback_rustc))
    with pytest.raises(Failed, match="rust is not on PATH"):
        _toolchain._resolve_rust_tool(root, "rustc")
    monkeypatch.undo()

    # Valid toolroom receipt with deployed rustc & cargo binaries.
    rust_bin = tmp_path / "tool-rust" / "bin"
    rust_bin.mkdir(parents=True)
    for binary in ("rustc", "cargo"):
        (rust_bin / binary).write_text("#!/bin/sh\n", encoding="utf-8")
    env.write_receipts(
        {
            "rust": ToolReceipt(
                tool="rust",
                version="1.100.1",
                host="macos-arm64",
                kind="download",
                mode="path",
                paths=(str(tmp_path / "nonexistent"), str(rust_bin)),
            )
        },
        host="macos-arm64",
    )
    fake_cc_dir = tmp_path / "cc-bin"
    fake_cc_dir.mkdir()
    for compiler in ("cc", "cc.cmd", "cl", "cl.cmd"):
        (fake_cc_dir / compiler).write_text("#!/bin/sh\n", encoding="utf-8")
        (fake_cc_dir / compiler).chmod(0o755)

    # Real cpp.toolchain_env integration before fallback test.
    assert isinstance(_toolchain._on_windows(), bool)
    monkeypatch.setenv("CXX", "c++")
    real_env = rust.rust_env(root)
    assert real_env["PATH"].startswith(str(rust_bin.resolve()))

    # Empty PATH in env omits trailing separator when prepending receipt bin.
    monkeypatch.setattr(_toolchain, "_cpp_toolchain_env", lambda: {"PATH": ""})
    assert rust.rust_env(root)["PATH"] == str(rust_bin.resolve())
    monkeypatch.undo()

    # Fallback when cpp lacks toolchain_env (e.g. floor leg against cpp 0.1.1).
    monkeypatch.setattr(_toolchain, "cpp", SimpleNamespace())
    monkeypatch.setattr(_toolchain, "_on_windows", lambda: False)
    monkeypatch.setenv("PATH", str(fake_cc_dir))
    found_env = rust.rust_env(root)
    assert found_env["PATH"].startswith(str(rust_bin.resolve()))
    assert rust.rust_env(None)["PATH"] == str(fake_cc_dir)

    def ok_probe(argv: list[str], **_k: object) -> object:
        if Path(argv[0]).stem == "rustc":
            return SimpleNamespace(code=0, stdout=SAMPLE_RUSTC_VV, stderr="")
        return SimpleNamespace(
            code=0, stdout="cargo 1.100.0 (3acc79c0c 2026-11-05)\n", stderr=""
        )

    monkeypatch.setattr(footman, "run", ok_probe)
    run_step(PhaseContext(root=root), _toolchain.sync_toolchain)

    loaded = rust.read_toolchain_receipt(root)
    assert loaded is not None
    assert loaded.version == "1.100.1"
    assert loaded.host == "aarch64-apple-darwin"
    assert loaded.commit_hash == "20ddd0171abcdef"
    assert loaded.llvm_version == "21.1.5"
    assert loaded.cargo_version == "1.100.0"
    assert loaded.rustc == str((rust_bin / "rustc").resolve())
    assert loaded.cargo == str((rust_bin / "cargo").resolve())
    assert loaded.linker == "cc"
    assert loaded.targets == ("wasm32-wasip2",)

    # Windows `.exe` / `cl` path also resolves and records `cl` + `rustc.exe`.
    monkeypatch.setattr(_toolchain, "_on_windows", lambda: True)
    run_step(PhaseContext(root=root), _toolchain.sync_toolchain)
    loaded_win = rust.read_toolchain_receipt(root)
    assert loaded_win is not None
    assert loaded_win.rustc == str((rust_bin / "rustc").resolve())
    assert loaded_win.linker == "cl"

    # Non-table or non-list [toolchain.rust] targets shapes return ().
    assert (
        rust.ToolchainReceipt.from_json(
            {**loaded.to_json(), "targets": "not-a-list"}
        ).targets
        == ()
    )
    root_plain = _workspace(tmp_path / "plain", {})
    assert _toolchain._declared_targets(tmp_path / "missing-root") == ()
    assert _toolchain._declared_targets(root_plain) == ()
    monkeypatch.setattr(
        _toolchain, "read_contract", lambda _r: {"toolchain": {"rust": "bad"}}
    )
    assert _toolchain._declared_targets(root_plain) == ()
    monkeypatch.setattr(
        _toolchain,
        "read_contract",
        lambda _r: {"toolchain": {"rust": {"targets": "bad"}}},
    )
    assert _toolchain._declared_targets(root_plain) == ()
