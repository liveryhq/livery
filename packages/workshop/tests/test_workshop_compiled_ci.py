"""Wave 2 compiled CI architecture tests across P3, P4, and P5.

Covers:
- Branded runner zero-``fm`` leak across GitHub Actions, Gitea Actions, GitLab CI,
  and ``setup.sh``.
- Primitive 1: ``fm ci.plan`` (read-only, ephemeral ``plan-meta``, zero
  ``refs/workshop/plan/`` writes, fork-PR narrowing parity, per-leg tool subsets,
  empty ``WORKSHOP_SYNC_TOOLS`` -> ``WORKSHOP_SKIP_TOOLS=1``, frugal 1-job collapse,
  ``main-check = "never"`` enforcement and zero ``push: [main]``).
- ``post_sync_tools`` generating ``typings/`` stubs even under ``WORKSHOP_SYNC_TOOLS``
  or ``WORKSHOP_SKIP_TOOLS=1``.
- GitLab >= 18.2 dynamic ``child.yml`` rendering, parent pipeline ``RunContext``
  propagation, and ``queue.yml`` wakeup on ``livery-queue/*`` branches.
- Read-only PR security-sensitive diff warning annotations via
  ``explain_privileged_diff``.
- Primitive 2: standalone ``pages.yml`` (docs digest + cache overlay fast-path +
  ``PagesDeploySpec``), narrow ``govern.yml`` paths, ``conan`` generic ``[ci.cache]``,
  and direct ``release.yml`` deletion-only guard.
- Primitive 3: ``audit.yml`` zero-checkout ref check + unique matrix legs,
  ``maintenance.yml`` unstarted-release-manifest fallback with no-infinite-retry rule,
  and ergonomic standalone ``[[ci.tasks]]`` workflows.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

import livery.footman as footman
from livery import git
from livery.workshop import (
    _ci_context,
    _ci_generate,
    _ci_tasks,
    _entry,
    _plan,
    _triggers,
)
from workshop_installed import skip_unless_installed


def _doc(text: str) -> dict[Any, Any]:
    docs = [item for item in yaml.safe_load_all(text) if isinstance(item, dict)]
    assert docs, text
    return docs[-1]


def _make_git_ws(
    tmp_path: Path,
    *,
    forge: str = "github",
    extensions: list[str] | None = None,
    ci_extra: str = "",
    extra_toml: str = "",
    packages: dict[str, dict[str, str]] | None = None,
) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    ext_list = ", ".join(f'"{e}"' for e in (extensions or []))
    (root / "workshop.toml").write_text(
        f"[workspace]\nextensions = [{ext_list}]\n\n"
        f'[forge]\nkind = "{forge}"\nowner = "acme"\n\n'
        f"[ci]\n{ci_extra}\n{extra_toml}",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "acme"\nrequires-python = ">=3.11"\n',
        encoding="utf-8",
    )
    for rel, files in (packages or {}).items():
        pdir = root / rel
        pdir.mkdir(parents=True, exist_ok=True)
        for fname, body in files.items():
            target = pdir / fname
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
    return root


def _init_git_repo(root: Path) -> None:
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(root)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.name", "Test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "commit.gpgsign", "false"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "add", "."], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "initial"],
        check=True,
        capture_output=True,
    )


# --- Branded runner zero-"fm" leak --------------------------------------------


def test_branded_runner_has_zero_fm_leaks_across_all_hosts_and_setup_sh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Branded app (prog='acme', env_prefix='ACME') emits zero hardcoded 'fm' calls."""
    skip_unless_installed("docs", "pages")
    branded = footman.App(
        name="acme", prog="acme", env_prefix="ACME", config_name="acme"
    )
    assert branded is not None
    monkeypatch.setattr(footman, "prog", lambda: "acme")
    monkeypatch.setattr(
        footman,
        "directory_variable",
        lambda kind: f"ACME_{kind}",
    )

    for forge in ("github", "gitea", "gitlab"):
        exts = ["docs"] if forge == "gitea" else ["docs", "pages"]
        dest = (
            '\n[[destinations.site]]\nname = "docs"\n'
            'path = "site"\nprovider = "pages"\n'
            if forge != "gitea"
            else ""
        )
        root = _make_git_ws(
            tmp_path / forge,
            forge=forge,
            extensions=exts,
            ci_extra=(
                'runners = ["ubuntu-latest", "macos-latest"]\n'
                'python-versions = ["3.13", "3.14"]\n'
            ),
            extra_toml=dest,
        )
        files = _ci_generate.generate(root)
        assert "setup.sh" in files
        assert "acme sync --locked" in files["setup.sh"]
        assert "ACME_DATA_DIR" in files["setup.sh"]
        for path, body in files.items():
            for lineno, line in enumerate(body.splitlines(), start=1):
                assert not re.search(r"\bfm\b", line), (
                    f"hardcoded 'fm' leaked into {forge}:{path}:{lineno}: {line!r}"
                )


