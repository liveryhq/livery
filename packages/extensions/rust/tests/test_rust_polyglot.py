"""Unit tests for Phase 6 Rust splitter, targets, dep-info, cache, and flags."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import time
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
from livery.extensions.rust import _cache, _splitter, _targets, _toolchain
from livery.footman import Failed
from livery.workshop._graph import build_repository_graph
from livery.workshop_sdk import (
    PART_BENCHES,
    PART_TESTS,
    Package,
    node_id,
)


def _ar_member(name: str, data: bytes) -> bytes:
    header = (f"{name:<16}{0:<12}{0:<6}{0:<6}{0o100644:<8}{len(data):<10}`\n").encode(
        "latin-1"
    )
    pad = b"\n" if len(data) & 1 else b""
    return header + data + pad


def _init_cargo_ws(root: Path) -> tuple[Package, Package]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["rust"]\n',
        encoding="utf-8",
    )
    (root / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\nmembers = [\n'
        '    "packages/core",\n    "packages/app",\n]\n',
        encoding="utf-8",
    )
    core = root / "packages" / "core"
    (core / "src").mkdir(parents=True)
    (core / "tests").mkdir(parents=True)
    (core / "benches").mkdir(parents=True)
    (core / "Cargo.toml").write_text(
        '[package]\nname = "acme-core"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (core / "src" / "lib.rs").write_text(
        'pub fn greet() -> &\'static str { "hi" }\n#[cfg(test)]\nmod tests;\n',
        encoding="utf-8",
    )
    (core / "src" / "tests.rs").write_text(
        '#[test]\nfn ok() { assert_eq!(super::greet(), "hi"); }\n',
        encoding="utf-8",
    )
    (core / "tests" / "int_a.rs").write_text("#[test]\nfn a() {}\n", encoding="utf-8")
    (core / "benches" / "b1.rs").write_text("fn main() {}\n", encoding="utf-8")

    app = root / "packages" / "app"
    (app / "src" / "bin").mkdir(parents=True)
    (app / "Cargo.toml").write_text(
        '[package]\nname = "acme-app"\nversion = "0.1.0"\nedition = "2021"\n'
        '[dependencies]\nacme-core = { path = "../core", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    (app / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    (app / "src" / "bin" / "tool.rs").write_text("fn main() {}\n", encoding="utf-8")

    pkg_core = Package(core, "packages/core", "acme-core", (), extensions=("rust",))
    pkg_app = Package(app, "packages/app", "acme-app", (), extensions=("rust",))
    return pkg_core, pkg_app


def test_mask_non_doc_comments_and_split_rust_pieces() -> None:
    sample = (
        b"/// doc line\n"
        b"//! inner doc\n"
        b"/** doc block */\n"
        b"/*! inner block */\n"
        b"// non-doc comment\n"
        b"//// four-slash non-doc\n"
        b"/* outer /* nested */ block */\n"
        b"/*** three-star non-doc */\n"
        b"pub fn f<'a>(s: &'a str) -> char {\n"
        b'    let _a = "keep // not comment \\"quote\\"";\n'
        b'    let _b = r#"raw // keep"#;\n'
        b'    let _c = br#"bytes"#;\n'
        b"    let _d = '\\'';\n"
        b"    let _e = '\n'.len_utf8();\n".replace(b"\n", b"\\n", 1)
        + b"    s.chars().next().unwrap_or('x')\n"
        b"}\n"
        b"mod inner {\n"
        b"    pub fn g() -> i32 { 1 }\n"
        b"    #[cfg(test)]\n"
        b"    mod inner_tests { #[test] fn t() {} }\n"
        b"}\n"
    )
    masked = _splitter.mask_non_doc_comments(sample)
    assert b"/// doc line" in masked
    assert b"//! inner doc" in masked
    assert b"/** doc block */" in masked
    assert b"/*! inner block */" in masked
    assert b"non-doc comment" not in masked
    assert b"four-slash" not in masked
    assert b"nested" not in masked
    assert b"three-star" not in masked
    assert b"// not comment" in masked
    assert b"raw // keep" in masked
    assert masked.count(b"\n") == sample.count(b"\n")

    # Trailing inline #[cfg(test)] mod growth keeps source piece identical.
    base = b"pub fn x() -> i32 { 1 }\n"
    v1 = base + b"#[cfg(test)]\nmod tests {\n    #[test] fn a() {}\n}\n"
    v2 = (
        base
        + b"#[cfg(all(test, unix))]\nmod tests {\n"
        + b"    #[test] fn a() {}\n    #[test] fn b() {}\n}\n"
    )
    s1, t1 = rust.split_rust_pieces(v1)
    s2, t2 = rust.split_rust_pieces(v2)
    assert s1 == s2
    assert t1 != t2

    # Non-test code shifted down by a comment changes source piece (panic line numbers).
    shifted = b"// extra line\n\npub fn x() -> i32 { 1 }\n"
    assert rust.split_rust_pieces(base)[0] != rust.split_rust_pieces(shifted)[0]

    # Unknown attribute macro prevents splitting the item out of source.
    macro_src = b"#[tokio::test]\n#[test]\nasync fn t() {}\n"
    ms, mt = rust.split_rust_pieces(macro_src)
    assert b"async fn t" in ms and mt == b""

    # Build script or non-inert crate attribute falls back conservatively.
    bs, bt = rust.split_rust_pieces(v1, has_build_script=True)
    assert b"mod tests" in bs and bt == b""
    cs, ct = rust.split_rust_pieces(b"#![my_macro]\n" + v1)
    assert b"mod tests" in cs and ct == b""
    # Inert crate attr still splits.
    isrc, itst = rust.split_rust_pieces(b"#![allow(dead_code)]\n" + v1)
    assert b"mod tests" not in isrc and b"mod tests" in itst

    # Test-only file puts everything into tests piece.
    osrc, otst = rust.split_rust_pieces(
        b"#[test] fn only() {}\n", is_test_only_file=True
    )
    assert osrc == b"" and b"fn only" in otst


def test_discover_cfg_test_mod_files_and_digest_piece(tmp_path: Path) -> None:
    crate = tmp_path / "c"
    (crate / "src" / "tests").mkdir(parents=True)
    (crate / "src" / "sub").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "c"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (crate / "src" / "lib.rs").write_text(
        '#[cfg(test)]\nmod tests;\n#[cfg(test)]\n#[path = "custom_t.rs"]\nmod ct;\n',
        encoding="utf-8",
    )
    (crate / "src" / "tests" / "mod.rs").write_text("", encoding="utf-8")
    (crate / "src" / "custom_t.rs").write_text("", encoding="utf-8")
    (crate / "src" / "sub.rs").write_text("#[cfg(test)]\nmod unit;\n", encoding="utf-8")
    (crate / "src" / "sub" / "unit.rs").write_text("", encoding="utf-8")

    found = rust.discover_cfg_test_mod_files(crate)
    assert "src/tests/mod.rs" in found
    assert "src/tests/**" in found
    assert "src/custom_t.rs" in found
    assert "src/sub/unit.rs" in found

    # digest_rust_source_piece handles tests, source, interface, and other pieces.
    t_bytes = b"#[test] fn a() {}\n"
    assert (
        rust.digest_rust_source_piece(tmp_path, "c/src/tests/mod.rs", "source", t_bytes)
        == hashlib.sha256(b"").hexdigest()
    )
    assert (
        rust.digest_rust_source_piece(tmp_path, "c/src/tests/mod.rs", "tests", t_bytes)
        == hashlib.sha256(t_bytes.strip()).hexdigest()
    )
    assert (
        rust.digest_rust_source_piece(tmp_path, "c/src/lib.rs", "raw", t_bytes)
        == hashlib.sha256(t_bytes).hexdigest()
    )
    assert (
        rust.digest_rust_source_piece(tmp_path, "c/tests/int.rs", "source", t_bytes)
        == hashlib.sha256(b"").hexdigest()
    )


def test_extract_rlib_objects_and_verify_equivalence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _splitter.extract_rlib_objects(b"not-an-ar") == {}
    long_name = b"very_long_crate_name.rcgu.o/\n"
    obj_a = b"\x7fELFobjA"
    obj_b = b"\x7fELFobjB1"  # even length
    archive = (
        b"!<arch>\n"
        + _ar_member("/", b"\x00\x00")
        + _ar_member("//", long_name)
        + _ar_member("/0", obj_a)
        + _ar_member("#1/8", b"bsd.o\x00\x00\x00" + obj_b)
        + _ar_member("lib.rmeta", b"meta")
    )
    extracted = _splitter.extract_rlib_objects(archive)
    assert extracted["very_long_crate_name.rcgu.o"] == hashlib.sha256(obj_a).hexdigest()
    assert extracted["bsd.o"] == hashlib.sha256(obj_b).hexdigest()
    assert "lib.rmeta" not in extracted

    # verify_split_object_equivalence against a real tmp git repo with mocked cargo.
    root = tmp_path / "ws"
    _init_cargo_ws(root)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=root,
        check=True,
    )
    # Edit test-only file src/tests.rs so source digest stays unchanged.
    (root / "packages" / "core" / "src" / "tests.rs").write_text(
        "#[test]\nfn ok() { assert_eq!(1, 1); }\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "test edit",
        ],
        cwd=root,
        check=True,
    )

    monkeypatch.setattr(_splitter, "resolve_rust_tool", lambda _r, _t: Path("/cargo"))
    monkeypatch.setattr(_splitter, "rust_env", lambda _r: {})
    calls = {"n": 0}

    def fake_build_ok(argv: list[str], cwd: Path, **_k: object) -> object:
        tdir = Path(argv[argv.index("--target-dir") + 1])
        deps = tdir / "debug" / "deps"
        deps.mkdir(parents=True, exist_ok=True)
        (deps / "libacme_core-abc.rlib").write_bytes(
            b"!<arch>\n" + _ar_member("core.rcgu.o", b"OBJDATA")
        )
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", fake_build_ok)
    assert rust.verify_split_object_equivalence(root) == ("acme-core",)

    def fake_build_mismatch(argv: list[str], cwd: Path, **_k: object) -> object:
        calls["n"] += 1
        tdir = Path(argv[argv.index("--target-dir") + 1])
        deps = tdir / "debug" / "deps"
        deps.mkdir(parents=True, exist_ok=True)
        payload = b"OBJ1" if calls["n"] == 1 else b"OBJ2"
        (deps / "libacme_core-abc.rlib").write_bytes(
            b"!<arch>\n" + _ar_member("core.rcgu.o", payload)
        )
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", fake_build_mismatch)
    with pytest.raises(Failed, match="object-equivalence proof failed"):
        rust.verify_split_object_equivalence(root)


def test_targets_depinfo_subtargets_and_narrowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    pkg_core, pkg_app = _init_cargo_ws(root)
    # Add a crates/sub crate under pkg_core to test subtargets projection.
    sub = pkg_core.directory / "crates" / "sub"
    (sub / "src").mkdir(parents=True)
    (sub / "Cargo.toml").write_text(
        '[package]\nname = "acme-sub"\nversion = "0.1.0"\n'
        '[dependencies]\nacme-core = { path = "../..", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    (sub / "src" / "lib.rs").write_text("#[cfg(test)]\nmod tests;\n", encoding="utf-8")
    (sub / "src" / "tests.rs").write_text("", encoding="utf-8")

    # Static crate & target discovery.
    crates = rust.discover_cargo_crates(root, use_metadata=False)
    by_name = {c.name: c for c in crates}
    assert {"acme-core", "acme-sub", "acme-app"} <= set(by_name)
    assert any(
        t.kind == "test" and t.name == "int_a" for t in by_name["acme-core"].targets
    )
    assert any(
        t.kind == "bench" and t.name == "b1" for t in by_name["acme-core"].targets
    )
    assert any(
        t.kind == "bin" and t.name == "tool" for t in by_name["acme-app"].targets
    )

    # Mocked cargo metadata discovery.
    monkeypatch.setattr(_targets, "resolve_rust_tool", lambda _r, _t: Path("/cargo"))
    monkeypatch.setattr(_targets, "rust_env", lambda _r: {})
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            code=0,
            stdout=json.dumps(
                {
                    "packages": [
                        {
                            "name": "acme-core",
                            "manifest_path": str(pkg_core.directory / "Cargo.toml"),
                            "targets": [
                                {
                                    "name": "acme_core",
                                    "kind": ["lib"],
                                    "src_path": str(
                                        pkg_core.directory / "src" / "lib.rs"
                                    ),
                                }
                            ],
                            "dependencies": [],
                        }
                    ]
                }
            ),
            stderr="",
        ),
    )
    meta_crates = rust.discover_cargo_crates(root, pkg_core, use_metadata=True)
    assert [c.name for c in meta_crates] == ["acme-core"]

    # Graph part rules & subtargets projection.
    graph = build_repository_graph(root, (pkg_core, pkg_app))
    assert graph.locate("packages/core/src/tests.rs") == node_id(
        "packages/core", PART_TESTS
    )
    assert graph.locate("packages/core/benches/b1.rs") == node_id(
        "packages/core", PART_BENCHES
    )
    assert graph.locate("packages/core/crates/sub/src/tests.rs") == node_id(
        "packages/core/crates/sub", PART_TESTS
    )

    # .d dep-info parsing & CARGO_PKG_VERSION detection.
    lib_path = (pkg_core.directory / "src" / "lib.rs").as_posix()
    dep_with_ver = (
        f"/out/libacme_core.rlib: \\\n"
        f"  {lib_path} {root.as_posix()}/missing\\ space.rs\n"
        "# env-dep:CARGO_PKG_VERSION=0.1.0\n"
    )
    files, reads_ver = rust.parse_depinfo(dep_with_ver, root)
    assert files == ("missing space.rs", "packages/core/src/lib.rs")
    assert reads_ver is True
    fp_ver = rust.depinfo_to_footprint(root, "packages/core/Cargo.toml", dep_with_ver)
    assert ("packages/core/Cargo.toml", "package.version") in fp_ver.pieces

    dep_no_ver = f"out.rlib: {lib_path}\n"
    fp_nover = rust.depinfo_to_footprint(root, "packages/core/Cargo.toml", dep_no_ver)
    assert ("packages/core/Cargo.toml", "build-inputs") in fp_nover.pieces

    # Persist dep-footprints from target/debug/deps/*.d.
    deps_dir = root / "target" / "debug" / "deps"
    deps_dir.mkdir(parents=True)
    (deps_dir / "libacme_core-1234.d").write_text(dep_no_ver, encoding="utf-8")
    collected = rust.collect_target_dep_footprints(root)
    assert "acme_core" in collected
    assert (root / _targets.DEP_FOOTPRINTS_REL).is_file()

    # Narrowing: version-only edit on non-reader wakes nothing.
    old_toml = (pkg_core.directory / "Cargo.toml").read_bytes()
    (pkg_core.directory / "Cargo.toml").write_bytes(
        old_toml.replace(b'version = "0.1.0"', b'version = "0.2.0"')
    )
    plan_ver = rust.narrow_cargo_targets(
        root,
        (pkg_core, pkg_app),
        changed_paths=["packages/core/Cargo.toml"],
        before_bytes={"packages/core/Cargo.toml": old_toml},
    )
    assert plan_ver.build_crates == ()

    # Version-only edit when dep-info records CARGO_PKG_VERSION wakes crate + deps.
    (deps_dir / "libacme_core-1234.d").write_text(dep_with_ver, encoding="utf-8")
    rust.collect_target_dep_footprints(root)
    plan_ver_used = rust.narrow_cargo_targets(
        root,
        (pkg_core, pkg_app),
        changed_paths=["packages/core/Cargo.toml"],
        before_bytes={"packages/core/Cargo.toml": old_toml},
    )
    assert "acme-core" in plan_ver_used.build_crates
    assert "acme-app" in plan_ver_used.build_crates

    # Integration test edit narrows nextest to --test int_a and skips doctests.
    plan_int = rust.narrow_cargo_targets(
        root,
        (pkg_core, pkg_app),
        changed_paths=["packages/core/tests/int_a.rs"],
    )
    assert plan_int.nextest_crates == ("acme-core",)
    assert plan_int.nextest_target_args == ("--test", "int_a")
    assert plan_int.doctest_crates == ()
    assert plan_int.rustdoc_crates == ()

    # Source edit propagates to dependents (acme-sub, acme-app).
    plan_src = rust.narrow_cargo_targets(
        root,
        (pkg_core, pkg_app),
        changed_paths=["packages/core/src/lib.rs"],
    )
    assert set(plan_src.build_crates) == {"acme-core", "acme-sub", "acme-app"}

    # Unknown path falls back to full set.
    plan_all = rust.narrow_cargo_targets(
        root,
        (pkg_core, pkg_app),
        changed_paths=["Cargo.lock"],
    )
    assert set(plan_all.build_crates) == {"acme-core", "acme-sub", "acme-app"}


def test_stable_cargo_mtime_cache_and_e0761_invalidation(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    pkg_core, pkg_app = _init_cargo_ws(root)
    (pkg_core.directory / "build.rs").write_text("fn main() {}\n", encoding="utf-8")
    (pkg_core.directory / "src" / "util.rs").write_text(
        "pub fn u() {}\n", encoding="utf-8"
    )

    # Missing state returns zeroed RestoreResult.
    assert rust.restore_cargo_inputs(root, (pkg_core, pkg_app)) == _cache.RestoreResult(
        0, 0, ()
    )

    state_file = rust.snapshot_cargo_inputs(root, (pkg_core, pkg_app))
    assert state_file.is_file()
    saved_lib_ns = (pkg_core.directory / "src" / "lib.rs").stat().st_mtime_ns

    # Populate fake fingerprint & build dirs for acme-core and acme-app.
    for cname in ("acme_core", "acme_app"):
        (root / "target" / "debug" / ".fingerprint" / f"{cname}-111").mkdir(
            parents=True
        )
        (root / "target" / "debug" / "build" / f"{cname}-222").mkdir(parents=True)

    # Simulate fresh checkout with skewed clock (year 2000) and unchanged content.
    old_ns = 946_684_800_000_000_000
    os.utime(pkg_core.directory / "src" / "lib.rs", ns=(old_ns, old_ns))
    res_same = rust.restore_cargo_inputs(root, (pkg_core, pkg_app))
    assert res_same.restored_files > 0
    assert res_same.invalidated_crates == ()
    assert (pkg_core.directory / "src" / "lib.rs").stat().st_mtime_ns == saved_lib_ns

    # Modify a file with clock skewed behind snapshot max -> bumped past snapshot max.
    main_rs = pkg_app.directory / "src" / "main.rs"
    main_rs.write_text('fn main() { println!("new"); }\n', encoding="utf-8")
    os.utime(main_rs, ns=(old_ns, old_ns))
    res_changed = rust.restore_cargo_inputs(root, (pkg_core, pkg_app))
    assert res_changed.bumped_files == 1
    assert main_rs.stat().st_mtime_ns > time.time_ns() - 60_000_000_000

    # Add src/util/mod.rs beside src/util.rs -> E0761 directory change invalidates core.
    (pkg_core.directory / "src" / "util").mkdir()
    (pkg_core.directory / "src" / "util" / "mod.rs").write_text("", encoding="utf-8")
    res_dir = rust.restore_cargo_inputs(root, (pkg_core, pkg_app))
    assert "acme-core" in res_dir.invalidated_crates
    assert not (root / "target" / "debug" / ".fingerprint" / "acme_core-111").exists()
    assert not (root / "target" / "debug" / "build" / "acme_core-222").exists()
    assert (root / "target" / "debug" / ".fingerprint" / "acme_app-111").exists()

    # Corrupt state returns zeroed RestoreResult.
    state_file.write_text("{corrupt", encoding="utf-8")
    assert rust.restore_cargo_inputs(root, (pkg_core, pkg_app)) == _cache.RestoreResult(
        0, 0, ()
    )


def test_unstable_cargo_flags_and_allow_features_guard(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["rust"]\n', encoding="utf-8"
    )
    # Default: zero -Z flags, no RUSTC_BOOTSTRAP, env untouched.
    assert rust.declared_unstable_cargo_flags(root) == ()
    assert rust.cargo_unstable_cli_args(root) == ()
    base_env = {"PATH": "/bin"}
    assert rust.apply_allow_features_guard(root, dict(base_env)) == base_env

    # Opt-in: RUSTC_BOOTSTRAP=1 + -Zallow-features= paired automatically.
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["rust"]\n'
        '[toolchain.rust]\nunstable-cargo-flags = ["checksum-freshness"]\n',
        encoding="utf-8",
    )
    assert rust.cargo_unstable_cli_args(root) == ("-Z", "checksum-freshness")
    guarded = rust.apply_allow_features_guard(root, {})
    assert guarded["RUSTC_BOOTSTRAP"] == "1"
    assert guarded["RUSTFLAGS"] == "-Zallow-features="

    # Preserves existing .cargo/config.toml [build] rustflags.
    (root / ".cargo").mkdir()
    (root / ".cargo" / "config.toml").write_text(
        '[build]\nrustflags = ["-C", "target-cpu=native"]\n', encoding="utf-8"
    )
    guarded_cfg = rust.apply_allow_features_guard(root, {})
    assert guarded_cfg["RUSTFLAGS"] == "-C target-cpu=native -Zallow-features="

    # Preserves CARGO_ENCODED_RUSTFLAGS with \x1f separator.
    enc_env = rust.apply_allow_features_guard(
        root, {"CARGO_ENCODED_RUSTFLAGS": "-C\x1fopt-level=2"}
    )
    assert (
        enc_env["CARGO_ENCODED_RUSTFLAGS"] == "-C\x1fopt-level=2\x1f-Zallow-features="
    )

    # Preserves explicit RUSTFLAGS and stays idempotent.
    rf_env = rust.apply_allow_features_guard(root, {"RUSTFLAGS": "-D warnings"})
    assert rf_env["RUSTFLAGS"] == "-D warnings -Zallow-features="
    assert (
        rust.apply_allow_features_guard(root, dict(rf_env))["RUSTFLAGS"]
        == "-D warnings -Zallow-features="
    )


def test_rust_presets_emit_separate_src_tests_rs(tmp_path: Path) -> None:
    from livery.workshop._scaffolding import create_package

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["rust"]\n', encoding="utf-8"
    )
    lib_dir = root / "packages" / "lib"
    bin_dir = root / "packages" / "bin"
    create_package(
        root,
        lib_dir,
        "rust-library",
        {"package_name": "acme-lib", "package_description": "Lib."},
    )
    create_package(
        root,
        bin_dir,
        "rust-binary",
        {"package_name": "acme-bin", "package_description": "Bin."},
    )
    assert "mod tests;" in (lib_dir / "src" / "lib.rs").read_text("utf-8")
    assert (lib_dir / "src" / "tests.rs").is_file()
    assert "mod tests;" in (bin_dir / "src" / "main.rs").read_text("utf-8")
    assert (bin_dir / "src" / "tests.rs").is_file()
    assert _toolchain.declared_unstable_cargo_flags(None) == ()


def test_splitter_lexing_error_and_object_eq_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover literal lexers, crate-build detection, and object-eq error paths."""
    # _is_char_literal_end: bounds, escapes, multi-byte UTF-8, non-char.
    assert _splitter._is_char_literal_end(b"x", 0) is None
    assert _splitter._is_char_literal_end(b"'", 0) is None
    assert _splitter._is_char_literal_end(b"'\\n'", 0) == 4
    assert _splitter._is_char_literal_end(b"'\\x41'", 0) == 6
    assert _splitter._is_char_literal_end(b"'\\u{1f600}'", 0) == 11
    assert _splitter._is_char_literal_end(b"'\\u{1\n", 0) is None
    assert _splitter._is_char_literal_end(b"'\\u{1234567890}'", 0) is None
    assert _splitter._is_char_literal_end("'é'".encode(), 0) == 4
    assert _splitter._is_char_literal_end(b"'ab'", 0) is None
    # _scan_raw_string: non-raw and missing opening quote.
    assert _splitter._scan_raw_string(b'b"not raw"', 0) is None
    assert _splitter._scan_raw_string(b"r#x", 0) is None
    assert _splitter._scan_raw_string(b'r#"unterm', 0) == 9
    assert _splitter._scan_raw_string(b'cr#"ok"#', 0) == 8

    # mask_non_doc_comments, _skip_ws_and_doc_comments, _scan_balanced, _scan_item_end
    tricky = (
        b"/// d1\n/** d2 */ // line\n/* block */\n"
        b'pub fn g() { let _s = "a\\"b"; let _r = br#"//x"#; '
        b"let _c = 'z'; /* inner /* nested */ */ // tail\n"
        b"let _arr = [1, 2]; let _t = (3, 4); }\n"
        b"#[cfg(test)]\nmod t {\n"
        b"    //! inner\n"
        b'    fn h() { let _s = "a\\"b"; let _r = r#"x"#; '
        b"let _c = 'a'; // c\n/* m */ }\n"
        b"}\n"
        b"#[attr_only]\n"
    )
    masked = _splitter.mask_non_doc_comments(tricky)
    assert b"// line" not in masked
    assert b"/* block */" not in masked
    assert _splitter._skip_ws_and_doc_comments(b"/// doc\n/** b */ x", 0) == 17
    assert _splitter._scan_balanced(
        b'{ "a\\"b" r#"}"# \'}\' // }\n/* } */ }', 0, 123, 125
    )
    assert _splitter._scan_balanced(b"{ unclosed", 0, 123, 125) == 10
    item_bytes = (
        b'fn f() -> [i32; 1] { let _ = (r#";"# + "a\\"b" + \';\' + // ;\n/* ; */ 1); }'
    )
    assert _splitter._scan_item_end(item_bytes, 0) == len(item_bytes)
    assert _splitter._scan_item_end(b"fn unfinished(", 0) == 14
    assert _splitter._parse_attr_sequence(b"#not_attr", 0) == ([], 0)

    # _collect_inline_test_spans: trailing attrs and nested mod.
    spans: list[tuple[int, int]] = []
    _splitter._collect_inline_test_spans(
        b"mod outer { #![allow(dead_code)] #[cfg(test)] fn t() {} }\n#[cfg(test)]",
        0,
        70,
        spans,
    )
    assert spans

    # _crate_has_build_script: build.rs, package.build, corrupt Cargo.toml, absent.
    cdir = tmp_path / "crate"
    cdir.mkdir()
    assert not _splitter._crate_has_build_script(cdir)
    (cdir / "Cargo.toml").write_text("[bad", encoding="utf-8")
    assert not _splitter._crate_has_build_script(cdir)
    (cdir / "Cargo.toml").write_text(
        '[package]\nname = "c"\nbuild = "gen.rs"\n', encoding="utf-8"
    )
    assert _splitter._crate_has_build_script(cdir)
    (cdir / "build.rs").write_text("fn main() {}\n", encoding="utf-8")
    assert _splitter._crate_has_build_script(cdir)

    # discover_cfg_test_mod_files: missing src/, OSError, outside path, sibling dir.
    assert rust.discover_cfg_test_mod_files(tmp_path / "none") == ()
    (cdir / "src" / "extra").mkdir(parents=True)
    bad_rs = cdir / "src" / "bad.rs"
    bad_rs.write_text("", encoding="utf-8")
    (cdir / "src" / "extra.rs").write_text("", encoding="utf-8")
    (cdir / "src" / "lib.rs").write_text(
        '#[cfg(test)]\n#[path = "../../outside.rs"]\nmod out;\n'
        "#[cfg(test)]\nmod extra;\n"
        "#[cfg(test)]\n",
        encoding="utf-8",
    )
    orig_read_bytes = Path.read_bytes

    def _flaky_bytes(self: Path) -> bytes:
        if self == bad_rs:
            raise OSError("boom")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _flaky_bytes)
    found = rust.discover_cfg_test_mod_files(cdir)
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)
    assert "src/extra.rs" in found
    assert "src/extra/**" in found

    # _find_crate_dir returning None & _matches_test_pattern False.
    assert _splitter._find_crate_dir(tmp_path / "empty", "a/b.rs") is None
    assert not _splitter._matches_test_pattern("src/lib.rs", ("src/tests/**", "x.rs"))
    # digest_rust_source_piece outside crate_dir path handling.
    assert rust.digest_rust_source_piece(tmp_path, "../ext.rs", "source", b"fn a(){}")

    # extract_rlib_objects: bad magic, bad size, truncated, BSD #1/, GNU without /.
    bad_hdr = b"!<arch>\n" + b"x" * 60
    assert _splitter.extract_rlib_objects(bad_hdr) == {}
    non_num = (
        b"!<arch>\n" + b"a.o/            0           0     0     100644  notnum    `\n"
    )
    assert _splitter.extract_rlib_objects(non_num) == {}
    trunc = (
        b"!<arch>\n"
        + b"a.o/            0           0     0     100644  999       `\nabc"
    )
    assert _splitter.extract_rlib_objects(trunc) == {}
    gnu_no_slash = (
        b"!<arch>\n" + _ar_member("//", b"long_one.o\n") + _ar_member("/0", b"ELF")
    )
    assert "long_one.o" in _splitter.extract_rlib_objects(gnu_no_slash)
    sym_hdr = b"!<arch>\n" + _ar_member("/SYM64/", b"s") + _ar_member("__.SYMDEF", b"s")
    assert _splitter.extract_rlib_objects(sym_hdr) == {}

    # verify_split_object_equivalence: GitError, no .rs, unchanged, build failure.
    from livery import git

    ws = tmp_path / "eq"
    pkg_core, _ = _init_cargo_ws(ws)
    monkeypatch.setattr(
        git,
        "changed_between",
        lambda *_a, **_k: (_ for _ in ()).throw(git.GitError("e")),
    )
    assert rust.verify_split_object_equivalence(ws) == ()
    assert rust.verify_split_object_equivalence(ws, changed_files=["README.md"]) == ()

    monkeypatch.setattr(git, "object_ids", lambda *_a, **_k: {})
    assert (
        rust.verify_split_object_equivalence(
            ws, changed_files=["packages/core/src/lib.rs"]
        )
        == ()
    )
    monkeypatch.setattr(
        git, "object_ids", lambda *_a, **_k: (_ for _ in ()).throw(git.GitError("e"))
    )
    assert (
        rust.verify_split_object_equivalence(
            ws, changed_files=["packages/core/src/lib.rs"]
        )
        == ()
    )
    cur_lib = (pkg_core.directory / "src" / "lib.rs").read_bytes().decode("utf-8")
    monkeypatch.setattr(
        git, "object_ids", lambda *_a, **_k: {"packages/core/src/lib.rs": "oid1"}
    )
    monkeypatch.setattr(git, "blobs_at", lambda *_a, **_k: {"oid1": cur_lib})
    assert (
        rust.verify_split_object_equivalence(
            ws, changed_files=["packages/core/src/lib.rs"]
        )
        == ()
    )
    # Test-only edit with bad Cargo.toml -> no affected crates.
    bad_toml_ws = tmp_path / "eq-bad"
    pc, _ = _init_cargo_ws(bad_toml_ws)
    (pc.directory / "Cargo.toml").write_text("[bad", encoding="utf-8")
    monkeypatch.setattr(
        git, "object_ids", lambda *_a, **_k: {"packages/core/src/tests.rs": "oid1"}
    )
    monkeypatch.setattr(git, "blobs_at", lambda *_a, **_k: {"oid1": "// old"})
    assert (
        rust.verify_split_object_equivalence(
            bad_toml_ws, changed_files=["packages/core/src/tests.rs"]
        )
        == ()
    )
    # Build failure & empty rlib & mismatch.
    monkeypatch.setattr(_splitter, "resolve_rust_tool", lambda _r, _t: Path("/cargo"))
    monkeypatch.setattr(_splitter, "rust_env", lambda _r: {})
    monkeypatch.setattr(
        git, "object_ids", lambda *_a, **_k: {"packages/core/src/tests.rs": "oid1"}
    )
    monkeypatch.setattr(git, "blobs_at", lambda *_a, **_k: {"oid1": "// old"})
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=1, stdout="", stderr="err"),
    )
    with pytest.raises(Failed, match="object-equivalence build failed"):
        rust.verify_split_object_equivalence(
            ws, changed_files=["packages/core/src/tests.rs"]
        )
    monkeypatch.setattr(
        footman, "run", lambda *_a, **_k: SimpleNamespace(code=0, stdout="", stderr="")
    )
    assert rust.verify_split_object_equivalence(
        ws, changed_files=["packages/core/src/tests.rs"]
    ) == ("acme-core",)


