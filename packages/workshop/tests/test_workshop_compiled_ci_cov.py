"""Unit tests for compiled CI generation, tasks, governance, legs, and shell."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from livery import git
from livery.ci import CredentialSpec, OidcAudience
from livery.footman import Failed
from livery.forge import Annotation, Run, Unsupported
from livery.forge import Job as ForgeJob
from livery.workshop import (
    _ci_generate,
    _ci_tasks,
    _credentials,
    _doctor,
    _governance,
    _materialise,
    _packages,
    _plan,
    _publish_entry,
    _shell,
    _sweep,
    _triggers,
)
from livery.workshop._ci_context import RunContext
from livery.workshop._proved import (
    MAIN,
    PROVED_TREE_BATCH_MEMBER,
    PROVED_TREE_DIRECT,
    BatchProvenance,
    ProvedTree,
)
from livery.workshop._triggers import Input, Job, Trigger

if TYPE_CHECKING:
    from pytest import CaptureFixture, MonkeyPatch


def test_shell_windows_and_posix_launch_branches(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Cover Windows/POSIX shell resolution, _git_bash, and launch_shell."""
    monkeypatch.setattr("livery.workshop._shell.sys.platform", "win32")
    assert _shell.default_kind() == "pwsh"

    # _git_bash via CLAUDE_CODE_GIT_BASH_PATH
    vendored = tmp_path / "vendored-bash.exe"
    vendored.write_text("", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CODE_GIT_BASH_PATH", str(vendored))
    assert _shell._git_bash() == str(vendored)

    # _git_bash via git.exe parent/bin/bash.exe
    monkeypatch.delenv("CLAUDE_CODE_GIT_BASH_PATH", raising=False)
    git_root = tmp_path / "Git"
    (git_root / "cmd").mkdir(parents=True)
    (git_root / "bin").mkdir(parents=True)
    git_exe = git_root / "cmd" / "git.exe"
    bash_exe = git_root / "bin" / "bash.exe"
    git_exe.write_text("", encoding="utf-8")
    bash_exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "livery.workshop._shell.shutil.which",
        lambda name: str(git_exe) if name == "git" else None,
    )
    assert _shell._resolve_binary("bash") == str(bash_exe)

    # _git_bash returning None -> SystemExit
    bash_exe.unlink()
    assert _shell._git_bash() is None
    with pytest.raises(SystemExit, match="no bash shell available"):
        _shell._resolve_binary("bash")

    # Windows pwsh fallback to powershell and zsh lookup
    monkeypatch.setattr(
        "livery.workshop._shell.shutil.which",
        lambda name: "C:/Windows/powershell.exe" if name == "powershell" else None,
    )
    assert _shell._resolve_binary("pwsh") == "C:/Windows/powershell.exe"
    monkeypatch.setattr(
        "livery.workshop._shell.shutil.which",
        lambda name: "C:/zsh.exe" if name == "zsh" else "C:/pwsh.exe",
    )
    assert _shell._resolve_binary("zsh") == "C:/zsh.exe"

    # Interactive-terminal guards on launch_shell and coding_agent()
    assert _shell.coding_agent() == ""
    monkeypatch.setenv("ANTIGRAVITY_AGENT", "0")
    assert _shell.coding_agent() == ""
    monkeypatch.setenv("ANTIGRAVITY_AGENT", "1")
    assert _shell.coding_agent() == "antigravity"
    with pytest.raises(SystemExit, match="coding agent 'antigravity'"):
        _shell.launch_shell("zsh", root=tmp_path)
    monkeypatch.delenv("ANTIGRAVITY_AGENT", raising=False)

    monkeypatch.setattr("livery.workshop._shell.sys.platform", "darwin")
    monkeypatch.setenv("TERM", "dumb")
    with pytest.raises(SystemExit, match="TERM=dumb"):
        _shell.launch_shell("zsh", root=tmp_path)

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr("livery.footman.attended", lambda: False)
    with pytest.raises(SystemExit, match="without an interactive terminal"):
        _shell.launch_shell("zsh", root=tmp_path)

    monkeypatch.setattr("livery.footman.attended", lambda: True)
    monkeypatch.setattr("livery.workshop._shell.sys.platform", "win32")

    # _realise and launch_shell on win32
    monkeypatch.setattr("livery.footman.scratch_dir", lambda _name: tmp_path / "scr")
    monkeypatch.setattr(
        "livery.workshop._shell.subprocess.run",
        lambda *_a, **_kw: SimpleNamespace(returncode=7),
    )
    with pytest.raises(SystemExit) as exc:
        _shell.launch_shell("zsh", root=tmp_path)
    assert exc.value.code == 7
    assert (tmp_path / "scr" / "livery-shell-zdot" / ".zshrc").is_file()

    # POSIX launch_shell and shell() task wrapper
    monkeypatch.setattr("livery.workshop._shell.sys.platform", "darwin")
    monkeypatch.setenv("SHELL", "/bin/bash")
    assert _shell.default_kind() == "bash"
    monkeypatch.setattr(
        "livery.workshop._shell.shutil.which", lambda _name: "/bin/bash"
    )
    exec_calls: list[tuple[str, list[str]]] = []

    def _fake_exec(prog: str, argv: list[str], _env: dict[str, str]) -> None:
        exec_calls.append((prog, argv))

    monkeypatch.setattr("livery.workshop._shell.os.execvpe", _fake_exec)
    monkeypatch.setattr("livery.footman.cwd", lambda: tmp_path)
    _shell.shell("bash")
    assert len(exec_calls) == 1
    assert exec_calls[0][0] == "/bin/bash"


def test_triggers_cadences_periods_and_main_check_policies(tmp_path: Path) -> None:
    """Cover cron validation, cadences, period keys, audit/maintenance, main_check."""
    with pytest.raises(Failed, match="not a 5-field UTC cron"):
        _triggers.validate_cron("0 1 *", where="test")
    assert _triggers.validate_cron("  5  2 * * 1 ", where="test") == "5 2 * * 1"

    with pytest.raises(Failed, match="not valid"):
        _triggers.cadence_to_cron("99d")
    for cad in ("1h", "6h", "12h", "1d", "3d", "1w", "2w"):
        expr = _triggers.cadence_to_cron(cad, salt="audit")
        assert len(expr.split(" ")) == 5

    dt_naive = datetime(2026, 5, 11, 14, 30)
    assert _triggers.period_key("1h", dt_naive).endswith("-H14")
    assert _triggers.period_key("6h", dt_naive).endswith("-Q2")
    assert _triggers.period_key("12h", dt_naive).endswith("-H1")
    assert "-D" in _triggers.period_key("3d", dt_naive)
    assert "-W" in _triggers.period_key("1w", dt_naive)
    assert "-2W" in _triggers.period_key("2w", dt_naive)
    assert _triggers.period_key("1d", dt_naive) == "2026-05-11"

    # Missing workshop.toml defaults
    assert _triggers.audit_every(tmp_path) == "1d"
    assert _triggers.maintenance_every(tmp_path) == "1d"
    assert _triggers.main_check_policy(tmp_path) == "if-unproved"

    # Invalid audit-every / maintenance-every / main-check
    wt = tmp_path / "workshop.toml"
    wt.write_text('[ci]\naudit-every = "bad"\n', encoding="utf-8")
    with pytest.raises(Failed, match="audit-every"):
        _triggers.audit_every(tmp_path)

    wt.write_text('[ci]\nmaintenance-every = "bad"\n', encoding="utf-8")
    with pytest.raises(Failed, match="maintenance-every"):
        _triggers.maintenance_every(tmp_path)

    wt.write_text('[ci]\nmain-check = "bogus"\n', encoding="utf-8")
    with pytest.raises(Failed, match="main-check"):
        _triggers.main_check_policy(tmp_path)

    wt.write_text('[ci]\nmain-check = "never"\n', encoding="utf-8")
    with pytest.raises(Failed, match='requires the "queue" extension'):
        _triggers.main_check_policy(tmp_path)