# --- Primitive 1: main-check, frugal collapse, ci.plan, fork parity -----------


def test_main_check_never_refused_without_queue_and_omits_main_push_with_queue(
    tmp_path: Path,
) -> None:
    root_no_q = _make_git_ws(
        tmp_path / "no-queue",
        forge="github",
        extensions=[],
        ci_extra='main-check = "never"\nrunners = ["ubuntu-latest"]\n',
    )
    with pytest.raises(footman.Failed, match=r'main-check = "never" requires.*queue'):
        _triggers.main_check_policy(root_no_q)

    root_q = _make_git_ws(
        tmp_path / "with-queue",
        forge="github",
        extensions=["queue"],
        ci_extra='main-check = "never"\nrunners = ["ubuntu-latest", "macos-latest"]\n',
    )
    assert _triggers.main_check_policy(root_q) == "never"
    ci_doc = _doc(_ci_generate.generate(root_q)[".github/workflows/ci.yml"])
    triggers = ci_doc.get("on", ci_doc.get(True))
    assert isinstance(triggers, dict)
    assert "pull_request" in triggers
    assert "workflow_dispatch" in triggers
    push_cfg = triggers.get("push")
    if push_cfg is not None:
        assert "main" not in push_cfg.get("branches", [])
    for job_name, job in ci_doc["jobs"].items():
        assert "actions" not in str(job.get("permissions", "")), job_name


def test_single_runner_unsharded_workspace_collapses_ci_without_plan_vm(
    tmp_path: Path,
) -> None:
    for forge in ("github", "gitea", "gitlab"):
        root = _make_git_ws(
            tmp_path / forge,
            forge=forge,
            extensions=[],
            ci_extra='runners = ["ubuntu-latest"]\npython-versions = ["3.14"]\n',
        )
        files = _ci_generate.generate(root)
        if forge == "gitlab":
            doc = _doc(files[".gitlab-ci.yml"])
            assert "plan" not in doc
            assert "ci-child" not in doc
            assert "test" in doc
            assert "gate" in doc
        else:
            doc = _doc(files[f".{forge}/workflows/ci.yml"])
            assert list(doc["jobs"]) == ["test", "gate"]
            assert "plan" not in doc["jobs"]
            assert "static" not in doc["jobs"]


