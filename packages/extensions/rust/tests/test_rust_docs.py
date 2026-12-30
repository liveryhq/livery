"""Tests for ``[for.docs]`` ``docs.rustdoc`` generation and site integration."""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.rust as rust
import livery.footman as footman
from livery.extensions.rust import _docs
from livery.footman import Failed
from livery.toolroom import Home, Record, Store, StoreError, resolve
from livery.workshop import Package, PhaseContext
from livery.workshop._ci_generate import static_tool_subset
from livery.workshop._extensions import (
    declaration,
    mount_extensions,
)
from livery.workshop._extensions import (
    restore as restore_extensions,
)
from livery.workshop._extensions import (
    snapshot as snapshot_extensions,
)
from livery.workshop._steps import (
    restore as restore_steps,
)
from livery.workshop._steps import (
    snapshot as snapshot_steps,
)
from livery.workshop._steps import (
    steps_by_name,
)
from livery.workshop._triggers import (
    restore as restore_triggers,
)
from livery.workshop._triggers import (
    snapshot as snapshot_triggers,
)
from livery.workshop.testing import CLAUSES, Clause, Subject

REPO_ROOT = Path(__file__).resolve().parents[4]

WS_RUST_DOCS = """\
[workspace]
name = "acme"
description = "Acme Rust workspace."
namespace = "acme"
authors = [{ name = "Acme", email = "dev@acme.test" }]
copyright-year = "2026"
extensions = ["docs", "rust"]
"""


def _make_crate(
    pkg_dir: Path,
    *,
    crate_name: str,
    lib_rs: str | None = None,
    main_rs: str | None = None,
    extra_toml: str = "",
) -> None:
    (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "Cargo.toml").write_text(
        f'[package]\nname = "{crate_name}"\n'
        f'version = "0.1.0"\nedition = "2024"\n{extra_toml}',
        encoding="utf-8",
    )
    if lib_rs is not None:
        (pkg_dir / "src" / "lib.rs").write_text(lib_rs, encoding="utf-8")
    if main_rs is not None:
        (pkg_dir / "src" / "main.rs").write_text(main_rs, encoding="utf-8")


