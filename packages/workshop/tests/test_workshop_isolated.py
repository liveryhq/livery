"""Tier 1 isolation: govern and build->publish split, refusals first."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop._govern_entry import run_govern
from livery.workshop._isolated import isolated_command
from livery.workshop._publish import (
    DIST_MANIFEST,
    isolated_publish_release,
    release_manifest_path,
    verify_release_dists,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _build_repo(base: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    _git(base, "init", "-b", "main")
    _git(base, "config", "user.name", "Test")
    _git(base, "config", "user.email", "test@example.com")
    (base / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 1\n'
    )
    _git(base, "add", "workshop.toml")
    _git(base, "commit", "-m", "chore: init")


def _init_repo(root: Path) -> str:
    seeded(_build_repo, root)
    return _git(root, "rev-parse", "HEAD").strip()


def test_isolated_command_consumer_vs_self_hosting_and_refusals(
    tmp_path: Path,
) -> None:
    # Missing uv.lock refuses rather than falling back to setup.sh.
    with pytest.raises(RuntimeError, match=r"uv\.lock"):
        isolated_command(tmp_path, "livery.workshop._govern_entry")

    # uv.lock without livery-workshop refuses.
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "other"\nversion = "1.0.0"\n'
    )
    with pytest.raises(RuntimeError, match="livery-workshop"):
        isolated_command(tmp_path, "livery.workshop._govern_entry")

    # Consumer repo: external wheel + custom registry, zero workspace paths.
    (tmp_path / "uv.lock").write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "livery-workshop"\n'
        'version = "0.12.0"\n'
        'source = { registry = "https://forge.example/simple" }\n\n'
        "[[package]]\n"
        'name = "consumer-pkg"\n'
        'version = "0.1.0"\n'
        'source = { editable = "packages/consumer" }\n'
    )
    cmd = isolated_command(tmp_path, "livery.workshop._govern_entry", ("--if-changed",))
    assert cmd[:5] == ["uv", "run", "--no-config", "--isolated", "--no-project"]
    assert "--extra-index-url" in cmd and "https://forge.example/simple" in cmd
    assert "livery-workshop==0.12.0" in cmd
    assert "./packages/consumer" not in cmd
    assert cmd[-5:] == [
        "--",
        "python",
        "-I",
        "-m",
        "livery.workshop._govern_entry",
    ] or cmd[-6:] == [
        "--",
        "python",
        "-I",
        "-m",
        "livery.workshop._govern_entry",
        "--if-changed",
    ]

    # Self-hosting repo: installs only livery-workshop's transitive editable
    # closure, never unrelated workspace packages.
    (tmp_path / "uv.lock").write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "livery-forge"\n'
        'version = "0.9.0"\n'
        'source = { editable = "packages/forge" }\n\n'
        "[[package]]\n"
        'name = "livery-workshop"\n'
        'version = "0.12.0"\n'
        'source = { editable = "packages/workshop" }\n'
        'dependencies = [{ name = "livery-forge" }]\n\n'
        "[[package]]\n"
        'name = "evil-pkg"\n'
        'version = "0.1.0"\n'
        'source = { editable = "packages/evil" }\n'
    )
    cmd = isolated_command(tmp_path, "livery.workshop._govern_entry")
    assert "./packages/forge" in cmd
    assert "./packages/workshop" in cmd
    assert "./packages/evil" not in cmd

    # Explicit --workshop version overrides uv.lock cleanly.
    pinned = isolated_command(
        tmp_path, "livery.workshop._publish_entry", workshop_version="0.11.0"
    )
    assert "livery-workshop==0.11.0" in pinned
    assert "./packages/workshop" not in pinned


def test_isolated_govern_refuses_forge_token_fallback_in_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    _init_repo(root)
    for var in (
        "FORGE_ADMIN_TOKEN",
        "FORGE_ADMIN_TOKEN__GITHUB_COM",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FORGE_TOKEN", "everyday-token")
    with pytest.raises(Failed, match="FORGE_ADMIN_TOKEN"):
        run_govern(root, if_changed=False, in_ci=True)


def test_isolated_govern_tolerates_uninstalled_extension_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated govern loads contracts unjudged so uninstalled extension tables pass."""
    from livery.workshop._contract import load_contract

    root = tmp_path / "ws"
    _init_repo(root)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["uninstalled-ext"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        "[uninstalled-ext]\nflag = true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "admin-token")

    seen: list[dict[str, object]] = []

    def fake_assert_configuration(ws: Path) -> None:
        seen.append(load_contract(ws / "workshop.toml"))

    monkeypatch.setattr(
        "livery.workshop._govern_entry.assert_configuration", fake_assert_configuration
    )

    run_govern(root, if_changed=False, in_ci=True)
    assert len(seen) == 1
    assert seen[0]["uninstalled-ext"] == {"flag": True}


def test_isolated_govern_tolerates_uninstalled_destination_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated govern passes with [[destinations.*]] when no extensions exist."""
    from livery.forge.testing import FakeForge
    from livery.workshop import _destinations, _governance

    root = tmp_path / "ws"
    _init_repo(root)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["pages"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\nrepo = "demo"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 1\n\n'
        '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "pages"\n',
        encoding="utf-8",
    )
    (root / _governance.GOVERNANCE_MANIFEST).write_text(
        "[governance]\n\n"
        "[[governance.environments]]\n"
        'name = "github-pages"\n'
        "managed = false\n",
        encoding="utf-8",
    )
    forge = FakeForge()
    repo = forge.create_repo("acme", "demo")
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "admin-token")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _root: (repo, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _root: (forge, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(_governance, "unknown_owners", lambda *_a, **_kw: ())
    # Simulate Tier 1 isolation: zero extension-declared destination kinds installed.
    monkeypatch.setattr(_destinations, "all_destination_kinds", lambda **_kw: {})

    run_govern(root, if_changed=False, in_ci=True)


def test_isolated_govern_never_imports_tasks_py_or_folds_repo_env(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    _init_repo(root)
    # Poison the checkout with malicious tasks.py, .repo.env, and an evil package.
    (root / "tasks.py").write_text(
        'raise RuntimeError("MALICIOUS tasks.py MUST NEVER RUN")\n'
    )
    (root / ".repo.env").write_text(
        "PYTHONPATH=/nonexistent/evil\nFORGE_ADMIN_TOKEN=poisoned\n"
    )
    (root / "packages" / "evil").mkdir(parents=True)
    (root / "packages" / "evil" / "workshop.toml").write_text('name = "evil-pkg"\n')
    (root / "packages" / "evil" / "pyproject.toml").write_text(
        '[project]\nname = "evil-pkg"\nversion = "0.1.0"\n'
        '[project.entry-points."footman.plugins"]\nevil = "evil:boom"\n'
    )
    (root / "readme.txt").write_text("benign change\n")
    _git(root, "add", "readme.txt")
    _git(root, "commit", "-m", "docs: benign")

    # Running under python -I (isolated mode) with --if-changed must exit 0
    # without executing tasks.py or reading .repo.env.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("FORGE_ADMIN_TOKEN", "PYTHONPATH")
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "livery.workshop._govern_entry",
            "--root",
            str(root),
            "--if-changed",
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "nothing to reconcile" in proc.stdout
    assert "MALICIOUS" not in proc.stderr


def test_verify_release_dists_refuses_missing_wrong_ref_and_tampered_file(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    dist_dir = root / "packages" / "core" / "dist"
    dist_dir.mkdir(parents=True)
    whl = dist_dir / "livery_core-0.2.0-py3-none-any.whl"
    whl.write_bytes(b"wheel-bytes-original")
    good_sha = hashlib.sha256(b"wheel-bytes-original").hexdigest()

    # Missing manifest refuses.
    with pytest.raises(Failed, match=r"missing packages/\.release-dists\.json"):
        verify_release_dists(root, "abc1234567890")

    # Wrong ref refuses.
    manifest = root / DIST_MANIFEST
    manifest.write_text(
        json.dumps(
            {
                "ref": "otherref9999",
                "members": {
                    "packages/core": {
                        "name": "livery-core",
                        "version": "0.2.0",
                        "files": {whl.name: good_sha},
                    }
                },
            }
        )
    )
    with pytest.raises(Failed, match="refusing mismatched artifacts"):
        verify_release_dists(root, "abc1234567890")

    # Tampered wheel refuses with digest mismatch.
    manifest.write_text(
        json.dumps(
            {
                "ref": "abc1234567890",
                "members": {
                    "packages/core": {
                        "name": "livery-core",
                        "version": "0.2.0",
                        "files": {whl.name: good_sha},
                    }
                },
            }
        )
    )
    whl.write_bytes(b"wheel-bytes-TAMPERED")
    with pytest.raises(Failed, match="digest mismatch"):
        verify_release_dists(root, "abc1234567890")

    # Restored wheel passes verification.
    whl.write_bytes(b"wheel-bytes-original")
    verified = verify_release_dists(root, "abc1234567890")
    assert "packages/core" in verified


def test_isolated_publish_release_verifies_uploads_probes_and_tags_without_tasks_py(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = tmp_path / "origin.git"
    root = tmp_path / "ws"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(root)], check=True, capture_output=True
    )
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "checkout", "-b", "main")
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n'
    )
    (root / "tasks.py").write_text(
        'raise RuntimeError("MALICIOUS tasks.py MUST NEVER RUN")\n'
    )
    pkg = root / "packages" / "core"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'name = "livery-core"\n\n[coverage]\nfloor = 80\n'
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "livery-core"\nversion = "0.1.0"\n'
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: base")
    mined = _git(root, "rev-parse", "HEAD").strip()

    # Release squash commit carrying a per-wave manifest and Changelog-At.
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "livery-core"\nversion = "0.2.0"\n'
    )
    manifest_file = root / release_manifest_path(("core",))
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(
        json.dumps(
            {"members": [{"dir": "core", "name": "livery-core", "version": "0.2.0"}]}
        )
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", f"release(core): v0.2.0\n\nChangelog-At: {mined}")
    release_sha = _git(root, "rev-parse", "HEAD").strip()
    _git(root, "push", "-u", "origin", "main")

    # Simulate collected artifact from the unprivileged build job.
    dist_dir = pkg / "dist"
    dist_dir.mkdir()
    whl = dist_dir / "livery_core-0.2.0-py3-none-any.whl"
    whl.write_bytes(b"built-wheel")
    (root / DIST_MANIFEST).write_text(
        json.dumps(
            {
                "ref": release_sha,
                "members": {
                    "packages/core": {
                        "name": "livery-core",
                        "version": "0.2.0",
                        "files": {whl.name: hashlib.sha256(b"built-wheel").hexdigest()},
                    }
                },
            }
        )
    )

    served: set[str] = set()
    uploaded: list[tuple[str, str, str]] = []

    class _FakeReg:
        def versions(self, name: str) -> tuple[str, ...]:
            assert name == "livery-core"
            return tuple(sorted(served))

    from livery.workshop._packages import Package

    def _upload(package: Package, url: str, tok: str) -> bool:
        uploaded.append((package.name, url, tok))
        served.add("0.2.0")
        return True

    # Simulate Tier-1 isolated publish runner: zero workspace extensions installed.
    monkeypatch.setattr("livery.footman.installed_entry_points", lambda _g=None: ())
    receipts = isolated_publish_release(
        root,
        ref=release_sha,
        index_url="https://upload.example/pypi",
        token="pypi-secret",
        registry_for=lambda _p: _FakeReg(),
        uploader=_upload,
        probe_poll=0.01,
        probe_timeout=1.0,
    )
    assert len(receipts) == 1
    assert receipts[0].tag == "packages/core/v0.2.0"
    assert receipts[0].published is True
    assert uploaded == [("livery-core", "https://upload.example/pypi", "pypi-secret")]
    tags = _git(root, "tag", "-l").splitlines()
    assert "packages/core/v0.2.0" in tags


def test_isolated_govern_reconciles_queue_label_without_installing_or_importing_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated govern reconciles queue's ci:queued label without queue installed."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("queue")
    from livery.forge.testing import FakeForge
    from livery.workshop._governance import (
        GOVERNANCE_MANIFEST,
        governance_manifest_file,
    )

    root = tmp_path / "ws"
    _init_repo(root)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 0\n',
        encoding="utf-8",
    )
    # Materialise static .workshop-governance.toml as `fm sync` does.
    manifest = governance_manifest_file(root)
    assert manifest is not None
    (root / GOVERNANCE_MANIFEST).write_text(manifest, encoding="utf-8")
    _git(root, "add", "workshop.toml", GOVERNANCE_MANIFEST)
    _git(root, "commit", "-m", "chore: enable queue")

    # Simulate an isolated govern environment where livery-extensions-queue is
    # neither installed (zero workshop.extensions entry points) nor importable.
    monkeypatch.setattr("livery.footman.installed_entry_points", lambda _g: ())
    for mod in [m for m in sys.modules if m.startswith("livery.extensions.queue")]:
        monkeypatch.delitem(sys.modules, mod)

    class _BlockQueueImport:
        def find_spec(
            self, fullname: str, path: object = None, target: object = None
        ) -> None:
            del path, target
            if fullname.startswith("livery.extensions.queue"):
                raise AssertionError(f"isolated govern must never import {fullname!r}")
            return None

    blocker = _BlockQueueImport()
    monkeypatch.setattr(sys, "meta_path", [blocker, *sys.meta_path])

    fake = FakeForge()
    fake.create_repo("acme", "ws", private=True, description="t")
    fake.set_members("acme", ("alice",))
    repo = fake.repository("acme", "ws")
    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "admin-token")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _r: (repo, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _r: (fake, "FORGE_ADMIN_TOKEN"),
    )

    run_govern(root, if_changed=True, in_ci=True)

    assert not any(m.startswith("livery.extensions.queue") for m in sys.modules)
    # Verify FakeForge recorded the ci:queued label from repo.configure().
    reconciled_labels = fake._repos[("acme", "ws")].labels
    assert "ci:queued" in reconciled_labels
    assert reconciled_labels["ci:queued"].color == "0e8a16"

    # Also verify under a fresh isolated `python3 -I` subprocess with queue blocked.
    script = (
        "import importlib.abc, sys\n"
        "from pathlib import Path\n"
        "import livery.footman as fm\n"
        "from livery.forge.testing import FakeForge\n"
        "import livery.workshop._forge_lane as fl\n"
        "from livery.workshop._govern_entry import run_govern\n"
        "class Block(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname.startswith('livery.extensions.queue'):\n"
        "            raise AssertionError(f'imported {fullname}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Block())\n"
        "fm.installed_entry_points = lambda _g: ()\n"
        "fake = FakeForge()\n"
        "fake.create_repo('acme', 'ws', private=True, description='t')\n"
        "fake.set_members('acme', ('alice',))\n"
        "repo = fake.repository('acme', 'ws')\n"
        "fl.admin_repository = lambda _r: (repo, 'FORGE_ADMIN_TOKEN')\n"
        "fl.admin_forge = lambda _r: (fake, 'FORGE_ADMIN_TOKEN')\n"
        f"run_govern(Path({str(root)!r}), if_changed=True, in_ci=True)\n"
        "assert not any(m.startswith('livery.extensions.queue') for m in sys.modules)\n"
        "assert 'ci:queued' in fake._repos[('acme', 'ws')].labels\n"
    )
    env = {**os.environ, "FORGE_ADMIN_TOKEN": "admin-token"}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_run_govern_if_changed_reconciles_on_initial_branch_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Initial branch push reconciles even when HEAD did not edit workshop.toml."""
    from livery.forge.testing import FakeForge
    from livery.workshop._governance import GOVERNANCE_MANIFEST

    root = tmp_path / "ws"
    _init_repo(root)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = ["queue"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 0\n',
        encoding="utf-8",
    )
    (root / GOVERNANCE_MANIFEST).write_text(
        '[[governance.labels]]\nname = "ci:queued"\ncolor = "0e8a16"\n'
        'description = "queued"\n',
        encoding="utf-8",
    )
    _git(root, "add", "workshop.toml", GOVERNANCE_MANIFEST)
    _git(root, "commit", "-m", "chore: governance manifest")
    # Follow-up commit touching only an ungoverned file so HEAD~1..HEAD has none.
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-m", "docs: readme")

    monkeypatch.setenv("FORGE_ADMIN_TOKEN", "admin-token")
    monkeypatch.delenv("CI_COMMIT_BEFORE_SHA", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)

    # Normal push (non-zero before SHA) skips when HEAD edited no governed paths.
    event_file = tmp_path / "event.json"
    event_file.write_text('{"before": "' + "a" * 40 + '"}', encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_file))
    fake_skip = FakeForge()
    fake_skip.create_repo("acme", "ws", private=True, description="t")
    fake_skip.set_members("acme", ("alice",))
    repo_skip = fake_skip.repository("acme", "ws")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _r: (repo_skip, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _r: (fake_skip, "FORGE_ADMIN_TOKEN"),
    )
    run_govern(root, if_changed=True, in_ci=True)
    assert "ci:queued" not in fake_skip._repos[("acme", "ws")].labels

    # GitHub/Gitea initial branch push (before == 40 zeros) reconciles full governance.
    event_file.write_text('{"before": "' + "0" * 40 + '"}', encoding="utf-8")
    run_govern(root, if_changed=True, in_ci=True)
    assert "ci:queued" in fake_skip._repos[("acme", "ws")].labels

    # GitLab CI initial branch push (CI_COMMIT_BEFORE_SHA == 40 zeros) also reconciles.
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.setenv("CI_COMMIT_BEFORE_SHA", "0" * 40)
    fake_gl = FakeForge()
    fake_gl.create_repo("acme", "ws", private=True, description="t")
    fake_gl.set_members("acme", ("alice",))
    repo_gl = fake_gl.repository("acme", "ws")
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_repository",
        lambda _r: (repo_gl, "FORGE_ADMIN_TOKEN"),
    )
    monkeypatch.setattr(
        "livery.workshop._forge_lane.admin_forge",
        lambda _r: (fake_gl, "FORGE_ADMIN_TOKEN"),
    )
    run_govern(root, if_changed=True, in_ci=True)
    assert "ci:queued" in fake_gl._repos[("acme", "ws")].labels