def test_ci_plan_writes_ephemeral_plan_meta_with_zero_git_refs_and_fork_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_git_ws(
        tmp_path,
        forge="github",
        extensions=[],
        ci_extra=(
            'runners = ["ubuntu-latest", "macos-latest"]\n'
            'python-versions = ["3.14"]\n'
            "affected-legs = true\n"
        ),
        packages={
            "packages/pure": {
                "workshop.toml": 'name = "pure"\n',
                "pyproject.toml": '[project]\nname = "pure"\nversion = "0.1.0"\n',
                "src/pure.py": "VALUE = 1\n",
                "tests/test_pure.py": "def test_ok(): assert True\n",
            },
        },
    )
    _init_git_repo(root)
    # Create a branch with a pure-Python edit so narrowing sees 1 affected package.
    subprocess.run(
        ["git", "-C", str(root), "checkout", "-q", "-b", "feat"],
        check=True,
        capture_output=True,
    )
    (root / "packages/pure/src/pure.py").write_text("VALUE = 2\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(root), "commit", "-aq", "-m", "edit pure"],
        check=True,
        capture_output=True,
    )
    # Point origin/main at main so git diff base works locally.
    main_sha = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "main"], text=True
    ).strip()
    subprocess.run(
        ["git", "-C", str(root), "update-ref", "refs/remotes/origin/main", main_sha],
        check=True,
        capture_output=True,
    )

    out_same = tmp_path / "same.out"
    out_fork = tmp_path / "fork.out"

    same_ctx = _ci_context.RunContext(
        forge="github",
        run_id="101",
        event="pull_request",
        ref="refs/pull/7/merge",
        base_ref="main",
        is_fork_pr=False,
    )
    fork_ctx = _ci_context.RunContext(
        forge="github",
        run_id="102",
        event="pull_request",
        ref="refs/pull/8/merge",
        base_ref="main",
        is_fork_pr=True,
    )

    monkeypatch.setattr(_plan, "run_context", lambda: same_ctx)
    _plan.plan_ci(root, trigger="pull-request", output=out_same)
    same_plan = json.loads((root / ".workshop/plan-meta/plan.json").read_text("utf-8"))

    monkeypatch.setattr(_plan, "run_context", lambda: fork_ctx)
    _plan.plan_ci(root, trigger="pull-request", output=out_fork)
    fork_plan = json.loads((root / ".workshop/plan-meta/plan.json").read_text("utf-8"))

    # Zero refs/workshop/plan/* git refs written!
    plan_refs = subprocess.check_output(
        ["git", "-C", str(root), "for-each-ref", "refs/workshop/plan/"], text=True
    ).strip()
    assert plan_refs == ""
    # Fork PRs narrow identically to same-repo PRs (zero is_fork_pr override!).
    assert {k: v for k, v in same_plan.items() if k != "run_id"} == {
        k: v for k, v in fork_plan.items() if k != "run_id"
    }
    assert out_same.read_text("utf-8") == out_fork.read_text("utf-8")

    # Outputs file carries matrix JSON, run_static, run_docs, run_test.
    kv = dict(
        line.split("=", 1)
        for line in out_same.read_text("utf-8").splitlines()
        if "=" in line
    )
    assert set(kv) >= {"matrix", "run_static", "run_docs", "run_test"}
    parsed_matrix = json.loads(kv["matrix"])
    entries = parsed_matrix.get("include", [])
    assert isinstance(entries, list) and entries
    # Pure-Python leg has empty sync_tools and skip_native_sync="1".
    for entry in entries:
        assert entry["sync_tools"] == ""
        assert entry["skip_native_sync"] == "1"


