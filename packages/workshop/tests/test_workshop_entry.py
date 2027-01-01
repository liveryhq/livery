"""The entry contract and the per-command reconcile.

The emitted ``setup.sh``, the uv pin derived from the lock, the
rendered workflows' bare spelling, and the reconcile that re-syncs a
venv the lock has moved past. Fallbacks before happy paths
throughout: the refusals, the never-fatal failures, and the inert
states are pinned first.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from workshop_extension_fakes import fake_extensions
from workshop_installed import skip_unless_installed

LOCK = (
    "version = 1\n\n"
    "[[package]]\n"
    'name = "something"\n'
    'version = "1.0.0"\n\n'
    "[[package]]\n"
    'name = "uv"\n'
    'version = "0.12.7"\n\n'
    "[[package]]\n"
    'name = "livery-workshop"\n'
    'version = "0.12.0"\n'
    'source = { registry = "https://pypi.org/simple" }\n'
    'wheels = [{ url = "https://files.pythonhosted.org/'
    'livery_workshop-0.12.0-py3-none-any.whl", hash = "sha256:' + "a" * 64 + '" }]\n'
)

LOCK_WITHOUT_UV = """\
version = 1

[[package]]
name = "something"
version = "1.0.0"
"""


def _contract_root(
    tmp_path: Path, kind: str, *, lock: str = LOCK, listed: str = ""
) -> Path:
    root = tmp_path / f"contract-{kind}"
    root.mkdir(exist_ok=True)
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        f"extensions = [{listed}]\n"
        "\n[forge]\n"
        f'kind = "{kind}"\n'
        'owner = "owner"\n'
        "\n[ci]\n"
        'runners = ["ubuntu-latest"]\n'
        'required-context = "gate"\n'
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "scratch"\nrequires-python = ">=3.11"\n'
    )
    if lock:
        (root / "uv.lock").write_text(lock)
    return root


# --- the pin, fallbacks first ------------------------------------------------


def test_a_workspace_without_a_lock_has_no_pin(tmp_path: Path) -> None:
    from livery.workshop._entry import installer_url, locked_uv_version

    assert locked_uv_version(tmp_path) == ""
    # The unpinned installer is the honest fallback, never an
    # invented version.
    assert installer_url("") == "https://astral.sh/uv/install.sh"


def test_a_lock_without_uv_or_unreadable_has_no_pin(tmp_path: Path) -> None:
    from livery.workshop._entry import locked_uv_version

    (tmp_path / "uv.lock").write_text(LOCK_WITHOUT_UV)
    assert locked_uv_version(tmp_path) == ""
    (tmp_path / "uv.lock").write_text("not = [valid")
    assert locked_uv_version(tmp_path) == ""


def test_the_lock_pin_reaches_script_and_workflows(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate
    from livery.workshop._entry import locked_uv_version

    root = _contract_root(tmp_path, "github")
    # Without toolroom.lock, uv.lock serves as the fallback pin.
    assert locked_uv_version(root) == "0.12.7"
    tool_lock = 'schema = 1\nhosts = ["linux-x64"]\n\n[tools.uv]\nversion = "0.13.12"\n'
    # With toolroom.lock naming uv, it is the single source of truth over uv.lock.
    (root / "toolroom.lock").write_text(tool_lock)
    assert locked_uv_version(root) == "0.13.12"
    files = generate(root)
    assert "https://astral.sh/uv/0.13.12/install.sh" in files["setup.sh"]
    assert "WORKSHOP_UV_VERSION: 0.13.12" in files[".github/workflows/ci.yml"]
    gitlab_root = _contract_root(tmp_path, "gitlab")
    (gitlab_root / "toolroom.lock").write_text(tool_lock)
    gitlab = generate(gitlab_root)[".gitlab-ci.yml"]
    assert "ghcr.io/astral-sh/uv:0.13.12-python" in gitlab
    # Unreadable or uv-less toolroom.lock falls back cleanly without raising.
    (root / "toolroom.lock").write_text("[not valid toml")
    assert locked_uv_version(root) == "0.12.7"
    (root / "toolroom.lock").write_text("schema = 1\nhosts = []\n[tools]\n")
    assert locked_uv_version(root) == "0.12.7"


# --- the rendered workflows -------------------------------------------------


def test_no_rendered_workflow_spells_uv_run(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    for kind in ("github", "gitea", "gitlab"):
        for path, content in generate(_contract_root(tmp_path, kind)).items():
            if path == "setup.sh" or path == "zensical.toml":
                continue
            # Workspace jobs enter through setup.sh and call fm bare; the only
            # permitted `uv run` in a rendered workflow is a static Tier 1
            # isolated invocation (`uv run --no-config ...`).
            scrubbed = content.replace(
                "uv run --no-config --isolated --no-project", ""
            ).replace("uv run --no-config --no-project", "")
            assert "uv run" not in scrubbed, f"{kind}: {path}"
            assert "uv sync" not in content, f"{kind}: {path}"
            assert "tomllib" not in content, f"{kind}: {path}"


def test_every_forge_kind_emits_the_entry_script(tmp_path: Path) -> None:
    from livery.workshop._ci_generate import generate

    for kind in ("github", "gitea", "gitlab"):
        files = generate(_contract_root(tmp_path, kind))
        script = files["setup.sh"]
        assert "Generated by workshop. Edits will be overwritten." in script
        assert "uv sync --project" in script
        assert ".workshop-sync-receipt" in script


def test_the_entry_step_carries_the_vars_beside_the_matrix_python(
    tmp_path: Path,
) -> None:
    # The emission the entry runs materialises the non-secret Actions
    # variables into the shared slot before it reads the cascade, under
    # one env: block with the leg's interpreter, never reading secrets.*.
    import yaml

    from livery.workshop._ci_generate import generate

    root = _contract_root(tmp_path, "gitea")
    (root / ".repo.env").write_text("SOME_KEY=value\n")
    gate = generate(root)[".gitea/workflows/ci.yml"]
    doc = yaml.safe_load(gate)
    enter = next(
        s
        for s in doc["jobs"]["test"]["steps"]
        if s.get("name") == "Enter the workspace"
    )
    assert enter["run"] == "bash setup.sh github"
    assert str(enter["env"]["UV_PYTHON"]) == "3.14"
    assert enter["env"]["RUNG_SOME_KEY"] == "${{ vars.SOME_KEY }}"
    assert "${{ secrets.SOME_KEY }}" not in gate


def test_the_matrix_leg_selects_its_interpreter_through_the_entry(
    tmp_path: Path,
) -> None:
    import yaml

    from livery.workshop._ci_generate import generate

    root = _contract_root(tmp_path, "github")
    (root / "workshop.toml").write_text(
        (root / "workshop.toml").read_text() + 'python-versions = ["3.13", "3.14"]\n'
    )
    gate = generate(root)[".github/workflows/ci.yml"]
    doc = yaml.safe_load(gate)
    enter = next(
        s
        for s in doc["jobs"]["legs"]["steps"]
        if s.get("name") == "Enter the workspace"
    )
    assert enter["env"]["UV_PYTHON"] == "${{ matrix.python }}"
    assert enter["run"] == "bash setup.sh github"


# --- the script itself, driven by bash --------------------------------------


def _find_bash() -> str | None:
    if sys.platform == "win32":
        git_exe = shutil.which("git")
        if git_exe:
            candidate = Path(git_exe).resolve().parent.parent / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
        return None
    return shutil.which("bash")


BASH = _find_bash()


#: An extension declaring a variable in a directory of its own, as a
#: tool whose cache takes one writer at a time does.
DECLARING = """\
[env.ACME_HOME]
value = "{place}/acme"
always = true
doc = "acme's cache takes one writer at a time"
"""


@pytest.fixture
def declaring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The installed extension ``acme.cache``, declaring ``ACME_HOME``; its name."""
    fake_extensions(tmp_path / "fakes", monkeypatch, cache=DECLARING)
    return '"acme.cache"'