def test_targets_cache_steps_and_toolchain_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover _targets, _cache, _steps, and _toolchain edge branches."""
    # _targets: _norm_kind fallback, explicit targets, string deps, metadata failures.
    assert _targets._norm_kind(["example"]) == "example"
    assert _targets._norm_kind([]) == "lib"
    ws = tmp_path / "t"
    ws.mkdir()
    (ws / "Cargo.toml").write_text('[workspace]\nmembers = ["pkg"]\n', encoding="utf-8")
    pdir = ws / "pkg"
    (pdir / "src" / "bin" / "subbin").mkdir(parents=True)
    (pdir / "tests" / "subtest").mkdir(parents=True)
    (pdir / "benches" / "subbench").mkdir(parents=True)
    (pdir / "src" / "bin" / "subbin" / "main.rs").write_text(
        "fn main(){}", encoding="utf-8"
    )
    (pdir / "tests" / "subtest" / "main.rs").write_text("fn main(){}", encoding="utf-8")
    (pdir / "benches" / "subbench" / "main.rs").write_text(
        "fn main(){}", encoding="utf-8"
    )
    (pdir / "Cargo.toml").write_text(
        '[package]\nname = "p"\nversion = "0.1.0"\nbuild = "gen.rs"\n'
        '[lib]\nname = "p_lib"\npath = "src/custom_lib.rs"\n'
        '[[bin]]\nname = "b_exp"\npath = "src/b.rs"\n'
        '[dependencies]\nsib = "0.1.0"\n',
        encoding="utf-8",
    )
    bad_dir = ws / "bad"
    bad_dir.mkdir()
    (bad_dir / "Cargo.toml").write_text("[bad", encoding="utf-8")
    no_pkg_dir = ws / "nopkg"
    no_pkg_dir.mkdir()
    (no_pkg_dir / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
    empty_dir = ws / "empty"
    empty_dir.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "t"\nextensions = ["rust"]\n', encoding="utf-8"
    )
    static_found = _targets._discover_crates_static(
        ws, (pdir, bad_dir, no_pkg_dir, empty_dir)
    )
    assert [c.name for c in static_found] == ["p"]
    assert any(t.kind == "custom-build" for t in static_found[0].targets)
    assert any(t.name == "b_exp" for t in static_found[0].targets)
    assert any(t.name == "subbin" for t in static_found[0].targets)
    assert any(t.name == "subtest" for t in static_found[0].targets)
    assert any(t.name == "subbench" for t in static_found[0].targets)
    # _discover_crates_static with non-list targets & outside root.
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    (ext_dir / "src").mkdir()
    (ext_dir / "Cargo.toml").write_text(
        '[package]\nname = "ext"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    assert (
        _targets._static_crate_targets(
            ws, ext_dir, {"package": {"name": "ext"}, "bin": "nope"}
        )
        == ()
    )
    assert (
        _targets._static_crate_targets(
            ws, ext_dir, {"package": {"name": "ext"}, "bin": ["nope", {"name": "x"}]}
        )
        == ()
    )
    # Metadata error branches.
    monkeypatch.setattr(
        _targets,
        "resolve_rust_tool",
        lambda _r, _t: (_ for _ in ()).throw(RuntimeError("x")),
    )
    assert _targets._discover_crates_via_metadata(ws) is None
    monkeypatch.setattr(_targets, "resolve_rust_tool", lambda _r, _t: Path("/cargo"))
    monkeypatch.setattr(_targets, "rust_env", lambda _r: {})
    monkeypatch.setattr(
        footman, "run", lambda *_a, **_k: SimpleNamespace(code=1, stdout="", stderr="")
    )
    assert _targets._discover_crates_via_metadata(ws) is None
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=0, stdout="{bad", stderr=""),
    )
    assert _targets._discover_crates_via_metadata(ws) is None
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=0, stdout='{"packages": 1}', stderr=""),
    )
    assert _targets._discover_crates_via_metadata(ws) is None
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            code=0,
            stdout=json.dumps(
                {
                    "packages": [
                        "skip",
                        {"name": "", "manifest_path": ""},
                        {"name": "out", "manifest_path": str(ext_dir / "Cargo.toml")},
                        {
                            "name": "p",
                            "manifest_path": str(pdir / "Cargo.toml"),
                            "targets": [
                                "skip",
                                {
                                    "name": "l",
                                    "kind": ["lib"],
                                    "src_path": "/outside/l.rs",
                                },
                            ],
                            "dependencies": ["skip", {"name": "x", "kind": None}],
                        },
                    ]
                }
            ),
            stderr="",
        ),
    )
    meta = _targets._discover_crates_via_metadata(ws)
    assert meta is not None and [c.name for c in meta] == ["p"]
    # Bare Cargo.toml root discovery + non-rust package part_rules/subtargets.
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "Cargo.toml").write_text(
        '[package]\nname = "b"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    assert [c.name for c in rust.discover_cargo_crates(bare, use_metadata=False)] == [
        "b"
    ]
    non_rust = Package(bare, ".", "b", (), extensions=("python",))
    assert _targets.part_rules(non_rust) == ()
    assert _targets.subtargets(non_rust) == ()
    # part_rules with empty crates dir, corrupt dep-footprints, narrow_cargo_targets.
    assert (
        _targets._crate_reads_pkg_version(
            bare, rust.discover_cargo_crates(bare, use_metadata=False)[0]
        )
        is False
    )
    fp_path = bare / _targets.DEP_FOOTPRINTS_REL
    fp_path.parent.mkdir(parents=True)
    fp_path.write_text("{bad", encoding="utf-8")
    assert (
        _targets._crate_reads_pkg_version(
            bare, rust.discover_cargo_crates(bare, use_metadata=False)[0]
        )
        is False
    )
    # Collect dep footprints merging duplicate crate entries & skipping non-deps .d.
    (bare / "target" / "debug" / "deps").mkdir(parents=True)
    (bare / "target" / "debug" / "build").mkdir(parents=True)
    (bare / "target" / "debug" / "build" / "skip.d").write_text(
        "x: y\n", encoding="utf-8"
    )
    (bare / "target" / "debug" / "deps" / "unknown-1.d").write_text(
        "x: y\n", encoding="utf-8"
    )
    (bare / "target" / "debug" / "deps" / "b-1.d").write_text(
        "x: a.rs\n", encoding="utf-8"
    )
    (bare / "target" / "debug" / "deps" / "b-2.d").write_text(
        "x: b.rs\n# env-dep:CARGO_PKG_VERSION=0.1.0\n", encoding="utf-8"
    )
    assert "b" in rust.collect_target_dep_footprints(bare)
    # _cache: symlink, ignored dir, packages=None, custom target_dir,
    # non-dict state, and build.rs modified-file invalidation.
    sym = bare / "link.rs"
    with contextlib.suppress(OSError):
        sym.symlink_to(bare / "Cargo.toml")
    (bare / ".git").mkdir()
    (bare / "build.rs").write_text("fn main(){}", encoding="utf-8")
    custom_t = tmp_path / "custom-target"
    rust.snapshot_cargo_inputs(bare, target_dir=custom_t)
    (bare / "build.rs").write_text('fn main(){ println!("x"); }', encoding="utf-8")
    (custom_t / "debug" / ".fingerprint").mkdir(parents=True)
    (custom_t / "debug" / ".fingerprint" / "b-file").write_text("x", encoding="utf-8")
    res_b = rust.restore_cargo_inputs(bare, target_dir=custom_t)
    assert "b" in res_b.invalidated_crates
    (custom_t / ".livery-mtime-cache.json").write_text("[]", encoding="utf-8")
    assert rust.restore_cargo_inputs(bare, target_dir=custom_t) == _cache.RestoreResult(
        0, 0, ()
    )
    _cache._remove_crate_artifacts(tmp_path / "missing-t", "b")
    assert _cache._workspace_crate_dirs(tmp_path / "nowhere", None) == {}
    # _toolchain: non-dict tables, non-list flags, string/list/invalid config rustflags.
    cfg_ws = tmp_path / "tc"
    cfg_ws.mkdir()
    assert _toolchain.declared_unstable_cargo_flags(cfg_ws) == ()
    (cfg_ws / "workshop.toml").write_text(
        '[workspace]\nname = "tc"\nextensions = ["rust"]\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        _toolchain, "read_contract", lambda _p: {"toolchain": {"rust": "nope"}}
    )
    assert _toolchain.declared_unstable_cargo_flags(cfg_ws) == ()
    monkeypatch.setattr(
        _toolchain,
        "read_contract",
        lambda _p: {"toolchain": {"rust": {"unstable-cargo-flags": "nope"}}},
    )
    assert _toolchain.declared_unstable_cargo_flags(cfg_ws) == ()
    (cfg_ws / ".cargo").mkdir()
    (cfg_ws / ".cargo" / "config.toml").write_text("[bad", encoding="utf-8")
    assert _toolchain._read_config_rustflags(cfg_ws) == []
    (cfg_ws / ".cargo" / "config.toml").write_text(
        '[build]\nrustflags = "-D warnings"\n', encoding="utf-8"
    )
    assert _toolchain._read_config_rustflags(cfg_ws) == ["-D", "warnings"]
    (cfg_ws / ".cargo" / "config.toml").write_text(
        "[build]\nrustflags = 42\n", encoding="utf-8"
    )
    assert _toolchain._read_config_rustflags(cfg_ws) == []
    (cfg_ws / ".cargo" / "config.toml").write_text(
        '[build]\nrustflags = ["-Zallow-features="]\n', encoding="utf-8"
    )
    assert _toolchain.apply_allow_features_guard(cfg_ws, {"RUSTC_BOOTSTRAP": "1"}) == {
        "RUSTC_BOOTSTRAP": "1"
    }
    assert _toolchain._read_config_rustflags(None) == []
    # _steps: audit trigger invokes verify_split_object_equivalence.
    from livery.extensions.rust import _steps
    from livery.workshop import PhaseContext

    pkg_b = Package(bare, ".", "b", (), extensions=("rust",))
    called: list[bool] = []
    monkeypatch.setattr(_steps, "scoped_packages", lambda *_a, **_k: (pkg_b,))
    monkeypatch.setattr(_steps, "resolve_rust_tool", lambda _r, _t: Path("/cargo"))
    monkeypatch.setattr(_steps, "rust_env", lambda _r, **_kw: {})
    monkeypatch.setattr(_steps, "_coverage_active", lambda _r: False)
    monkeypatch.setattr(
        footman, "run", lambda *_a, **_k: SimpleNamespace(code=0, stdout="", stderr="")
    )
    monkeypatch.setattr(_cache, "snapshot_cargo_inputs", lambda *_a, **_k: bare)
    monkeypatch.setattr(_targets, "collect_target_dep_footprints", lambda *_a, **_k: {})
    monkeypatch.setattr(
        _splitter, "verify_split_object_equivalence", lambda _r: called.append(True)
    )
    from livery.workshop_sdk import (
        TRIGGER_VARIABLE,
    )

    monkeypatch.setenv(TRIGGER_VARIABLE, "audit")
    run_step(
        PhaseContext(
            root=bare,
            packages=(pkg_b,),
            arguments=(),
        ),
        _steps.build_cargo,
    )
    assert called == [True]


def test_remaining_rust_polyglot_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover final edge branches across _toolchain, _cache, _splitter, and _targets."""
    # _toolchain: non-dict [build] & existing -Zallow-features= in encoded flags.
    tc = tmp_path / "tc2"
    (tc / ".cargo").mkdir(parents=True)
    (tc / "workshop.toml").write_text(
        '[workspace]\nname = "tc"\nextensions = ["rust"]\n', encoding="utf-8"
    )
    (tc / ".cargo" / "config.toml").write_text('build = "nope"\n', encoding="utf-8")
    assert _toolchain._read_config_rustflags(tc) == []
    enc = {"RUSTC_BOOTSTRAP": "1", "CARGO_ENCODED_RUSTFLAGS": "-Zallow-features="}
    assert _toolchain.apply_allow_features_guard(tc, dict(enc)) == enc

    # _cache: missing crate dir, workshop.toml packages=None, newer root file, non-dir
    # .fingerprint, non-dict old_crate.
    cws = tmp_path / "cws"
    pkg_core, pkg_app = _init_cargo_ws(cws)
    assert _cache._scan_crate_tree(cws, cws / "nope") == ({}, {}, 0)
    custom_t = tmp_path / "ct"
    rust.snapshot_cargo_inputs(cws, packages=None, target_dir=custom_t)
    future_ns = time.time_ns() + 60_000_000_000
    os.utime(cws / "Cargo.toml", ns=(future_ns, future_ns))
    rust.snapshot_cargo_inputs(cws, packages=(pkg_core, pkg_app), target_dir=custom_t)
    (custom_t / ".fingerprint").write_text("file", encoding="utf-8")
    _cache._remove_crate_artifacts(custom_t, "acme-core")
    (custom_t / ".livery-mtime-cache.json").write_text(
        json.dumps({"crates": {"acme-core": "nope"}, "files": {}}), encoding="utf-8"
    )
    assert (
        rust.restore_cargo_inputs(
            cws, packages=(pkg_core, pkg_app), target_dir=custom_t
        ).invalidated_crates
        == ()
    )

    # _splitter: nested block comments, item-end literals/comments, ar edges.
    assert _splitter._is_char_literal_end("'éx".encode(), 0) is None
    assert _splitter.mask_non_doc_comments(b'"unterm') == b'"unterm'
    cr_masked = _splitter.mask_non_doc_comments(b"// cr\r\n/* cr\r\n */ /x")
    assert b"\r\n" in cr_masked and cr_masked.endswith(b"/x")
    assert _splitter._skip_ws_and_doc_comments(b"/** o /* i */ */ x", 0) == 17
    assert _splitter._scan_balanced(b"{ /* o /* i */ */ }", 0, 123, 125) == 19
    assert _splitter._scan_balanced(b'{ "unterm', 0, 123, 125) == 9
    assert _splitter._scan_item_end(b'const X: &str = r#";"#; // c\n', 0) == 23
    assert _splitter._scan_item_end(b'const Y: &str = "a\\"b";', 0) == 23
    assert _splitter._scan_item_end(b"const Z: i32 = 'x';", 0) == 19
    assert _splitter._scan_item_end(b"const W: i32 = // ;\n1;", 0) == 22
    assert _splitter._scan_item_end(b"const V: i32 = /* a /* b */ */ 1;", 0) == 33
    assert _splitter._scan_item_end(b'const U: &str = "a";', 0) == 20
    gnu_missing_off = (
        b"!<arch>\n"
        + _ar_member("//", b"only\n")
        + _ar_member("/99", b"x")
        + _ar_member("foo.txt/", b"txt")
    )
    assert _splitter.extract_rlib_objects(gnu_missing_off) == {}

    # _targets: duplicate/outside targets, dict/missing deps, metadata w/o Cargo.toml,
    # two-crate metadata deps, empty crates/, invalid sub-crate, parse_depinfo edges,
    # collect w/o target, _crate_reads_pkg_version fallback, narrow_cargo_targets modes.
    t2 = tmp_path / "t2"
    p_a = t2 / "packages" / "a"
    p_b = t2 / "packages" / "b"
    (p_a / "src" / "bin" / "sb").mkdir(parents=True)
    (p_a / "src" / "bin" / "sb" / "main.rs").write_text("fn main(){}", encoding="utf-8")
    (p_a / "src" / "lib.rs").write_text(
        'pub fn v() -> &\'static str { env!("CARGO_PKG_VERSION") }\n', encoding="utf-8"
    )
    (p_a / "Cargo.toml").write_text(
        '[package]\nname = "a"\nversion = "0.1.0"\n'
        '[[bin]]\nname = "sb"\npath = "src/bin/sb/main.rs"\n'
        '[[bin]]\nname = "out"\npath = "../../../outside.rs"\n'
        '[dependencies]\nb = { version = "0.1.0" }\n'
        'c = { path = "../missing" }\n',
        encoding="utf-8",
    )
    (p_b / "src").mkdir(parents=True)
    (p_b / "Cargo.toml").write_text(
        '[package]\nname = "b"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (t2 / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["packages/a", "packages/b"]\n', encoding="utf-8"
    )
    (t2 / "workshop.toml").write_text(
        '[workspace]\nname = "t2"\nextensions = ["rust"]\n', encoding="utf-8"
    )
    found_ab = _targets._discover_crates_static(t2, (p_a, p_b))
    by_ab = {c.name: c for c in found_ab}
    assert by_ab["a"].local_deps == ("b",)
    assert any(t.name == "out" for t in by_ab["a"].targets)
    assert _targets._discover_crates_via_metadata(tmp_path / "no-cargo") is None
    monkeypatch.setattr(_targets, "resolve_rust_tool", lambda _r, _t: Path("/cargo"))
    monkeypatch.setattr(_targets, "rust_env", lambda _r: {})
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            code=0,
            stdout=json.dumps(
                {
                    "packages": [
                        {
                            "name": "a",
                            "manifest_path": str(p_a / "Cargo.toml"),
                            "targets": [],
                            "dependencies": [
                                {"name": "b", "kind": None},
                                {"name": "b", "kind": "dev"},
                            ],
                        },
                        {
                            "name": "b",
                            "manifest_path": str(p_b / "Cargo.toml"),
                            "targets": [],
                            "dependencies": [],
                        },
                    ]
                }
            ),
            stderr="",
        ),
    )
    meta_ab = _targets._discover_crates_via_metadata(t2)
    assert meta_ab is not None and meta_ab[0].local_deps == ("b",)
    pkg_a = Package(p_a, "packages/a", "a", (), extensions=("rust",))
    pkg_b = Package(p_b, "packages/b", "b", (), extensions=("rust",))
    assert [
        c.name for c in rust.discover_cargo_crates(t2, pkg_a, use_metadata=False)
    ] == ["a"]
    (p_b / "crates").mkdir()
    assert _targets.subtargets(pkg_b) == ()
    (p_b / "crates" / "bad").mkdir()
    (p_b / "crates" / "bad" / "Cargo.toml").write_text("[bad", encoding="utf-8")
    assert _targets.subtargets(pkg_b) == ()
    assert rust.parse_depinfo("blank\n\nout.rlib: /outside/x.rs \\\n", t2) == (
        (),
        False,
    )
    assert rust.collect_target_dep_footprints(tmp_path / "no-target") == {}
    assert _targets._crate_reads_pkg_version(t2, by_ab["a"]) is True
    assert _targets._crate_reads_pkg_version(t2, by_ab["b"]) is False
    assert rust.narrow_cargo_targets(t2, (), changed_paths=[]).build_crates == ()
    plan_meta = rust.narrow_cargo_targets(t2, (pkg_a, pkg_b), use_metadata=True)
    assert set(plan_meta.build_crates) == {"a", "b"}
    # Integration-test-only, helper-in-tests/, and inline-test-only narrowing.
    plan_it = rust.narrow_cargo_targets(
        cws, (pkg_core, pkg_app), changed_paths=["packages/core/tests/int_a.rs"]
    )
    assert plan_it.nextest_target_args == ("--test", "int_a")
    assert plan_it.doctest_crates == ()
    plan_hlp = rust.narrow_cargo_targets(
        cws, (pkg_core, pkg_app), changed_paths=["packages/core/tests/helper.rs"]
    )
    assert plan_hlp.nextest_target_args == ()
    lib_file = pkg_core.directory / "src" / "lib.rs"
    old_lib = lib_file.read_bytes()
    lib_file.write_bytes(old_lib + b"// comment-only change\n")
    plan_inline = rust.narrow_cargo_targets(
        cws,
        (pkg_core, pkg_app),
        changed_paths=["packages/core/src/lib.rs"],
        before_bytes={"packages/core/src/lib.rs": old_lib},
    )
    assert plan_inline.build_crates == ("acme-core",)
    assert plan_inline.rustdoc_crates == ()
    # Final _splitter & _targets branches: build.rs piece, auto*=false, empty subdirs,
    # non-crate dep-info, version-only w/o existing file, empty metadata fallback.
    assert rust.digest_rust_source_piece(
        cws, "packages/core/build.rs", "source", b"fn main(){}"
    )
    assert rust.digest_rust_source_piece(cws, "outside.rs", "source", b"fn a(){}")
    no_auto = tmp_path / "noauto"
    (no_auto / "src" / "bin" / "empty").mkdir(parents=True)
    (no_auto / "tests" / "empty").mkdir(parents=True)
    (no_auto / "benches" / "empty").mkdir(parents=True)
    assert (
        _targets._static_crate_targets(
            no_auto,
            no_auto,
            {
                "package": {
                    "name": "na",
                    "autolib": False,
                    "autobins": False,
                    "autotests": False,
                    "autobenches": False,
                }
            },
        )
        == ()
    )
    assert (
        _targets._static_crate_targets(no_auto, no_auto, {"package": {"name": "na"}})
        == ()
    )
    # Empty Cargo.toml crate dir with no matching metadata entry & unreadable src/*.rs.
    unreadable = t2 / "packages" / "b" / "src" / "unreadable.rs"
    unreadable.mkdir()
    assert _targets._crate_reads_pkg_version(t2, by_ab["b"]) is False
    # Verify _splitter branches: mod without brace, empty/duplicate equivalence inputs.
    spans_nb: list[tuple[int, int]] = []
    _splitter._collect_inline_test_spans(b"mod no_brace;", 0, 13, spans_nb)
    assert spans_nb == []
    assert (
        _splitter.verify_split_object_equivalence(
            cws, changed_files=["packages/core/src/lib.rs"]
        )
        == ()
    )
    # _splitter: symlink outside crate and non-.rs path attr.
    outside_rs = tmp_path / "ext_outside.rs"
    outside_rs.write_text("pub fn o() {}\n", encoding="utf-8")
    link_rs = pkg_core.directory / "src" / "ext_link.rs"
    with contextlib.suppress(OSError):
        link_rs.symlink_to(outside_rs)
        assert rust.digest_rust_source_piece(
            cws, "packages/core/src/ext_link.rs", "source", b"pub fn o() {}\n"
        )
    assert _splitter._scan_item_end(b'const S: &str = "unterm', 0) == 23
    non_rs = tmp_path / "nonrs"
    (non_rs / "src").mkdir(parents=True)
    (non_rs / "src" / "lib.rs").write_text(
        '#[cfg(test)]\n#[path = "custom.bin"]\nmod f;\n', encoding="utf-8"
    )
    assert rust.discover_cfg_test_mod_files(non_rs) == ()
    # _targets remaining branches.
    only_sub = tmp_path / "onlysub"
    (only_sub / "crates" / "empty").mkdir(parents=True)
    assert (
        _targets._package_crate_dirs(
            Package(only_sub, ".", "os", (), extensions=("rust",))
        )
        == ()
    )
    assert rust.discover_cargo_crates(tmp_path / "no-ws", use_metadata=False) == ()
    assert _targets._split_dep_tokens("a  b  ") == ["a", "b"]
    assert rust.parse_depinfo("# plain comment\nout.rlib:\n", t2) == ((), False)
    assert (
        rust.depinfo_to_footprint(t2, "missing/Cargo.toml", "out.rlib:\n").pieces == {}
    )
    # Diamond reverse-dependents graph.
    diamond = (
        _targets.CargoCrate("d", "d", (), ()),
        _targets.CargoCrate("b", "b", (), ("d",)),
        _targets.CargoCrate("c", "c", (), ("d",)),
        _targets.CargoCrate("a", "a", (), ("b", "c")),
    )
    assert _targets._reverse_crate_dependents(diamond, {"d"}) == {"a", "b", "c", "d"}
    # Build-inputs change in Cargo.toml + metadata fallback + duplicate crate dir.
    monkeypatch.setattr(_targets, "_discover_crates_via_metadata", lambda _r: None)
    core_toml = pkg_core.directory / "Cargo.toml"
    old_ct = core_toml.read_bytes()
    core_toml.write_bytes(old_ct + b'[dependencies]\nfoo = "1.0"\n')
    plan_bi = rust.narrow_cargo_targets(
        cws,
        (pkg_core, pkg_core, pkg_app),
        changed_paths=["packages/core/Cargo.toml"],
        before_bytes={"packages/core/Cargo.toml": old_ct},
        use_metadata=True,
    )
    assert "acme-core" in plan_bi.build_crates
    core_toml.write_bytes(old_ct)