def test_unproved_full_leg_keeps_unskipped_sibling_tools_and_native_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unproved full legs keep sibling tools & native sync when affected-legs is off."""
    monkeypatch.setattr(
        _entry,
        "native_member_paths",
        lambda _root: frozenset({"packages/native_ext"}),
    )
    for affected in (False, True):
        root = _make_git_ws(
            tmp_path / f"affected_{affected}",
            forge="github",
            extensions=[],
            ci_extra=(
                'runners = ["ubuntu-latest", "macos-latest"]\n'
                'python-versions = ["3.14"]\n'
                f"affected-legs = {'true' if affected else 'false'}\n"
            ),
            packages={
                "packages/pure": {
                    "workshop.toml": 'name = "pure"\n',
                    "pyproject.toml": '[project]\nname = "pure"\nversion = "0.1.0"\n',
                    "src/pure.py": "VALUE = 1\n",
                    "tests/test_pure.py": "def test_ok(): assert True\n",
                },
                "packages/native_ext": {
                    "workshop.toml": (
                        'name = "native-ext"\n[toolroom]\nrequires = ["cmake"]\n'
                    ),
                    "pyproject.toml": (
                        '[project]\nname = "native-ext"\nversion = "0.1.0"\n'
                    ),
                    "src/native_ext.py": "VALUE = 1\n",
                    "tests/test_native_ext.py": "def test_ok(): assert True\n",
                },
            },
        )
        _init_git_repo(root)
        subprocess.run(
            ["git", "-C", str(root), "checkout", "-q", "-b", "feat"],
            check=True,
            capture_output=True,
        )
        (root / "packages/pure/src/pure.py").write_text("VALUE = 2\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(root), "commit", "-aq", "-m", "edit pure"],
            check=True,
            capture_output=True,
        )
        main_sha = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "main"], text=True
        ).strip()
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "update-ref",
                "refs/remotes/origin/main",
                main_sha,
            ],
            check=True,
            capture_output=True,
        )
        out = root / "plan.out"
        ctx = _ci_context.RunContext(
            forge="github",
            run_id="201",
            event="pull_request",
            ref="refs/pull/1/merge",
            base_ref="main",
            is_fork_pr=False,
        )
        monkeypatch.setattr(_plan, "run_context", lambda c=ctx: c)
        _plan.plan_ci(root, trigger="pull-request", output=out)
        kv = dict(
            line.split("=", 1)
            for line in out.read_text("utf-8").splitlines()
            if "=" in line
        )
        entries = json.loads(kv["matrix"]).get("include", [])
        assert entries
        for entry in entries:
            if affected:
                assert entry["skip_native_sync"] == "1"
                assert "cmake" not in entry["sync_tools"]
            else:
                assert entry["skip_native_sync"] == ""
                assert "cmake" in entry["sync_tools"]


def test_empty_sync_tools_means_skip_tools_and_typings_still_generated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty WORKSHOP_SYNC_TOOLS skips tool binaries while keeping typings/ stubs."""
    monkeypatch.delenv(_entry.SKIP_TOOLS_VAR, raising=False)
    monkeypatch.setenv(_entry.SYNC_TOOLS_VAR, "")
    assert _entry.skip_tools() is True

    monkeypatch.setenv(_entry.SYNC_TOOLS_VAR, "ruff")
    assert _entry.skip_tools() is False
    assert _entry.sync_tools_subset() == ("ruff",)

    # setup.sh explicitly sets WORKSHOP_SKIP_TOOLS=1 when WORKSHOP_SYNC_TOOLS=""
    root = _make_git_ws(tmp_path, forge="github", extensions=[])
    script = _entry.entry_script(root)
    assert 'if [ "${WORKSHOP_SYNC_TOOLS+set}" = set ]; then' in script
    assert "WORKSHOP_SKIP_TOOLS=1" in script

    # _sync_locked_tools still invokes post_sync_tools under WORKSHOP_SKIP_TOOLS=1
    from livery.workshop import _sync, _tools

    (root / "toolroom.lock").write_text("schema = 1\n[tools]\n", encoding="utf-8")
    called: list[Path] = []
    monkeypatch.setenv(_entry.SKIP_TOOLS_VAR, "1")

    def _fake_post_sync(
        r: Path, *, offline: bool = False, strict: bool = True
    ) -> list[str]:
        del offline, strict
        called.append(r)
        return []

    monkeypatch.setattr(_tools, "post_sync_tools", _fake_post_sync)
    _sync._sync_locked_tools(root, frozen=True, offline=True, skip=True)
    assert called == [root]


# --- GitLab >= 18.2 child.yml, RunContext propagation, and queue wakeup -------