def _script_home(tmp_path: Path, listed: str = "") -> tuple[Path, Path, dict[str, str]]:
    """A rendered setup.sh beside a lock, with a stubbed PATH and HOME.

    The root lists *listed*, the extensions whose declared variables the
    script sets.
    """
    from livery.workshop._ci_generate import generate

    root = _contract_root(tmp_path, "github", listed=listed)
    (root / "setup.sh").write_text(
        generate(root)["setup.sh"], encoding="utf-8", newline="\n"
    )
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir(exist_ok=True)
    home = tmp_path / "stub-home"
    home.mkdir(exist_ok=True)
    # A stub sleep so the retry arm costs nothing.
    _stub(bin_dir / "sleep", "#!/bin/sh\nexit 0\n")
    # The full environment, PATH replaced: stubs first, then the
    # system utilities the script needs (dirname, cp). uv itself
    # never lives in /usr/bin or /bin, so the uv-missing arm stays
    # forced. Windows needs the rest of the environment for process
    # creation, so only PATH and HOME are overridden. The job's own
    # directories are the test's, a GitHub job's temp and a GitLab job's
    # checkout, and the declared variable is not inherited: a runner
    # running this suite sets them for its own job.
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    path_dirs = [str(bin_dir), "/usr/bin", "/bin"]
    if sys.platform == "win32" and BASH is not None:
        git_usr_bin = Path(BASH).resolve().parent.parent / "usr" / "bin"
        if git_usr_bin.is_dir():
            path_dirs.append(str(git_usr_bin))
    env = {
        **os.environ,
        "PATH": os.pathsep.join(path_dirs),
        "HOME": str(home),
        "RUNNER_TEMP": str(runner_temp),
        "CI_PROJECT_DIR": str(root),
    }
    env.pop("ACME_HOME", None)
    return root, bin_dir, env


#: Each kind of CI job: how it runs the entry, the variable that names
#: the job's own directory, and the declared home under that directory. A
#: GitLab job sources the script in the shell that runs its later lines.
_CI_JOBS = {
    "github": (("setup.sh", "github"), "RUNNER_TEMP", "acme"),
    "gitlab": (("-c", "source setup.sh gitlab"), "CI_PROJECT_DIR", ".workshop/acme"),
}


