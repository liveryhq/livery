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
from livery.workshop._govern_entry import run_govern
from livery.workshop._isolated import isolated_command
from livery.workshop._publish import (
    DIST_MANIFEST,
    MANIFEST,
    isolated_publish_release,
    verify_release_dists,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[owners]\nusers = ["alice"]\napprovals = 1\n'
    )
    _git(root, "add", "workshop.toml")
    _git(root, "commit", "-m", "chore: init")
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
    assert cmd[:4] == ["uv", "run", "--isolated", "--no-project"]
    assert "--extra-index-url" in cmd and "https://forge.example/simple" in cmd
    assert "livery-workshop==0.12.0" in cmd
    assert "./packages/consumer" not in cmd
    assert cmd[-5:] == [
        "--",
        "python3",
        "-I",
        "-m",
        "livery.workshop._govern_entry",
    ] or cmd[-6:] == [
        "--",
        "python3",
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
    (root / "packages" / "evil" / "workshop.toml").write_text(
        'extensions = ["python"]\nname = "evil-pkg"\n'
    )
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
    tmp_path: Path,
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
        'extensions = ["python"]\nname = "livery-core"\n'
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "livery-core"\nversion = "0.1.0"\n'
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "chore: base")
    mined = _git(root, "rev-parse", "HEAD").strip()

    # Release squash commit carrying .release-manifest.json and Mined-At.
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "livery-core"\nversion = "0.2.0"\n'
    )
    (root / MANIFEST).write_text(
        json.dumps(
            {"members": [{"dir": "core", "name": "livery-core", "version": "0.2.0"}]}
        )
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-m", f"release(core): v0.2.0\n\nMined-At: {mined}")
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