def test_gitlab_child_pipeline_rendering_and_parent_run_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_git_ws(
        tmp_path,
        forge="gitlab",
        extensions=[],
        ci_extra=(
            'runners = ["ubuntu-latest", "macos-latest"]\npython-versions = ["3.14"]\n'
        ),
        packages={
            "packages/demo": {
                "workshop.toml": 'name = "demo"\n',
                "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\n',
                "tests/test_demo.py": "def test_ok(): pass\n",
            },
        },
    )
    _init_git_repo(root)
    child_path = tmp_path / "child.yml"
    monkeypatch.setattr(
        _plan,
        "run_context",
        lambda: _ci_context.RunContext(
            forge="gitlab",
            run_id="555",
            event="push",
            ref="refs/heads/main",
        ),
    )
    _plan.plan_ci(root, trigger="pull-request", emit_gitlab_child=child_path)
    assert child_path.is_file()
    doc = _doc(child_path.read_text("utf-8"))
    assert "static" in doc
    assert "gate" in doc
    assert "test (ubuntu-latest, 3.14)" in doc
    assert "test (macos-latest, 3.14)" in doc
    assert any("GITLAB_PUSH_TOKEN" in line for line in doc["gate"].get("script", []))

    # Parent pipeline env vars propagate into child RunContext!
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITEA_ACTIONS", raising=False)
    monkeypatch.setenv("GITLAB_CI", "true")
    monkeypatch.setenv("CI_PIPELINE_ID", "999")
    monkeypatch.setenv("CI_PIPELINE_SOURCE", "parent_pipeline")
    monkeypatch.setenv("WORKSHOP_PARENT_PIPELINE_ID", "555")
    monkeypatch.setenv("WORKSHOP_PARENT_PIPELINE_SOURCE", "merge_request_event")
    monkeypatch.setenv("WORKSHOP_PARENT_MR_IID", "42")
    monkeypatch.setenv("WORKSHOP_PARENT_MR_TARGET_BRANCH", "main")
    monkeypatch.setenv("WORKSHOP_PARENT_MR_SOURCE_BRANCH", "feat")
    monkeypatch.setenv("WORKSHOP_PARENT_IS_FORK_MR", "1")
    ctx = _ci_context.run_context()
    assert ctx is not None
    assert ctx.run_id == "555"
    assert ctx.event == "pull_request"
    assert ctx.pull_request == 42
    assert ctx.base_ref == "main"
    assert ctx.head_ref == "feat"
    assert ctx.is_fork_pr is True


def test_gitlab_gate_wakes_queue_workflow_on_queue_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_git_ws(
        tmp_path,
        forge="gitlab",
        extensions=["queue"],
        ci_extra='main-check = "never"\nrunners = ["ubuntu-latest"]\n',
    )
    dispatched: list[tuple[str, str, dict[str, str]]] = []

    class FakeChecks:
        def dispatch(
            self, workflow: str, *, ref: str = "", inputs: dict[str, str] | None = None
        ) -> None:
            dispatched.append((workflow, ref, dict(inputs or {})))

    class FakeRepo:
        checks = FakeChecks()

    ctx = _ci_context.RunContext(
        forge="gitlab",
        run_id="777",
        event="push",
        ref="refs/heads/livery-queue/batch-1",
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda: ctx)
    _ci_tasks._wake_gitlab_queue(FakeRepo(), root)  # type: ignore[arg-type]
    assert dispatched == [("queue.yml", "main", {"workflow": "queue.yml"})]


# --- Security-sensitive PR read-only warning annotation -----------------------


def test_pr_security_warning_emits_github_annotation_and_text_on_other_forges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.workshop import _governance

    monkeypatch.setattr(
        _governance,
        "explain_privileged_diff",
        lambda root, base_ref: (
            "packages/demo/workshop.toml: modifies release credentials",
        ),
    )
    gh_ctx = _ci_context.RunContext(
        forge="github",
        run_id="1",
        event="pull_request",
        ref="refs/pull/5/merge",
        base_ref="main",
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda: gh_ctx)
    _ci_tasks._emit_security_pr_warning(tmp_path)
    out = capsys.readouterr().out
    assert "::warning title=Security-sensitive PR::" in out
    assert "modifies release credentials" in out

    gl_ctx = _ci_context.RunContext(
        forge="gitlab",
        run_id="2",
        event="pull_request",
        ref="refs/merge-requests/5/head",
        base_ref="main",
    )
    monkeypatch.setattr(_ci_context, "run_context", lambda: gl_ctx)
    _ci_tasks._emit_security_pr_warning(tmp_path)
    out = capsys.readouterr().out
    assert "::warning" not in out
    assert "Security-sensitive PR:" in out
    assert "modifies release credentials" in out