def _stub(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


#: The arm a stubbed uv answers `--version` with, at the test lock's pin.
_AT_PIN = 'case "$1" in --version) echo "uv 0.12.7"; exit 0;; esac\n'


def _uv_stub(path: Path, body: str) -> None:
    """A stubbed uv at the pin: *body* follows the shebang and the version arm."""
    shebang, _, rest = body.partition("\n")
    _stub(path, shebang + "\n" + _AT_PIN + rest)


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="the stubbed curl and sh are the POSIX entry's install path",
)
def test_a_failed_uv_install_names_the_network(tmp_path: Path) -> None:
    root, bin_dir, env = _script_home(tmp_path)
    # No uv anywhere, and the installer unreachable.
    _stub(bin_dir / "curl", "#!/bin/sh\nexit 7\n")
    _stub(bin_dir / "sh", f"#!{BASH}\nexit 7\n")
    done = subprocess.run(
        [str(BASH), "setup.sh"], cwd=root, env=env, capture_output=True, text=True
    )
    assert done.returncode == 1
    assert "could not install uv 0.12.7:" in done.stderr
    assert "astral.sh" in done.stderr


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="the stubbed curl and sh are the POSIX entry's install path",
)
def test_a_system_uv_bootstraps_and_an_absent_uv_installs_the_pin_once(
    tmp_path: Path,
) -> None:
    # Any system uv on PATH is used to bootstrap without hitting astral.sh;
    # the entered environment's emission puts the tool store's pinned uv on PATH.
    root, bin_dir, env = _script_home(tmp_path)
    system_calls = tmp_path / "system-calls"
    _stub(
        bin_dir / "uv",
        f'#!/bin/sh\ncase "$1" in --version) echo "uv 0.11.0"; exit 0;; esac\n'
        f'echo "$@" >> "{system_calls}"\nmkdir -p "{root}/.venv"\nexit 0\n',
    )
    curls = tmp_path / "curls"
    _stub(bin_dir / "curl", f'#!/bin/sh\necho "$@" >> "{curls}"\nexit 0\n')
    done = subprocess.run(
        [str(BASH), "setup.sh"], cwd=root, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert not curls.exists()
    syncs = [line for line in system_calls.read_text().splitlines() if "sync" in line]
    assert len(syncs) >= 2

    # Without any uv on PATH, the pinned uv lands under the runner's data
    # directory once and serves every later cold run.
    (bin_dir / "uv").unlink()
    data = tmp_path / "data"
    env["FOOTMAN_DATA_DIR"] = str(data)
    pinned_calls = tmp_path / "pinned-calls"
    _stub(
        bin_dir / "sh",
        f'#!{BASH}\nmkdir -p "$UV_UNMANAGED_INSTALL"\n'
        f"cat > \"$UV_UNMANAGED_INSTALL/uv\" <<'EOF'\n#!/bin/sh\n{_AT_PIN}"
        f'echo "$@" >> "{pinned_calls}"\nmkdir -p "{root}/.venv"\nexit 0\nEOF\n'
        f'chmod +x "$UV_UNMANAGED_INSTALL/uv"\n',
    )
    for _ in range(2):
        done = subprocess.run(
            [str(BASH), "setup.sh"], cwd=root, env=env, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
    assert (data / "uv" / "0.12.7" / "uv").is_file()
    assert len(curls.read_text().splitlines()) == 1
    pinned_syncs = [
        line for line in pinned_calls.read_text().splitlines() if "sync" in line
    ]
    assert len(pinned_syncs) >= 2


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
def test_a_failed_sync_is_named_after_one_retry(tmp_path: Path) -> None:
    root, bin_dir, env = _script_home(tmp_path)
    calls = tmp_path / "uv-calls"
    _uv_stub(
        bin_dir / "uv",
        f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 1\n',
    )
    done = subprocess.run(
        [str(BASH), "setup.sh"], cwd=root, env=env, capture_output=True, text=True
    )
    assert done.returncode == 1
    assert "uv sync failed" in done.stderr
    # The retry arm ran: two sync attempts, not one.
    synced = [line for line in calls.read_text().splitlines() if "sync" in line]
    assert len(synced) == 2


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="the stubbed curl and sh are the POSIX entry's install path",
)
def test_bootstrapped_uv_dir_is_appended_to_github_path(tmp_path: Path) -> None:
    root, bin_dir, env = _script_home(tmp_path)
    data = tmp_path / "data"
    gh_path = tmp_path / "github-path"
    gh_env = tmp_path / "github-env"
    gh_path.write_text("", encoding="utf-8")
    gh_env.write_text("", encoding="utf-8")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    _stub(bin_dir / "curl", "#!/bin/sh\nexit 0\n")
    _stub(
        bin_dir / "sh",
        f'#!{BASH}\nmkdir -p "$UV_UNMANAGED_INSTALL"\n'
        f"cat > \"$UV_UNMANAGED_INSTALL/uv\" <<'EOF'\n#!/bin/sh\n{_AT_PIN}"
        f'mkdir -p "{root}/.venv"\nexit 0\nEOF\n'
        f'chmod +x "$UV_UNMANAGED_INSTALL/uv"\n',
    )
    run_env = {
        **env,
        "FOOTMAN_DATA_DIR": str(data),
        "GITHUB_ACTIONS": "true",
        "GITHUB_PATH": str(gh_path),
        "GITHUB_ENV": str(gh_env),
        "RUNNER_TEMP": str(runner_temp),
    }
    done = subprocess.run(
        [str(BASH), "setup.sh", "github"],
        cwd=root,
        env=run_env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    expected = str(data / "uv" / "0.12.7")
    assert expected in gh_path.read_text(encoding="utf-8").splitlines()


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
@pytest.mark.parametrize("kind", sorted(_CI_JOBS))
def test_a_ci_entry_whose_runner_names_no_job_directory_refuses_naming_it(
    tmp_path: Path, kind: str, declaring: str
) -> None:
    # A job keeps a declared home in a directory of its own; without one
    # the entry stops before any sync could build through a shared home,
    # naming the variable and the extension that declares it.
    entry, variable, _home = _CI_JOBS[kind]
    root, bin_dir, env = _script_home(tmp_path, declaring)
    calls = tmp_path / "uv-calls"
    _uv_stub(bin_dir / "uv", f'#!/bin/sh\necho "$@" >> "{calls}"\nexit 0\n')
    unset = {key: value for key, value in env.items() if key != variable}
    done = subprocess.run(
        [str(BASH), *entry], cwd=root, env=unset, capture_output=True, text=True
    )
    assert done.returncode == 1
    assert (
        f"setup: this job's runner sets no {variable}; acme.cache declares"
        " ACME_HOME in a directory of the job's own"
    ) in done.stderr
    missing = tmp_path / "gone" / "job"
    done = subprocess.run(
        [str(BASH), *entry],
        cwd=root,
        env={**env, variable: str(missing)},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1
    assert (
        f"setup: {variable} names {missing}, which is not a directory;"
        " acme.cache declares ACME_HOME in it"
    ) in done.stderr
    assert not calls.exists()


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
@pytest.mark.parametrize("kind", sorted(_CI_JOBS))
def test_a_ci_entry_with_no_variable_in_a_directory_of_its_own_needs_none(
    tmp_path: Path, kind: str
) -> None:
    # No extension of the set declares a variable that names {place}: the
    # entry asks the runner for no directory of the job's own.
    entry, variable, _home = _CI_JOBS[kind]
    root, bin_dir, env = _script_home(tmp_path)
    calls = tmp_path / "uv-calls"
    _uv_stub(
        bin_dir / "uv",
        f'#!/bin/sh\necho "$@" >> "{calls}"\nmkdir -p "{root}/.venv"\nexit 0\n',
    )
    missing = tmp_path / "gone" / "job"
    done = subprocess.run(
        [str(BASH), *entry],
        cwd=root,
        env={**env, variable: str(missing)},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert "_job_place " not in (root / "setup.sh").read_text().split("_declared()")[1]


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
@pytest.mark.parametrize("kind", sorted(_CI_JOBS))
def test_two_jobs_at_once_on_one_runner_sync_with_two_declared_homes(
    tmp_path: Path, kind: str, declaring: str
) -> None:
    # One runner, two jobs started together, one ACME_HOME the runner
    # sets for both: the declaration says always, so each job's sync
    # runs with the home in the job's own directory.
    entry, variable, under = _CI_JOBS[kind]
    jobs: list[tuple[str, Path, subprocess.Popen[str]]] = []
    for name in ("check", "docs"):
        job = tmp_path / name
        job.mkdir()
        root, bin_dir, env = _script_home(job, declaring)
        calls = job / "uv-calls"
        _uv_stub(
            bin_dir / "uv",
            f'#!/bin/sh\necho "$@ ACME_HOME=$ACME_HOME" >> "{calls}"\n'
            f'mkdir -p "{root}/.venv"\nexit 0\n',
        )
        env["ACME_HOME"] = str(tmp_path / "runner" / "acme")
        started = subprocess.Popen(
            [str(BASH), *entry],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        jobs.append((f"{env[variable]}/{under}", calls, started))
    homes: list[str] = []
    for wanted, calls, started in jobs:
        _, stderr = started.communicate(timeout=60)
        assert started.returncode == 0, stderr
        # The runner's home is named as not used, with the declaration's doc.
        assert (
            f"setup: ACME_HOME is {wanted}, as acme.cache declares it; the"
            f" environment's ACME_HOME, {tmp_path / 'runner' / 'acme'}, is not"
            " used: acme's cache takes one writer at a time"
        ) in stderr
        synced = [
            line for line in calls.read_text().splitlines() if "sync --locked" in line
        ]
        assert synced, calls.read_text()
        home = synced[-1].rpartition("ACME_HOME=")[2]
        assert home == wanted
        homes.append(home)
    assert len(set(homes)) == 2


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
def test_the_happy_path_syncs_locked_records_and_emits(
    tmp_path: Path, declaring: str
) -> None:
    root, bin_dir, env = _script_home(tmp_path, declaring)
    calls = tmp_path / "uv-calls"
    _uv_stub(
        bin_dir / "uv",
        f'#!/bin/sh\necho "$@ ACME_HOME=$ACME_HOME" >> "{calls}"\n'
        f'mkdir -p "{root}/.venv"\nexit 0\n',
    )
    done = subprocess.run(
        [str(BASH), "setup.sh", "github"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    lines = calls.read_text().splitlines()
    assert any("sync" in line and "--locked" in line for line in lines)
    assert any(
        "env.emit posix --github" in line and "--no-sync" in line for line in lines
    )
    receipt = root / ".venv" / ".workshop-sync-receipt"
    assert receipt.read_bytes() == (root / "uv.lock").read_bytes()
    # One job alone: the workshop's sync builds with the declared home
    # under the job's temp, and with no home set by the runner nothing is
    # said.
    synced = [line for line in lines if "sync --locked" in line]
    assert synced[-1].endswith(f"ACME_HOME={tmp_path / 'runner-temp'}/acme")
    assert "ACME_HOME" not in done.stderr


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
def test_a_gitlab_job_alone_syncs_and_keeps_its_declared_home_in_its_shell(
    tmp_path: Path, declaring: str
) -> None:
    # A GitLab job sources the entry, and the same shell runs the job's
    # later lines: the workshop's sync builds with the home in the
    # job's checkout, the shell keeps it after, and the emission is the
    # sourced one, with nothing persisted.
    root, bin_dir, env = _script_home(tmp_path, declaring)
    calls = tmp_path / "uv-calls"
    _uv_stub(
        bin_dir / "uv",
        f'#!/bin/sh\necho "$@ ACME_HOME=$ACME_HOME" >> "{calls}"\n'
        f'mkdir -p "{root}/.venv"\nexit 0\n',
    )
    done = subprocess.run(
        [str(BASH), "-c", 'source setup.sh gitlab && echo "after: $ACME_HOME"'],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    home = f"{root}/.workshop/acme"
    assert done.stdout.splitlines()[-1] == f"after: {home}"
    lines = calls.read_text().splitlines()
    synced = [line for line in lines if "sync --locked" in line]
    assert synced[-1].endswith(f"ACME_HOME={home}")
    assert any("env.emit posix" in line for line in lines)
    assert not any("--github" in line for line in lines)
    assert "ACME_HOME" not in done.stderr


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
def test_a_native_member_is_left_to_the_workshop_sync(tmp_path: Path) -> None:
    """One uv sync leaves a platform-wheel member out; the workshop sync builds it."""
    skip_unless_installed("nanobind")
    from livery.workshop._entry import entry_script, native_members

    root, bin_dir, env = _script_home(tmp_path)
    (root / "workshop.toml").write_text('[workspace]\nextensions = ["nanobind"]\n')
    assert native_members(root) == ()
    member = root / "packages" / "ext"
    member.mkdir(parents=True)
    (member / "workshop.toml").write_text('name = "acme-ext"\n')
    (member / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["scikit-build-core>=0.10", "nanobind>=2.5"]\n'
        'build-backend = "scikit_build_core.build"\n\n'
        '[project]\nname = "acme-ext"\n'
    )
    (member / "CMakeLists.txt").write_text("project(ext)\n")
    assert native_members(root) == ("acme-ext",)
    (root / "setup.sh").write_text(entry_script(root), encoding="utf-8", newline="\n")
    calls = tmp_path / "uv-calls"
    _uv_stub(
        bin_dir / "uv",
        f'#!/bin/sh\necho "$@" >> "{calls}"\nmkdir -p "{root}/.venv"\nexit 0\n',
    )
    done = subprocess.run(
        [str(BASH), "setup.sh", "github"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    lines = calls.read_text().splitlines()
    syncs = [line for line in lines if line.startswith("sync ")]
    assert len(syncs) == 1
    assert "--no-install-package acme-ext" in syncs[0]

    def step(line: str) -> str:
        if line.startswith("sync "):
            return "sync"
        for tag in ("sync --locked", "env.emit posix --github", "env.emit posix"):
            if tag in line:
                return tag
        return ""

    # The workshop's own sync runs in the mode that changes nothing a
    # commit holds, after the bootstrap sync; the emission is one call
    # that enters this shell and persists for the steps after. No uv
    # sync follows the workshop's: it installed the native member.
    order = [tag for tag in map(step, lines) if tag]
    assert order == ["sync", "sync --locked", "env.emit posix --github"]


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
def test_sourcing_the_entry_enters_without_persisting(
    tmp_path: Path, declaring: str
) -> None:
    from livery.workshop._entry import entry_script

    root, bin_dir, env = _script_home(tmp_path, declaring)
    (root / "setup.sh").write_text(entry_script(root), encoding="utf-8", newline="\n")
    calls = tmp_path / "uv-calls"
    _uv_stub(
        bin_dir / "uv",
        f'#!/bin/sh\necho "$@" >> "{calls}"\nmkdir -p "{root}/.venv"\nexit 0\n',
    )
    done = subprocess.run(
        [str(BASH), "setup.sh"], cwd=root, env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    lines = calls.read_text().splitlines()
    assert any(line.endswith("env.emit posix") for line in lines)
    assert not any("--github" in line for line in lines)
    # A person's shell gets no declared home placed, whatever job
    # variables it happens to hold.
    done = subprocess.run(
        [str(BASH), "-c", 'source setup.sh && echo "after: ${ACME_HOME-unset}"'],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == "after: unset"


# --- the hook's record of installed code, fallbacks first ------------------


def _venv_site(root: Path, *dists: str) -> Path:
    site = root / ".venv" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True, exist_ok=True)
    for previous in site.glob("*.dist-info"):
        shutil.rmtree(previous)
    for dist in dists:
        (site / f"{dist}.dist-info").mkdir()
    return site


def test_a_sync_that_rewrites_entry_points_at_the_same_version_is_a_change(
    tmp_path: Path,
) -> None:
    # An editable member re-installed at the same version keeps its
    # dist-info's name, and new entry points are a change all the same:
    # the process mounted the old ones.
    from livery.workshop import _reconcile

    site = _venv_site(tmp_path, "member-1.0.0", "other-2.0.0")
    points = site / "member-1.0.0.dist-info" / "entry_points.txt"
    points.write_text("[workshop.extensions]\nmember = member._extension\n")
    before = _reconcile.installed_distributions(tmp_path)
    points.write_text("[workshop.extensions]\nmember = member\n")
    after = _reconcile.installed_distributions(tmp_path)
    assert before["other-2.0.0.dist-info"] == after["other-2.0.0.dist-info"] == ""
    assert before["member-1.0.0.dist-info"] != after["member-1.0.0.dist-info"]


def test_record_receipt_writes_both_receipts(tmp_path: Path) -> None:
    from livery.workshop import _reconcile

    # The lock as bytes: the receipt is the lock's bytes, and a text-mode
    # write would give the lock Windows line ends the receipt then keeps.
    (tmp_path / "uv.lock").write_bytes(LOCK.encode())
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "ws"\n')
    _venv_site(tmp_path, "something-1.0.0")
    _reconcile.record_receipt(tmp_path)
    assert _reconcile.receipt_path(tmp_path).read_bytes() == LOCK.encode()
    manifests = _reconcile.manifests_receipt_path(tmp_path)
    assert manifests.read_text("utf-8") == _reconcile.manifests_digest(tmp_path)


def test_the_rerun_guard_refuses_a_second_lap_for_one_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop import _reconcile

    monkeypatch.setenv("WORKSHOP_RECONCILE_REEXEC", "moved,synced")
    monkeypatch.setattr(os, "execve", lambda *a: pytest.fail("exec despite the guard"))
    _reconcile._reexec(tmp_path, _reconcile.SYNCED)
    assert (
        "already re-ran once because the environment synced" in capsys.readouterr().err
    )
    # Another cause re-runs once more: a sync that moved the checkout
    # mounts the extensions it installed.
    if sys.platform == "win32":
        pytest.skip("posix exec shape; the windows arm waits and forwards")
    monkeypatch.setattr(shutil, "which", lambda name: "/stub/uv")
    seen: list[dict[str, str]] = []
    monkeypatch.setattr(os, "execve", lambda path, argv, env: seen.append(dict(env)))
    _reconcile._reexec(tmp_path, _reconcile.INSTALLED)
    (handed_on,) = seen
    assert handed_on["WORKSHOP_RECONCILE_REEXEC"] == "installed,moved,synced"


def test_a_missing_uv_degrades_the_rerun_to_a_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from livery.workshop import _reconcile

    monkeypatch.delenv("WORKSHOP_RECONCILE_REEXEC", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(
        os, "execve", lambda *a: pytest.fail("exec without a uv to run")
    )
    _reconcile._reexec(tmp_path, _reconcile.SYNCED)
    assert "continuing on the loaded code" in capsys.readouterr().err


def test_the_rerun_hands_the_guard_on_and_writes_none_of_it_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replacement gets the guard in its environment, not this process.

    An ambient environment write is a footman note, and the note is
    judged at the task's boundary, which an exec never reaches. So
    the wall that catches this everywhere else cannot catch it here,
    and the shape has to be right rather than caught.
    """
    from livery.workshop import _reconcile

    monkeypatch.delenv("WORKSHOP_RECONCILE_REEXEC", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/stub/uv")
    monkeypatch.setattr(sys, "argv", ["/somewhere/.venv/bin/fm", "check", "--affected"])
    seen: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        os,
        "execve",
        lambda path, argv, env: seen.append((path, list(argv), dict(env))),
    )
    if sys.platform == "win32":
        pytest.skip("posix exec shape; the windows arm waits and forwards")
    _reconcile._reexec(tmp_path, _reconcile.SYNCED)
    ((path, argv, handed_on),) = seen
    assert path == "/stub/uv"
    assert argv[:5] == ["/stub/uv", "run", "--project", str(tmp_path), "--no-sync"]
    assert argv[-2:] == ["check", "--affected"]
    assert handed_on["WORKSHOP_RECONCILE_REEXEC"] == "synced"
    assert handed_on["PATH"] == os.environ["PATH"]  # extended, not replaced
    assert "WORKSHOP_RECONCILE_REEXEC" not in os.environ


def test_the_rerun_drops_leading_directory_flags_already_applied_by_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Post-chdir re-exec drops leading `-C`/`--directory` flags.

    Forwarding a relative directory flag after footman already chdir'd
    into it re-applies the relative path from inside the target directory.
    """
    from livery.workshop import _reconcile

    assert _reconcile._without_directory(
        ["-C=.claude/worktrees/wt", "sync", "--offline"]
    ) == ["sync", "--offline"]
    assert _reconcile._without_directory(
        ["--quiet", "--directory=.claude/worktrees/wt", "check", "--affected"]
    ) == ["--quiet", "check", "--affected"]
    assert _reconcile._without_directory(
        ["-C", ".claude/worktrees/wt", "--directory", "other", "sync"]
    ) == ["sync"]
    # Task-level flags after the task name or `--` stay intact.
    assert _reconcile._without_directory(
        ["-C=wt", "sync", "-C=keep", "--directory=also-keep"]
    ) == ["sync", "-C=keep", "--directory=also-keep"]
    assert _reconcile._without_directory(["--", "-C=keep"]) == ["--", "-C=keep"]
    assert _reconcile._without_directory(["--quiet", "-C=wt"]) == ["--quiet"]

    if sys.platform == "win32":
        pytest.skip("posix exec shape; _without_directory itself is verified above")
    monkeypatch.delenv("WORKSHOP_RECONCILE_REEXEC", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/stub/uv")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "/somewhere/.venv/bin/fm",
            "--quiet",
            "-C=.claude/worktrees/wt",
            "sync",
            "--offline",
        ],
    )
    seen: list[list[str]] = []
    monkeypatch.setattr(os, "execve", lambda path, argv, env: seen.append(list(argv)))
    _reconcile._reexec(tmp_path, _reconcile.INSTALLED)
    (argv,) = seen
    assert argv[:5] == ["/stub/uv", "run", "--project", str(tmp_path), "--no-sync"]
    assert argv[6:] == ["--quiet", "sync", "--offline"]


def test_a_profiled_rerun_hands_its_trace_on_with_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever a plugin hands on rides in the replacement's environment.

    An exec runs no exit handler, so state worth keeping dies with the
    process unless the replacement is told where to find it. The verb asks
    footman, not a plugin: what subscribes to the moment is none of its
    business. Both arms build one environment, so pinning the exec's is
    pinning the wait's too.
    """
    import contextlib

    import livery.footman as footman
    from livery.workshop import _reconcile

    if sys.platform == "win32":
        pytest.skip("posix exec shape; the windows arm waits and forwards")
    monkeypatch.delenv("WORKSHOP_RECONCILE_REEXEC", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/stub/uv")
    monkeypatch.setattr(sys, "argv", ["fm", "sync"])

    def _handing_off() -> contextlib.AbstractContextManager[dict[str, str]]:
        return contextlib.nullcontext({"FM_PROFILE_HANDOFF": str(tmp_path / "box")})

    monkeypatch.setattr(footman, "handing_off", _handing_off)
    seen: list[dict[str, str]] = []
    monkeypatch.setattr(os, "execve", lambda path, argv, env: seen.append(dict(env)))
    _reconcile._reexec(tmp_path, _reconcile.MOVED)
    (handed_on,) = seen
    assert handed_on["FM_PROFILE_HANDOFF"] == str(tmp_path / "box")
    assert handed_on["WORKSHOP_RECONCILE_REEXEC"] == "moved"
    assert "FM_PROFILE_HANDOFF" not in os.environ


def test_the_windows_arm_hands_the_guard_on_and_forwards_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows has no exec, so it waits; the guard rides the same way."""
    import subprocess

    from livery.workshop import _reconcile

    monkeypatch.delenv("WORKSHOP_RECONCILE_REEXEC", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/stub/uv")
    monkeypatch.setattr(sys, "argv", ["fm", "check"])
    monkeypatch.setattr(sys, "platform", "win32")
    seen: list[dict[str, str]] = []

    # The signature is the call's own, so a change to either side of
    # the handoff is a type error rather than a stub quietly agreeing.
    def _waited(
        cmd: list[str], *, check: bool, env: dict[str, str]
    ) -> subprocess.CompletedProcess[bytes]:
        assert not check  # the caller reads the code itself
        seen.append(dict(env))
        return subprocess.CompletedProcess(cmd, 3)

    monkeypatch.setattr(subprocess, "run", _waited)
    with pytest.raises(SystemExit) as exited:
        _reconcile._reexec(tmp_path, _reconcile.SYNCED)
    assert exited.value.code == 3
    (handed_on,) = seen
    assert handed_on["WORKSHOP_RECONCILE_REEXEC"] == "synced"
    assert "WORKSHOP_RECONCILE_REEXEC" not in os.environ


def test_only_the_runner_process_runs_the_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from livery.workshop._reconcile import is_cli_process

    # pytest, the refresh child, and an empty argv all stay inert.
    monkeypatch.setattr(sys, "argv", ["/usr/bin/pytest"])
    assert is_cli_process() is False
    monkeypatch.setattr(sys, "argv", ["-c"])
    assert is_cli_process() is False
    monkeypatch.setattr(sys, "argv", [])
    assert is_cli_process() is False
    monkeypatch.setattr(sys, "argv", ["/somewhere/.venv/bin/fm", "check"])
    assert is_cli_process() is True


def test_record_receipt_is_silent_without_a_venv(tmp_path: Path) -> None:
    from livery.workshop._reconcile import receipt_path, record_receipt

    (tmp_path / "uv.lock").write_text(LOCK)
    record_receipt(tmp_path)  # no venv: nothing to record, no raise
    assert not receipt_path(tmp_path).is_file()
    (tmp_path / ".venv").mkdir()
    record_receipt(tmp_path)
    assert receipt_path(tmp_path).read_bytes() == (tmp_path / "uv.lock").read_bytes()


# --- the emission's venv path, per platform ---------------------------------


def test_the_emission_names_the_platform_bin_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._env_tasks import venv_bin

    monkeypatch.setattr(sys, "platform", "win32")
    assert venv_bin(tmp_path).name == "Scripts"
    monkeypatch.setattr(sys, "platform", "darwin")
    assert venv_bin(tmp_path).name == "bin"


def test_the_entry_holds_each_declared_variable_rendered_from_its_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fallback first: a plain value is set in every mode, and the
    # environment's value wins without always.
    from livery.workshop._entry import entry_script

    fake_extensions(
        tmp_path / "fakes",
        monkeypatch,
        cache=DECLARING,
        plain='[env.ACME_MODE]\nvalue = "quiet $HOME"\ndoc = "how acme reports"\n',
    )
    root = _contract_root(tmp_path, "github", listed='"acme.cache", "acme.plain"')
    script = entry_script(root)
    github = script.index(
        '    _job_place RUNNER_TEMP "${RUNNER_TEMP:-}" ACME_HOME acme.cache \\\n'
    )
    gitlab = script.index(
        '    _job_place CI_PROJECT_DIR "${CI_PROJECT_DIR:-}" ACME_HOME acme.cache \\\n'
    )
    assert '    _place="$RUNNER_TEMP"\n' in script
    assert '    _place="$CI_PROJECT_DIR/.workshop"\n' in script
    declared = script.index(
        '[ -z "$_place" ] || _declared ACME_HOME "$_place"/acme always acme.cache'
        """ 'acme'"'"'s cache takes one writer at a time'\n"""
    )
    plain = script.index(
        "_declared ACME_MODE 'quiet $HOME' '' acme.plain 'how acme reports'\n"
    )
    sync = script.index("uv sync --project")
    assert github < gitlab < declared < sync and plain < sync
    if BASH is None:
        return
    # Run as a person's shell sources it: the plain value is set where the
    # environment has none, and the environment's value wins otherwise;
    # the value naming a directory of its own is not set off a CI job.
    shown = 'echo "$ACME_MODE|${ACME_HOME-unset}"'
    prelude = script.split("# Any uv on PATH bootstraps")[0]
    (tmp_path / "prelude.sh").write_text(
        prelude + shown + "\n", encoding="utf-8", newline="\n"
    )
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("ACME_")
    }
    done = subprocess.run(
        [str(BASH), str(tmp_path / "prelude.sh")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "quiet $HOME|unset", done.stderr
    done = subprocess.run(
        [str(BASH), str(tmp_path / "prelude.sh")],
        env={**env, "ACME_MODE": "loud"},
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "loud|unset", done.stderr


def test_the_entry_expands_devnull_per_host_only_when_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._entry import entry_script

    # Without {devnull}, setup.sh emits no _devnull helper.
    plain_base = tmp_path / "no-devnull"
    plain_base.mkdir()
    plain_root = _contract_root(plain_base, "github")
    assert "_devnull" not in entry_script(plain_root)

    fake_extensions(
        tmp_path / "fakes",
        monkeypatch,
        sink='[env.ACME_SINK]\nvalue = "{devnull}"\ndoc = "null sink"\n',
    )
    sink_base = tmp_path / "with-devnull"
    sink_base.mkdir()
    root = _contract_root(sink_base, "github", listed='"acme.sink"')
    script = entry_script(root)
    assert (
        'case "${OSTYPE:-}" in msys*|cygwin*|win32*) _devnull=NUL ;;'
        " *) _devnull=/dev/null ;; esac\n" in script
    )
    assert "_declared ACME_SINK \"$_devnull\" '' acme.sink 'null sink'\n" in script
    if BASH is None:
        return
    prelude = script.split("# Any uv on PATH bootstraps")[0]
    (tmp_path / "sink-prelude.sh").write_text(
        prelude + 'echo "$ACME_SINK"\n', encoding="utf-8", newline="\n"
    )
    env = {key: value for key, value in os.environ.items() if key != "ACME_SINK"}
    posix = subprocess.run(
        [str(BASH), str(tmp_path / "sink-prelude.sh")],
        env={**env, "OSTYPE": "linux-gnu"},
        capture_output=True,
        text=True,
    )
    assert posix.stdout.strip() == "/dev/null", posix.stderr
    msys = subprocess.run(
        [str(BASH), str(tmp_path / "sink-prelude.sh")],
        env={**env, "OSTYPE": "msys"},
        capture_output=True,
        text=True,
    )
    assert msys.stdout.strip() == "NUL", msys.stderr


def test_the_entry_places_the_uv_cache_before_its_sync_on_a_github_job(
    tmp_path: Path,
) -> None:
    # The export precedes the sync so the sync links wheels from the
    # working drive, and it is conditional on the github mode, so a
    # sourced shell places nothing.
    from livery.footman import _paths  # pyright: ignore[reportPrivateUsage]
    from livery.workshop._entry import entry_script

    script = entry_script(tmp_path)
    data_var = _paths.env_var("DATA_DIR")
    placed = script.index('UV_CACHE_DIR="${UV_CACHE_DIR:-$RUNNER_TEMP/uv-cache}"')
    assert 'if [ "${1:-}" = github ]; then' in script
    # A placement the job already carries stands; the temp is the fallback.
    assert f'{data_var}="${{{data_var}:-$RUNNER_TEMP/footman}}"' in script
    assert 'elif [ "${1:-}" = gitlab ]; then' in script
    assert placed < script.index("uv sync --project")
    assert script.index(f'{data_var}="') < script.index(
        'sync --locked "${_ci_sync_args[@]}" >&2'
    )
    assert script.count(f"export UV_CACHE_DIR {data_var}\n") == 1
    assert "__DATA_DIR_VAR__" not in script


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
def test_entry_propagates_env_emit_failure_and_guards_empty_runner_temp(
    tmp_path: Path,
) -> None:
    root, bin_dir, env = _script_home(tmp_path)
    calls = tmp_path / "uv-calls"
    _uv_stub(
        bin_dir / "uv",
        f'#!/bin/sh\necho "$@ UV_CACHE_DIR=${{UV_CACHE_DIR-unset}}" >> "{calls}"\n'
        'case "$*" in *"env.emit"*) echo "emit boom" >&2; exit 1 ;; esac\n'
        f'mkdir -p "{root}/.venv"\nexit 0\n',
    )
    env_no_temp = {
        k: v for k, v in env.items() if k not in ("RUNNER_TEMP", "UV_CACHE_DIR")
    }
    done = subprocess.run(
        [str(BASH), "setup.sh", "github"],
        cwd=root,
        env=env_no_temp,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1
    assert "env.emit posix --github failed" in done.stderr
    # With RUNNER_TEMP unset, UV_CACHE_DIR must not become "/uv-cache".
    assert all(
        "UV_CACHE_DIR=/uv-cache" not in line for line in calls.read_text().splitlines()
    )


@pytest.mark.skipif(BASH is None, reason="no bash on this machine")
def test_entry_windows_github_exports_refs_temp_and_conan_home(
    tmp_path: Path,
) -> None:
    from workshop_installed import skip_unless_installed

    skip_unless_installed("conan")
    from livery.workshop._entry import entry_script

    root, bin_dir, env = _script_home(tmp_path)
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "acme"\nextensions = ["conan", "cpp"]\n'
        '[forge]\nkind = "github"\n',
        encoding="utf-8",
    )
    (root / "setup.sh").write_text(entry_script(root), encoding="utf-8")
    runner_temp = tmp_path / "refs-temp"
    runner_temp.mkdir()
    gh_env = tmp_path / "github_env"
    gh_env.write_text("", encoding="utf-8")
    captured = tmp_path / "captured-env"
    fsutil_calls = tmp_path / "fsutil-calls"
    _uv_stub(
        bin_dir / "fsutil",
        f'#!/bin/sh\necho "$@" >> "{fsutil_calls}"\nexit 1\n',
    )
    _uv_stub(
        bin_dir / "uv",
        "#!/bin/sh\n"
        'echo "TMP=${TMP:-} TEMP=${TEMP:-} TMPDIR=${TMPDIR:-}'
        f' CONAN_HOME=${{CONAN_HOME:-}}" >> "{captured}"\n'
        'case "$*" in *"env.emit"*) echo ":"; exit 0 ;; esac\n'
        f'mkdir -p "{root}/.venv"\nexit 0\n',
    )
    win_env = {
        **env,
        "RUNNER_OS": "Windows",
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(gh_env),
    }
    win_env.pop("CONAN_HOME", None)
    done = subprocess.run(
        [str(BASH), "setup.sh", "github"],
        cwd=root,
        env=win_env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert (runner_temp / "tmp").is_dir()
    # The script joins with "/", which Windows accepts beside its own separator.
    first_line = captured.read_text(encoding="utf-8").splitlines()[0]
    first_call = first_line.replace("\\", "/")
    temp = runner_temp.as_posix()
    assert f"TMP={temp}/tmp" in first_call
    assert f"TEMP={temp}/tmp" in first_call
    assert f"TMPDIR={temp}/tmp" in first_call
    assert f"CONAN_HOME={temp}/conan" in first_call