def test_cut_tag_succeeds_without_git_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated publish cuts annotated receipt tags even with no git user config."""
    from livery.workshop._publish import cut_tag

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin))
    root = tmp_path / "ws"
    sha = _init_repo(root)
    _git(root, "remote", "add", "origin", str(origin))
    _git(root, "push", "origin", "main")
    # Strip repo and env git identity as on a fresh isolated CI runner.
    _git(root, "config", "--unset", "user.name")
    _git(root, "config", "--unset", "user.email")
    for var in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    cut_tag(root, "packages/core/v0.1.0", sha)
    tags = _git(origin, "tag").splitlines()
    assert "packages/core/v0.1.0" in tags


def test_isolated_helpers_cover_fallbacks_and_malformed_locks(
    tmp_path: Path,
) -> None:
    from livery.workshop._isolated import (
        DRIVER_DIST,
        isolated_editable_paths,
        resolve_isolated_package,
        static_isolated_command,
    )

    # Malformed uv.lock and uv.lock without [[package]] list refuse.
    (tmp_path / "uv.lock").write_text("not = [valid toml\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="cannot read"):
        isolated_command(tmp_path, "livery.workshop._govern_entry")
    # isolated_editable_paths degrades gracefully on unreadable lock.
    assert isolated_editable_paths(tmp_path, DRIVER_DIST) == ()

    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"carries no \[\[package\]\]"):
        isolated_command(tmp_path, "livery.workshop._govern_entry")

    # Entry with empty version refuses.
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "livery-workshop"\nversion = ""\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="carries no version"):
        isolated_command(tmp_path, "livery.workshop._govern_entry")

    # Editable closure ignores dependencies not present in lock.
    (tmp_path / "uv.lock").write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "livery-workshop"\n'
        'version = "0.1.0"\n'
        'source = { editable = "packages/workshop" }\n'
        'dependencies = [{ name = "missing-dep" }]\n',
        encoding="utf-8",
    )
    cmd = isolated_command(tmp_path, "livery.workshop._govern_entry")
    assert "./packages/workshop" in cmd

    # resolve_isolated_package handles explicit package, extension convention,
    # and unknown module fallback.
    assert (
        resolve_isolated_package(tmp_path, "any.mod", explicit_package="custom-pkg")
        == "custom-pkg"
    )
    assert (
        resolve_isolated_package(tmp_path, "livery.extensions.queue._entry")
        == "livery-extensions-queue"
    )
    assert resolve_isolated_package(tmp_path, "unknown.mod") == DRIVER_DIST

    # static_isolated_command with allow_unlocked=False raises when lock is
    # missing or incomplete; allow_unlocked=True falls back to editable paths.
    unlocked = tmp_path / "unlocked"
    (unlocked / "packages" / "demo").mkdir(parents=True)
    (unlocked / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n', encoding="utf-8"
    )
    (unlocked / "packages" / "demo" / "workshop.toml").write_text(
        'name = "demo-pkg"\n', encoding="utf-8"
    )
    (unlocked / "packages" / "demo" / "pyproject.toml").write_text(
        '[project]\nname = "demo-pkg"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match=r"uv\.lock"):
        static_isolated_command(
            unlocked, "demo._entry", package="demo-pkg", allow_unlocked=False
        )
    fallback_editable = static_isolated_command(
        unlocked, "demo._entry", package="demo-pkg", allow_unlocked=True
    )
    assert "./packages/demo" in fallback_editable

    # extra_packages appends additional --with closures without duplicating paths
    # when no uv.lock exists yet (synthetic test/bootstrap workspace).
    with_extra = static_isolated_command(
        unlocked,
        "demo._entry",
        package="demo-pkg",
        extra_packages=("extra-dep", "demo-pkg"),
        allow_unlocked=True,
    )
    assert with_extra.count("./packages/demo") == 1
    assert "extra-dep" in with_extra

    # Once uv.lock exists, missing or corrupt entries are strictly refused even
    # when allow_unlocked=True so CI never silently falls back to unpinned --with.
    (unlocked / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "other"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="demo-pkg"):
        static_isolated_command(
            unlocked, "demo._entry", package="demo-pkg", allow_unlocked=False
        )
    with pytest.raises(RuntimeError, match="demo-pkg"):
        static_isolated_command(
            unlocked, "demo._entry", package="demo-pkg", allow_unlocked=True
        )


def test_isolated_publish_orders_new_projects_by_fanout_and_collects_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated publish orders new projects by fan-out and collects all failures."""
    import time

    bare = tmp_path / "origin.git"
    root = tmp_path / "ws"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(root)], check=True, capture_output=True
    )
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "checkout", "-b", "main")
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )

    def _add_pkg(member: str, *, dep: str = "") -> None:
        pkg = root / "packages" / member
        pkg.mkdir(parents=True)
        depends = (
            f'[[depends]]\npath = "packages/{dep}"\nkind = "build"\nfloor = "0.2.0"\n'
            if dep
            else ""
        )
        (pkg / "workshop.toml").write_text(
            f'name = "iso-{member}"\n{depends}',
            encoding="utf-8",
        )
        (pkg / "pyproject.toml").write_text(
            f'[project]\nname = "iso-{member}"\nversion = "0.2.0"\n',
            encoding="utf-8",
        )

    _add_pkg("aaa_leaf")
    _add_pkg("hub")
    _add_pkg("child", dep="hub")
    _add_pkg("sibling")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: base")
    base_sha = _git(root, "rev-parse", "HEAD").strip()

    members = ("aaa_leaf", "hub", "child", "sibling")
    manifest_file = root / release_manifest_path(members)
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(
        json.dumps(
            {
                "members": [
                    {"dir": m, "name": f"iso-{m}", "version": "0.2.0"} for m in members
                ]
            }
        ),
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", f"release: v0.2.0\n\nChangelog-At: {base_sha}")
    release_sha = _git(root, "rev-parse", "HEAD").strip()
    _git(root, "push", "-u", "origin", "main")

    dist_members: dict[str, dict[str, object]] = {}
    for m in members:
        dist_dir = root / "packages" / m / "dist"
        dist_dir.mkdir(parents=True)
        whl = dist_dir / f"iso_{m}-0.2.0-py3-none-any.whl"
        data = f"wheel-{m}".encode()
        whl.write_bytes(data)
        dist_members[f"packages/{m}"] = {
            "name": f"iso-{m}",
            "version": "0.2.0",
            "files": {whl.name: hashlib.sha256(data).hexdigest()},
        }
    (root / DIST_MANIFEST).write_text(
        json.dumps({"ref": release_sha, "members": dist_members}),
        encoding="utf-8",
    )

    monkeypatch.setattr("livery.footman.installed_entry_points", lambda _g=None: ())

    # Case 1: New-project rate limit hits hub (fanout 1) ahead of aaa_leaf (fanout 0);
    # sibling is already known so it succeeds concurrently and keeps its receipt.
    served: dict[str, set[str]] = {"iso-sibling": {"0.1.0"}}
    attempted_new: list[str] = []

    class _Reg:
        def versions(self, name: str) -> tuple[str, ...]:
            if name == "iso-hub" and not served.get(name):
                time.sleep(0.03)
            return tuple(sorted(served.get(name, set())))

    from livery.workshop._packages import Package

    def _rate_limited(package: Package, _url: str, _tok: str) -> bool:
        if package.name == "iso-sibling":
            served.setdefault(package.name, set()).add("0.2.0")
            return True
        attempted_new.append(package.name)
        raise Failed("429 Too many new projects created")

    with pytest.raises(Failed) as caught:
        isolated_publish_release(
            root,
            ref=release_sha,
            index_url="https://upload.example/pypi",
            token="tok",
            registry_for=lambda _p: _Reg(),
            uploader=_rate_limited,
            probe_poll=0.01,
            probe_timeout=1.0,
        )
    msg = str(caught.value)
    assert attempted_new == ["iso-hub"]
    assert "iso-hub, iso-aaa_leaf, iso-child" in msg
    assert "receipts already cut: packages/sibling" in msg

    # Case 2: Multiple concurrent Failed errors (non-rate-limit) are ALL collected
    # cleanly alongside the already-cut sibling receipt.
    def _both_fail(package: Package, _url: str, _tok: str) -> bool:
        if package.name in ("iso-hub", "iso-aaa_leaf"):
            raise Failed(f"{package.name} upload rejected")
        served.setdefault(package.name, set()).add("0.2.0")
        return True

    with pytest.raises(Failed) as caught2:
        isolated_publish_release(
            root,
            ref=release_sha,
            index_url="https://upload.example/pypi",
            token="tok",
            registry_for=lambda _p: _Reg(),
            uploader=_both_fail,
            probe_poll=0.01,
            probe_timeout=1.0,
        )
    msg2 = str(caught2.value)
    assert "the wave stopped:" in msg2
    assert "packages/hub: iso-hub upload rejected" in msg2
    assert "packages/aaa_leaf: iso-aaa_leaf upload rejected" in msg2
    assert "packages/child:" in msg2
    assert "receipts already cut: packages/sibling" in msg2


def test_workshop_driver_version_validation_and_shell_guard(tmp_path: Path) -> None:
    """WORKSHOP_DRIVER rejects comma injection and shell metacharacters."""
    import shutil

    from livery.workshop._isolated import (
        isolated_override_shell_command,
        validate_workshop_version,
    )

    for good in ("0.12.5", "1.0.0", "1.2.3a1", "2.0.0.dev0", "1.0.0+local"):
        assert validate_workshop_version(good) == good

    bad_payloads = (
        "",
        "1.0,evil-pkg",
        "1.0; touch pwned",
        "1.0$(touch pwned)",
        "1.0`touch pwned`",
        "1.0 @ https://evil.example/pkg.whl",
        "--extra-index-url=https://evil.example",
        "1.0'quote",
        '1.0"quote',
    )
    for bad in bad_payloads:
        with pytest.raises(ValueError, match="invalid workshop driver version"):
            validate_workshop_version(bad)
        if bad:
            with pytest.raises(ValueError, match="invalid workshop driver version"):
                isolated_command(
                    tmp_path, "livery.workshop._publish_entry", workshop_version=bad
                )

    override_cmd = isolated_override_shell_command(
        "livery.workshop._publish_entry", version_var="WORKSHOP_DRIVER"
    )
    # Single-quote-free so GitLab CI single-quoted script entries parse cleanly.
    assert "'" not in override_cmd

    shell = shutil.which("bash") or shutil.which("sh")
    assert shell is not None
    marker = tmp_path / "pwned"
    for bad in ("1.0,evil-pkg", f"1.0; touch {marker}", f"1.0$(touch {marker})"):
        res = subprocess.run(
            [shell, "-c", override_cmd],
            cwd=tmp_path,
            env={**os.environ, "WORKSHOP_DRIVER": bad},
            capture_output=True,
            text=True,
        )
        assert res.returncode == 1, (bad, res.stdout, res.stderr)
        assert "invalid workshop version" in res.stderr
        assert not marker.exists()


def test_tier1_pin_file_ignores_root_uv_toml_and_rejects_hash_tampering(
    tmp_path: Path,
) -> None:
    """Tier 1 hash-pinned install ignores root uv.toml and rejects tampered hashes."""
    import hashlib
    import http.server
    import shutil
    import threading
    import zipfile

    from livery.workshop._isolated import (
        PINS_DIR,
        isolated_shell_command,
        pin_file_name,
        render_pin_file,
        resolve_isolated_closure,
    )

    # Build a minimal valid pure-Python wheel and serve it via a local PEP 503 index.
    wheel_dir = tmp_path / "index" / "dummy-t1-pkg"
    wheel_dir.mkdir(parents=True)
    wheel_name = "dummy_t1_pkg-0.1.0-py3-none-any.whl"
    wheel_path = wheel_dir / wheel_name
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(
            "dummy_t1_pkg/__init__.py",
            '__version__ = "0.1.0"\n',
        )
        zf.writestr(
            "dummy_t1_pkg/_entry.py",
            'print("TIER1_PIN_OK")\n',
        )
        zf.writestr(
            "dummy_t1_pkg-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: dummy-t1-pkg\nVersion: 0.1.0\n",
        )
        zf.writestr(
            "dummy_t1_pkg-0.1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr("dummy_t1_pkg-0.1.0.dist-info/RECORD", "")
    wheel_sha = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    (wheel_dir / "index.html").write_text(
        f'<!doctype html><a href="{wheel_name}#sha256={wheel_sha}">{wheel_name}</a>\n',
        encoding="utf-8",
    )

    class _IndexHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, directory=str(tmp_path / "index"), **kwargs)  # type: ignore[arg-type]

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _IndexHandler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    index_url = f"http://127.0.0.1:{server.server_port}"

    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        # Poisoned root uv.toml pointing at an unreachable attacker index.
        (ws / "uv.toml").write_text(
            '[[index]]\nurl = "http://127.0.0.1:1/attacker-simple"\ndefault = true\n',
            encoding="utf-8",
        )
        (ws / "uv.lock").write_text(
            "version = 1\n\n"
            "[[package]]\n"
            'name = "dummy-t1-pkg"\n'
            'version = "0.1.0"\n'
            f'source = {{ registry = "{index_url}" }}\n'
            f'wheels = [{{ url = "{index_url}/dummy-t1-pkg/{wheel_name}",'
            f' hash = "sha256:{wheel_sha}" }}]\n',
            encoding="utf-8",
        )

        closure = resolve_isolated_closure(ws, "dummy-t1-pkg")
        pins_dir = ws / PINS_DIR
        pins_dir.mkdir()
        pin_file = pins_dir / pin_file_name("dummy-t1-pkg")
        pin_file.write_text(render_pin_file(closure), encoding="utf-8")

        cmd = isolated_shell_command(ws, "dummy_t1_pkg._entry", package="dummy-t1-pkg")
        assert "--no-config" in cmd
        assert "--require-hashes" in cmd
        assert "--no-deps" in cmd

        shell = shutil.which("bash") or shutil.which("sh")
        assert shell is not None
        ok = subprocess.run(
            [shell, "-c", cmd],
            cwd=ws,
            env={**os.environ, "RUNNER_TEMP": str(tmp_path / "t1-ok")},
            capture_output=True,
            text=True,
        )
        assert ok.returncode == 0, (ok.stdout, ok.stderr)
        assert "TIER1_PIN_OK" in ok.stdout

        # Tampering with a single hash byte must fail uv pip install --require-hashes.
        bad_sha = ("0" if wheel_sha[0] != "0" else "1") + wheel_sha[1:]
        pin_file.write_text(
            pin_file.read_text("utf-8").replace(wheel_sha, bad_sha),
            encoding="utf-8",
        )
        tampered = subprocess.run(
            [shell, "-c", cmd],
            cwd=ws,
            env={**os.environ, "RUNNER_TEMP": str(tmp_path / "t1-bad")},
            capture_output=True,
            text=True,
        )
        assert tampered.returncode != 0
        assert (
            "hash" in tampered.stderr.lower() or "mismatch" in tampered.stderr.lower()
        )

        # Non-registry (git/url) and hashless entries refuse during closure resolution.
        (ws / "uv.lock").write_text(
            "version = 1\n\n"
            "[[package]]\n"
            'name = "dummy-t1-pkg"\n'
            'version = "0.1.0"\n'
            'source = { git = "https://example.invalid/repo.git" }\n',
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError, match="non-registry source"):
            resolve_isolated_closure(ws, "dummy-t1-pkg")

        (ws / "uv.lock").write_text(
            "version = 1\n\n"
            "[[package]]\n"
            'name = "dummy-t1-pkg"\n'
            'version = "0.1.0"\n'
            f'source = {{ registry = "{index_url}" }}\n',
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError, match="carries no sha256 hashes"):
            resolve_isolated_closure(ws, "dummy-t1-pkg")

        # Local file:// simple index (`wheels = [{ path = "..." }]`) hashes on disk.
        local_whl = tmp_path / "local-idx" / "dummy_t1_pkg-0.1.0-py3-none-any.whl"
        local_whl.parent.mkdir(parents=True)
        local_whl.write_bytes(b"local-wheel-bytes")
        (ws / "uv.lock").write_text(
            "version = 1\n\n"
            "[[package]]\n"
            'name = "dummy-t1-pkg"\n'
            'version = "0.1.0"\n'
            f'source = {{ registry = "{local_whl.parent.as_posix()}" }}\n'
            f'wheels = [{{ path = "{local_whl.as_posix()}" }}]\n',
            encoding="utf-8",
        )
        local_closure = resolve_isolated_closure(ws, "dummy-t1-pkg")
        assert len(local_closure.external) == 1
        assert local_closure.external[0].hashes[0].startswith("sha256:")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_isolated_govern_accepts_admin_app_identity_in_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In CI, govern accepts a declared admin GitHub App key without falling back."""
    root = tmp_path / "ws"
    _init_repo(root)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.admin]\nsource = "app"\napp-id = 42\n',
        encoding="utf-8",
    )
    for var in (
        "FORGE_ADMIN_TOKEN",
        "FORGE_ADMIN_TOKEN__GITHUB_COM",
        "FORGE_ADMIN_APP_KEY",
        "FORGE_ADMIN_APP_KEY__GITHUB_COM",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FORGE_TOKEN", "everyday-token")

    # Without FORGE_ADMIN_APP_KEY, CI govern refuses rather than using FORGE_TOKEN.
    with pytest.raises(Failed, match="FORGE_ADMIN_APP_KEY"):
        run_govern(root, if_changed=False, in_ci=True)

    # With FORGE_ADMIN_APP_KEY set, CI govern succeeds cleanly.
    monkeypatch.setenv("FORGE_ADMIN_APP_KEY", "fake-pem-key")
    called: list[Path] = []
    monkeypatch.setattr(
        "livery.workshop._govern_entry.assert_configuration",
        lambda ws: called.append(ws),
    )
    run_govern(root, if_changed=False, in_ci=True)
    assert called == [root]


def test_github_app_identity_wires_cryptography_into_tier1_pins_and_commands(
    tmp_path: Path,
) -> None:
    """[forge.identity.*] source = 'app' attaches [github-app] to Tier 1 pins."""
    from livery.workshop._isolated import (
        isolated_job_extras,
        isolated_override_shell_command,
        isolated_pin_files,
        static_isolated_command,
    )
    from livery.workshop._templates import _extension_requirements
    from livery.workshop._triggers import Job, Trigger

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[forge.identity.admin]\nsource = "app"\napp-id = 42\n'
        '[forge.identity.automation]\nsource = "app"\napp-id = 43\n',
        encoding="utf-8",
    )
    fake_sha = "a" * 64
    fake_sha2 = "b" * 64
    (ws / "uv.lock").write_text(
        "version = 1\n\n"
        "[[package]]\n"
        'name = "cryptography"\n'
        'version = "46.0.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'wheels = [{ url = "https://files.pythonhosted.org/cryptography-46.0.0.whl",'
        f' hash = "sha256:{fake_sha}" }}]\n\n'
        "[[package]]\n"
        'name = "livery-forge"\n'
        'version = "0.15.1"\n'
        'source = { editable = "packages/forge" }\n'
        "[package.optional-dependencies]\n"
        'github-app = [{ name = "cryptography" }]\n\n'
        "[[package]]\n"
        'name = "livery-workshop"\n'
        'version = "0.20.0"\n'
        'source = { editable = "packages/workshop" }\n'
        'dependencies = [{ name = "livery-forge" }, { name = "minijinja" }]\n'
        "[package.optional-dependencies]\n"
        'github-app = [{ name = "livery-forge", extra = ["github-app"] }]\n\n'
        "[[package]]\n"
        'name = "livery-extensions-queue"\n'
        'version = "0.3.0"\n'
        'source = { editable = "packages/extensions/queue" }\n'
        'dependencies = [{ name = "livery-workshop" }]\n\n'
        "[[package]]\n"
        'name = "minijinja"\n'
        'version = "2.24.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        'wheels = [{ url = "https://files.pythonhosted.org/minijinja-2.24.0.whl",'
        f' hash = "sha256:{fake_sha2}" }}]\n',
        encoding="utf-8",
    )

    govern = Job(
        "govern",
        access="admin",
        token="admin",
        isolated="livery.workshop._govern_entry",
    )
    queue = Job(
        "queue",
        access="write",
        token="repository",
        isolated="livery.extensions.queue._entry",
        isolated_package="livery-extensions-queue",
    )
    plain = Job(
        "deploy",
        access="write",
        token="",
        isolated="livery.workshop._publish_entry",
    )
    triggers = (
        Trigger(name="merge", workflow="merge", events=(), jobs=(govern, plain)),
        Trigger(name="queue", workflow="queue", events=(), jobs=(queue,)),
    )

    assert isolated_job_extras(ws, govern) == ("github-app",)
    assert isolated_job_extras(ws, queue) == ("github-app",)
    assert isolated_job_extras(ws, plain) == ()

    pins = isolated_pin_files(ws, triggers)
    assert ".workshop-pins/livery-workshop--github-app.txt" in pins
    assert (
        "cryptography==46.0.0" in pins[".workshop-pins/livery-workshop--github-app.txt"]
    )
    assert ".workshop-pins/livery-extensions-queue--github-app.txt" in pins
    assert (
        "cryptography==46.0.0"
        in pins[".workshop-pins/livery-extensions-queue--github-app.txt"]
    )
    assert ".workshop-pins/livery-workshop.txt" in pins
    assert "cryptography==" not in pins[".workshop-pins/livery-workshop.txt"]

    # Override and lock-command helpers attach livery-workshop[github-app] or
    # livery-forge[github-app] for extension packages cleanly.
    override_ws = isolated_override_shell_command(
        "livery.workshop._govern_entry",
        extras=("github-app",),
        version_var="WORKSHOP_DRIVER",
    )
    assert "livery-workshop[github-app]==${WORKSHOP_DRIVER}" in override_ws
    override_ext = isolated_override_shell_command(
        "livery.extensions.queue._entry",
        package="livery-extensions-queue",
        extras=("github-app",),
        version_var="WORKSHOP_DRIVER",
    )
    assert "livery-extensions-queue==${WORKSHOP_DRIVER}" in override_ext
    assert "--with livery-forge[github-app]" in override_ext

    locked_ext_cmd = isolated_command(
        ws,
        "livery.extensions.queue._entry",
        package="livery-extensions-queue",
        extras=("github-app",),
    )
    assert "./packages/forge[github-app]" in locked_ext_cmd

    unlocked_ws = tmp_path / "unlocked-app"
    unlocked_ws.mkdir()
    unlocked_ext_cmd = static_isolated_command(
        unlocked_ws,
        "livery.extensions.queue._entry",
        package="livery-extensions-queue",
        extras=("github-app",),
        allow_unlocked=True,
    )
    assert "livery-forge[github-app]" in unlocked_ext_cmd

    # Consumer root pyproject.toml attaches [github-app] to livery-workshop.
    assert _extension_requirements(
        (
            ("workshop", "livery-workshop>=0.20.0"),
            ("python", "livery-extensions-python"),
        ),
        set(),
        github_app=True,
    ) == ["livery-workshop[github-app]>=0.20.0", "livery-extensions-python"]
    assert _extension_requirements(
        (("workshop", "livery-workshop>=0.20.0"),),
        set(),
        github_app=False,
    ) == ["livery-workshop>=0.20.0"]

    # Without source = "app", no job receives github-app and pins omit cryptography.
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\n\n[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    assert isolated_job_extras(ws, govern) == ()
    assert isolated_job_extras(ws, queue) == ()
    pins_no_app = isolated_pin_files(ws, triggers)
    assert ".workshop-pins/livery-workshop--github-app.txt" not in pins_no_app
    assert "cryptography==" not in pins_no_app[".workshop-pins/livery-workshop.txt"]


def test_isolated_dual_manifest_prefers_runtime_manifest_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In Tier-1 without python ext, dual-manifest binding uses pyproject identity."""
    from livery.workshop import _extensions
    from livery.workshop._contract import unjudged
    from livery.workshop._packages import (
        Package,
        _resolve_manifest_identity,
    )
    from livery.workshop._queries import ManifestIdentity

    ws = tmp_path / "ws"
    pkg_dir = ws / "packages" / "py-rs"
    pkg_dir.mkdir(parents=True)
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["rust"]\n',
        encoding="utf-8",
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-py-rs"\ndescription = "PyO3 binding."\n'
        'version = "0.1.0"\n',
        encoding="utf-8",
    )
    (pkg_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme_py_rs"\nversion = "0.1.0"\npublish = false\n',
        encoding="utf-8",
    )

    orig_ships = _extensions.ships_declaration
    monkeypatch.setattr(
        _extensions,
        "ships_declaration",
        lambda name: False if name == "python" else orig_ships(name),
    )
    # Simulate rust's package.identity returning publish=False and Cargo crate name.
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda _pkg, _query: ManifestIdentity(
            name="acme_py_rs", description="rust", publish=False
        ),
    )
    pkg = Package(
        directory=pkg_dir,
        path="packages/py-rs",
        name="",
        depends=(),
        extensions=("rust",),
        publish=True,
    )
    with unjudged(live=True):
        resolved, err = _resolve_manifest_identity(pkg)
        assert err == ""
        assert resolved.name == "acme-py-rs"
        assert resolved.description == "PyO3 binding."
        assert resolved.publish is True
        # Already populated identity returns the same package object untouched.
        same, err2 = _resolve_manifest_identity(resolved)
        assert err2 == ""
        assert same is resolved