# --- Primitive 2: docs pages fast-path, govern paths, conan cache -------------


def test_pages_workflow_compiles_docs_digest_cache_overlay_and_host_native_pages(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs", "pages")
    root = _make_git_ws(
        tmp_path,
        forge="github",
        extensions=["docs", "pages"],
        ci_extra='runners = ["ubuntu-latest"]\n',
        extra_toml=(
            '\n[[destinations.site]]\nname = "docs"\n'
            'path = "site"\nprovider = "pages"\n'
        ),
    )
    files = _ci_generate.generate(root)
    pages_text = files[".github/workflows/pages.yml"]
    assert "docs.input-digest" in pages_text
    assert "docs.prepare-site" in pages_text
    assert "site-${{ runner.os }}-${{ runner.arch }}-" in pages_text
    assert "docs-${{ runner.os }}-${{ runner.arch }}-" in pages_text

    # govern.yml never watches benign packages/**/workshop.toml
    govern_doc = _doc(files[".github/workflows/govern.yml"])
    govern_on = govern_doc.get("on", govern_doc.get(True))
    assert isinstance(govern_on, dict)
    paths = govern_on["push"]["paths"]
    assert "workshop.toml" in paths
    assert ".workshop-governance.toml" in paths
    assert ".github/CODEOWNERS" in paths
    assert not any(p.startswith("packages/") for p in paths)


def test_extension_ci_cache_compiles_generically_for_conan(tmp_path: Path) -> None:
    skip_unless_installed("conan")
    root = _make_git_ws(
        tmp_path,
        forge="github",
        extensions=["conan"],
        ci_extra='runners = ["ubuntu-latest", "macos-latest"]\n',
    )
    ci_text = _ci_generate.generate(root)[".github/workflows/ci.yml"]
    assert "Cache conan" in ci_text
    assert "conanfile.py" in ci_text


# --- Primitive 3: standalone [[ci.tasks]], audit unique legs, release fallback


def test_standalone_ci_tasks_compile_with_environment_secrets_vars_and_grouping(
    tmp_path: Path,
) -> None:
    root = _make_git_ws(
        tmp_path,
        forge="github",
        extensions=[],
        ci_extra='runners = ["ubuntu-latest"]\n',
        extra_toml=(
            "\n[[ci.tasks]]\n"
            'name = "tool-refresh"\n'
            'task = "toolroom.refresh"\n'
            'every = "1w"\n'
            'access = "write"\n'
            'environment = "automation"\n'
            'secrets = ["CUSTOM_SECRET"]\n'
            'vars = ["CUSTOM_VAR"]\n'
            "\n[[ci.tasks]]\n"
            'name = "tool-refresh"\n'
            'job = "verify"\n'
            'task = "status"\n'
            'every = "1w"\n'
            'access = "minimal"\n'
            "\n[[ci.tasks]]\n"
            'task = "ci.balance"\n'
            'cron = "15 3 * * 1"\n'
            'paths = ["workshop.toml"]\n'
        ),
    )
    files = _ci_generate.generate(root)
    assert ".github/workflows/tool-refresh.yml" in files
    assert ".github/workflows/ci-balance.yml" in files
    assert ".github/workflows/scheduled.yml" not in files

    tr_doc = _doc(files[".github/workflows/tool-refresh.yml"])
    assert list(tr_doc["jobs"]) == ["tool-refresh", "verify"]
    main_job = tr_doc["jobs"]["tool-refresh"]
    assert main_job["environment"] == "automation"
    assert "secrets.CUSTOM_SECRET" in yaml.safe_dump(main_job)
    assert "vars.CUSTOM_VAR" in yaml.safe_dump(main_job)

    bal_doc = _doc(files[".github/workflows/ci-balance.yml"])
    bal_on = bal_doc.get("on", bal_doc.get(True))
    assert isinstance(bal_on, dict)
    assert bal_on["schedule"] == [{"cron": "15 3 * * 1"}]
    assert bal_on["push"] == {
        "branches": ["main"],
        "paths": ["workshop.toml", ".github/workflows/ci-balance.yml"],
    }


def test_audit_unique_matrix_never_duplicates_primary_runner_gate_python(
    tmp_path: Path,
) -> None:
    root = _make_git_ws(
        tmp_path,
        forge="github",
        extensions=[],
        ci_extra='runners = ["ubuntu-latest", "macos-latest"]\n',
    )
    audit_doc = _doc(_ci_generate.generate(root)[".github/workflows/audit.yml"])
    include = audit_doc["jobs"]["suite"]["strategy"]["matrix"]["include"]
    pairs = [(row["os"], str(row["python"])) for row in include]
    assert len(pairs) == len(set(pairs)), f"duplicate audit legs: {pairs}"
    assert ("ubuntu-latest", "3.14") in pairs
    assert ("macos-latest", "3.14") in pairs
    assert ("ubuntu-latest", "3.11") in pairs
    assert ("macos-latest", "3.11") not in pairs


def test_reconcile_unstarted_release_manifest_respects_no_infinite_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release fallback dispatches once with zero runs; skips on a failed run."""
    from dataclasses import dataclass

    @dataclass
    class FakeRun:
        id: str
        workflow: str
        status: str
        conclusion: str | None
        head_sha: str
        event: str = "push"

    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "--initial-branch=main", str(origin)],
        check=True,
        capture_output=True,
    )
    root = tmp_path / "work"
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(root)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.name", "Test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "commit.gpgsign", "false"],
        check=True,
        capture_output=True,
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "github"\nowner = "acme"\n'
        '[ci]\nrunners = ["ubuntu-latest"]\n',
        encoding="utf-8",
    )
    manifest_dir = root / ".release-manifests"
    manifest_dir.mkdir(exist_ok=True)
    (manifest_dir / "2026-01-01.json").write_text(
        json.dumps({"members": [{"dir": "acme-pkg", "version": "1.0.0"}]}),
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "-C", str(root), "add", "workshop.toml", ".release-manifests"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "release manifest"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "push", "-q", "-u", "origin", "main"],
        check=True,
        capture_output=True,
    )
    head_sha = git.head_sha(root)

    dispatched: list[tuple[str, str, dict[str, str]]] = []
    runs_by_wf: dict[str, list[FakeRun]] = {}

    class FakeChecks:
        def runs(self, workflow: str, **kwargs: Any) -> list[FakeRun]:
            return list(runs_by_wf.get(workflow, ()))

        def dispatch(
            self, workflow: str, *, ref: str = "", inputs: dict[str, str] | None = None
        ) -> None:
            dispatched.append((workflow, ref, dict(inputs or {})))

    class FakeRepo:
        checks = FakeChecks()

    monkeypatch.setattr(_ci_generate, "compiled_watch_paths", lambda r: {})

    # 1. Zero prior release.yml runs for this manifest commit -> dispatches once!
    runs_by_wf["release.yml"] = []
    _ci_tasks.reconcile_ci(FakeRepo(), root)  # type: ignore[arg-type]
    assert any(wf == "release.yml" for wf, _, _ in dispatched)

    # 2. Failed run already exists for this manifest commit -> NO infinite retry!
    dispatched.clear()
    runs_by_wf["release.yml"] = [
        FakeRun(
            id="99",
            workflow="release.yml",
            status="completed",
            conclusion="failure",
            head_sha=head_sha,
        )
    ]
    _ci_tasks.reconcile_ci(FakeRepo(), root)  # type: ignore[arg-type]
    assert not any(wf == "release.yml" for wf, _, _ in dispatched)
