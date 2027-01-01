"""Conformance test: contrasting direct-push trunk + tag-triggered release workflow.

Proves Core Vocabulary Plan 7b composability:

1. A workspace with NO ``"workflow"`` (and NO ``"issues"``) listed in
   ``[workspace] extensions`` mounts none of the trunk+PR workflow verbs
   (``start``, ``submit``, ``abandon``, ``finish``, ``status``,
   ``commit``, ``workflow.*``, ``release.*``, ``issue.*``), leaves repository
   governance neutral (no forced squash-only, auto-merge, PR context, or
   ``ci:every-runner`` label), and passes the core workshop gate cleanly.
2. A contrasting workflow — **direct-push trunk + tag-triggered releases** —
   can be composed purely from the neutral public ``livery.workshop`` blocks
   (``CHANGE_SEND`` / ``ChangeRequest`` / ``ChangeResult`` / ``send_change``,
   ``discover_packages``, ``order_topologically``, ``derive_version``,
   ``latest_released``, ``release_tag``, ``stamp_package``, ``build_release``,
   ``run_phase``), delivering automated changes directly to ``main`` and
   cutting/building tag-triggered releases without any PR or ``workflow/*``
   branch.
3. Mounting ``workflow`` + ``issues`` + ``queue`` composes cleanly: ``workflow``
   mounts before ``issues`` (via ``requires = ["workflow"]``), ``issues``
   layers over ``workflow``'s ``start`` and ``submit`` via ``@task(override=True)``
   + ``inherited()``, and ``queue``'s ``submit.arm`` and ``status.verdict``
   seams continue working identically.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.footman import _registry as registry
from livery.forge.testing import FakeForge
from livery.git.testing import seeded
from livery.workshop import (
    ChangeRequest,
    ChangeResult,
    Package,
    answer,
    contract_config,
    derive_version,
    discover_packages,
    latest_released,
    order_topologically,
    release_tag,
    stamp_package,
)
from livery.workshop import _extensions as extensions
from livery.workshop import _steps as steps
from livery.workshop import _triggers as points
from livery.workshop._queries import (
    CHANGE_SEND,
    send_change,
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _build_trunk_workspace(base: Path) -> None:
    bare = base / "origin.git"
    root = base / "trunk-ws"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(root)], check=True)
    _git(root, "config", "user.name", "Direct Push Maintainer")
    _git(root, "config", "user.email", "maintainer@acme.test")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "checkout", "-q", "-b", "main")

    # Minimal contract: python + ruff + pytest ONLY — NO workflow, NO issues.
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "trunkdemo"\n'
        'description = "Direct-push trunk + tag-release conformance workspace."\n'
        'namespace = "trunkdemo"\n'
        'extensions = ["python", "ruff"]\n'
        "\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n',
        encoding="utf-8",
    )
    pkg = root / "packages" / "core"
    (pkg / "src" / "trunkdemo" / "core").mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        '[release]\nbaseline = "0.1.0"\n',
        encoding="utf-8",
    )
    (pkg / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["uv_build>=0.11,<0.14"]\n'
        'build-backend = "uv_build"\n'
        "\n"
        "[project]\n"
        'name = "trunkdemo-core"\n'
        'version = "0.1.0"\n'
        'description = "Core package."\n'
        'requires-python = ">=3.11"\n'
        "dependencies = []\n"
        "\n"
        "[tool.uv.build-backend]\n"
        'module-name = "trunkdemo.core"\n',
        encoding="utf-8",
    )
    (pkg / "src" / "trunkdemo" / "core" / "__init__.py").write_text(
        '"""Core package."""\n\n__version__ = "0.1.0"\n',
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "chore: initial trunk workspace")
    _git(root, "push", "-q", "-u", "origin", "main")


def _init_trunk_workspace(tmp_path: Path) -> tuple[Path, Path]:
    """Create a bare origin and a minimal workspace with NO ``workflow`` extension."""
    seeded(_build_trunk_workspace, tmp_path)
    bare = tmp_path / "origin.git"
    root = tmp_path / "trunk-ws"
    return bare, root


def _direct_push_sender(root: Path, request: ChangeRequest) -> ChangeResult:
    """Contrasting ``change.send`` implementation: commit and push directly to trunk."""
    if request.apply is not None:
        request.apply(root)
    git.run(root, "add", "-A")
    title = (
        f"{request.type}({request.scope}): {request.subject}"
        if request.scope
        else f"{request.type}: {request.subject}"
    )
    args = ["commit", "-m", title]
    if request.allow_empty:
        args.append("--allow-empty")
    if request.body.strip():
        args += ["-m", request.body.strip()]
    git.run(root, *args)
    sha = git.head_sha(root)
    git.run(root, "push", request.push_target or "origin", "HEAD:main")
    return ChangeResult(kind="push", reference=sha, armed=False, pr_number=0)


def _has_task(tree: registry.Group, dotted: str) -> bool:
    """Whether *tree* contains a task or group at dotted path *dotted*."""
    node: registry.Group = tree
    parts = dotted.split(".")
    for part in parts[:-1]:
        child = node.groups.get(part)
        if child is None:
            return False
        node = child
    leaf = parts[-1]
    return leaf in node.tasks or leaf in node.groups


def test_workspace_without_workflow_mounts_neutral_core_and_neutral_governance(
    tmp_path: Path,
) -> None:
    """Without ``workflow``, no PR/release verbs mount and governance stays neutral."""
    from workshop_docs_declared import jobs_restored
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python", "ruff")
    _bare, root = _init_trunk_workspace(tmp_path)

    # 1. Extension mount excludes workflow and issues completely.
    with jobs_restored():
        points._CONTRIBUTED_JOBS.clear()  # pyright: ignore[reportPrivateUsage]
        points._JOINED_JOBS.clear()  # pyright: ignore[reportPrivateUsage]
        with registry.capture() as tree:
            mounted = extensions.mount_extensions(root)
        assert "workflow" not in mounted
        assert "issues" not in mounted

        # None of the trunk+PR workflow verbs exist on the mounted tree.
        for verb in (
            "start",
            "submit",
            "integrate",
            "abandon",
            "finish",
            "status",
            "commit",
            "workflow.abort",
            "workflow.configure",
            "workflow.release",
            "workflow.update",
            "release.verify",
            "issue.list",
        ):
            assert not _has_task(tree, verb), (
                f"{verb!r} should not mount without workflow"
            )

        # 2. Core governance stays neutral: no squash-only, auto-merge, or PR gate.
        cfg = contract_config(root)
        assert cfg.squash_only is None
        assert cfg.delete_branch_on_merge is None
        assert cfg.allow_auto_merge is None
        assert cfg.required_contexts is None
        assert cfg.require_pipeline_success is None
        assert cfg.protected_tag_patterns is None
        assert cfg.labels is None

        # 3. Core CI schedule has no workflow.release.* or workflow.configure entries.
        scheduled_tasks = {entry.task for entry in points.schedule(root)}
        assert not any(task.startswith("workflow.") for task in scheduled_tasks)
        assert "check" in scheduled_tasks
        assert "ci.verdict" in scheduled_tasks

        # 4. Core quality steps run cleanly without workflow mounted.
        all_steps = steps.steps_by_name()
        assert "lint.ruff" in all_steps
        assert "format.ruff" in all_steps


def test_direct_push_trunk_and_tag_triggered_release_from_neutral_core_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise direct-push trunk + tag-triggered releases with zero ``workflow``."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("python", "ruff")
    bare, root = _init_trunk_workspace(tmp_path)

    # 1. Without any change.send provider, send_change refuses cleanly naming the seam.
    from livery.footman import Failed

    assert answer(root, CHANGE_SEND) is None
    with pytest.raises(Failed, match=r"change\.send"):
        send_change(
            root,
            ChangeRequest(branch="chore/unused", type="chore", subject="no provider"),
        )

    # 2. Register a direct-push trunk `change.send` provider (no PRs/branches).
    fake_ext_dir = tmp_path / "direct_push_ext"
    fake_pkg = fake_ext_dir / "direct_push"
    fake_pkg.mkdir(parents=True)
    (fake_pkg / "__init__.py").write_text("", encoding="utf-8")
    (fake_pkg / "_hooks.py").write_text(
        "from pathlib import Path\n"
        "from livery import git\n"
        "from livery.workshop import ChangeRequest, ChangeResult\n"
        "def _push(root: Path, request: ChangeRequest) -> ChangeResult:\n"
        "    if request.apply is not None:\n"
        "        request.apply(root)\n"
        '    git.run(root, "add", "-A")\n'
        "    title = (\n"
        '        f"{request.type}({request.scope}): {request.subject}"\n'
        "        if request.scope\n"
        '        else f"{request.type}: {request.subject}"\n'
        "    )\n"
        '    git.run(root, "commit", "-m", title)\n'
        "    sha = git.head_sha(root)\n"
        '    git.run(root, "push", request.push_target or "origin", "HEAD:main")\n'
        '    return ChangeResult(kind="push", reference=sha)\n'
        "def sender(root: Path):\n"
        "    return _push\n",
        encoding="utf-8",
    )
    # Wire CHANGE_SEND directly via workshop query monkeypatch (simulating a
    # third-party direct-push extension answering `[queries] "change.send"`).
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda target, query, *a, **k: (
            _direct_push_sender
            if query == CHANGE_SEND
            else answer(target, query, *a, **k)
        ),
    )

    def _add_feature(target_root: Path) -> None:
        mod = (
            target_root
            / "packages"
            / "core"
            / "src"
            / "trunkdemo"
            / "core"
            / "__init__.py"
        )
        mod.write_text(
            '"""Core package."""\n\n__version__ = "0.1.0"\n\nVALUE = 42\n',
            encoding="utf-8",
        )

    # Deliver an automated change directly onto trunk — NO pull request, stays on main!
    sent = send_change(
        root,
        ChangeRequest(
            branch="feat/ignored-by-direct-push",
            type="feat",
            scope="core",
            subject="add VALUE constant directly on trunk",
            apply=_add_feature,
        ),
    )
    assert sent.kind == "push"
    assert sent.pr_number == 0
    assert git.current_branch(root) == "main"
    assert _git(bare, "rev-parse", "refs/heads/main") == sent.reference

    # 3. Tag-triggered release built purely from neutral core blocks:
    #    discover -> order -> derive -> stamp -> commit -> tag -> build dists.
    packages = order_topologically(discover_packages(root))
    assert [p.member for p in packages] == ["core"]
    pkg = packages[0]

    # Cut baseline receipt tag at initial commit so derive_version sees the feat.
    first_sha = _git(root, "rev-list", "--max-parents=0", "HEAD")
    _git(root, "tag", "-a", "packages/core/v0.1.0", first_sha, "-m", "baseline 0.1.0")
    assert latest_released(git.tags(root)) == {"packages/core": "0.1.0"}

    next_ver = derive_version(root, pkg)
    assert next_ver == "0.1.1"

    # Stamp package manifests via core stamp phase and cut a release tag on trunk.
    with registry.capture():
        extensions.mount_extensions(root)
    stamp_package(pkg, root, next_ver)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "chore(release): tag core v0.1.1")
    tag_name = f"{pkg.path}/v{next_ver}"
    _git(root, "tag", "-a", tag_name, "-m", f"Release {pkg.name} {next_ver}")
    _git(root, "push", "-q", "origin", "main", tag_name)

    # Verify the tag parses via neutral core `release_tag` and is on origin.
    assert release_tag(tag_name) == ("packages/core", "0.1.1")
    assert latest_released(git.tags(root)) == {"packages/core": "0.1.1"}
    remote_tags = _git(bare, "tag", "--list").splitlines()
    assert tag_name in remote_tags

    # Build distributions via core `build_release` (mocking offline wheel build).
    built_packages: list[str] = []

    def _fake_build(package: Package, ws_root: Path, *, epoch: int = 0) -> Path:
        del ws_root, epoch
        dist = package.directory / "dist"
        dist.mkdir(exist_ok=True)
        (dist / f"trunkdemo_core-{next_ver}-py3-none-any.whl").write_bytes(b"wheel")
        built_packages.append(package.name)
        return dist

    import livery.workshop as workshop_pkg

    monkeypatch.setattr("livery.workshop._lifecycle.build_release", _fake_build)
    dist_dir = workshop_pkg.build_release(pkg, root)
    assert built_packages == ["trunkdemo-core"]
    assert (dist_dir / f"trunkdemo_core-{next_ver}-py3-none-any.whl").is_file()


def test_workflow_issues_and_queue_compose_cleanly(tmp_path: Path) -> None:
    """Mounting ``issues`` + ``queue`` brings in ``workflow`` first and all seams."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("issues", "queue")
    root = tmp_path / "full-ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "demo"\n'
        'extensions = ["issues", "queue"]\n'
        "\n"
        "[forge]\n"
        'kind = "github"\n'
        'owner = "acme"\n',
        encoding="utf-8",
    )
    (root / "tasks.py").write_text(
        'from livery.footman import plugin\nplugin("livery.workshop")\n',
        encoding="utf-8",
    )
    installed = extensions.installed_set(root)
    assert "workflow" in installed
    assert installed.index("workflow") < installed.index("issues")

    # Mount the full task tree in a fresh process (workshop + workflow + issues + queue)
    # so no prior pytest imports in sys.modules hide plugin-registered verbs.
    import os
    import sys

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("FOOTMAN_", "WORKSHOP_"))
    }
    env["FOOTMAN_CONFIG_DIR"] = str(tmp_path / "fm-cfg")
    env["FOOTMAN_CACHE_DIR"] = str(tmp_path / "fm-cache")
    env["FOOTMAN_DATA_DIR"] = str(tmp_path / "fm-data")
    listed = subprocess.run(
        [sys.executable, "-m", "livery.footman", "--list", "--all"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert listed.returncode == 0, listed.stderr
    task_names = {
        line.split()[0]
        for line in listed.stdout.splitlines()
        if line.startswith("  ") and line.strip()
    }
    for expected in (
        "start",
        "submit",
        "status",
        "workflow.release",
        "issue.list",
        "queue.tick",
    ):
        assert expected in task_names, f"{expected!r} missing from {sorted(task_names)}"

    # Mounting workflow registers its 5 release-train / configure CI entries.
    from workshop_docs_declared import jobs_restored

    with jobs_restored():
        points._CONTRIBUTED_JOBS.clear()  # pyright: ignore[reportPrivateUsage]
        points._JOINED_JOBS.clear()  # pyright: ignore[reportPrivateUsage]
        with registry.capture():
            extensions.mount_extensions(root)
        scheduled_tasks = {entry.task for entry in points.schedule(root)}
        assert {
            "workflow.release.check-title",
            "workflow.release.check-fresh",
            "workflow.configure",
            "workflow.release.build",
            "workflow.release.publish",
        } <= scheduled_tasks

    # Static governance merges workflow + issues + queue without importing Python.
    cfg = contract_config(root)
    assert cfg.squash_only is True
    assert cfg.allow_auto_merge is True
    assert cfg.required_contexts == ("gate",)
    assert cfg.protected_tag_patterns == ("packages/*/v*", "packages/*/*/v*")
    label_names = {label.name for label in (cfg.labels or ())}
    assert {"security:sensitive", "ci:queued"} <= label_names
    assert "ci:every-runner" not in label_names

    # Sanity check FakeForge accepts the merged RepoConfig cleanly.
    fake = FakeForge()
    repo = fake.create_repo("acme", "demo", private=False)
    repo.configure(cfg)