def _try_provision_rust(root: Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Provision pinned ``rust`` from the local toolroom store if available."""
    from livery.workshop import store_home

    home: Home = store_home()
    store = Store(home, offline=False)
    record = Record.load(
        REPO_ROOT / "packages" / "toolroom-registry" / "records" / "rust.jsonl"
    )
    deployment = resolve(record, "1.100.1", store.host)
    assert deployment is not None
    try:
        ensured = store.supply("rust", record.kind, "1.100.1", deployment)
    except (StoreError, OSError):
        return False
    from livery.toolroom import Env, ToolReceipt

    receipt = ToolReceipt(
        tool="rust",
        version="1.100.1",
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
    Env.for_project(root).write_receipts({"rust": receipt}, host=store.host)
    monkeypatch.setenv("CARGO_HOME", str(root / ".cargo-home"))
    return True


@pytest.fixture
def mounted_rust_docs(tmp_path: Path) -> Iterator[Path]:
    """Mount ``docs`` + ``rust`` in an isolated workspace and restore registries."""
    from livery.footman import _registry as registry

    ext_snap = snapshot_extensions(initial=True)
    step_snap = snapshot_steps(initial=True)
    trig_snap = snapshot_triggers(initial=True)
    root = tmp_path / "mounted-ws"
    root.mkdir()
    (root / "workshop.toml").write_text(WS_RUST_DOCS, encoding="utf-8")
    with registry.capture():
        mount_extensions(root)
    try:
        yield root
    finally:
        restore_steps(step_snap)
        restore_triggers(trig_snap)
        restore_extensions(ext_snap)


# --- Conformance, refusals, and omissions first ---------------------------------------


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_rust_for_docs_conforms(clause: Clause, mounted_rust_docs: Path) -> None:
    del mounted_rust_docs
    found = declaration("rust")
    assert found is not None
    assert "docs" in found.targets
    rust_steps = tuple(
        record for record in steps_by_name().values() if record.extension == "rust"
    )
    assert "docs.rustdoc" in {record.name for record in rust_steps}
    subject = Subject(
        "livery.extensions.rust",
        sets=(("cpp", "rust"), ("cpp", "docs", "rust")),
        steps=rust_steps,
    )
    assert clause.judge(subject) == []


def test_ci_static_tool_subset_includes_rust_when_docs_and_rust_listed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["docs", "rust"]\n',
        encoding="utf-8",
    )
    # Without toolroom.lock, static_tool_subset still identifies rust as required.
    mode_nolock, subset_nolock, _ = static_tool_subset(root)
    assert mode_nolock == "subset"
    assert "rust" in subset_nolock

    # With a toolroom.lock containing [tools.rust], subset includes rust and hashes it.
    (root / "toolroom.lock").write_text(
        'schema = 1\nhosts = ["macos-arm64", "linux-x64"]\n\n'
        '[tools.rust]\nversion = "1.100.1"\n'
        'source = "packages/toolroom-registry/records"\n',
        encoding="utf-8",
    )
    mode, subset, lock_hash = static_tool_subset(root)
    assert mode == "subset"
    assert "rust" in subset
    assert lock_hash


def test_api_false_omits_rustdoc_and_nav_api_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "packages" / "hidden-rs"
    _make_crate(pkg_dir, crate_name="hidden-rs", lib_rs="pub fn secret() {}\n")
    (tmp_path / "workshop.toml").write_text(WS_RUST_DOCS, encoding="utf-8")
    (pkg_dir / "workshop.toml").write_text(
        "\n[docs]\napi = false\n",
        encoding="utf-8",
    )
    stale_gen = pkg_dir / "docs" / "_generated"
    (stale_gen / "api").mkdir(parents=True)
    (stale_gen / "api" / "index.md").write_text("stale\n", encoding="utf-8")
    (stale_gen / "nav.api.toml").write_text("nav = []\n", encoding="utf-8")

    pkg = Package(pkg_dir, "packages/hidden-rs", "hidden-rs", (), extensions=("rust",))
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: pytest.fail("cargo doc must not run when api = false"),
    )
    assert _docs.documented_crates(pkg) == ()
    assert _docs.build_rustdoc_pages(tmp_path, (pkg,)) == []
    assert not (stale_gen / "api").exists()
    assert not (stale_gen / "nav.api.toml").exists()


def test_failed_cargo_doc_refuses_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "packages" / "core-rs"
    _make_crate(pkg_dir, crate_name="core-rs", lib_rs="pub fn ok() {}\n")
    (tmp_path / "workshop.toml").write_text(WS_RUST_DOCS, encoding="utf-8")
    (pkg_dir / "workshop.toml").write_text(
        "",
        encoding="utf-8",
    )
    pkg = Package(pkg_dir, "packages/core-rs", "core-rs", (), extensions=("rust",))

    fake_cargo = tmp_path / "bin" / "cargo"
    monkeypatch.setattr(_docs, "resolve_rust_tool", lambda _r, _b: fake_cargo)
    seen_packages: list[object] = []

    def fake_rust_env(_r: Path, **kw: object) -> dict[str, str]:
        seen_packages.append(kw.get("packages"))
        return {"RUSTDOCFLAGS": "--cfg docsrs"}

    monkeypatch.setattr(_docs, "rust_env", fake_rust_env)
    seen: list[tuple[list[str], dict[str, str]]] = []

    def fail_run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        raw_env = kwargs.get("env")
        env = (
            {str(k): str(v) for k, v in raw_env.items()}
            if isinstance(raw_env, Mapping)
            else {}
        )
        seen.append((list(argv), env))
        return SimpleNamespace(code=1, stdout="", stderr="broken rustdoc invocation\n")

    monkeypatch.setattr(footman, "run", fail_run)
    with pytest.raises(Failed, match="cargo doc exited 1:\nbroken rustdoc invocation"):
        _docs.rustdoc_run(PhaseContext(root=tmp_path, packages=(pkg,)))

    assert seen_packages == [(pkg,)]
    argv, env = seen[0]
    assert argv[0] == str(fake_cargo)
    assert argv[1:4] == ["doc", "--no-deps", "--locked"]
    assert "--target-dir" in argv
    assert "-p" in argv and "core-rs" in argv
    flags = env["RUSTDOCFLAGS"]
    assert flags.startswith("--cfg docsrs ")
    assert "--extend-css .workshop/.cache/rustdoc/zensical-bridge.css" in flags
    assert "--html-in-header .workshop/.cache/rustdoc/zensical-header.html" in flags


def test_documented_crates_variants_and_multi_package_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "workshop.toml").write_text(WS_RUST_DOCS, encoding="utf-8")

    # Non-rust package, empty crate, invalid [package], and custom lib/bin variants.
    py_dir = tmp_path / "packages" / "py-pkg"
    py_dir.mkdir(parents=True)
    (py_dir / "workshop.toml").write_text("", encoding="utf-8")
    (py_dir / "pyproject.toml").write_text(
        '[project]\nname = "py-pkg"\n', encoding="utf-8"
    )
    py_pkg = Package(py_dir, "packages/py-pkg", "py-pkg", (), extensions=("python",))
    assert _docs.documented_crates(py_pkg) == ()

    empty_dir = tmp_path / "packages" / "empty-rs"
    empty_dir.mkdir(parents=True)
    (empty_dir / "workshop.toml").write_text("", encoding="utf-8")
    (empty_dir / "Cargo.toml").write_text('package = "bad"\n', encoding="utf-8")
    empty_pkg = Package(
        empty_dir, "packages/empty-rs", "empty-rs", (), extensions=("rust",)
    )
    assert _docs.documented_crates(empty_pkg) == ()

    nameless_dir = tmp_path / "packages" / "nameless-rs"
    nameless_dir.mkdir(parents=True)
    (nameless_dir / "workshop.toml").write_text("", encoding="utf-8")
    (nameless_dir / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
    nameless_pkg = Package(
        nameless_dir, "packages/nameless-rs", "nameless-rs", (), extensions=("rust",)
    )
    assert _docs.documented_crates(nameless_pkg) == ()

    notarget_dir = tmp_path / "packages" / "notarget-rs"
    _make_crate(notarget_dir, crate_name="notarget-rs")
    (notarget_dir / "workshop.toml").write_text("", encoding="utf-8")
    notarget_pkg = Package(
        notarget_dir, "packages/notarget-rs", "notarget-rs", (), extensions=("rust",)
    )
    assert _docs.documented_crates(notarget_pkg) == ()

    custom_dir = tmp_path / "packages" / "custom-lib"
    _make_crate(
        custom_dir,
        crate_name="custom-lib",
        extra_toml='\n[lib]\nname = "my_custom"\n',
    )
    (custom_dir / "workshop.toml").write_text("", encoding="utf-8")
    custom_pkg = Package(
        custom_dir, "packages/custom-lib", "custom-lib", (), extensions=("rust",)
    )
    assert _docs.documented_crates(custom_pkg) == (("custom-lib", ("my_custom",)),)

    bin_dir = tmp_path / "packages" / "cli-rs"
    _make_crate(bin_dir, crate_name="cli-rs", main_rs="fn main() {}\n")
    (bin_dir / "workshop.toml").write_text("", encoding="utf-8")
    bin_pkg = Package(bin_dir, "packages/cli-rs", "cli-rs", (), extensions=("rust",))
    assert _docs.documented_crates(bin_pkg) == (("cli-rs", ("cli_rs",)),)

    # Multi-crate package under crates/* with both lib and sub-bin crate
    multi_dir = tmp_path / "packages" / "multi-rs"
    multi_dir.mkdir(parents=True, exist_ok=True)
    (multi_dir / "workshop.toml").write_text("", encoding="utf-8")
    _make_crate(
        multi_dir / "crates" / "sub-lib",
        crate_name="sub-lib",
        lib_rs="pub fn a() {}\n",
    )
    _make_crate(
        multi_dir / "crates" / "sub-bin",
        crate_name="sub-bin",
        main_rs="fn main() {}\n",
        extra_toml='\n[[bin]]\nname = "sub-cli"\npath = "src/main.rs"\n',
    )
    _make_crate(
        multi_dir / "crates" / "sub-auto",
        crate_name="sub-auto",
        main_rs="fn main() {}\n",
    )
    _make_crate(
        multi_dir / "crates" / "sub-named-bin",
        crate_name="sub-named-bin",
        main_rs="fn main() {}\n",
        extra_toml='\n[[bin]]\nname = "sub-named-bin"\npath = "src/main.rs"\n',
    )
    (multi_dir / "crates" / "sub-disabled-bin").mkdir(parents=True, exist_ok=True)
    (multi_dir / "crates" / "sub-disabled-bin" / "Cargo.toml").write_text(
        '[package]\nname = "sub-disabled-bin"\nversion = "0.1.0"\n'
        'edition = "2024"\nautobins = false\n[dependencies]\n',
        encoding="utf-8",
    )
    (multi_dir / "crates" / "sub-bad-bin").mkdir(parents=True, exist_ok=True)
    (multi_dir / "crates" / "sub-bad-bin" / "Cargo.toml").write_text(
        'bin = ["not-a-dict", { other = 1 }]\n\n'
        '[package]\nname = "sub-bad-bin"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    multi_pkg = Package(
        multi_dir, "packages/multi-rs", "multi-rs", (), extensions=("rust",)
    )
    assert _docs.documented_crates(multi_pkg) == (
        ("sub-auto", ("sub_auto",)),
        ("sub-bin", ("sub_cli",)),
        ("sub-lib", ("sub_lib",)),
        ("sub-named-bin", ("sub_named_bin",)),
    )

    # Simulate cargo doc producing HTML for sub_lib and cli_rs, but missing my_custom
    fake_cargo = tmp_path / "bin" / "cargo"
    monkeypatch.setattr(_docs, "resolve_rust_tool", lambda _r, _b: fake_cargo)
    monkeypatch.setattr(_docs, "rust_env", lambda _r, **_kw: {})

    def fake_doc(argv: list[str], **_k: object) -> SimpleNamespace:
        td_idx = argv.index("--target-dir")
        doc_root = Path(argv[td_idx + 1]) / "doc"
        (doc_root / "static.files").mkdir(parents=True, exist_ok=True)
        (doc_root / "static.files" / "rustdoc.css").write_text(
            "/* css */", encoding="utf-8"
        )
        for crate_dir_name in ("cli_rs", "sub_lib", "sub_cli"):
            (doc_root / crate_dir_name).mkdir(parents=True, exist_ok=True)
            (doc_root / crate_dir_name / "index.html").write_text(
                f"<h1>{crate_dir_name}</h1>\n", encoding="utf-8"
            )
            (doc_root / "src" / crate_dir_name).mkdir(parents=True, exist_ok=True)
            (doc_root / "src" / crate_dir_name / "lib.rs.html").write_text(
                "code\n", encoding="utf-8"
            )
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", fake_doc)
    written = _docs.build_rustdoc_pages(
        tmp_path, (py_pkg, empty_pkg, notarget_pkg, custom_pkg, bin_pkg, multi_pkg)
    )
    assert written == ["cli-rs", "multi-rs"]

    # Empty workspace / no-package run skips cleanly via rustdoc_run
    _docs.rustdoc_run(PhaseContext(root=tmp_path, packages=()))
    _docs.rustdoc_run(PhaseContext(root=tmp_path, packages=(py_pkg,)))

    # Package digester tracks Cargo.toml, build.rs, src/*.rs, and opt-outs.
    digester = _docs.package_digester(tmp_path)(tmp_path, (py_pkg, empty_pkg, bin_pkg))
    assert digester(py_pkg) == ""
    bare_rs_dir = tmp_path / "packages" / "no-cargo"
    bare_rs_dir.mkdir(parents=True)
    (bare_rs_dir / "workshop.toml").write_text('name = "no-cargo"\n', encoding="utf-8")
    bare_rs_pkg = Package(
        bare_rs_dir, "packages/no-cargo", "no-cargo", (), extensions=("rust",)
    )
    assert digester(bare_rs_pkg) == ""
    (bin_dir / "build.rs").write_text("fn main() {}\n", encoding="utf-8")
    (bin_dir / "tests").mkdir()
    (bin_dir / "tests" / "it.rs").write_text("#[test] fn t() {}\n", encoding="utf-8")
    d1 = digester(bin_pkg)
    assert len(d1) == 64
    (bin_dir / "tests" / "it.rs").write_text("#[test] fn t2() {}\n", encoding="utf-8")
    assert digester(bin_pkg) == d1
    (bin_dir / "src" / "main.rs").write_text(
        'fn main() { println!("hi"); }\n', encoding="utf-8"
    )
    assert digester(bin_pkg) != d1
    # Crate without src/ hashes Cargo.toml cleanly.
    no_src_dir = tmp_path / "packages" / "nosrc-rs"
    no_src_dir.mkdir(parents=True)
    (no_src_dir / "workshop.toml").write_text("", encoding="utf-8")
    (no_src_dir / "Cargo.toml").write_text(
        '[package]\nname = "nosrc-rs"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    no_src_pkg = Package(
        no_src_dir, "packages/nosrc-rs", "nosrc-rs", (), extensions=("rust",)
    )
    assert len(digester(no_src_pkg)) == 64

    # cli-rs only gets cli_rs, not sub_lib/sub_cli
    cli_api = bin_dir / "docs" / "_generated" / "api"
    assert (cli_api / "cli_rs" / "index.html").is_file()
    assert not (cli_api / "sub_lib").exists()
    assert not (cli_api / "src" / "sub_lib").exists()
    # custom-lib produced no doc dir so its generated api stays clean
    assert not (custom_dir / "docs" / "_generated" / "api").exists()
    # multi-rs index links both sub-bin and sub-lib
    multi_index = (multi_dir / "docs" / "_generated" / "api" / "index.md").read_text(
        encoding="utf-8"
    )
    assert "[`sub-bin`](sub_cli/index.html)" in multi_index
    assert "[`sub-lib`](sub_lib/index.html)" in multi_index


# --- Live rust 1.100.1 + real Zensical end-to-end build -------------------------------


def test_live_rustdoc_and_zensical_docs_build_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs_site = pytest.importorskip("livery.extensions.docs._site")
    if shutil.which("zensical") is None:
        pytest.skip("zensical is not on PATH")
    root = tmp_path / "ws"
    root.mkdir()
    if not _try_provision_rust(root, monkeypatch):
        pytest.skip("rust 1.100.1 is not cached in the offline toolroom store")
    (root / "docs").mkdir()
    (root / "docs" / "index.md").write_text(
        "# Home\n\nWorkspace home.\n", encoding="utf-8"
    )
    (root / "overrides").mkdir()
    (root / "overrides" / "main.html").write_text(
        "{% extends 'base.html' %}\n", encoding="utf-8"
    )
    (root / "workshop.toml").write_text(
        WS_RUST_DOCS + '\n[docs]\ntitle = "Acme Rust Docs"\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text('[project]\nname = "acme"\n', encoding="utf-8")

    # 1. Documented rust-library package
    core_dir = root / "packages" / "acme-core"
    _make_crate(
        core_dir,
        crate_name="acme-core",
        lib_rs=(
            "//! Core Rust crate.\n\n"
            "/// Return a friendly greeting.\n"
            'pub fn greet() -> &\'static str { "hello" }\n'
        ),
    )
    (core_dir / "workshop.toml").write_text(
        "",
        encoding="utf-8",
    )
    (core_dir / "docs").mkdir()
    (core_dir / "docs" / "index.md").write_text(
        "# acme-core\n\nCore library overview.\n", encoding="utf-8"
    )

    # 2. Opted-out rust-library package ([docs] api = false)
    hidden_dir = root / "packages" / "acme-hidden"
    _make_crate(
        hidden_dir,
        crate_name="acme-hidden",
        lib_rs="/// Internal helper.\npub fn internal() -> i32 { 42 }\n",
    )
    (hidden_dir / "workshop.toml").write_text(
        "\n[docs]\napi = false\n",
        encoding="utf-8",
    )
    (hidden_dir / "docs").mkdir()
    (hidden_dir / "docs" / "index.md").write_text(
        "# acme-hidden\n\nHidden crate overview.\n", encoding="utf-8"
    )

    (root / "Cargo.toml").write_text(
        '[workspace]\nresolver = "2"\n'
        'members = ["packages/acme-core", "packages/acme-hidden"]\n',
        encoding="utf-8",
    )
    subprocess.run(
        [str(rust.resolve_rust_tool(root, "cargo")), "generate-lockfile"],
        cwd=root,
        env=rust.rust_env(root),
        check=True,
    )

    from livery.footman import _registry as registry

    ext_snap = snapshot_extensions(initial=True)
    step_snap = snapshot_steps(initial=True)
    trig_snap = snapshot_triggers(initial=True)
    try:
        with registry.capture():
            mount_extensions(root)
        monkeypatch.chdir(root)
        monkeypatch.setattr("livery.workshop.ci_run", lambda: None)
        monkeypatch.setattr(docs_site, "guidance", lambda _r, _a: [])

        docs_site.docs_build()

        # Verify zensical.toml navigation: acme-core has API; acme-hidden does not.
        config_text = (root / "zensical.toml").read_text(encoding="utf-8")
        parsed = tomllib.loads(config_text)
        assert "packages/acme-core/api/index.md" in config_text
        assert "packages/acme-hidden/api" not in config_text
        assert not (hidden_dir / "docs" / "_generated" / "nav.api.toml").exists()
        assert not (hidden_dir / "docs" / "_generated" / "api").exists()
        assert (core_dir / "docs" / "_generated" / "nav.api.toml").is_file()
        assert parsed["project"]["site_name"] == "Acme Rust Docs"

        # Verify Zensical strict build copied rustdoc assets & pages into site/.
        site = root / "site"
        assert (site / "index.html").is_file()
        assert (site / "packages" / "acme-core" / "index.html").is_file()
        api_root = site / "packages" / "acme-core" / "api"
        assert (api_root / "index.html").is_file()
        assert (api_root / "acme_core" / "index.html").is_file()
        assert (api_root / "acme_core" / "fn.greet.html").is_file()
        assert (api_root / "static.files").is_dir()
        assert not (site / "packages" / "acme-hidden" / "api").exists()

        # Verify Zensical bridge CSS and header script appear in rustdoc HTML.
        crate_html = (api_root / "acme_core" / "index.html").read_text(encoding="utf-8")
        assert "zensicalTheme" in crate_html
        assert "livery-rustdoc-bar" in crate_html
        assert "Package overview" in crate_html
        css_files = list((api_root / "static.files").glob("*.css")) + list(
            api_root.glob("*.css")
        )
        assert any(
            "--main-background-color: #faf9f6" in path.read_text(encoding="utf-8")
            for path in css_files
        )

        # Single-package preview build also succeeds with themed rustdoc output.
        docs_site.docs_build(package="acme-core")
        preview_api = (
            root
            / ".docs-preview"
            / "acme-core"
            / "site"
            / "packages"
            / "acme-core"
            / "api"
        )
        assert (preview_api / "index.html").is_file()
        assert (preview_api / "acme_core" / "index.html").is_file()
    finally:
        restore_steps(step_snap)
        restore_triggers(trig_snap)
        restore_extensions(ext_snap)


def test_rust_declines_api_inherits_subtree(tmp_path: Path) -> None:
    from livery.workshop import discover_packages

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        WS_RUST_DOCS + '\n[subtrees."packages/noapi".docs]\napi = false\n',
        encoding="utf-8",
    )
    rs_dir = root / "packages" / "noapi" / "rs"
    _make_crate(rs_dir, crate_name="demo-rs", lib_rs="pub fn f() {}\n")
    (rs_on := root / "packages" / "noapi" / "rs-on").mkdir(parents=True)
    _make_crate(rs_on, crate_name="demo-rs-on", lib_rs="pub fn g() {}\n")
    (rs_on / "workshop.toml").write_text("[docs]\napi = true\n", encoding="utf-8")

    pkgs = {p.path: p for p in discover_packages(root)}
    assert _docs.declines_api(pkgs["packages/noapi/rs"]) is True
    assert _docs.declines_api(pkgs["packages/noapi/rs-on"]) is False

    detached = Package(
        directory=tmp_path / "nowhere",
        path="packages/nowhere",
        name="nowhere",
        depends=(),
    )
    assert _docs.declines_api(detached) is False


def test_python_maturin_package_yields_api_docs_to_mkdocstrings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "packages" / "maturin-rs"
    _make_crate(pkg_dir, crate_name="maturin-rs", lib_rs="pub fn binding() {}\n")
    (tmp_path / "workshop.toml").write_text(WS_RUST_DOCS, encoding="utf-8")
    (pkg_dir / "workshop.toml").write_text("", encoding="utf-8")
    generated = pkg_dir / "docs" / "_generated"
    (generated / "api").mkdir(parents=True)
    index_md = generated / "api" / "index.md"
    nav_toml = generated / "nav.api.toml"
    index_md.write_text("# mkdocstrings\n", encoding="utf-8")
    nav_toml.write_text("nav = []\n", encoding="utf-8")

    pkg = Package(
        pkg_dir,
        "packages/maturin-rs",
        "maturin-rs",
        (),
        extensions=("maturin", "python", "rust"),
    )
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: pytest.fail("cargo doc must not run for maturin packages"),
    )
    assert _docs.documented_crates(pkg) == ()
    assert _docs._rust_package_digest(pkg) == ""
    assert _docs.build_rustdoc_pages(tmp_path, (pkg,)) == []
    assert index_md.read_text(encoding="utf-8") == "# mkdocstrings\n"
    assert nav_toml.read_text(encoding="utf-8") == "nav = []\n"