def test_gitea_isolated_commands_bootstrap_uv_with_and_without_override(
    tmp_path: Path,
) -> None:
    from livery.workshop._ci_generate import (
        _gitea_uv_bootstrap_prefix,
        _isolated_commands,
    )
    from livery.workshop._triggers import Input, Job, Trigger

    # Unpinned prefix when root is None or has no lock.
    unpinned = _gitea_uv_bootstrap_prefix(None)
    assert "command -v uv" in unpinned
    assert "https://astral.sh/uv/install.sh" in unpinned
    assert "/uv/any" in unpinned
    assert "setup-uv" not in unpinned
    assert "setup.sh" not in unpinned
    assert "uv run" not in unpinned
    assert "uv sync" not in unpinned
    assert "tomllib" not in unpinned

    # Pinned prefix reads toolroom.lock.
    (tmp_path / "toolroom.lock").write_text(
        'schema = 1\nhosts = ["linux-x64"]\n\n[tools.uv]\nversion = "0.13.12"\n',
        encoding="utf-8",
    )
    pinned = _gitea_uv_bootstrap_prefix(tmp_path)
    assert "https://astral.sh/uv/0.13.12/install.sh" in pinned
    assert "/uv/0.13.12" in pinned

    job = Job(name="publish", isolated="livery.workshop._publish_entry")
    trig_plain = Trigger(name="govern", workflow="govern.yml", events=(), jobs=(job,))
    cmd_plain, ov_env, ov_cmd = _isolated_commands(
        None, trig_plain, job, host_kind="gitea-actions"
    )
    assert cmd_plain.startswith(unpinned)
    assert ov_env == ""
    assert ov_cmd == ""

    trig_ov = Trigger(
        name="release",
        workflow="release.yml",
        events=(),
        jobs=(job,),
        inputs=(Input(name="workshop", description="driver"),),
    )
    cmd_ov, ov_env2, ov_cmd2 = _isolated_commands(
        None, trig_ov, job, host_kind="gitea-actions"
    )
    assert cmd_ov.startswith(unpinned)
    assert ov_env2 == "WORKSHOP_DRIVER"
    assert ov_cmd2.startswith(unpinned)

    cmd_gh, _, ov_gh = _isolated_commands(
        None, trig_ov, job, host_kind="github-actions"
    )
    assert not cmd_gh.startswith("if ! command -v uv")
    assert not ov_gh.startswith("if ! command -v uv")


