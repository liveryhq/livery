"""Real Tier-1 ``uv run --isolated`` smoke test against zero extensions.

Exercises the exact isolated closure emitted for Tier-1 jobs
(``livery-workshop`` and its transitive editable dependencies alone,
with zero ``workshop.extensions`` entry points installed) in a single
``uv run --isolated --no-project`` subprocess covering:

1. ``_govern_entry.run_govern`` against this repository's real
   ``workshop.toml`` (with ``[[destinations.site]]`` and
   ``.workshop-governance.toml``), backed by ``FakeForge``.
2. ``isolated_publish_release`` against a synthetic git workspace with
   ``[[destinations.site]]``, an uninstalled extension table (``[ruff]``),
   prebuilt wheel + ``packages/.release-dists.json``, and zero git user
   identity configuration.
3. ``_ci_tasks.ci_metrics_record``, ``ci_metrics_collect``, and
   ``ci_metrics_drop`` with all forge credentials stripped, proving
   tokenless jobs exit 0 loudly.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from livery.workshop._isolated import DRIVER_DIST, isolated_editable_paths

ROOT = Path(__file__).resolve().parents[1]

_SMOKE_SCRIPT = """\
import importlib.metadata
import os
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
synth_root = Path(sys.argv[2])
release_sha = sys.argv[3]
empty_gitconfig = Path(sys.argv[4])
empty_gh_dir = Path(sys.argv[5])

# Confirm genuine Tier-1 isolation: zero workshop.extensions entry points installed.
ext_eps = list(importlib.metadata.entry_points(group="workshop.extensions"))
assert ext_eps == [], f"expected zero workshop.extensions, got {ext_eps!r}"

# 1. Isolated govern against this repository's real workshop.toml.
from livery.forge.testing import FakeForge
from livery.workshop import _forge_lane, _governance
from livery.workshop._govern_entry import run_govern

fake = FakeForge()
fake.create_repo("liveryhq", "livery", private=False, description="livery")
fake.set_members("liveryhq", ("willemkokke",))
repo = fake.repository("liveryhq", "livery")
os.environ["FORGE_ADMIN_TOKEN"] = "tier1-smoke-admin-token"
_forge_lane.admin_repository = lambda _r: (repo, "FORGE_ADMIN_TOKEN")
_forge_lane.admin_forge = lambda _r: (fake, "FORGE_ADMIN_TOKEN")
_governance.unknown_owners = lambda *_a, **_kw: ()

run_govern(repo_root, if_changed=False, in_ci=True)
assert "ci:queued" in fake._repos[("liveryhq", "livery")].labels

# 2. Isolated publish with uninstalled extension tables, store="releases",
# and zero git identity (exercises ReleaseRegistry + upload_release_assets
# inside worker threads with zero workshop.extensions installed).
for var in (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
):
    os.environ.pop(var, None)
os.environ["GIT_CONFIG_GLOBAL"] = str(empty_gitconfig)
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"

from livery.workshop import _publish
from livery.workshop._publish import isolated_publish_release

fake_rel = FakeForge()
fake_rel.create_repo("acme", "smoke", private=True, description="smoke")
rel_repo = fake_rel.repository("acme", "smoke")
os.environ["FORGE_TOKEN"] = "tier1-smoke-forge-token"
_orig_this_repo = _forge_lane.this_repository
_orig_this_forge = _forge_lane.this_forge
_forge_lane.this_repository = lambda _r: rel_repo
_forge_lane.this_forge = lambda _r: fake_rel
_real_cut_tag = _publish.cut_tag


def _mirror_cut_tag(root, tag, commit):
    _real_cut_tag(root, tag, commit)
    fake_rel.create_tag("acme", "smoke", tag)


_publish.cut_tag = _mirror_cut_tag