def test_governance_manifest_contract_workflow_and_diff_explanations(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Cover security delta explainers, banner rendering, and privileged diff."""
    # ci_environments custom role + offline_forge error
    envs = _governance.ci_environments(
        {"ci": {"environments": {"govern": "sec-gov", "staging": "stg", "empty": ""}}}
    )
    assert envs["govern"] == "sec-gov"
    assert envs["staging"] == "stg"
    assert "empty" not in envs

    monkeypatch.setattr(
        _governance, "load_contract", lambda _p: {"forge": {"kind": "bogus"}}
    )
    with pytest.raises(Failed, match="unknown forge kind"):
        _governance.offline_forge(tmp_path)
    monkeypatch.undo()

    monkeypatch.setattr(
        _governance, "load_contract", lambda _p: {"forge": {"kind": "github"}}
    )
    offline = _governance.offline_forge(tmp_path)
    with pytest.raises(Failed, match="offline_forge attempted a network call"):
        offline.whoami()
    monkeypatch.undo()

    assert _governance._repo_dir_pattern("https://example.com/x") == ""
    assert _governance._repo_dir_pattern("../outside") == ""
    assert _governance._repo_dir_pattern("tools/records") == "/tools/records/"
    assert not _governance._path_matches_privileged("", "/setup.sh")
    assert _governance._parse_toml_or_empty("") == {}
    assert _governance._parse_toml_or_empty("not = [valid") == {}

    # Governance manifest deltas: lowered vs changed, weakened vs changed, reordered
    before_gov = """
[governance]
squash-only = true
delete-branch-on-merge = false
protected-tag-patterns = ["v1/*", "v2/*"]

[[governance.environments]]
name = "publish"
protected-branches-only = true

[[governance.environments]]
name = "old-env"
protected-branches-only = true

[governance.protection]
min-approvals = 2
require-codeowner-review = true
dismiss-stale-reviews = false
required-contexts = ["gate", "docs"]

[package-ci."packages/alpha"]
platform-neutral = false
runners = ["ubuntu-latest", "macos-latest"]
test-routes = ["a"]

[package-ci."packages/beta"]
platform-neutral = true
runners = ["ubuntu-latest"]
"""
    after_gov = """
[governance]
squash-only = false
delete-branch-on-merge = true
protected-tag-patterns = ["v2/*", "v3/*"]

[[governance.environments]]
name = "publish"
protected-branches-only = false

[[governance.environments]]
name = "new-env"
protected-branches-only = true

[governance.protection]
min-approvals = 1
require-codeowner-review = false
dismiss-stale-reviews = true
required-contexts = ["docs", "static"]

[package-ci."packages/alpha"]
platform-neutral = true
runners = ["ubuntu-latest"]
test-routes = ["b"]

[package-ci."packages/beta"]
platform-neutral = false
runners = ["ubuntu-latest", "windows-latest"]
"""
    reasons = _governance._explain_governance_manifest_delta(before_gov, after_gov)
    joined = "\n".join(reasons)
    assert "required approvals lowered (`2` -> `1`)" in joined
    assert "codeowner review requirement weakened" in joined
    assert "stale review dismissal changed" in joined
    assert "removed gate; added static" in joined
    assert "squash-only merge policy weakened" in joined
    assert "protected tag patterns weakened" in joined
    assert "protected environment `new-env` added" in joined
    assert "protected environment `old-env` removed" in joined
    assert "protected environment `publish` policy modified" in joined
    assert "runner scope narrowed (`platform-neutral: false -> true`)" in joined
    assert "removed runner(s) `[macos-latest]`" in joined
    assert "changed `test-routes`" in joined
    assert "`platform-neutral: true -> false`" in joined

    # Reordered contexts/tags, raised approvals, fallback snapshot modified
    reord_b = (
        '[governance]\nprotected-tag-patterns = ["a", "b"]\n'
        '[governance.protection]\nmin-approvals = 0\nrequired-contexts = ["x", "y"]\n'
    )
    reord_a = (
        '[governance]\nprotected-tag-patterns = ["b", "a"]\n'
        '[governance.protection]\nmin-approvals = 2\nrequired-contexts = ["y", "x"]\n'
    )
    reasons2 = _governance._explain_governance_manifest_delta(reord_b, reord_a)
    assert any("required approvals changed (`0` -> `2`)" in r for r in reasons2)
    assert any("reordered" in r for r in reasons2)
    fallback_gov = _governance._explain_governance_manifest_delta(
        "[other]\nx = 1\n", "[other]\nx = 2\n"
    )
    assert any(
        "static repository governance snapshot modified" in r for r in fallback_gov
    )

    # Root contract deltas
    rc_b = (
        '[owners]\napprovals = 2\n[ci.environments]\ngovern = "a"\n'
        '[ci]\nshards-max = 2\n[forge]\nkind = "github"\n'
    )
    rc_a = (
        '[owners]\napprovals = 1\n[ci.environments]\ngovern = "b"\n'
        '[ci]\nshards-max = 4\n[forge]\nkind = "gitlab"\n'
    )
    rc_lower = _governance._explain_root_contract_delta(rc_b, rc_a)
    assert any("required approvals lowered (`2` -> `1`)" in r for r in rc_lower)
    assert any("`[ci.environments]`" in r for r in rc_lower)
    assert any("`shards-max`" in r for r in rc_lower)
    assert any("`[forge]`" in r for r in rc_lower)

    rc_raise = _governance._explain_root_contract_delta(
        '[owners]\napprovals = 0\nusers = ["a"]\n',
        '[owners]\napprovals = 1\nusers = ["a"]\n',
    )
    assert any("required approvals changed (`0` -> `1`)" in r for r in rc_raise)
    rc_users = _governance._explain_root_contract_delta(
        '[owners]\napprovals = 1\nusers = ["a"]\n',
        '[owners]\napprovals = 1\nusers = ["b"]\n',
    )
    assert any("reviewer declarations modified" in r for r in rc_users)
    rc_same = _governance._explain_root_contract_delta("# a\n", "# b\n")
    assert rc_same == ["`workshop.toml`: root workspace contract modified"]

    # Workflow environment extraction and workflow delta
    wf_yaml = """
jobs:
  deploy:
    permissions:
      contents: write
    environment:
      # comment
      name: publish
  gov:
    environment: govern
  plain:
    environment:
    runs-on: ubuntu-latest
"""
    assert _governance._extract_workflow_environments(wf_yaml) == ("publish", "govern")
    assert "CI workflow added" in _governance._explain_workflow_delta(
        ".github/workflows/ci.yml", "", wf_yaml
    )
    assert "CI workflow removed" in _governance._explain_workflow_delta(
        ".github/workflows/ci.yml", wf_yaml, ""
    )
    assert "CI workflow definition modified" in _governance._explain_workflow_delta(
        ".github/workflows/ci.yml", wf_yaml, wf_yaml + "\n# edit\n"
    )

    # Security warning banner apply/update/strip
    assert _governance.render_security_warning_banner([]) == ""
    assert _governance.apply_security_warning_banner("Hello", []) == "Hello"
    with_banner = _governance.apply_security_warning_banner(
        "", ["`setup.sh`: modified"]
    )
    assert _governance.SECURITY_WARNING_MARKER in with_banner
    updated = _governance.apply_security_warning_banner(
        with_banner + "\n\nBody text", ["`uv.lock`: modified"]
    )
    assert "`uv.lock`: modified" in updated and "Body text" in updated
    stripped = _governance.apply_security_warning_banner(updated, [])
    assert stripped == "Body text"

    # explain_privileged_diff end-to-end with mocked git diff & file_at
    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n[toolroom]\nrecords = "tools/records"\n',
        encoding="utf-8",
    )
    changed_files = (
        ".workshop-governance.toml",
        "workshop.toml",
        ".github/CODEOWNERS",
        "CODEOWNERS",
        ".github/workflows/ci.yml",
        ".workshop-pins/govern.txt",
        "packages/iso/src/a.py",
        "packages/govext/src/govext/extension.toml",
        "packages/govext2/src/govext2/extension.toml",
        "tools/records/rg.toml",
        "setup.sh",
        "toolroom.lock",
        "uv.lock",
        "tasks.py",
        ".repo.env",
        "packages/plain/README.md",
    )
    monkeypatch.setattr(_governance, "_git_changed_files", lambda *_a: changed_files)
    monkeypatch.setattr(_governance, "_git_merge_base", lambda *_a: "base123")
    monkeypatch.setattr(
        _governance,
        "_privileged_paths_unjudged",
        lambda _r: (
            (
                "/.workshop-governance.toml",
                "/workshop.toml",
                "/.github/CODEOWNERS",
                "/CODEOWNERS",
                "/.github/workflows/",
                "/.workshop-pins/",
                "/packages/iso/",
                "/packages/govext/src/govext/extension.toml",
                "/packages/govext2/src/govext2/extension.toml",
                "/tools/records/",
                "/setup.sh",
                "/toolroom.lock",
                "/uv.lock",
                "/tasks.py",
                "/.repo.env",
                "/custom.priv",
            ),
            ("/packages/iso/",),
            (
                "/packages/govext/src/govext/extension.toml",
                "/packages/govext2/src/govext2/extension.toml",
            ),
        ),
    )

    def _fake_file_at(_r: Path, ref: str, path: str) -> str:
        if path == ".github/CODEOWNERS":
            return "# approvals: 1\n" if ref == "base123" else "# approvals: 2\n"
        if path == "packages/govext/src/govext/extension.toml":
            return (
                "[governance]\nx = 1\n" if ref == "base123" else "[governance]\nx = 2\n"
            )
        return "x = 1\n" if ref == "base123" else "x = 2\n"

    monkeypatch.setattr(git, "file_at", _fake_file_at)
    diff_reasons = _governance.explain_privileged_diff(tmp_path, "origin/main")
    diff_joined = "\n".join(diff_reasons)
    assert "required approval annotations modified" in diff_joined
    assert "`CODEOWNERS`: code ownership rules modified" in diff_joined
    assert "Tier-1 isolated dependency pin hashes" in diff_joined
    assert "Tier-1 isolated runtime package closure modified" in diff_joined
    assert "extension `[governance]` declaration modified" in diff_joined
    assert "governance-declaring `extension.toml` modified" in diff_joined
    assert "toolroom supply-chain records modified" in diff_joined
    assert "`setup.sh`: CI bootstrap script modified" in diff_joined
    assert "`toolroom.lock`" in diff_joined
    assert "`uv.lock`" in diff_joined
    assert "`tasks.py`" in diff_joined
    assert "`.repo.env`" in diff_joined


def test_packages_sparse_git_helpers_and_snapshots(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Cover sparse gitdir, config flag, index paths, and snapshot helpers."""
    # _worktree_gitdir & _common_gitdir
    assert _packages._worktree_gitdir(tmp_path) is None
    real_git = tmp_path / "real_git"
    real_git.mkdir()
    common_git = tmp_path / "common_git"
    common_git.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: ../real_git\n", encoding="utf-8")
    assert _packages._worktree_gitdir(wt) == real_git.resolve()
    (real_git / "commondir").write_text("../common_git\n", encoding="utf-8")
    assert _packages._common_gitdir(real_git) == common_git.resolve()

    # _parse_git_bool & _read_sparse_config_flag
    assert _packages._parse_git_bool(b"yes") is True
    assert _packages._parse_git_bool("off") is False
    assert _packages._parse_git_bool("maybe") is None
    assert _packages._read_sparse_config_flag(tmp_path / "missing") is None

    cfg = real_git / "config.worktree"
    cfg.write_text(
        "# comment\n[other]\nsparseCheckout = false\n"
        "[core]\nsparseCheckout = true ; inline\n",
        encoding="utf-8",
    )
    assert _packages._read_sparse_config_flag(cfg) is True

    # Fallback path of is_sparse_checkout & sparse_state_stamp
    (real_git / "info").mkdir()
    (real_git / "info" / "sparse-checkout").write_text(
        "packages/a/\n", encoding="utf-8"
    )
    (real_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (common_git / "packed-refs").write_text("# pack-refs\n", encoding="utf-8")
    assert _packages.is_sparse_checkout(wt) is True
    stamp = _packages.sparse_state_stamp(wt)
    assert len(stamp) == 4 and stamp[0] == "ref: refs/heads/main"

    # Fallback sparse_index_paths & _path_in_index & sparse_head_blobs
    monkeypatch.setattr(git, "index_paths", None, raising=False)
    monkeypatch.setattr(git, "tree_glob_blobs", None, raising=False)

    def _fake_git_call(_root: Path, *args: str) -> SimpleNamespace:
        if args[:2] == ("ls-files", "--cached"):
            return SimpleNamespace(
                code=0,
                stdout=(
                    "packages/a/workshop.toml\0"
                    "packages/a/pyproject.toml\0"
                    "packages/a/src/a.py\0"
                    "packages/a/extra/workshop.toml\0"
                    "packages/b/\0"
                ),
            )
        if args[:2] == ("ls-tree", "-r"):
            return SimpleNamespace(
                code=0,
                stdout=(
                    "packages/a/workshop.toml\0"
                    "packages/a/pyproject.toml\0"
                    "packages/a/src/a.py\0"
                    "packages/a/extra/workshop.toml\0"
                    "packages/b/workshop.toml\0"
                    "packages/b/tests/test_b.py\0"
                    "packages/.hidden/workshop.toml\0"
                ),
            )
        return SimpleNamespace(code=1, stdout="")

    monkeypatch.setattr(git, "call", _fake_git_call)
    monkeypatch.setattr(
        git,
        "file_at",
        lambda _r, _ref, rel: f"# blob for {rel}\n",
    )

    idx = _packages.sparse_index_paths(wt)
    assert _packages._path_in_index("packages/a/workshop.toml", idx) is True
    assert _packages._path_in_index("packages/b/src/deep.py", idx) is True
    assert _packages._path_in_index("packages/c/workshop.toml", idx) is False

    assert _packages.sparse_file_bytes(wt, "packages/c/missing.toml") is None
    raw_bytes = _packages.sparse_file_bytes(wt, "packages/a/workshop.toml")
    assert raw_bytes == b"# blob for packages/a/workshop.toml\n"

    contracts, manifests, nested = _packages.sparse_head_snapshot(wt, ("packages",))
    assert set(contracts) == {"packages/a", "packages/b"}
    assert "packages/a" in manifests
    assert nested == (("packages/a", "packages/a/extra"),)

    assert _packages.sparse_head_py_dirs(wt, ()) == frozenset()
    py_dirs = _packages.sparse_head_py_dirs(wt, ("packages/a", "packages/b"))
    assert py_dirs == frozenset({"packages/a/src", "packages/b/tests"})


def test_ci_generate_tool_subsets_watch_paths_and_custom_docs_workflow(
    tmp_path: Path,
) -> None:
    """Cover _ci_generate tool subset helpers, watch paths, and docs job."""
    assert (
        _ci_generate._req_tool_name("cmake>=3.28; sys_platform == 'linux'") == "cmake"
    )
    assert _ci_generate._req_tool_name("bad requirement === ??? >=1") == "bad"
    assert (
        _ci_generate._match_lock_name("git-cliff", {"git_cliff": object()})
        == "git_cliff"
    )
    assert _ci_generate._match_lock_name("missing-tool", {"git_cliff": object()}) == ""
    assert _ci_generate._finalize_subset((), None) == ("none", (), "")
    assert _ci_generate._finalize_subset(("ruff", "ruff"), None) == (
        "subset",
        ("ruff",),
        "",
    )
    assert _ci_generate.base_tool_subset(None) == ("none", (), "")
    assert _ci_generate.leg_tool_subset(None, ("packages/a",)) == ((), True)

    # _isolated_args, _publishes_index_for, _isolated_commands with root=None
    gov_job = Job(name="govern", isolated="livery.workshop._govern_entry")
    assert _ci_generate._isolated_args(gov_job) == ("--if-changed",)
    custom_iso = Job(
        name="custom",
        isolated="livery.workshop._govern_entry",
        isolated_args=("--dry-run",),
    )
    assert _ci_generate._isolated_args(custom_iso) == ("--dry-run",)
    assert (
        _ci_generate._publishes_index_for(None, Job(name="j", publishes_index=False))
        is False
    )
    assert (
        _ci_generate._publishes_index_for(None, Job(name="j", publishes_index=True))
        is True
    )
    assert _ci_generate._isolated_commands(
        None,
        Trigger(name="t", workflow="t.yml", events=("push",)),
        Job(name="plain"),
        host_kind="github-actions",
    ) == ("", "", "")
    cmd, ov_env, ov_cmd = _ci_generate._isolated_commands(
        None,
        Trigger(
            name="t",
            workflow="t.yml",
            events=("workflow_dispatch",),
            inputs=(Input(name="workshop", description="override"),),
        ),
        gov_job,
        host_kind="github-actions",
    )
    assert "livery.workshop._govern_entry" in cmd
    assert ov_env and ov_cmd

    # _plain_cred, _plain_oidc, _install_apt_step, _token_env_and_checkout
    plain_c = CredentialSpec(name="TOK", access="write")
    assert _ci_generate._plain_cred(plain_c) is plain_c
    plain_o = OidcAudience(audience="pypi", reads_as="OIDC_TOK")
    assert _ci_generate._plain_oidc(plain_o) is plain_o
    assert _ci_generate._install_apt_step(()) is None
    apt_gh = _ci_generate._install_apt_step(("graphviz",), host_kind="github-actions")
    apt_gl = _ci_generate._install_apt_step(("graphviz",), host_kind="gitlab-ci")
    assert apt_gh is not None and "sudo apt-get" in apt_gh.run
    assert apt_gl is not None and "sudo " not in apt_gl.run

    sec_env, sec_ck = _ci_generate._token_env_and_checkout(
        None, "secret", host_kind="github-actions", pushes=True
    )
    assert len(sec_env) == 1 and sec_ck is not None
    assert _ci_generate._resolve_env_name({}, "") == ""
    assert (
        _ci_generate._resolve_env_name({"environments": {"govern": "gov2"}}, "govern")
        == "gov2"
    )

    # Workspace with two dependent packages + retired .gitlab-ci.yml
    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n[workspace]\npackage-roots = ["packages"]\n',
        encoding="utf-8",
    )
    pkg_a = tmp_path / "packages" / "a"
    pkg_b = tmp_path / "packages" / "b"
    (pkg_a / "src").mkdir(parents=True)
    (pkg_b / "src").mkdir(parents=True)
    (pkg_a / "workshop.toml").write_text(
        '[toolroom]\nrequires = ["ruff"]\n[[depends]]\npath = "packages/b"\n',
        encoding="utf-8",
    )
    (pkg_b / "workshop.toml").write_text("", encoding="utf-8")
    assert _ci_generate._package_build_tools(tmp_path, ("packages/missing",)) is None
    bt = _ci_generate._package_build_tools(tmp_path, ("packages/a",))
    assert bt is not None and "ruff" in bt[0] and bt[1] is True
    assert _ci_generate.leg_tool_subset(tmp_path, ()) == ((), True)
    assert _ci_generate.leg_tool_subset(tmp_path, ("packages/unknown",)) == ((), True)
    tools_a, skip_nat = _ci_generate.leg_tool_subset(tmp_path, ("packages/a",))
    assert "ruff" in tools_a and skip_nat is True

    # _destination_watch_paths with root=None and _govern_watch_paths across hosts
    dest_trig = Trigger(
        name="pages",
        workflow="pages.yml",
        events=("push",),
        destination_name="site",
        jobs=(gov_job,),
    )
    watch_none = _ci_generate._destination_watch_paths(
        None, dest_trig, host_kind="github-actions"
    )
    assert "workshop.toml" in watch_none
    assert ".gitlab/CODEOWNERS" in _ci_generate._govern_watch_paths("gitlab-ci")
    assert ".gitea/CODEOWNERS" in _ci_generate._govern_watch_paths("gitea-actions")

    norm_paths = _ci_generate._normalize_trigger_push_paths(
        None,
        Trigger(
            name="custom",
            workflow="custom.yml",
            events=("push",),
            push_paths=(".github/workflows/custom.yml", "docs/**"),
            jobs=(gov_job,),
        ),
        host_kind="gitea-actions",
    )
    assert ".gitea/workflows/custom.yml" in norm_paths

    # A docs build that needs system packages installs them on the leg that
    # builds it, in the collapsed form and behind the matrix flag alike.
    everything = _triggers.emitted_triggers(tmp_path)
    docs_with_apt = Job(
        name="docs",
        installs=lambda _r: ("graphviz",),
        cache_dir=".cache/docs",
        note="Custom docs with graphviz.",
    )
    import dataclasses

    from livery.ci import Eq, MatrixRef

    patched_triggers = tuple(
        dataclasses.replace(t, jobs=(*t.jobs, docs_with_apt))
        if t.name == "pull-request"
        else t
        for t in everything
    )
    facts_single = _ci_generate._facts(tmp_path, patched_triggers)
    facts_single["runners"] = ["ubuntu-latest"]
    facts_single["pr_runners"] = ["ubuntu-latest"]
    spec_collapsed = _ci_generate.build_pipeline_spec(
        facts_single, "fm", patched_triggers, host_kind="github-actions", header=""
    )
    ci_collapsed = next(w for w in spec_collapsed.workflows if w.filename == "ci.yml")
    assert [job.name for job in ci_collapsed.jobs] == ["test", "gate"]
    docs_names = ["Install system packages", "Restore docs cache", "Docs check"]
    found = {getattr(step, "name", None): step for step in ci_collapsed.jobs[0].steps}
    assert [name for name in found if name in docs_names] == docs_names
    assert "graphviz" in getattr(found[docs_names[0]], "run", "")

    facts_multi = dict(facts_single)
    facts_multi["runners"] = ["ubuntu-latest", "macos-latest"]
    facts_multi["pr_runners"] = ["ubuntu-latest", "macos-latest"]
    spec_dynamic = _ci_generate.build_pipeline_spec(
        facts_multi, "fm", patched_triggers, host_kind="github-actions", header=""
    )
    ci_dynamic = next(w for w in spec_dynamic.workflows if w.filename == "ci.yml")
    assert [job.name for job in ci_dynamic.jobs] == ["plan", "legs", "gate"]
    found = {getattr(step, "name", None): step for step in ci_dynamic.jobs[1].steps}
    assert [name for name in found if name in docs_names] == docs_names
    building = Eq(MatrixRef("builds_docs"), "1")
    for name in docs_names:
        assert getattr(found[name], "condition", None) == building

    # retired_files picking up generated .gitlab-ci.yml
    gl_file = tmp_path / ".gitlab-ci.yml"
    gl_file.write_text(f"{_ci_generate.GENERATED_MARK} test\n", encoding="utf-8")
    retired = _ci_generate.retired_files(tmp_path, owned=frozenset({"setup.sh"}))
    assert gl_file in retired


def test_ci_tasks_audit_verdict_reconcile_plan_and_flows(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    """Cover ci.plan, audit.verdict, ci.reconcile, annotations, and CI-only flows."""
    # _git_pathspecs & _parse_iso_utc & _format_annotation
    assert _ci_tasks._git_pathspecs((":(glob)a/*", "docs/**", "README.md")) == (
        ":(glob)a/*",
        ":(glob)docs/**",
        "README.md",
    )
    assert _ci_tasks._parse_iso_utc("") is None
    assert _ci_tasks._parse_iso_utc("not-a-date") is None
    assert isinstance(_ci_tasks._parse_iso_utc("2026-12-20T10:00:00Z"), datetime)
    assert isinstance(_ci_tasks._parse_iso_utc("2026-12-20T10:00:00"), datetime)

    ann1 = Annotation(
        level="failure",
        message="line1\nline2",
        title="Boom",
        path="src/a.py",
        start_line=10,
        end_line=12,
    )
    ann2 = Annotation(
        level="warning", message="single", path="src/b.py", start_line=5, end_line=5
    )
    ann3 = Annotation(level="notice", message="plain", path="src/c.py")
    assert "src/a.py:10-12: Boom: line1" in _ci_tasks._format_annotation(ann1)[0]
    assert "src/b.py:5: single" in _ci_tasks._format_annotation(ann2)[0]
    assert "src/c.py: plain" in _ci_tasks._format_annotation(ann3)[0]

    # _try_resolved & _target_pr refusals
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: None)
    assert _ci_tasks._try_resolved("metrics") is None
    fake_repo: Any = SimpleNamespace(
        pr=SimpleNamespace(
            get=lambda num: (
                None
                if num == 404
                else SimpleNamespace(
                    number=num,
                    title="t",
                    state="closed",
                    head_sha="abc",
                )
            )
        ),
        checks=SimpleNamespace(
            job_annotations=lambda _j: (_ for _ in ()).throw(
                Unsupported("no annotations")
            )
        ),
    )
    assert _ci_tasks._read_annotations(fake_repo, 1) == ()
    with pytest.raises(Failed, match="not a pull request number"):
        _ci_tasks._target_pr(fake_repo, tmp_path, "abc")
    with pytest.raises(Failed, match="does not exist"):
        _ci_tasks._target_pr(fake_repo, tmp_path, "404")
    with pytest.raises(Failed, match="is closed"):
        _ci_tasks._target_pr(fake_repo, tmp_path, "#12")

    # ci.status & ci.logs mutual exclusion refusal
    with pytest.raises(Failed, match="not both"):
        _ci_tasks.ci_status(pr="1", trigger="audit")
    with pytest.raises(Failed, match="not both"):
        _ci_tasks.ci_logs(pr="1", trigger="audit")

    # ci.plan spooling trace in CI context
    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n', encoding="utf-8"
    )
    monkeypatch.setattr(_ci_tasks, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(_plan, "plan_ci", lambda *_a, **_kw: ({}, {}))
    ci_ctx = RunContext(
        forge="github",
        run_id="99",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="abcdef1234567890",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_ctx)
    monkeypatch.setattr(
        "livery.workshop._traces.policy",
        lambda _r: (SimpleNamespace(profile=True), ""),
    )
    spooled: list[str] = []
    monkeypatch.setattr(
        "livery.workshop._traces.spool",
        lambda *_a, **kw: spooled.append(str(kw.get("job"))),
    )
    _ci_tasks.ci_plan(trigger="pull-request")
    assert spooled == ["plan"]

    # audit_verdict_flow branches: not CI, missing run, red suite, fork PR, green push
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    with pytest.raises(Failed, match="not a CI run"):
        _ci_tasks.audit_verdict_flow(fake_repo, tmp_path)

    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_ctx)
    audit_repo: Any = SimpleNamespace(
        checks=SimpleNamespace(
            runs=lambda **_kw: (),
            jobs=lambda _id: (),
        )
    )
    with pytest.raises(Failed, match="lists no run 99"):
        _ci_tasks.audit_verdict_flow(audit_repo, tmp_path)

    forge_run = Run(
        id=99,
        workflow="audit.yml",
        head_sha="abcdef1234567890",
        event="schedule",
        status="running",
        conclusion="",
    )
    red_job = ForgeJob(
        id=1, name="suite (ubuntu)", status="completed", conclusion="failure"
    )
    green_job = ForgeJob(
        id=1, name="suite (ubuntu)", status="completed", conclusion="success"
    )
    audit_repo.checks.runs = lambda **_kw: (forge_run,)
    audit_repo.checks.jobs = lambda _id: (red_job,)
    with pytest.raises(Failed, match="audit run is red"):
        _ci_tasks.audit_verdict_flow(audit_repo, tmp_path)

    fork_ctx = RunContext(
        forge="github",
        run_id="99",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="abcdef1234567890",
        is_fork_pr=True,
    )
    audit_repo.checks.jobs = lambda _id: (green_job,)
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: fork_ctx)
    _ci_tasks.audit_verdict_flow(audit_repo, tmp_path)

    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: ci_ctx)
    monkeypatch.setattr(
        git, "call", lambda *_a: SimpleNamespace(code=0, stdout="", stderr="")
    )
    monkeypatch.setattr(git, "head_sha", lambda _r: "abcdef1234567890")
    _ci_tasks.audit_verdict_flow(audit_repo, tmp_path)
    assert _ci_tasks.AUDIT_VERDICT_REF in capsys.readouterr().out

    # reconcile_ci: overdue cron dispatch + unstarted release manifest + path drift
    manifests = tmp_path / ".release-manifests"
    manifests.mkdir()
    (manifests / "wave.json").write_text(
        '{"packages": {"alpha": "1.2.0"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "livery.workshop._publish.read_manifest",
        lambda _txt: (("alpha", "1.2.0"),),
    )
    monkeypatch.setattr(
        "livery.workshop._triggers.read_periodic_stamp",
        lambda *_a: (
            {"period": "2026-01-01", "completed_at": "2026-01-01T00:00:00Z"},
            "",
        ),
    )
    monkeypatch.setattr(
        _ci_generate,
        "compiled_watch_paths",
        lambda _r: {"govern.yml": ("workshop.toml",)},
    )
    monkeypatch.setattr(git, "run", lambda *_a: "11112222333344445555\n")

    def _reconcile_git_call(_r: Path, *args: str) -> SimpleNamespace:
        if args and args[0] == "diff":
            return SimpleNamespace(code=1, stdout="", stderr="")
        return SimpleNamespace(code=1, stdout="", stderr="")

    monkeypatch.setattr(git, "call", _reconcile_git_call)
    dispatched_wfs: list[str] = []

    def _rec_runs(*, workflow: str = "", limit: int = 20) -> tuple[Run, ...]:
        del limit
        if workflow == "govern.yml":
            return (
                Run(
                    id=5,
                    workflow="govern.yml",
                    head_sha="0000000000000000",
                    event="push",
                    status="completed",
                    conclusion="success",
                    ref="refs/heads/main",
                ),
            )
        return ()

    rec_repo: Any = SimpleNamespace(
        checks=SimpleNamespace(
            runs=_rec_runs,
            dispatch=lambda wf, **_kw: dispatched_wfs.append(wf),
        )
    )
    rec_lines = _ci_tasks.reconcile_ci(
        rec_repo,
        tmp_path,
        now=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
    )
    assert "audit.yml" in dispatched_wfs
    assert "release.yml" in dispatched_wfs
    assert "govern.yml" in dispatched_wfs
    assert any("dispatched recovery run" in ln for ln in rec_lines)

    # Outside-CI early returns on leg/fold/collect/drop/record flows
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: None)
    _ci_tasks.leg_flow(tmp_path, job="test", trace=Path("t.json"))
    _ci_tasks.fold_flow(tmp_path)
    _ci_tasks.metrics_collect_flow(tmp_path, rec_repo)
    _ci_tasks.drop_flow(tmp_path, rec_repo, trigger="pull-request", job="gate")
    _ci_tasks.record_flow(tmp_path, rec_repo, trigger="audit", job="suite")

    # ci_profile --from invalid commit and write_run failure
    monkeypatch.setattr(_ci_tasks, "_resolved", lambda: (rec_repo, tmp_path))
    monkeypatch.setattr(git, "sha_of", lambda _r, _c: "")
    with pytest.raises(Failed, match="names no commit"):
        _ci_tasks.ci_profile(from_="bad-ref")
    monkeypatch.setattr(
        "livery.workshop._traces.write_run",
        lambda *_a, **_kw: (None, ["no trace available"]),
    )
    with pytest.raises(Failed, match="no trace available"):
        _ci_tasks.ci_profile(run="123")


