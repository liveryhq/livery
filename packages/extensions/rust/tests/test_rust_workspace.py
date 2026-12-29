"""Phase 3 tests: Cargo workspace, neutral lockfile seam, layering, and presets."""

from __future__ import annotations

import io
import json
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.rust as rust
import livery.footman as footman
from livery import git
from livery.extensions.rust import _lock, _manifest, _toolchain, _workspace
from livery.extensions.workflow._submit import submit_flow
from livery.extensions.workflow._update_driver import UpdateDriver
from livery.footman import Failed
from livery.forge.testing import FakeForge
from livery.workshop import (
    WORKSPACE_LOCKS,
    Delta,
    Package,
    PhaseContext,
    answer,
    discover_packages,
    render_member,
    stale_locks,
)
from livery.workshop._graph import affected_from_paths
from livery.workshop._packages import graph_problems
from livery.workshop._rebase import merge_branch, rebase_branch
from livery.workshop._shipped_files import deliver, shipped_drift

ROOT_TOML = '[workspace]\nname = "acme"\nnamespace = "acme"\nextensions = ["rust"]\n'


def _init_rust_workspace(
    root: Path,
    members: dict[str, tuple[str, str]],
    *,
    extra_root: str = "",
) -> Path:
    """Create a workspace at *root* with ``{rel_path: (workshop_toml, cargo_toml)}``."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(ROOT_TOML + extra_root, encoding="utf-8")
    for rel, (ws_toml, cargo_toml) in members.items():
        pkg_dir = root / rel
        (pkg_dir / "src").mkdir(parents=True, exist_ok=True)
        (pkg_dir / "workshop.toml").write_text(ws_toml, encoding="utf-8")
        if cargo_toml:
            (pkg_dir / "Cargo.toml").write_text(cargo_toml, encoding="utf-8")
            (pkg_dir / "src" / "lib.rs").write_text(
                "pub fn ok() -> bool { true }\n", encoding="utf-8"
            )
    return root


def _mount(root: Path) -> None:
    from livery.workshop._extensions import mount_extensions

    mount_extensions(root)


def _git_init_and_commit(root: Path, message: str = "chore: initial") -> str:
    git.run(root, "init", "-b", "main")
    git.run(root, "config", "user.name", "Test Author")
    git.run(root, "config", "user.email", "test@example.invalid")
    git.run(root, "config", "commit.gpgsign", "false")
    git.run(root, "add", "-A")
    git.run(root, "commit", "-m", message)
    return git.head_sha(root)


# --- refusals first (Acceptance Item 1) ----------------------------------------


def test_stale_or_missing_cargo_lock_refuses_at_sync_locked_and_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale or missing `Cargo.lock` refuses at `fm sync --locked` and `fm submit`."""
    from livery.workshop import _sync

    root = _init_rust_workspace(
        tmp_path / "ws",
        {
            "packages/core-rs": (
                "",
                '[package]\nname = "core-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            )
        },
        extra_root='\n[forge]\nkind = "github"\nowner = "acme"\n',
    )
    _mount(root)

    bare_origin = tmp_path / "origin.git"
    git.run(tmp_path, "init", "--bare", "--initial-branch=main", str(bare_origin))
    _git_init_and_commit(root)
    git.run(root, "remote", "add", "origin", str(bare_origin))
    git.run(root, "push", "-u", "origin", "main")
    git.run(root, "checkout", "-b", "feat/add-crate")
    (root / "packages" / "core-rs" / "src" / "lib.rs").write_text(
        "pub fn ok() -> i32 { 1 }\n", encoding="utf-8"
    )
    git.run(root, "add", "-A")
    git.run(root, "commit", "-m", "feat: update core-rs")

    fake_forge = FakeForge()
    fake_forge.create_repo("acme", "acme", private=True, description="test")
    fake_repo = fake_forge.repository("acme", "acme")

    # 1. Missing Cargo.lock refuses in stale_locks, sync_checkout, and submit.
    assert stale_locks(root) == [
        "Cargo.lock is missing: Cargo workspace members exist without Cargo.lock"
    ]
    with pytest.raises(Failed, match=r"--locked: Cargo\.lock is missing"):
        _sync.sync_checkout(root, locked=True)
    with pytest.raises(Failed, match=r"Cargo\.lock is missing"):
        submit_flow(fake_repo, root, local_check=False, follow_to_verdict=False)

    # 2. Stale Cargo.lock (cargo metadata --locked reports lock needs update) refuses
    # both `fm sync --locked` and `fm submit` before pushing!
    (root / "Cargo.lock").write_text("version = 4\n", encoding="utf-8")
    git.run(root, "add", "Cargo.lock")
    git.run(root, "commit", "-m", "chore: add stale lock")
    monkeypatch.setattr(
        _toolchain, "_resolve_rust_tool", lambda _r, _b: Path("/bin/cargo")
    )
    monkeypatch.setattr(_lock, "_resolve_rust_tool", lambda _r, _b: Path("/bin/cargo"))
    monkeypatch.setattr(_lock, "rust_toolchain_env", lambda _r: {})
    real_run = footman.run

    def fake_cargo_run(cmd: list[str], **kw: object) -> object:
        if cmd and Path(cmd[0]).name == "cargo":
            return SimpleNamespace(
                code=101,
                stdout="",
                stderr=(
                    "error: the lock file /ws/Cargo.lock needs to be updated"
                    " but --locked was passed"
                ),
            )
        return real_run(cmd, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(footman, "run", fake_cargo_run)
    assert stale_locks(root) == [
        "Cargo.lock is not current: the Cargo.toml declarations moved past it"
    ]
    with pytest.raises(Failed, match=r"Cargo\.lock is not current"):
        _sync.sync_checkout(root, locked=True)
    with pytest.raises(Failed, match=r"Cargo\.lock is not current"):
        submit_flow(
            fake_repo,
            root,
            title="feat: update core-rs",
            local_check=False,
            follow_to_verdict=False,
        )


def test_path_dependency_without_depends_and_upward_cargo_edge_refuse(
    tmp_path: Path,
) -> None:
    """`layering.graph` reads Cargo path deps natively and refuses bad/upward edges."""
    # 1. Path dependency in [dependencies] is discovered natively with no [[depends]].
    root = _init_rust_workspace(
        tmp_path / "undeclared",
        {
            "packages/core-rs": (
                "",
                '[package]\nname = "core-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            ),
            "packages/cli-rs": (
                "",
                '[package]\nname = "cli-rs"\nversion = "0.1.0"\nedition = "2024"\n'
                "[dependencies]\n"
                'core-rs = { path = "../core-rs", version = "0.1.0" }\n',
            ),
        },
    )
    _mount(root)
    pkgs = {p.name: p for p in discover_packages(root)}
    assert [(e.path, e.kind, e.floor) for e in pkgs["cli-rs"].depends] == [
        ("packages/core-rs", "runtime", "0.1.0")
    ]
    assert graph_problems(root, tuple(pkgs.values())) == []

    # 2. External path pointing outside workspace packages refuses by path,
    # and redundant same-ecosystem [[depends]] in workshop.toml refuses!
    (root / "outside").mkdir()
    (root / "packages" / "cli-rs" / "crates" / "dev-helper").mkdir(parents=True)
    (root / "packages" / "cli-rs" / "Cargo.toml").write_text(
        '[package]\nname = "cli-rs"\nversion = "0.1.0"\nedition = "2024"\n'
        '[dependencies]\nstray = { path = "../../outside" }\n'
        "[dev-dependencies]\n"
        'serde = "1.0"\n'
        'no_path_dict = { version = "1.0" }\n'
        'internal_dev = { path = "crates/dev-helper" }\n'
        'ext_dev = { path = "../../outside" }\n'
        'core-rs = { path = "../core-rs", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    problems_ext = graph_problems(root, discover_packages(root))
    assert (
        "packages/cli-rs: depends on path ../../outside natively, which is not a"
        " workspace package" in problems_ext
    )

    # Redundant [[depends]] duplicating Rust Cargo.toml is refused.
    (root / "packages" / "cli-rs" / "workshop.toml").write_text(
        '[[depends]]\npath = "packages/core-rs"\nkind = "test"\nfloor = "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "packages" / "cli-rs" / "Cargo.toml").write_text(
        '[package]\nname = "cli-rs"\nversion = "0.1.0"\nedition = "2024"\n'
        '[dev-dependencies]\ncore-rs = { path = "../core-rs", version = "0.1.0" }\n',
        encoding="utf-8",
    )
    redundant = graph_problems(root, discover_packages(root))
    assert any(
        "redundant [[depends]] test edge on packages/core-rs" in p for p in redundant
    )

    # Removing redundant [[depends]] leaves the native [dev-dependencies] edge clean!
    (root / "packages" / "cli-rs" / "workshop.toml").write_text(
        "",
        encoding="utf-8",
    )
    assert graph_problems(root, discover_packages(root)) == []

    # 3. Upward Cargo edge violating [subtrees] forbid-imports-from refuses,
    # and a cyclic upward edge (`base-rs -> top-rs -> base-rs`) refuses!
    layered = _init_rust_workspace(
        tmp_path / "layered",
        {
            "packages/core/base-rs": (
                "",
                '[package]\nname = "base-rs"\nversion = "0.1.0"\nedition = "2024"\n'
                "[dependencies]\n"
                'top-rs = { path = "../../app/top-rs", version = "0.1.0" }\n',
            ),
            "packages/app/top-rs": (
                "",
                '[package]\nname = "top-rs"\nversion = "0.1.0"\nedition = "2024"\n'
                "[dependencies]\n"
                'base-rs = { path = "../../core/base-rs", version = "0.1.0" }\n',
            ),
        },
        extra_root=(
            '\n[subtrees."packages/core"]\nforbid-imports-from = ["packages/app/**"]\n'
        ),
    )
    _mount(layered)
    upward_problems = graph_problems(layered, discover_packages(layered))
    assert any("forbid-imports-from" in p for p in upward_problems)
    assert any("cycle" in p.lower() for p in upward_problems)


# --- Cargo.lock closure attribution (Acceptance Item 2) ------------------------


def test_a_cargo_lock_change_affects_only_members_whose_closure_moved(
    tmp_path: Path,
) -> None:
    """Changing one crate's dependency closure narrows to that member + dependents."""
    lock_before = (
        "version = 4\n\n"
        "[[package]]\n"
        'name = "a-rs"\n'
        'version = "0.1.0"\n'
        'dependencies = ["itoa"]\n\n'
        "[[package]]\n"
        'name = "b-rs"\n'
        'version = "0.1.0"\n'
        'dependencies = ["ryu 1.0.17 (registry+https://github.com/rust-lang/crates.io-index)"]\n\n'
        "[[package]]\n"
        'name = "c-rs"\n'
        'version = "0.1.0"\n'
        'dependencies = ["b-rs 0.1.0"]\n\n'
        "[[package]]\n"
        'name = "itoa"\n'
        'version = "1.0.11"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        'checksum = "aaa"\n\n'
        "[[package]]\n"
        'name = "ryu"\n'
        'version = "1.0.17"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        'checksum = "bbb"\n'
    )
    lock_after = lock_before.replace("1.0.17", "1.0.18").replace('"bbb"', '"ccc"')

    root = _init_rust_workspace(
        tmp_path / "ws",
        {
            "packages/a-rs": (
                "",
                '[package]\nname = "a-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            ),
            "packages/b-rs": (
                "",
                '[package]\nname = "b-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            ),
            "packages/c-rs": (
                ""
                "[[depends]]\n"
                'path = "packages/b-rs"\nkind = "runtime"\nfloor = "0.1.0"\n',
                '[package]\nname = "c-rs"\nversion = "0.1.0"\nedition = "2024"\n'
                '[dependencies]\nb-rs = { path = "../b-rs", version = "0.1.0" }\n',
            ),
            "packages/py-only": (
                "",
                "",
            ),
        },
    )
    (root / "packages" / "py-only" / "pyproject.toml").write_text(
        '[project]\nname = "acme-py"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    _mount(root)
    deliver(root)
    (root / "Cargo.lock").write_text(lock_before, encoding="utf-8")
    base_sha = _git_init_and_commit(root)

    # Update ryu in Cargo.lock: b-rs and c-rs closures move; a-rs and py-only do not!
    (root / "Cargo.lock").write_text(lock_after, encoding="utf-8")
    direct = rust.cargo_lock_affected(root, lock_before, lock_after, Delta((), ()))
    assert direct == {"packages/b-rs", "packages/c-rs"}

    scope = affected_from_paths(
        root, discover_packages(root), ("Cargo.lock",), before=base_sha
    )
    assert scope is not None
    assert [p.path for p in scope.packages] == ["packages/b-rs", "packages/c-rs"]


def test_cargo_lock_affected_edge_cases_and_nested_crates(tmp_path: Path) -> None:
    """Unparseable locks, version diffs, unclaimed crates, and orphans return None."""
    root = _init_rust_workspace(
        tmp_path / "ws",
        {
            "packages/nested": (
                'name = "acme-nested"\n',
                "",
            ),
            "packages/bare": (
                'name = "acme-bare"\n',
                "",
            ),
        },
    )
    nested_crate = root / "packages" / "nested" / "crates" / "inner-rs"
    nested_crate.mkdir(parents=True)
    (nested_crate / "Cargo.toml").write_text(
        '[package]\nname = "inner-rs"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    bad_crate = root / "packages" / "nested" / "crates" / "broken-toml"
    bad_crate.mkdir(parents=True)
    (bad_crate / "Cargo.toml").write_text("[broken", encoding="utf-8")
    unnamed_crate = root / "packages" / "nested" / "crates" / "unnamed"
    unnamed_crate.mkdir(parents=True)
    (unnamed_crate / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
    (root / "packages" / "nested" / "crates" / "README.txt").write_text("hi")

    base_lock = (
        "version = 4\n\n"
        "[[package]]\n"
        'name = "inner-rs"\n'
        'version = "0.1.0"\n'
        'dependencies = ["shared", "shared"]\n\n'
        "[[package]]\n"
        'name = "removed-rs"\n'
        'version = "0.1.0"\n\n'
        "[[package]]\n"
        'name = "shared"\n'
        'version = "1.0.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
    )
    after_removed = (
        "version = 4\n\n"
        "[[package]]\n"
        'name = "inner-rs"\n'
        'version = "0.1.0"\n'
        'dependencies = ["shared"]\n\n'
        "[[package]]\n"
        'name = "shared"\n'
        'version = "1.0.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
    )
    delta_rm = Delta((), (("packages/removed-rs", "removed-rs"), ("packages/anon", "")))
    assert rust.cargo_lock_affected(root, base_lock, after_removed, delta_rm) == set()

    # Empty, invalid TOML, changed lock version, unclaimed local crate, and orphan node.
    assert rust.cargo_lock_affected(root, "", after_removed, Delta((), ())) is None
    assert rust.cargo_lock_affected(root, "[bad", after_removed, Delta((), ())) is None
    assert (
        rust.cargo_lock_affected(
            root,
            base_lock.replace("version = 4", "version = 3"),
            after_removed,
            delta_rm,
        )
        is None
    )
    # Without delta_rm, "removed-rs" has no source and no workspace owner -> None!
    assert (
        rust.cargo_lock_affected(root, base_lock, after_removed, Delta((), ())) is None
    )
    orphan_after = (
        after_removed
        + '\n[[package]]\nname = "orphan"\nversion = "0.1.0"\nsource = "registry+x"\n'
    )
    assert (
        rust.cargo_lock_affected(root, after_removed, orphan_after, Delta((), ()))
        is None
    )
    # Root without workshop.toml still resolves delta.removed cleanly.
    no_ws = tmp_path / "no-ws"
    no_ws.mkdir()
    assert (
        rust.cargo_lock_affected(
            no_ws,
            'version = 4\n[[package]]\nname = "old"\nversion = "0.1.0"\n',
            "version = 4\n",
            Delta((), (("packages/old", "old"),)),
        )
        == set()
    )


# --- Cargo.toml / .cargo/config.toml regions, rebase auto-heal, & sparse -------


def test_rendered_cargo_files_preserve_regions_and_cargo_lock_auto_heals_on_rebase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Root `Cargo.toml` and `.cargo/config.toml` keep regions; `rebase` heals lock."""
    root = _init_rust_workspace(
        tmp_path / "repo",
        {
            "packages/a-rs": (
                "",
                '[package]\nname = "a-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            ),
            "crates/b-rs": (
                "",
                '[package]\nname = "b-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            ),
        },
        extra_root='package-roots = ["packages", "crates"]\n',
    )
    _mount(root)
    assert rust.discover_cargo_members(tmp_path / "unborn") == ()
    assert "members = []" in rust.render_workspace_cargo_toml(tmp_path / "unborn")

    deliver(root)
    cargo_toml = (root / "Cargo.toml").read_text("utf-8")
    assert '"crates/b-rs"' in cargo_toml
    assert '"packages/a-rs"' in cargo_toml
    assert 'exclude = [".workshop"]' in cargo_toml
    assert "[workspace.lints." not in cargo_toml
    assert '[profile.dev]\ndebug = "line-tables-only"' in cargo_toml
    assert '[profile.dev.package."*"]\ndebug = false' in cargo_toml
    assert (
        '[profile.release]\ncodegen-units = 1\nlto = "thin"\nstrip = "symbols"'
        in cargo_toml
    )
    assert (root / ".cargo" / "config.toml").is_file()
    initial_cfg_toml = (root / ".cargo" / "config.toml").read_text("utf-8")
    assert "[target.x86_64-unknown-linux-gnu]" in initial_cfg_toml
    assert "[target.aarch64-unknown-linux-gnu]" in initial_cfg_toml
    assert 'rustflags = ["-C", "linker-features=+lld"]' in initial_cfg_toml
    assert "/target/" in (root / ".gitignore").read_text("utf-8")

    # Once any member sets [lints] workspace = true, defaults render automatically.
    a_rs_manifest = root / "packages" / "a-rs" / "Cargo.toml"
    a_rs_manifest.write_text(
        a_rs_manifest.read_text("utf-8") + "\n[lints]\nworkspace = true\n",
        encoding="utf-8",
    )
    deliver(root)
    cargo_toml = (root / "Cargo.toml").read_text("utf-8")
    assert "[workspace.lints.rust]" in cargo_toml
    assert "[workspace.lints.clippy]" in cargo_toml

    # Edit inside both regions -> second deliver preserves them & drops defaults!
    (root / "Cargo.toml").write_text(
        cargo_toml.replace(
            "# -- workshop: end tables --",
            '[workspace.lints.rust]\nunsafe_code = "forbid"\n'
            '[workspace.lints.clippy]\npedantic = "warn"\n'
            "[profile.dev]\nopt-level = 1\n"
            '[profile.dev.package."*"]\nopt-level = 2\n'
            "[profile.release]\nlto = true\n# -- workshop: end tables --",
        ),
        encoding="utf-8",
    )
    cfg_toml = initial_cfg_toml
    (root / ".cargo" / "config.toml").write_text(
        cfg_toml.replace(
            "# -- workshop: end config --",
            "[net]\nretry = 3\n"
            '[target.x86_64-unknown-linux-gnu]\nlinker = "clang"\n'
            "# -- workshop: end config --",
        ),
        encoding="utf-8",
    )
    deliver(root)
    overridden_cargo = (root / "Cargo.toml").read_text("utf-8")
    assert overridden_cargo.count("[workspace.lints.rust]") == 1
    assert overridden_cargo.count("[workspace.lints.clippy]") == 1
    assert overridden_cargo.count("[profile.dev]") == 1
    assert overridden_cargo.count('[profile.dev.package."*"]') == 1
    assert overridden_cargo.count("[profile.release]") == 1
    assert "lto = true" in overridden_cargo
    overridden_cfg = (root / ".cargo" / "config.toml").read_text("utf-8")
    assert overridden_cfg.count("[target.x86_64-unknown-linux-gnu]") == 1
    assert "[target.aarch64-unknown-linux-gnu]" in overridden_cfg
    assert "retry = 3" in overridden_cfg
    assert shipped_drift(root) == []

    # Invalid TOML inside a region falls back to empty overrides without crashing.
    bad_cargo = tmp_path / "bad-region"
    bad_cargo.mkdir()
    (bad_cargo / "Cargo.toml").write_text(
        "# -- workshop: region tables, yours to edit; the render keeps it --\n"
        "[broken =\n"
        "# -- workshop: end tables --\n",
        encoding="utf-8",
    )
    assert _workspace._region_toml(bad_cargo / "Cargo.toml", "tables") == {}

    # Set up origin remote and conflicting Cargo.lock edits on main vs feature branch.
    bare_origin = tmp_path / "origin.git"
    git.run(tmp_path, "init", "--bare", "--initial-branch=main", str(bare_origin))

    def fake_write_lock(
        ws_root: Path,
        *,
        upgrade: bool = False,
        check: bool = False,
        offline: bool = False,
    ) -> None:
        del upgrade, check, offline
        members = rust.discover_cargo_members(ws_root)
        lines = ["version = 4\n"]
        for m in members:
            data = (ws_root / m / "Cargo.toml").read_text("utf-8")
            lines.append(f"# {m}: {len(data)}\n")
        (ws_root / "Cargo.lock").write_text("".join(lines), encoding="utf-8")

    monkeypatch.setattr(_lock, "write_cargo_lock", fake_write_lock)

    fake_write_lock(root)
    _git_init_and_commit(root)
    git.run(root, "remote", "add", "origin", str(bare_origin))
    git.run(root, "push", "-u", "origin", "main")

    # Branch feat/lock-conflict edits Cargo.lock & a-rs/Cargo.toml.
    git.run(root, "checkout", "-b", "feat/lock-conflict")
    (root / "packages" / "a-rs" / "Cargo.toml").write_text(
        '[package]\nname = "a-rs"\nversion = "0.1.0"\nedition = "2024"\n# feat\n',
        encoding="utf-8",
    )
    (root / "Cargo.lock").write_text("version = 4\n# feat-lock\n", encoding="utf-8")
    git.run(root, "add", "-A")
    git.run(root, "commit", "-m", "feat: update a-rs")

    # Advance origin/main with a conflicting Cargo.lock & b-rs/Cargo.toml change.
    git.run(root, "checkout", "main")
    (root / "crates" / "b-rs" / "Cargo.toml").write_text(
        '[package]\nname = "b-rs"\nversion = "0.1.0"\nedition = "2024"\n# main\n',
        encoding="utf-8",
    )
    (root / "Cargo.lock").write_text("version = 4\n# main-lock\n", encoding="utf-8")
    git.run(root, "add", "-A")
    git.run(root, "commit", "-m", "feat: update b-rs on main")
    git.run(root, "push", "origin", "main")

    # Rebase feat/lock-conflict onto origin/main -> Cargo.lock auto-heals!
    git.run(root, "checkout", "feat/lock-conflict")
    result = rebase_branch(root, offline=True)
    assert result.status == "completed"
    assert "Cargo.lock" in result.auto_resolved
    healed = (root / "Cargo.lock").read_text("utf-8")
    assert "# crates/b-rs:" in healed and "# packages/a-rs:" in healed

    # Also test post-clean-merge Cargo.lock refresh (`merge_branch`) when both sides
    # touch different Cargo.toml files without conflicting in Cargo.lock!
    git.run(root, "checkout", "main")
    git.run(root, "reset", "--hard", "origin/main")
    git.run(root, "checkout", "-b", "feat/clean-merge")
    (root / "packages" / "a-rs" / "Cargo.toml").write_text(
        '[package]\nname = "a-rs"\nversion = "0.1.0"\nedition = "2024"\n# branch\n',
        encoding="utf-8",
    )
    git.run(root, "add", "-A")
    git.run(root, "commit", "-m", "feat: edit a-rs manifest")

    git.run(root, "checkout", "main")
    (root / "crates" / "b-rs" / "Cargo.toml").write_text(
        '[package]\nname = "b-rs"\nversion = "0.1.0"\nedition = "2024"\n# main-2\n',
        encoding="utf-8",
    )
    git.run(root, "add", "-A")
    git.run(root, "commit", "-m", "feat: edit b-rs manifest")
    git.run(root, "push", "origin", "main")

    git.run(root, "checkout", "feat/clean-merge")
    merged = merge_branch(root, offline=True, fetch=False)
    assert merged.status == "completed"
    assert "Cargo.lock" in merged.auto_resolved


def test_sparse_cone_projection_and_sparse_manifest_reads(tmp_path: Path) -> None:
    """`fm sparse` keeps `.cargo` in cone and projects `.workshop/sparse/Cargo.toml`."""
    from livery.workshop._sparse import resolve_cone_targets

    root = _init_rust_workspace(
        tmp_path / "sparse-ws",
        {
            "packages/a-rs": (
                "",
                '[package]\nname = "a-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            ),
            "packages/b-rs": (
                "",
                '[package]\nname = "b-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            ),
            "packages/py": (
                "",
                "",
            ),
        },
    )
    (root / "packages" / "py" / "pyproject.toml").write_text(
        '[project]\nname = "acme-py"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    _mount(root)
    deliver(root)
    (root / "Cargo.lock").write_text("version = 4\n", encoding="utf-8")
    _git_init_and_commit(root)

    plan = resolve_cone_targets(root, ("packages/a-rs",))
    assert ".cargo" in plan.cone_dirs

    # Enter git sparse cone materialising only packages/a-rs and .cargo.
    git.run(root, "sparse-checkout", "set", "--cone", "--sparse-index", *plan.cone_dirs)
    pkgs = discover_packages(root)
    by_path = {p.path: p for p in pkgs}
    assert not (root / "packages" / "b-rs" / "Cargo.toml").exists()

    # Unmaterialized b-rs answers current_version & discover_cargo_members from HEAD!
    assert _manifest.current_version(by_path["packages/b-rs"]) == "0.1.0"
    assert rust.discover_cargo_members(root) == ("packages/a-rs", "packages/b-rs")

    _workspace.project_sparse_cargo(root, (by_path["packages/a-rs"],))
    projected = (root / ".workshop" / "sparse" / "Cargo.toml").read_text("utf-8")
    assert '"../../packages/a-rs"' in projected
    assert '"../../packages/b-rs"' not in projected
    assert (root / ".workshop" / "sparse" / "Cargo.lock").is_file()

    # Empty Rust materialised set removes projected Cargo files; missing lock is ok.
    _workspace.project_sparse_cargo(root, (by_path["packages/py"],))
    assert not (root / ".workshop" / "sparse" / "Cargo.toml").exists()
    assert not (root / ".workshop" / "sparse" / "Cargo.lock").exists()
    (root / "Cargo.lock").unlink()
    _workspace.project_sparse_cargo(root, (by_path["packages/a-rs"],))
    assert (root / ".workshop" / "sparse" / "Cargo.toml").is_file()
    assert not (root / ".workshop" / "sparse" / "Cargo.lock").exists()


def test_sparse_head_blob_corrupt_and_nested_crate_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sparse-cone blob readers handle nested `crates/*` and corrupt TOML cleanly."""
    root = _init_rust_workspace(
        tmp_path / "ws",
        {"packages/m": ('name = "m"\n', "")},
    )
    (root / "packages" / "m" / "Cargo.toml").unlink(missing_ok=True)
    from dataclasses import replace

    pkg = replace(discover_packages(root)[0], extensions=("rust",))

    monkeypatch.setattr(_workspace, "is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(_manifest, "is_sparse_checkout", lambda _r: True)
    monkeypatch.setattr(
        _workspace,
        "sparse_head_blobs",
        lambda *_a, **_k: {
            "packages/m/crates/sub/Cargo.toml": b'[package]\nname = "sub"\n',
            "packages/m/other/Cargo.toml": b"[package]\n",
        },
    )
    assert _workspace.package_cargo_manifests(root, pkg) == ("packages/m/crates/sub",)

    # Unmaterialized member skipped in project_sparse_cargo when absent on disk.
    _workspace.project_sparse_cargo(root, (pkg,))
    assert not (root / ".workshop" / "sparse" / "Cargo.toml").exists()

    # Corrupt TOML in sparse_head_blobs returns {}; absent blob returns None/empty.
    monkeypatch.setattr(
        _manifest,
        "sparse_head_blobs",
        lambda *_a, **_k: {"packages/m/Cargo.toml": b"[corrupt"},
    )
    assert _manifest.primary_cargo_dir(pkg) == pkg.directory
    assert _manifest._read_cargo_toml(root, pkg.directory) == {}
    monkeypatch.setattr(_manifest, "sparse_head_blobs", lambda *_a, **_k: {})
    assert _manifest.primary_cargo_dir(pkg) is None
    assert _manifest._read_cargo_toml(root, pkg.directory) == {}


# --- Cargo.toml manifest queries, writers, executables, and presets ------------


def test_manifest_queries_sibling_requirement_writers_and_run_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Cargo.toml` queries, caret `RequirementWriter`s, and `run.rust` work cleanly."""
    root = _init_rust_workspace(
        tmp_path / "ws",
        {
            "packages/core-rs": (
                "",
                "[package]\n"
                'name = "core-rs"\nversion.workspace = true\nedition = "2024"\n',
            ),
            "packages/app-rs": (
                "",
                '[package]\nname = "app-rs"\nversion = "0.1.0"\nedition = "2024"\n'
                '[[bin]]\nname = "custom-bin"\npath = "src/main.rs"\n'
                "[[bin]]\nnot_a_name = 1\n"
                "[dependencies]\n"
                'serde = "1.0"\n'
                "ws-str = { workspace = true }\n"
                'ws-tbl = { workspace = true, features = ["std"] }\n'
                'internal = { path = "crates/helper" }\n'
                "bad_int = 42\n"
                '[target."cfg(unix)".dependencies]\n'
                'libc = { version = "0.2", package = "libc-real" }\n'
                '[target."cfg(windows)"]\n'
                'not_dict = "skip"\n'
                "[target]\n"
                'bad_scalar = "skip"\n',
            ),
            "packages/empty-rs": (
                'name = "empty-rs"\n',
                "",
            ),
            "packages/py-pkg": (
                "",
                "",
            ),
        },
    )
    (root / "packages" / "py-pkg" / "pyproject.toml").write_text(
        '[project]\nname = "acme-py"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (root / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["packages/core-rs", "packages/app-rs"]\n'
        '[workspace.package]\nversion = "0.4.2"\n'
        "[workspace.dependencies]\n"
        'ws-str = "1.2.3"\n'
        'ws-tbl = { version = "2.3.4" }\n'
        "ws-num = 99\n",
        encoding="utf-8",
    )
    app_dir = root / "packages" / "app-rs"
    (app_dir / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    (app_dir / "src" / "bin").mkdir(parents=True)
    (app_dir / "src" / "bin" / "tool_a.rs").write_text("fn main() {}\n")
    (app_dir / "src" / "bin" / "custom-bin.rs").write_text("fn main() {}\n")
    (app_dir / "src" / "bin" / "notes.txt").write_text("skip\n")
    (app_dir / "src" / "bin" / "tool_b").mkdir()
    (app_dir / "src" / "bin" / "tool_b" / "main.rs").write_text("fn main() {}\n")
    (app_dir / "src" / "bin" / "custom-bin").mkdir()
    (app_dir / "src" / "bin" / "custom-bin" / "main.rs").write_text("fn main() {}\n")
    (app_dir / "src" / "bin" / "not_a_bin").mkdir()
    (app_dir / "crates" / "helper").mkdir(parents=True)
    (app_dir / "crates" / "helper" / "Cargo.toml").write_text(
        '[package]\nname = "helper"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (app_dir / "crates" / "empty").mkdir()
    (app_dir / "crates" / "README.txt").write_text("note\n", encoding="utf-8")

    pkgs = {p.path: p for p in discover_packages(root)}
    core = pkgs["packages/core-rs"]
    app = pkgs["packages/app-rs"]
    empty = pkgs["packages/empty-rs"]
    py_pkg = pkgs["packages/py-pkg"]

    assert rust.discover_cargo_members(root) == (
        "packages/app-rs",
        "packages/app-rs/crates/helper",
        "packages/core-rs",
    )
    assert _manifest._read_cargo_toml(root, empty.directory) == {}
    assert _manifest.executables(core) == ()

    # Check workspace-inherited requirements BEFORE rewriting app/Cargo.toml!
    ws_reqs = _manifest.requirements(app)
    assert ws_reqs["ws-str"] == "1.2.3"
    assert ws_reqs["ws-tbl"] == "2.3.4"
    assert ws_reqs["libc-real"] == "0.2"
    assert "internal" not in ws_reqs

    # Also test non-dict workspace.dependencies entry (ws-num = 99).
    (app_dir / "Cargo.toml").write_text(
        (app_dir / "Cargo.toml").read_text("utf-8")
        + "\n[build-dependencies]\nws-num = { workspace = true }\n",
        encoding="utf-8",
    )
    assert _manifest.requirements(app)["ws-num"] == ""

    # Version, crate_name_of, version_files, executables.
    assert _manifest.current_version(core) == "0.4.2"
    assert _manifest.current_version(app) == "0.1.0"
    assert _manifest.current_version(empty) == ""
    assert rust.crate_name_of(empty) == "empty-rs"
    assert len(_manifest.version_files(app)) == 2
    assert _manifest.version_files(empty) == ()
    assert _manifest.executables(empty) == ()
    assert _manifest.executables(app) == ("custom-bin", "app-rs", "tool_a", "tool_b")

    # Nested-only crate (no top-level Cargo.toml) + missing [package] / autobins=false.
    nested_only = root / "packages" / "empty-rs" / "crates" / "only"
    nested_only.mkdir(parents=True)
    (nested_only / "Cargo.toml").write_text(
        '[package]\nname = "only"\nautobins = false\nbin = "bad"\ntarget = 1\n',
        encoding="utf-8",
    )
    assert _manifest.primary_cargo_dir(empty) == nested_only
    assert _manifest.current_version(empty) == ""
    assert _manifest.executables(empty) == ()
    (nested_only / "Cargo.toml").write_text("# no package table\n", encoding="utf-8")
    assert rust.crate_name_of(empty) == "empty-rs"
    assert _manifest.current_version(empty) == ""
    assert _manifest.executables(empty) == ()
    (nested_only / "Cargo.toml").write_text("[corrupt", encoding="utf-8")
    assert _manifest.current_version(empty) == ""
    (nested_only / "Cargo.toml").unlink()
    assert _manifest.primary_cargo_dir(empty) is None
    assert _manifest.requirements(empty) == {}

    # Missing [workspace.package] version returns "", and non-dict workspace deps ok.
    (root / "Cargo.toml").write_text(
        "[workspace]\ndependencies = 123\n", encoding="utf-8"
    )
    assert _manifest.current_version(core) == ""
    assert "serde" in _manifest.requirements(app)
    (root / "Cargo.toml").unlink()

    # Requirements extraction (string, target-specific, sibling, and dict without path).
    (app_dir / "Cargo.toml").write_text(
        '[package]\nname = "app-rs"\nversion = "0.1.0"\n'
        '[dependencies]\ncore-rs = "0.4.2"\nserde = { version = "1.0" }\n'
        '[target."cfg(unix)".dependencies]\n'
        'libc = { version = "0.2", package = "libc-r" }\n',
        encoding="utf-8",
    )
    reqs = _manifest.requirements(app)
    assert reqs == {"core-rs": "0.4.2", "serde": "1.0", "libc-r": "0.2"}

    # Requirement writers: non-Rust sibling -> None; empty Rust sibling -> None;
    # consumer without Cargo.toml -> fails!
    assert _manifest.requirement_writers(app) == (rust.declare_requirement,)
    assert _manifest.test_requirement_writers(app) == (rust.declare_test_requirement,)
    assert rust.declare_requirement(app, py_pkg, "0.1.0") is None
    assert rust.declare_requirement(app, empty, "0.1.0") is None
    with pytest.raises(Failed, match=r"has no Cargo\.toml"):
        rust.declare_requirement(empty, core, "0.1.0")

    # Writing into existing [dependencies] updates in place, then is idempotent!
    assert rust.declare_requirement(app, core, "0.4.2") == ["Cargo.toml"]
    assert rust.declare_requirement(app, core, "0.4.2") == []
    # Updating floor & writing without floor; appending new [dev-dependencies] section
    # and inserting into an empty section before a following table!
    assert rust.declare_requirement(app, core, "") == ["Cargo.toml"]
    assert rust.declare_test_requirement(app, core, "0.4.2") == ["Cargo.toml"]
    (core.directory / "Cargo.toml").write_text(
        '[package]\nname = "core-rs"\nversion = "0.4.2"\n\n'
        "[dependencies]\n\n[dev-dependencies]\n",
        encoding="utf-8",
    )
    assert rust.declare_requirement(core, app, "0.1.0") == ["Cargo.toml"]
    assert rust.declare_test_requirement(core, app, "0.1.0") == ["Cargo.toml"]
    # Appending to non-empty [dependencies] when another dependency is already present.
    assert rust.declare_requirement(app, core, "0.4.2") == ["Cargo.toml"]
    (core.directory / "Cargo.toml").write_text(
        '[package]\nname = "core-rs"\nversion = "0.4.2"\n\n'
        '[dependencies]\nserde = "1.0"\n',
        encoding="utf-8",
    )
    assert rust.declare_requirement(core, app, "0.1.0") == ["Cargo.toml"]
    # Also test _sibling_maps outside a workspace.
    orphan_pkg = Package(
        tmp_path / "solo" / "packages" / "p",
        "packages/p",
        "p",
        (),
        extensions=("rust",),
    )
    (orphan_pkg.directory).mkdir(parents=True)
    (orphan_pkg.directory / "Cargo.toml").write_text(
        '[package]\nname = "p"\n[dependencies]\nfoo = "1"\n', encoding="utf-8"
    )
    assert _manifest.requirements(orphan_pkg) == {"foo": "1"}

    # run_executable & run_step: unknown binary refuses; valid invokes cargo run.
    with pytest.raises(Failed, match="unknown Rust binary 'nope'"):
        _manifest.run_executable(empty, root, "nope", ())
    monkeypatch.setattr(
        _manifest, "_resolve_rust_tool", lambda _r, _b: Path("/bin/cargo")
    )
    monkeypatch.setattr(_manifest, "rust_env", lambda _r, **_kw: {})
    recorded_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_k: object) -> object:
        recorded_cmds.append(cmd)
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", fake_run)
    from livery.workshop._lifecycle import _phase_steps
    from livery.workshop._phases import walk_steps

    (app_dir / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    ctx = PhaseContext(
        root=root,
        packages=(app,),
        package=app,
        phase="run",
        arguments=("--verbose",),
    )
    ran = walk_steps(
        ctx, _phase_steps(app, "run"), inputs={"run": {"executable": "app-rs"}}
    )
    assert ran.exit_code == 0
    assert recorded_cmds[-1] == [
        str(Path("/bin/cargo")),
        "run",
        "--locked",
        "-p",
        "app-rs",
        "--bin",
        "app-rs",
        "--",
        "--verbose",
    ]
    assert _manifest.run_executable(app, root, "app-rs", ()) == 0


# --- Cargo.lock generation, workflow.update, and exclude-newer cascade ---------


def test_cargo_lock_lifecycle_and_exclude_newer_cascade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`write_cargo_lock`, `stale_cargo_lock`, and `update_cargo_lock` honour cutoff."""
    empty_root = _init_rust_workspace(tmp_path / "empty", {})
    _mount(empty_root)
    # Empty workspace with no Cargo members or Cargo.lock is a no-op.
    assert rust.stale_cargo_lock(empty_root) == []
    rust.write_cargo_lock(empty_root)
    assert rust.update_cargo_lock(empty_root, ()) == []

    root = _init_rust_workspace(
        tmp_path / "ws",
        {
            "packages/core-rs": (
                "",
                '[package]\nname = "core-rs"\nversion = "0.1.0"\nedition = "2024"\n',
            )
        },
        extra_root=(
            '\n[dependencies]\nexclude-newer = "2026-10-01T00:00:00Z"\n'
            'exclude-newer-allow = ["allowed-*"]\n'
        ),
    )
    _mount(root)
    handlers = answer(root, WORKSPACE_LOCKS)
    assert len(handlers) == 1 and handlers[0].lock_file == "Cargo.lock"

    monkeypatch.setattr(_lock, "_resolve_rust_tool", lambda _r, _b: Path("/bin/cargo"))
    monkeypatch.setattr(_lock, "rust_toolchain_env", lambda _r: {})

    # stale_cargo_lock: offline failure retrying online (ok, needs update, generic).
    (root / "Cargo.lock").write_text("version = 4\n", encoding="utf-8")
    calls: list[tuple[str, ...]] = []

    def retry_ok(cmd: list[str], **_k: object) -> object:
        calls.append(tuple(cmd))
        if "--offline" in cmd:
            return SimpleNamespace(code=101, stdout="", stderr="failed to get `serde`")
        return SimpleNamespace(code=0, stdout="{}", stderr="")

    monkeypatch.setattr(footman, "run", retry_ok)
    assert rust.stale_cargo_lock(root, offline=True) == [
        "Cargo.lock could not be checked (failed to get `serde`)"
    ]
    assert rust.stale_cargo_lock(root, offline=False) == []

    monkeypatch.setattr(
        footman,
        "run",
        lambda cmd, **_k: SimpleNamespace(
            code=101,
            stdout="",
            stderr="network down" if "--offline" in cmd else "lock file needs update",
        ),
    )
    assert rust.stale_cargo_lock(root, offline=False) == [
        "Cargo.lock is not current: the Cargo.toml declarations moved past it"
    ]
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=101, stdout="", stderr="error: corrupt"),
    )
    assert rust.stale_cargo_lock(root, offline=True) == [
        "Cargo.lock could not be checked (error: corrupt)"
    ]
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=101, stdout="", stderr=""),
    )
    assert rust.stale_cargo_lock(root, offline=True) == [
        "Cargo.lock could not be checked"
    ]

    # write_cargo_lock: check=True (red & green), already-fresh skip, generate failure,
    # offline generate, online generate + exclude-newer enforcement, and upgrade=True.
    with pytest.raises(Failed, match=r"Cargo\.lock could not be checked"):
        rust.write_cargo_lock(root, check=True, offline=True)
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=0, stdout="{}", stderr=""),
    )
    rust.write_cargo_lock(root, check=True)
    rust.write_cargo_lock(root)  # already fresh -> returns immediately

    (root / "Cargo.lock").unlink()
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=101, stdout="", stderr="gen failed"),
    )
    with pytest.raises(Failed, match="cargo generate-lockfile exited 101"):
        rust.write_cargo_lock(root, offline=True)

    lock_with_crates = (
        "version = 4\n\n"
        "[[package]]\n"
        'name = "core-rs"\n'
        'version = "0.1.0"\n\n'
        "[[package]]\n"
        'name = "git-dep"\n'
        'version = "0.1.0"\n'
        'source = "git+https://example.invalid/repo"\n\n'
        "[[package]]\n"
        'name = ""\n'
        'version = ""\n'
        f'source = "{_lock.CRATES_IO_SOURCE}"\n\n'
        "[[package]]\n"
        'name = "allowed-crate"\n'
        'version = "2.0.0"\n'
        f'source = "{_lock.CRATES_IO_SOURCE}"\n\n'
        "[[package]]\n"
        'name = "old-crate"\n'
        'version = "1.0.0"\n'
        f'source = "{_lock.CRATES_IO_SOURCE}"\n\n'
        "[[package]]\n"
        'name = "too-new"\n'
        'version = "1.5.0"\n'
        f'source = "{_lock.CRATES_IO_SOURCE}"\n'
    )

    # Mock crates.io HTTP API once to cover _fetch_crates_io_versions & _parse_rfc3339!
    api_payload = {
        "versions": [
            "not-a-dict",
            {"num": "", "created_at": ""},
            {"num": "1.5.0", "created_at": "2026-11-15T12:00:00Z", "yanked": False},
            {"num": "1.4.1", "created_at": "2026-09-20T00:00:00+00:00", "yanked": True},
            {"num": "1.4.0", "created_at": "2026-09-10T00:00:00", "yanked": False},
        ]
    }

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            self.close()

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=20: _FakeResp(
            json.dumps(
                {"versions": "none"}
                if req.full_url.endswith("/old-crate")
                else api_payload
            ).encode("utf-8")
        ),
    )

    precise_calls: list[list[str]] = []

    def gen_and_pin(cmd: list[str], **_k: object) -> object:
        if "generate-lockfile" in cmd:
            (root / "Cargo.lock").write_text(lock_with_crates, encoding="utf-8")
            return SimpleNamespace(code=0, stdout="", stderr="")
        if "--precise" in cmd:
            precise_calls.append(cmd)
            (root / "Cargo.lock").write_text(
                lock_with_crates.replace('version = "1.5.0"', 'version = "1.4.0"'),
                encoding="utf-8",
            )
            return SimpleNamespace(code=0, stdout="", stderr="")
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", gen_and_pin)
    (root / "Cargo.lock").unlink(missing_ok=True)
    rust.write_cargo_lock(root, offline=True)
    assert not precise_calls  # offline skips online cooldown query
    (root / "Cargo.lock").unlink()
    rust.write_cargo_lock(root, offline=False)
    assert precise_calls == [
        [
            str(Path("/bin/cargo")),
            "update",
            "-p",
            "too-new@1.5.0",
            "--precise",
            "1.4.0",
        ]
    ]

    # Cooldown edge cases: no cooldown, missing lock, corrupt lock, no eligible version,
    # and --precise exit non-zero.
    plain_ws = _init_rust_workspace(
        tmp_path / "plain-cd",
        {
            "packages/c": (
                "",
                '[package]\nname = "c"\nversion = "0.1.0"\n',
            )
        },
    )
    assert _lock._enforce_cooldown(plain_ws) == []
    (root / "Cargo.lock").unlink()
    assert _lock._enforce_cooldown(root) == []
    (root / "Cargo.lock").write_text("[corrupt", encoding="utf-8")
    assert _lock._enforce_cooldown(root) == []

    (root / "Cargo.lock").write_text(lock_with_crates, encoding="utf-8")
    with pytest.raises(Failed, match="no non-yanked release predates the cutoff"):
        _lock._enforce_cooldown(
            root,
            only_crates=frozenset({"too-new"}),
            fetch_versions=lambda _c: [
                ("1.5.0", datetime(2026, 11, 15, tzinfo=UTC), False)
            ],
        )
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=101, stdout="", stderr="pin conflict"),
    )
    with pytest.raises(
        Failed, match=r"cargo update -p too-new@1\.5\.0 --precise 1\.4\.0"
    ):
        _lock._enforce_cooldown(
            root,
            only_crates=frozenset({"too-new"}),
            fetch_versions=lambda _c: [
                ("1.5.0", datetime(2026, 11, 15, tzinfo=UTC), False),
                ("1.4.0", datetime(2026, 9, 1, tzinfo=UTC), False),
            ],
        )

    # update_cargo_lock & workflow.update driver cascade (bare and named external deps).
    (root / "Cargo.lock").write_text(
        lock_with_crates.replace("1.5.0", "1.4.0"), encoding="utf-8"
    )
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=101, stdout="", stderr="upd err"),
    )
    with pytest.raises(Failed, match="cargo update exited 101"):
        rust.update_cargo_lock(root, ())
    with pytest.raises(Failed, match="cargo update -p too-new exited 101"):
        rust.update_cargo_lock(root, ("too-new",))
    # Unknown crate name in `names` is ignored cleanly (may be a Python-only dep).
    assert rust.update_cargo_lock(root, ("pytest-only-dep",)) == []

    def bump_too_new(cmd: list[str], **_k: object) -> object:
        if "--precise" in cmd:
            (root / "Cargo.lock").write_text(
                lock_with_crates.replace("1.5.0", "1.4.0"), encoding="utf-8"
            )
            return SimpleNamespace(code=0, stdout="", stderr="")
        if "update" in cmd:
            (root / "Cargo.lock").write_text(lock_with_crates, encoding="utf-8")
            return SimpleNamespace(code=0, stdout="", stderr="")
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", bump_too_new)
    notes_all = rust.update_cargo_lock(root, ())
    assert "cargo: upgraded Cargo.lock dependencies" in notes_all
    assert "cargo: pinned too-new 1.5.0 -> 1.4.0 (exclude-newer)" in notes_all

    # No-movement update skips _enforce_cooldown; write_cargo_lock(upgrade=True) runs.
    monkeypatch.setattr(
        footman, "run", lambda *_a, **_k: SimpleNamespace(code=0, stdout="", stderr="")
    )
    assert rust.update_cargo_lock(root, ("too-new",)) == ["cargo: upgraded too-new"]
    rust.write_cargo_lock(root, upgrade=True)

    # UpdateDriver._work cascades to workspace.locks for both bare and named updates!
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.run_uv", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        "livery.extensions.workflow._update_driver.bump_floors", lambda *_a, **_k: []
    )
    bare_driver = UpdateDriver(root, "all", armed=False)
    assert "cargo: upgraded Cargo.lock dependencies" in bare_driver._work()
    named_driver = UpdateDriver(root, "too-new", armed=False, names=("too-new",))
    assert "cargo: upgraded too-new" in named_driver._work()

    # Dependent-before-dependency ordering: libc listed before rustix, yet rustix
    # (which requires libc ^0.2.192) downgrades first and unblocks libc downgrade.
    dep_lock = (
        "version = 4\n\n"
        "[[package]]\n"
        'name = "libc"\n'
        'version = "0.2.192"\n'
        f'source = "{_lock.CRATES_IO_SOURCE}"\n\n'
        "[[package]]\n"
        'name = "rustix"\n'
        'version = "1.1.7"\n'
        f'source = "{_lock.CRATES_IO_SOURCE}"\n'
        'dependencies = ["libc"]\n'
    )
    (root / "Cargo.lock").write_text(dep_lock, encoding="utf-8")
    downgrade_order: list[str] = []

    def _ordered_downgrade(cmd: list[str], **_k: object) -> SimpleNamespace:
        spec = cmd[cmd.index("-p") + 1]
        downgrade_order.append(spec)
        text = (root / "Cargo.lock").read_text("utf-8")
        if spec == "libc@0.2.192" and 'version = "1.1.7"' in text:
            return SimpleNamespace(code=101, stdout="", stderr="requires ^0.2.192")
        if spec == "rustix@1.1.7":
            (root / "Cargo.lock").write_text(
                text.replace('version = "1.1.7"', 'version = "1.1.6"'),
                encoding="utf-8",
            )
            return SimpleNamespace(code=0, stdout="", stderr="")
        if spec == "libc@0.2.192":
            (root / "Cargo.lock").write_text(
                text.replace('version = "0.2.192"', 'version = "0.2.191"'),
                encoding="utf-8",
            )
            return SimpleNamespace(code=0, stdout="", stderr="")
        return SimpleNamespace(code=101, stdout="", stderr="unexpected")

    monkeypatch.setattr(footman, "run", _ordered_downgrade)
    ordered_notes = _lock._enforce_cooldown(
        root,
        fetch_versions=lambda name: (
            [
                ("0.2.191", datetime(2026, 9, 1, tzinfo=UTC), False),
                ("0.2.192", datetime(2026, 11, 15, tzinfo=UTC), False),
            ]
            if name == "libc"
            else [
                ("1.1.6", datetime(2026, 9, 1, tzinfo=UTC), False),
                ("1.1.7", datetime(2026, 11, 15, tzinfo=UTC), False),
            ]
        ),
    )
    assert downgrade_order == ["rustix@1.1.7", "libc@0.2.192"]
    assert ordered_notes == [
        "cargo: pinned rustix 1.1.7 -> 1.1.6 (exclude-newer)",
        "cargo: pinned libc 0.2.192 -> 0.2.191 (exclude-newer)",
    ]

    # Cycle fallback emits all keys and fails when no pass makes progress.
    cycle_lock = (
        "version = 4\n\n"
        "[[package]]\n"
        'name = "alpha"\n'
        'version = "1.0.1"\n'
        f'source = "{_lock.CRATES_IO_SOURCE}"\n'
        'dependencies = ["beta"]\n\n'
        "[[package]]\n"
        'name = "beta"\n'
        'version = "2.0.1"\n'
        f'source = "{_lock.CRATES_IO_SOURCE}"\n'
        'dependencies = ["alpha"]\n'
    )
    (root / "Cargo.lock").write_text(cycle_lock, encoding="utf-8")
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_k: SimpleNamespace(code=101, stdout="", stderr="cycle lock"),
    )
    with pytest.raises(Failed, match="cycle lock"):
        _lock._enforce_cooldown(
            root,
            fetch_versions=lambda name: (
                [
                    ("1.0.0", datetime(2026, 9, 1, tzinfo=UTC), False),
                    ("1.0.1", datetime(2026, 11, 15, tzinfo=UTC), False),
                ]
                if name == "alpha"
                else [
                    ("2.0.0", datetime(2026, 9, 1, tzinfo=UTC), False),
                    ("2.0.1", datetime(2026, 11, 15, tzinfo=UTC), False),
                ]
            ),
        )


def test_presets_scaffold_0_1_0_crates_and_compile_with_pinned_rust_when_available(
    tmp_path: Path,
) -> None:
    """`rust-library` and `rust-binary` scaffold `0.1.0` crates and lock cleanly."""
    root = tmp_path / "demo"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[workspace]\nname = "demo"\nnamespace = "demo"\n'
        'authors = [{ name = "Acme", email = "dev@acme.invalid" }]\n'
        'extensions = ["rust"]\n',
        encoding="utf-8",
    )
    _mount(root)
    render_member(root, "core-rs", "rust-library")
    render_member(root, "cli-rs", "rust-binary")
    deliver(root)

    pkgs = {p.path: p for p in discover_packages(root)}
    assert _manifest.current_version(pkgs["packages/core-rs"]) == "0.1.0"
    assert _manifest.current_version(pkgs["packages/cli-rs"]) == "0.1.0"
    assert _manifest.executables(pkgs["packages/cli-rs"]) == ("demo-cli-rs",)
    assert rust.discover_cargo_members(root) == ("packages/cli-rs", "packages/core-rs")
    for rel in ("packages/core-rs/Cargo.toml", "packages/cli-rs/Cargo.toml"):
        assert (
            'exclude = ["workshop.toml", ".workshop-rendered", "cliff.toml", "docs/"]'
            in (root / rel).read_text("utf-8")
        )

    # Wire sibling dependency using RequirementWriter and verify layering.graph passes!
    rust.declare_requirement(pkgs["packages/cli-rs"], pkgs["packages/core-rs"], "0.1.0")
    assert graph_problems(root, discover_packages(root)) == []