receipts = isolated_publish_release(
    synth_root,
    ref=release_sha,
    probe_poll=0.01,
    probe_timeout=1.0,
)
_forge_lane.this_repository = _orig_this_repo
_forge_lane.this_forge = _orig_this_forge
_publish.cut_tag = _real_cut_tag
assert len(receipts) == 2
by_tag = {r.tag: r for r in receipts}
assert by_tag["packages/demo/v0.2.0"].published is True
assert by_tag["packages/native-lib/v0.2.0"].published is True
asset_names = {a.name for a in rel_repo.release.assets("packages/demo/v0.2.0")}
assert "smoke_demo-0.2.0-py3-none-any.whl" in asset_names
assert "livery-release-manifest.json" in asset_names
assert ".gitignore" not in asset_names
native_assets = {a.name for a in rel_repo.release.assets("packages/native-lib/v0.2.0")}
assert "smoke_native_lib-0.2.0.tgz" in native_assets

# 3. Tokenless metrics record/collect/drop fail open loudly and exit 0.
for key in list(os.environ):
    if (
        key in ("GITHUB_TOKEN", "GH_TOKEN", "GITLAB_TOKEN", "GITEA_TOKEN")
        or key.startswith("FORGE_TOKEN")
        or key.startswith("FORGE_ADMIN_TOKEN")
    ):
        os.environ.pop(key, None)
os.environ["GH_CONFIG_DIR"] = str(empty_gh_dir)
os.chdir(repo_root)

from livery.workshop._ci_tasks import (
    ci_metrics_collect,
    ci_metrics_drop,
    ci_metrics_record,
)