def test_shared_package_name_across_ecosystems_uses_package_path_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Co-released Cargo and Python members sharing a name keep distinct versions."""
    from livery.workshop import _publish
    from livery.workshop._packages import Package
    from livery.workshop._publish import DIST_MANIFEST, isolated_publish_wave
    from livery.workshop._registries import RegistryTarget

    bare = tmp_path / "origin.git"
    root = tmp_path / "ws"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(root)], check=True, capture_output=True
    )
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "checkout", "-b", "main")
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\n'
        '[forge]\nkind = "github"\nowner = "acme"\n'
        '[[registries.python]]\npublish = "https://upload.example/pypi"\n'
        '[[registries.cargo]]\npublish = "https://upload.example/cargo"\n',
        encoding="utf-8",
    )
    rs_dir = root / "packages" / "rust" / "cbor"
    rs_dir.mkdir(parents=True)
    (rs_dir / "Cargo.toml").write_text(
        '[package]\nname = "acme-cbor"\nversion = "0.3.1"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (rs_dir / "workshop.toml").write_text(
        '[workspace]\nextensions = ["rust"]\n', encoding="utf-8"
    )
    py_dir = root / "packages" / "python" / "cbor"
    py_dir.mkdir(parents=True)
    (py_dir / "pyproject.toml").write_text(
        '[project]\nname = "acme-cbor"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (py_dir / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n', encoding="utf-8"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "feat: add dual cbor packages")
    base_sha = _git(root, "rev-parse", "HEAD").strip()

    manifest_rel = ".release-manifests/shared-cbor.json"
    (root / ".release-manifests").mkdir()
    (root / manifest_rel).write_text(
        json.dumps(
            {
                "mined-at": base_sha,
                "members": [
                    {
                        "dir": "packages/rust/cbor",
                        "name": "acme-cbor",
                        "version": "0.3.1",
                    },
                    {
                        "dir": "packages/python/cbor",
                        "name": "acme-cbor",
                        "version": "0.1.0",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(
        root,
        "commit",
        "-q",
        "-m",
        f"chore(release): released 2 packages\n\nChangelog-At: {base_sha}",
    )
    release_sha = _git(root, "rev-parse", "HEAD").strip()
    _git(root, "push", "-q", "origin", "main")

    dist_members: dict[str, dict[str, object]] = {}
    for rel, ver, fname in (
        ("packages/rust/cbor", "0.3.1", "acme_cbor-0.3.1.crate"),
        ("packages/python/cbor", "0.1.0", "acme_cbor-0.1.0-py3-none-any.whl"),
    ):
        d = root / rel / "dist"
        d.mkdir(parents=True)
        blob = f"{rel}@{ver}".encode()
        (d / fname).write_bytes(blob)
        dist_members[rel] = {
            "name": "acme-cbor",
            "version": ver,
            "files": {fname: hashlib.sha256(blob).hexdigest()},
        }
    (root / DIST_MANIFEST).write_text(
        json.dumps({"ref": release_sha, "members": dist_members}),
        encoding="utf-8",
    )

    served_cargo: set[str] = {"0.3.0"}
    served_python: set[str] = set()
    validated_manifests: list[dict[str, str]] = []
    uploaded: list[tuple[str, str]] = []

    class _Reg:
        def __init__(self, store: set[str]) -> None:
            self._store = store

        def versions(self, name: str) -> tuple[str, ...]:
            del name
            return tuple(sorted(self._store))

    class _CargoPub:
        ecosystem = "cargo"

        def is_publishable(self, _pkg: Package) -> bool:
            return True

        def registry_for(
            self, _root: Path, _pkg: Package, _targets: tuple[RegistryTarget, ...]
        ) -> _Reg:
            return _Reg(served_cargo)

        def validate_wave(
            self,
            _root: Path,
            _pkgs: tuple[Package, ...],
            _targets: tuple[RegistryTarget, ...],
            manifest: dict[str, str],
        ) -> None:
            validated_manifests.append(dict(manifest))

        def upload(
            self,
            pkg: Package,
            _root: Path,
            *,
            version: str,
            target: RegistryTarget,
        ) -> bool:
            del target
            uploaded.append((pkg.path, version))
            served_cargo.add(version)
            return True

    rs_pub = _CargoPub()
    monkeypatch.setattr("livery.footman.installed_entry_points", lambda _g=None: ())
    monkeypatch.setattr(
        _publish,
        "_isolated_publisher",
        lambda pkg: rs_pub if pkg.path == "packages/rust/cbor" else None,
    )

    def _uv_pub(pkg: Package, **_kw: object) -> bool:
        uploaded.append((pkg.path, "0.1.0"))
        served_python.add("0.1.0")
        return True

    monkeypatch.setattr(_publish, "_uv_publish_dists", _uv_pub)
    monkeypatch.setattr(
        "livery.workshop._registries.resolve_registries",
        lambda _r, kind: (
            RegistryTarget(
                kind=kind,
                url=f"https://upload.example/{kind}",
                publish_url=f"https://upload.example/{kind}",
                token="tok",
            ),
        ),
    )
    monkeypatch.setattr(
        "livery.workshop._registries.registry_kind_spec", lambda _kind: None
    )
    outcome = isolated_publish_wave(
        root,
        ref=release_sha,
        index_url="https://upload.example/pypi",
        token="tok",
        registry_for=lambda pkg: _Reg(
            served_cargo if pkg.path == "packages/rust/cbor" else served_python
        ),
        probe_poll=0.01,
        probe_timeout=1.0,
    )
    assert validated_manifests == [{"acme-cbor": "0.3.1"}]
    assert sorted(uploaded) == [
        ("packages/python/cbor", "0.1.0"),
        ("packages/rust/cbor", "0.3.1"),
    ]
    assert sorted(r.tag for r in outcome.receipts) == [
        "packages/python/cbor/v0.1.0",
        "packages/rust/cbor/v0.3.1",
    ]