@pytest.mark.parametrize(
    ("source", "masked"),
    [
        (b"a // b\nc", b"a     \nc"),
        (b"a // no line end", b"a               "),
        (b"/// doc\n//! doc\n//// not\n", b"/// doc\n//! doc\n        \n"),
        (b"/* a /* b */ c */ d", b"                  d"),
        (b"/* never\r\nclosed", b"        \r\n      "),
        (b"/** doc */ /*! doc */ /**/ x", b"/** doc */ /*! doc */      x"),
        (b'"// text" // c', b'"// text"     '),
        (b'"\\"// text" // c', b'"\\"// text"     '),
        (b'"never closed // c', b'"never closed // c'),
        (b'r#"a"// b"# // c', b'r#"a"// b"#     '),
        (b'br"\\" // c', b'br"\\"     '),
        (b'for"a" // c', b'for"a"     '),
        (b"'\"' // c", b"'\"'     "),
        (b"&'a str // c", b"&'a str     "),
    ],
)
def test_comments_are_masked_and_literals_are_not(source: bytes, masked: bytes) -> None:
    from livery.extensions.rust import _splitter

    assert _splitter.mask_non_doc_comments(source) == masked


def test_an_item_ends_outside_its_literals_and_comments() -> None:
    from livery.extensions.rust import _splitter

    for item in (
        b"const A: [u8; 2] = [1, 2];",
        b'const B: &str = ";";',
        b"const C: char = ';';",
        b'fn d(x: [u8; 1]) { let s = "}"; /* } */ // }\n }',
        b'fn e() { let r = r#"}"#; { } }',
    ):
        assert _splitter._scan_item_end(item + b" fn next() {}", 0) == len(item)
    # An item that never ends reaches the end of the file.
    assert _splitter._scan_item_end(b"fn f() { (", 0) == 10