ci_metrics_record(trigger="release", job="build")
ci_metrics_collect(trigger="release")
ci_metrics_drop(trigger="release", job="build")
print("TIER1_SMOKE_OK")
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _build_synthetic_publish_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    """Create a bare origin + workspace with uninstalled extensions and no git user."""
    bare = tmp_path / "origin.git"
    ws = tmp_path / "ws"
    subprocess.run(
        ["git", "init", "--bare", str(bare)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "clone", str(bare), str(ws)], check=True, capture_output=True
    )
    _git(ws, "config", "user.name", "Smoke")
    _git(ws, "config", "user.email", "smoke@example.invalid")
    _git(ws, "checkout", "-b", "main")
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "smoke"\n'
        'extensions = ["pages", "ruff", "scikit-build-core", "unmounted-native"]\n\n'
        '[forge]\nkind = "github"\nowner = "acme"\n\n'
        '[[destinations.site]]\nname = "docs"\npath = "site"\nprovider = "pages"\n\n'
        '[[registries.python]]\nstore = "releases"\n\n'
        "[ruff]\nline-length = 88\n",
        encoding="utf-8",
    )
    core = ws / "packages" / "core"
    (core / "src" / "smoke_core").mkdir(parents=True)
    (core / "pyproject.toml").write_text(
        '[project]\nname = "smoke-core"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (core / "src" / "smoke_core" / "__init__.py").write_text(
        '__version__ = "0.1.0"\n',
        encoding="utf-8",
    )
    pkg = ws / "packages" / "demo"
    (pkg / "src" / "smoke_demo").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        '[scikit-build-core]\nwheel-platforms = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "smoke-demo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (pkg / "src" / "smoke_demo" / "__init__.py").write_text(
        '__version__ = "0.1.0"\n',
        encoding="utf-8",
    )
    native = ws / "packages" / "native-lib"
    native.mkdir(parents=True)
    (native / "recipe.txt").write_text("name = smoke-native-lib\n", encoding="utf-8")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-m", "chore: base")
    base_sha = _git(ws, "rev-parse", "HEAD").strip()

    (pkg / "pyproject.toml").write_text(
        '[project]\nname = "smoke-demo"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    (pkg / "src" / "smoke_demo" / "__init__.py").write_text(
        '__version__ = "0.2.0"\n',
        encoding="utf-8",
    )
    manifest_path = ws / ".release-manifests" / "demo.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(
            {
                "members": [
                    {"dir": "demo", "name": "smoke-demo", "version": "0.2.0"},
                    {
                        "dir": "native-lib",
                        "name": "smoke-native-lib",
                        "version": "0.2.0",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    _git(ws, "add", "-A")
    _git(ws, "commit", "-m", f"release(demo): v0.2.0\n\nChangelog-At: {base_sha}")
    release_sha = _git(ws, "rev-parse", "HEAD").strip()
    _git(ws, "push", "-u", "origin", "main")

    # Strip repo git identity to mirror a clean Tier-1 runner.
    _git(ws, "config", "--unset", "user.name")
    _git(ws, "config", "--unset", "user.email")

    dist_dir = pkg / "dist"
    dist_dir.mkdir()
    (dist_dir / ".gitignore").write_text("*\n", encoding="utf-8")
    whl = dist_dir / "smoke_demo-0.2.0-py3-none-any.whl"
    whl_bytes = b"smoke-wheel-bytes"
    whl.write_bytes(whl_bytes)
    native_dist = native / "dist"
    native_dist.mkdir()
    native_tgz = native_dist / "smoke_native_lib-0.2.0.tgz"
    native_bytes = b"smoke-native-bytes"
    native_tgz.write_bytes(native_bytes)
    (ws / "packages" / ".release-dists.json").write_text(
        json.dumps(
            {
                "ref": release_sha,
                "members": {
                    "packages/demo": {
                        "name": "smoke-demo",
                        "version": "0.2.0",
                        "files": {whl.name: hashlib.sha256(whl_bytes).hexdigest()},
                    },
                    "packages/native-lib": {
                        "name": "smoke-native-lib",
                        "version": "0.2.0",
                        "files": {
                            native_tgz.name: hashlib.sha256(native_bytes).hexdigest()
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return bare, ws, release_sha


def _run_isolated(
    uv: str,
    with_args: list[str],
    script_args: list[str],
    *,
    offline: bool,
) -> subprocess.CompletedProcess[str]:
    command = [uv, "run", "--isolated", "--no-project"]
    if offline:
        command.append("--offline")
    command.extend(
        [
            "--python",
            sys.executable,
            *with_args,
            "--",
            "python",
            "-I",
            "-c",
            _SMOKE_SCRIPT,
            *script_args,
        ]
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_tier1_isolated_govern_publish_and_metrics_smoke(tmp_path: Path) -> None:
    """Real ``uv run --isolated`` passes govern, publish, and tokenless metrics."""
    uv = shutil.which("uv") or "uv"
    closure = isolated_editable_paths(ROOT, DRIVER_DIST)
    assert closure, "expected self-hosting editable closure for livery-workshop"
    with_args = [item for rel in closure for item in ("--with-editable", f"./{rel}")]

    bare, ws, release_sha = _build_synthetic_publish_repo(tmp_path)
    empty_gitconfig = tmp_path / "empty-gitconfig"
    empty_gitconfig.write_text("", encoding="utf-8")
    empty_gh_dir = tmp_path / "empty-gh"
    empty_gh_dir.mkdir()
    script_args = [
        str(ROOT),
        str(ws),
        release_sha,
        str(empty_gitconfig),
        str(empty_gh_dir),
    ]

    proc = _run_isolated(uv, with_args, script_args, offline=True)
    stderr_lower = proc.stderr.lower()
    if proc.returncode != 0 and any(
        phrase in stderr_lower
        for phrase in (
            "offline",
            "no solution found",
            "network connectivity is disabled",
            "wasn't found in the cache",
        )
    ):
        proc = _run_isolated(uv, with_args, script_args, offline=False)

    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "metrics record: skipped" in proc.stdout
    assert "metrics collect: skipped" in proc.stdout
    assert "metrics drop: skipped" in proc.stdout
    assert "TIER1_SMOKE_OK" in proc.stdout

    origin_tags = _git(bare, "tag", "-l").splitlines()
    assert "packages/demo/v0.2.0" in origin_tags
    assert "packages/native-lib/v0.2.0" in origin_tags