def test_legs_queue_batch_verification_and_promote_main_never(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Cover _plan queue diffing, batch-member verification, and main-check=never."""
    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n[ci]\nrunners = ["ubuntu-latest", "macos-latest"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(_plan, "gate_pythons", lambda _r: ("3.14",))

    # _queue_changed_paths empty & fetch fallback
    assert _plan._queue_changed_paths(tmp_path, "") is None
    calls = 0

    def _diff_after_fetch(_r: Path, *args: str) -> SimpleNamespace:
        nonlocal calls
        if args[0] == "diff":
            calls += 1
            if calls == 1:
                return SimpleNamespace(code=128, stdout="")
            return SimpleNamespace(code=0, stdout="packages/a/x.py\0")
        return SimpleNamespace(code=1, stdout="")

    monkeypatch.setattr(git, "call", _diff_after_fetch)
    assert _plan._queue_changed_paths(tmp_path, "deadbeef") == ("packages/a/x.py",)

    # _queue_narrowing guards
    push_ctx = RunContext(
        forge="github",
        run_id="42",
        event="push",
        ref="refs/heads/livery-queue/batch-1",
        head_sha="aaaa1111",
    )
    assert _plan._queue_narrowing(tmp_path, (), None, prov=None) == (None, ())
    empty_prov = BatchProvenance(
        batch_id="1", branch="livery-queue/batch-1", base_sha=""
    )
    assert _plan._queue_narrowing(tmp_path, (), push_ctx, prov=empty_prov) == (None, ())

    # _verify_batch_member_tree & _validate_proved_main_tree
    expected = ("test-ubuntu-latest-3.14", "test-macos-latest-3.14")
    no_ref_member = ProvedTree(
        tree="t1",
        branch="livery-queue/batch-1",
        run="1",
        sha="s1",
        legs=(),
        kind=PROVED_TREE_BATCH_MEMBER,
        batch_tree="",
    )
    assert (
        _plan._verify_batch_member_tree(
            tmp_path, no_ref_member, expected_legs=expected
        )[0]
        is None
    )

    tip_store: dict[str, tuple[ProvedTree | None, str]] = {}
    monkeypatch.setattr(
        _plan,
        "read_proved_tree",
        lambda _r, tid, **_kw: tip_store.get(tid, (None, "")),
    )
    member = ProvedTree(
        tree="t1",
        branch="livery-queue/batch-1",
        run="1",
        sha="s1",
        legs=(),
        kind=PROVED_TREE_BATCH_MEMBER,
        batch_tree="tip1234567890",
    )
    assert (
        "missing from proved/trees"
        in _plan._verify_batch_member_tree(tmp_path, member, expected_legs=expected)[1]
    )

    tip_store["tip1234567890"] = (None, "corrupt blob")
    assert (
        "corrupt blob"
        in _plan._verify_batch_member_tree(tmp_path, member, expected_legs=expected)[1]
    )

    tip_store["tip1234567890"] = (
        ProvedTree(
            tree="tip1234567890",
            branch="livery-queue/batch-1",
            run="1",
            sha="s2",
            legs=expected,
            kind=PROVED_TREE_BATCH_MEMBER,
        ),
        "",
    )
    assert (
        "expected 'direct'"
        in _plan._verify_batch_member_tree(tmp_path, member, expected_legs=expected)[1]
    )

    degraded_tip = ProvedTree(
        tree="tip1234567890",
        branch="livery-queue/batch-1",
        run="1",
        sha="s2",
        legs=("test-ubuntu-latest-3.14",),
        degraded=("macos-latest",),
        kind=PROVED_TREE_DIRECT,
    )
    tip_store["tip1234567890"] = (degraded_tip, "")
    assert (
        _plan._validate_proved_main_tree(
            tmp_path, member, expected_legs=expected, allow_degraded=True
        )
        == ""
    )
    assert "missing proved leg" in _plan._validate_proved_main_tree(
        tmp_path, member, expected_legs=expected, allow_degraded=False
    )

    # _can_promote_proved_tree_read_only
    assert _plan._can_promote_proved_tree_read_only(
        tmp_path, member, expected_legs=expected
    ) == (False, "batch-member tree")
    main_direct = ProvedTree(
        tree="t2",
        branch=MAIN,
        run="2",
        sha="s2",
        legs=expected,
        kind=PROVED_TREE_DIRECT,
    )
    assert _plan._can_promote_proved_tree_read_only(
        tmp_path, main_direct, expected_legs=expected
    ) == (True, "")

    pr_direct = ProvedTree(
        tree="t3",
        branch="feat/demo",
        run="3",
        sha="s3",
        legs=("test-ubuntu-latest-3.14",),
        degraded=("macos-latest",),
        kind=PROVED_TREE_DIRECT,
    )
    fake_store: Any = object()
    monkeypatch.setattr(_plan, "PROVED_FAMILY", SimpleNamespace(listed=lambda _s: None))
    assert _plan._can_promote_proved_tree_read_only(
        tmp_path, pr_direct, expected_legs=expected, store=fake_store
    ) == (False, "proved refs could not be listed")

    monkeypatch.setattr(_plan, "PROVED_FAMILY", SimpleNamespace(listed=lambda _s: ()))
    ok, why = _plan._can_promote_proved_tree_read_only(
        tmp_path, pr_direct, expected_legs=expected, store=fake_store
    )
    assert not ok and "missing source proved ref" in why

    # _promote_main_never: batch-member skipped + degraded read_only promotion
    from contextlib import nullcontext

    monkeypatch.setattr(git, "remote_snapshot", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(_plan, "head_tree_id", lambda _r: "t1")
    monkeypatch.setattr(_plan, "is_superseded_on_main", lambda *_a: True)
    monkeypatch.setattr(_plan, "write_plan_meta", lambda *_a, **_kw: None)
    monkeypatch.setattr(_plan, "_has_contributed_docs", lambda _r: False)
    tip_store["t1"] = (member, "")
    main_run = RunContext(
        forge="github", run_id="100", event="push", ref="refs/heads/main", head_sha="s1"
    )
    assert _plan._promote_main_never(tmp_path, run=main_run, store=fake_store) == (
        False,
        member,
        True,
    )

    monkeypatch.setattr(_plan, "head_tree_id", lambda _r: "t3")
    tip_store["t3"] = (pr_direct, "")
    assert _plan._promote_main_never(
        tmp_path, run=main_run, store=fake_store, read_only=True
    ) == (False, None, False)


def test_credentials_and_doctor_helpers(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    """Cover _credentials desk/status helpers and _doctor ssh/uv_cache/security."""
    # _credentials helpers
    assert _credentials._github_roots("") == (
        "https://api.github.com",
        "https://github.com",
    )
    assert _credentials._github_roots("https://ghe.example.com/") == (
        "https://ghe.example.com/api/v3",
        "https://ghe.example.com",
    )
    assert _credentials._default_manifest_app_name("!!!", "admin") == "admin"
    assert _credentials._default_manifest_app_name("a" * 40, "admin").startswith("a")
    stanza = _credentials._format_identity_stanza("admin", 42, secret="ADM_PEM")
    assert 'secret = "ADM_PEM"' in stanza and "app-id = 42" in stanza
    assert (
        _credentials._desk_var_name("FORGE_TOKEN", qualifier="GH", host_scoped=True)
        == "FORGE_TOKEN__GH"
    )
    assert (
        _credentials._desk_var_name("FORGE_TOKEN", qualifier="GH", host_scoped=False)
        == "FORGE_TOKEN"
    )
    pem_file = _credentials._store_desk_app_pem(tmp_path, "APP_KEY", "-----BEGIN---\n")
    assert pem_file.is_file()

    # _read_pem_from_stdin unattended & attended
    import io

    monkeypatch.setattr("livery.footman.attended", lambda: False)
    monkeypatch.setattr(
        "livery.workshop._credentials.sys.stdin", io.StringIO("PEM-UNATTENDED\n")
    )
    assert _credentials._read_pem_from_stdin("admin", "SEC") == "PEM-UNATTENDED\n"

    monkeypatch.setattr("livery.footman.attended", lambda: True)
    pem_lines = (
        "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\nextra\n"
    )
    monkeypatch.setattr(
        "livery.workshop._credentials.sys.stdin", io.StringIO(pem_lines)
    )
    read_pem = _credentials._read_pem_from_stdin("admin", "SEC")
    assert "END RSA PRIVATE KEY" in read_pem and "extra" not in read_pem

    # _known_credential_names & credential_status
    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n'
        '[[registries.python]]\nurl = "https://idx.invalid"\ntoken-env = "IDX_TOK"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(_credentials, "workspace_root", lambda: None)
    assert _credentials._known_credential_names() == ("automation", "admin", "org")
    monkeypatch.setattr(_credentials, "workspace_root", lambda: tmp_path)
    names = _credentials._known_credential_names()
    assert "registry-python" in names
    _credentials.credential_status(live=False)
    assert "Credentials:" in capsys.readouterr().out

    # _doctor: ssh, uv_cache, security
    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    (fake_home / ".ssh" / "config").write_text(
        "Host *\n  ControlMaster auto\n", encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr("livery.footman.data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr("livery.footman.cwd", lambda: tmp_path)
    monkeypatch.setattr(git, "config_get", lambda *_a: "")
    monkeypatch.setattr(git, "ssh_environment", lambda *_a, **_kw: ({}, "unsupported"))
    assert any("unsupported" in f.what for f in _doctor.ssh())
    monkeypatch.setattr(git, "ssh_environment", lambda *_a, **_kw: ({}, ""))
    assert any("command of your own" in f.what for f in _doctor.ssh())
    monkeypatch.setattr(
        git, "ssh_environment", lambda *_a, **_kw: ({"GIT_SSH_COMMAND": "ssh"}, "")
    )
    assert any("one connection per host" in f.what for f in _doctor.ssh())

    # uv_cache & security doctor branches
    monkeypatch.setattr(_doctor, "workspace_root", lambda: None)
    assert "no workspace" in _doctor.uv_cache()[0].what
    assert "no workspace" in _doctor.security()[0].what

    monkeypatch.setattr(_doctor, "workspace_root", lambda: tmp_path)
    cache_dir = tmp_path / "uvcache"
    (cache_dir / "sub").mkdir(parents=True)
    (cache_dir / "sub" / "blob").write_bytes(b"x" * 2048)
    monkeypatch.setattr(_doctor, "uv_cache_dir", lambda: cache_dir)
    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n[workspace]\nuv-cache-limit = "bad"\n',
        encoding="utf-8",
    )
    assert "not a size" in _doctor.uv_cache()[0].found

    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n[workspace]\nuv-cache-limit = "1K"\n',
        encoding="utf-8",
    )
    over = _doctor.uv_cache()[0]
    assert "over the 1K limit" in over.found

    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n[workspace]\nuv-cache-limit = "10M"\n',
        encoding="utf-8",
    )
    assert "under the 10M limit" in _doctor.uv_cache()[0].what
    assert isinstance(_doctor.security(), list)


def test_publish_entry_materialise_and_sweep_edges(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """Cover _publish_entry CLI branches, _materialise links, and _sweep."""
    # _publish_entry: _write_github_output + main() outcomes
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    _publish_entry._write_github_output("k", "v")
    gh_out = tmp_path / "gh_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))

    def _fail_wave(*_a: object, **_kw: object) -> object:
        raise Failed("digest mismatch")

    monkeypatch.setattr(_publish_entry, "isolated_publish_wave", _fail_wave)
    assert _publish_entry.main(["--root", str(tmp_path)]) == 1

    monkeypatch.setattr(
        _publish_entry,
        "isolated_publish_wave",
        lambda *_a, **_kw: SimpleNamespace(receipts=("a",), deferred_receipts=("b",)),
    )
    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n[ci]\nprofile = true\n', encoding="utf-8"
    )
    spool_dir = tmp_path / ".workshop" / "release-traces"
    spool_dir.mkdir(parents=True)
    monkeypatch.setattr(
        "livery.workshop._traces.release_spool_dir", lambda _r: spool_dir
    )
    monkeypatch.setattr("livery.workshop._traces.push_spooled", lambda _r: "pushed 1")
    monkeypatch.setattr("livery.workshop._traces.about", lambda _r: "about 1")
    assert _publish_entry.main(["--root", str(tmp_path)]) == 0
    assert "pending_receipts=true" in gh_out.read_text("utf-8")

    monkeypatch.setattr(
        _publish_entry,
        "isolated_publish_wave",
        lambda *_a, **_kw: SimpleNamespace(receipts=("a",), deferred_receipts=()),
    )
    assert _publish_entry.main(["--root", str(tmp_path), "--receipts-only"]) == 0
    assert _publish_entry.main(["--root", str(tmp_path)]) == 0

    # _materialise: dangling link, wrong link, empty dir, local override, reclaimed copy
    shipped = tmp_path / "shipped.txt"
    shipped.write_text("shipped-v1", encoding="utf-8")
    other = tmp_path / "other.txt"
    other.write_text("other", encoding="utf-8")
    link = tmp_path / "dest" / "entry.txt"
    assert _materialise._points_at(link, shipped) is False

    overrides: list[str] = []
    reclaimed: list[str] = []
    first_ours, first_mode = _materialise._entry(
        link, other, overrides, reclaimed, copied_digest=None
    )
    assert first_ours is True
    # Re-point existing symlink (or refresh recorded copy on Windows) -> shipped
    prev_digest = _materialise._digest(other) if first_mode == "copied" else None
    refreshed_ours, refreshed_mode = _materialise._entry(
        link, shipped, overrides, reclaimed, copied_digest=prev_digest
    )
    assert refreshed_ours is True and refreshed_mode in ("linked", "copied")
    # Reclaim identical plain file copy
    _materialise._remove(link)
    link.write_text("shipped-v1", encoding="utf-8")
    assert (
        _materialise._entry(link, shipped, overrides, reclaimed, copied_digest=None)[0]
        is True
    )
    assert reclaimed == ["entry.txt"]
    # Keep differing local override (distinct byte length avoids NTFS filecmp cache hit)
    _materialise._remove(link)
    link.write_text("local-edit-override-longer", encoding="utf-8")
    assert _materialise._entry(
        link, shipped, overrides, reclaimed, copied_digest=None
    ) == (False, "")
    assert overrides == ["entry.txt"]
    # Empty directory replaced by link
    empty_d = tmp_path / "dest" / "empty_dir"
    empty_d.mkdir()
    shipped_d = tmp_path / "shipped_dir"
    shipped_d.mkdir()
    (shipped_d / "f.txt").write_text("hi", encoding="utf-8")
    assert (
        _materialise._entry(
            empty_d, shipped_d, overrides, reclaimed, copied_digest=None
        )[0]
        is True
    )

    # _sweep: objects bytes, locks, reachable bytes, prune_unreachable_objects
    assert _sweep._objects_disk_bytes(tmp_path / "no-objects") == 0
    common = tmp_path / "git_common"
    (common / "objects" / "pack").mkdir(parents=True)
    (common / "objects" / "ab").mkdir(parents=True)
    (common / "objects" / "pack" / "pack-1.pack").write_bytes(b"p" * 10_000)
    (common / "objects" / "ab" / "123456").write_bytes(b"l" * 512)
    assert _sweep._objects_disk_bytes(common / "objects") == 10_512
    assert _sweep._dir_has_lock(tmp_path / "missing-dir") is False
    (common / "gc.pid").write_text("123", encoding="utf-8")
    assert _sweep._has_any_lock(common, []) is True
    (common / "gc.pid").unlink()
    (common / "refs" / "heads").mkdir(parents=True)
    (common / "refs" / "heads" / "main.lock").write_text("", encoding="utf-8")
    assert _sweep._has_any_lock(common, []) is True
    (common / "refs" / "heads" / "main.lock").unlink()
    assert _sweep._has_any_lock(common, []) is False

    def _sweep_git_call(_r: Path, *args: str, **_kw: object) -> SimpleNamespace:
        if args[:2] == ("rev-parse", "--git-common-dir"):
            return SimpleNamespace(code=0, stdout=str(common) + "\n")
        if args[:2] == ("rev-list", "--objects"):
            return SimpleNamespace(code=0, stdout="deadbeef path/a\n")
        if args and args[0] == "cat-file":
            return SimpleNamespace(code=0, stdout="1024\n")
        if args[:2] == ("worktree", "list"):
            return SimpleNamespace(code=0, stdout=f"worktree {tmp_path}\n")
        if args and args[0] in ("repack", "prune"):
            return SimpleNamespace(code=0, stdout="")
        return SimpleNamespace(code=1, stdout="")

    monkeypatch.setattr(git, "call", _sweep_git_call)
    monkeypatch.setattr(git, "other_active_leases", lambda *_a, **_kw: False)
    monkeypatch.setattr(_sweep, "CRUFT_MIN_OBJECTS_BYTES", 100)
    monkeypatch.setattr(_sweep, "CRUFT_MIN_UNREACHABLE_BYTES", 100)
    dry = _sweep.prune_unreachable_objects(tmp_path, dry_run=True, cache_dir=tmp_path)
    assert len(dry) == 1 and "would prune" in dry[0]
    done = _sweep.prune_unreachable_objects(tmp_path, dry_run=False, cache_dir=tmp_path)
    assert len(done) == 1 and "pruned" in done[0]


def test_single_shard_planned_leg_honors_pinned_scope_across_image_versions(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """1-shard planned legs honor WORKSHOP_PINNED_SCOPE and OS-family image matching."""
    from livery.workshop import _proved, _quality

    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n', encoding="utf-8"
    )
    run = RunContext(
        forge="github",
        run_id="500",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="1234567890abcdef",
        leg="test-macos-latest-3.14",
    )
    monkeypatch.setenv("WORKSHOP_PINNED_SCOPE", "affected:packages/workshop")
    planned = _quality._planned_scope(tmp_path, run)
    assert planned is not None
    assert planned.scope == "affected"
    assert planned.packages == ("packages/workshop",)

    # _proved_decision uses exact_image=False on 1-shard leg when scope is pinned
    from livery.workshop._shard import ONE

    seen_exact: list[bool] = []
    monkeypatch.setattr(_quality, "_context", lambda **_kw: object())
    step = SimpleNamespace(name="test.pytest", variants=("os", "python"))
    monkeypatch.setattr(_quality, "_candidate_units", lambda _ctx: [(step, "p")])
    monkeypatch.setattr(
        _proved,
        "current_platform",
        lambda _leg="", **_: _proved.Platform("macos-latest", "img-a", "3.14"),
    )
    monkeypatch.setattr(
        _proved,
        "lookup_proved_rows_for_decision",
        lambda _root, **_kw: ({"u": ()}, {}, ""),
    )

    def _fake_decide(_ctx: object, **kw: Any) -> _proved.UnitDecision:
        seen_exact.append(bool(kw["exact_image"]))
        return _proved.UnitDecision(proved=frozenset(), running=())

    monkeypatch.setattr(_proved, "decide_units", _fake_decide)
    assert (
        _quality._proved_decision(tmp_path, run=run, trigger="pull-request", shard=ONE)
        is not None
    )
    monkeypatch.delenv("WORKSHOP_PINNED_SCOPE", raising=False)
    assert (
        _quality._proved_decision(tmp_path, run=run, trigger="pull-request", shard=ONE)
        is not None
    )
    assert seen_exact == [False, True]


def test_the_verdict_reads_the_docs_build_as_a_step_of_a_leg(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """ci.verdict asks for no docs job, since a leg builds the docs."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("docs")
    (tmp_path / "workshop.toml").write_text(
        '[forge]\nkind = "github"\n[workspace]\nextensions = ["docs"]\n',
        encoding="utf-8",
    )
    run = RunContext(
        forge="github",
        run_id="777",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_sha="abcdef1234567890",
    )
    monkeypatch.setattr("livery.workshop._ci_context.run_context", lambda: run)
    forge_run = Run(
        id=777,
        workflow="ci.yml",
        head_sha="abcdef1234567890",
        event="pull_request",
        status="running",
        conclusion="",
    )
    jobs = (
        ForgeJob(id=1, name="plan", status="completed", conclusion="success"),
        ForgeJob(id=2, name="base", status="completed", conclusion="success"),
        ForgeJob(
            id=3,
            name="test (ubuntu-latest, 3.14)",
            status="completed",
            conclusion="success",
        ),
        ForgeJob(id=4, name="gate", status="running", conclusion=""),
    )
    repo: Any = SimpleNamespace(
        checks=SimpleNamespace(
            runs=lambda **_kw: (forge_run,),
            jobs=lambda _id: jobs,
        )
    )
    assert (
        _ci_tasks.verdict_flow(
            repo, needs=("base", "test", "docs"), job="gate", root=tmp_path
        )
        == []
    )


def test_leg_tool_subset_includes_workspace_judges_and_scopes_targets(
    tmp_path: Path,
) -> None:
    """``leg_tool_subset`` includes active judges and scopes per-package targets."""
    from workshop_installed import skip_unless_installed

    skip_unless_installed("conan", "coverage", "nextest", "pytest", "python", "rust")
    (tmp_path / "workshop.toml").write_text(
        "[workspace]\n"
        'package-roots = ["packages"]\n'
        'extensions = ["conan", "coverage", "nextest", "pytest", "python"]\n',
        encoding="utf-8",
    )
    core_rs = tmp_path / "packages" / "core-rs"
    (core_rs / "src").mkdir(parents=True)
    (core_rs / "Cargo.toml").write_text(
        '[package]\nname = "core-rs"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    py_only = tmp_path / "packages" / "py-only"
    (py_only / "src").mkdir(parents=True)
    (py_only / "pyproject.toml").write_text(
        '[project]\nname = "py-only"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    rust_tools, _skip_rust = _ci_generate.leg_tool_subset(
        tmp_path, ("packages/core-rs",)
    )
    assert {"rust", "cargo_nextest", "llvm_tools"} <= set(rust_tools)
    assert "pkgconf" not in rust_tools

    py_tools, _skip_py = _ci_generate.leg_tool_subset(tmp_path, ("packages/py-only",))
    assert "rust" not in py_tools
    assert "cargo_nextest" not in py_tools
    assert "llvm_tools" not in py_tools
    assert "pkgconf" not in py_tools

    build_rust = _ci_generate._package_build_tools(tmp_path, ("packages/core-rs",))
    assert build_rust is not None
    assert "rust" in build_rust[0]
    assert "pkgconf" not in build_rust[0]

    # A tool only steps with ``ci = false`` need is not installed on any leg.
    contract = tmp_path / "workshop.toml"
    contract.write_text(
        contract.read_text(encoding="utf-8") + "\n[phases.test.nextest]\nci = false\n",
        encoding="utf-8",
    )
    without, _skip = _ci_generate.leg_tool_subset(tmp_path, ("packages/core-rs",))
    assert "cargo_nextest" not in without
    assert "rust" in without