def test_digesting_a_crate_reads_each_file_s_declarations_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each digest asks which files are tests alone, and the answer spans the crate."""
    from livery.extensions.rust import _splitter

    crate = tmp_path / "packages" / "kit"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text('[package]\nname = "kit"\n', "utf-8")
    sources = {
        "lib.rs": "#[cfg(test)]\nmod checks;\npub fn a() {}\n",
        "checks.rs": "fn helper() {}\n",
        "other.rs": "pub fn b() {}\n",
    }
    for name, text in sources.items():
        (crate / "src" / name).write_text(text, "utf-8")
    reads: list[bytes] = []
    declarations = _splitter._cfg_test_mods

    def counted(content: bytes) -> tuple[tuple[str, str | None], ...]:
        reads.append(content)
        return declarations(content)

    monkeypatch.setattr(_splitter, "_cfg_test_mods", counted)
    monkeypatch.setattr(_splitter, "_DECLARED", {})

    def tests_piece(name: str) -> str:
        path = f"packages/kit/src/{name}"
        content = (tmp_path / path).read_bytes()
        return _splitter.digest_rust_source_piece(tmp_path, path, "tests", content)

    empty = hashlib.sha256(b"").hexdigest()
    digests = {name: tests_piece(name) for name in sources}
    assert digests["checks.rs"] != empty
    assert digests["other.rs"] == empty
    assert len(reads) == len(sources)

    # An edit to one file reads that file again, and its new answer counts.
    (crate / "src" / "lib.rs").write_text("pub fn a() {}\n", "utf-8")
    assert tests_piece("checks.rs") == empty
    assert len(reads) == len(sources) + 1


def test_a_source_that_is_gone_declares_no_test_module(tmp_path: Path) -> None:
    from livery.extensions.rust import _splitter

    assert _splitter._declared_test_mods(tmp_path / "gone.rs") == ()
