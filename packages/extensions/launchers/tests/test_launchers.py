"""The launchers extension: unlisted it does nothing; listed, it renders launchers."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from livery.extensions.launchers import _render

CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)

ALL_LAUNCHERS = (
    "setup.ps1",
    "shell-pwsh.bat",
    "shell-bash.bat",
    "vscode.bat",
    "shell.command",
    "vscode.command",
    "shell.sh",
    "vscode.sh",
)

POSIX_EXECUTABLES = (
    "shell.command",
    "vscode.command",
    "shell.sh",
    "vscode.sh",
)


def _workspace(root: Path, extensions: str, extra: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT + f"extensions = {extensions}\n{extra}", encoding="utf-8"
    )
    return root


def test_unlisted_delivers_nothing_and_listed_delivers_all_launchers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as footman_registry
    from livery.workshop import _steps as registry
    from livery.workshop._extensions import mount_extensions
    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "ws", "[]")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    state = registry.snapshot()
    try:
        with footman_registry.capture():
            assert mount_extensions(root) == ()
        deliver(root)
        for name in ALL_LAUNCHERS:
            assert not (root / name).exists()

        # Listing launchers renders all 8 root files and marks POSIX scripts +x.
        (root / "workshop.toml").write_text(
            CONTRACT + 'extensions = ["launchers"]\n', encoding="utf-8"
        )
        with footman_registry.capture():
            mount_extensions(root)
        deliver(root)
        for name in ALL_LAUNCHERS:
            assert (root / name).is_file(), name
        if sys.platform != "win32":
            for name in POSIX_EXECUTABLES:
                mode = (root / name).stat().st_mode
                assert mode & stat.S_IXUSR, name
            # Stripping +x on an already-matching file is repaired on re-deliver.
            target = root / "shell.command"
            target.chmod(0o644)
            assert not (target.stat().st_mode & stat.S_IXUSR)
            deliver(root)
            assert target.stat().st_mode & stat.S_IXUSR
            # Updating a previously delivered executable keeps +x.
            (root / "workshop.toml").write_text(
                CONTRACT.replace('"acme"', '"beta"') + 'extensions = ["launchers"]\n',
                encoding="utf-8",
            )
            deliver(root)
            assert target.stat().st_mode & stat.S_IXUSR

        # Removing launchers withdraws all unedited launcher files.
        (root / "workshop.toml").write_text(
            CONTRACT + "extensions = []\n", encoding="utf-8"
        )
        deliver(root)
        for name in ALL_LAUNCHERS:
            assert not (root / name).exists(), name
    finally:
        registry.restore(state)


def test_contract_filters_platforms_targets_and_setup_ps1(tmp_path: Path) -> None:
    from livery.workshop._shipped_files import deliver

    root = _workspace(
        tmp_path / "filtered",
        '["launchers"]',
        (
            "\n[launchers]\n"
            'platforms = ["windows", "macos"]\n'
            'targets = ["vscode"]\n'
            "setup-ps1 = false\n"
        ),
    )
    deliver(root)
    assert (root / "vscode.bat").is_file()
    assert (root / "vscode.command").is_file()
    for absent in (
        "setup.ps1",
        "shell-pwsh.bat",
        "shell-bash.bat",
        "shell.command",
        "shell.sh",
        "vscode.sh",
    ):
        assert not (root / absent).exists(), absent
    # When setup-ps1 = false, vscode.bat enters directly via env.emit pwsh.
    vscode_text = (root / "vscode.bat").read_text(encoding="utf-8")
    assert "env.emit pwsh" in vscode_text
    assert "setup.ps1" not in vscode_text

    # shell-pwsh.bat without setup.ps1 also falls back directly to env.emit pwsh.
    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["launchers"]\n'
        + '[launchers]\nplatforms = ["windows"]\ntargets = ["shell"]\n'
        + "setup-ps1 = false\n",
        encoding="utf-8",
    )
    pwsh_bat = _render.shell_pwsh_bat(root)
    assert pwsh_bat is not None
    assert "env.emit pwsh" in pwsh_bat
    assert "setup.ps1" not in pwsh_bat
    # Disabled platforms/targets return None directly.
    assert _render.setup_ps1(root) is None
    assert _render.vscode_bat(root) is None
    assert _render.shell_command(root) is None
    assert _render.vscode_command(root) is None
    assert _render.shell_sh(root) is None
    assert _render.vscode_sh(root) is None

    # Linux-only disables shell-bash.bat and shell-pwsh.bat.
    (root / "workshop.toml").write_text(
        CONTRACT
        + 'extensions = ["launchers"]\n'
        + '[launchers]\nplatforms = ["linux"]\n',
        encoding="utf-8",
    )
    assert _render.shell_pwsh_bat(root) is None
    assert _render.shell_bash_bat(root) is None


def test_setup_ps1_pins_uv_skips_native_members_and_emits_declared_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._declaration import DeclaredVariable
    from livery.workshop._packages import Package

    # Unpinned workspace (no toolroom.lock or uv.lock).
    root = _workspace(tmp_path / "unpinned", '["launchers"]')
    unpinned = _render.setup_ps1(root)
    assert unpinned is not None
    assert "https://astral.sh/uv/install.ps1" in unpinned
    assert "$_pin = ''" in unpinned

    # Fallback to uv.lock when toolroom.lock does not exist.
    (root / "uv.lock").write_text(
        '[[package]]\nname = "uv"\nversion = "0.9.1"\n', encoding="utf-8"
    )
    from_uv_lock = _render.setup_ps1(root)
    assert from_uv_lock is not None
    assert "https://astral.sh/uv/0.9.1/install.ps1" in from_uv_lock

    # uv.lock without a uv entry falls back to unpinned.
    (root / "uv.lock").write_text(
        '[[package]]\nname = "pytest"\nversion = "9.0.0"\n', encoding="utf-8"
    )
    assert _render._locked_uv_version(root) == ""

    # toolroom.lock wins over uv.lock, and native members + declared vars render.
    (root / "toolroom.lock").write_text(
        '[tools.uv]\nversion = "0.13.12"\n', encoding="utf-8"
    )
    (root / "packages").mkdir()
    pkg = Package(
        directory=root / "packages" / "native",
        path="packages/native",
        name="acme-native",
        depends=(),
        extensions=("python",),
    )
    other_pkg = Package(
        directory=root / "packages" / "pure",
        path="packages/pure",
        name="acme-pure",
        depends=(),
        extensions=("python",),
    )
    monkeypatch.setattr(_render, "answer", lambda _r, _q: {"packages/native": "wheels"})
    monkeypatch.setattr(_render, "discover_packages", lambda _r: (pkg, other_pkg))
    monkeypatch.setattr(
        _render,
        "workspace_variables",
        lambda _r: (
            DeclaredVariable(
                name="KEEP_DEFAULT",
                value="v1",
                doc="default var",
                always=False,
                extension="acme",
            ),
            DeclaredVariable(
                name="FORCE_VAL",
                value="it's-forced",
                doc="always var",
                always=True,
                extension="acme",
            ),
            DeclaredVariable(
                name="JOB_SCOPED",
                value="{place}/cache",
                doc="placed var",
                always=True,
                extension="acme",
            ),
            DeclaredVariable(
                name="NULL_SINK",
                value="{devnull}",
                doc="sink",
                always=False,
                extension="acme",
            ),
        ),
    )
    pinned = _render.setup_ps1(root)
    assert pinned is not None
    assert "https://astral.sh/uv/0.13.12/install.ps1" in pinned
    assert "'--no-install-package', 'acme-native'" in pinned
    assert "if (-not $env:KEEP_DEFAULT) { $env:KEEP_DEFAULT = 'v1' }" in pinned
    assert "$env:FORCE_VAL = 'it''s-forced'" in pinned
    assert "if (-not $env:NULL_SINK) { $env:NULL_SINK = 'NUL' }" in pinned
    assert "JOB_SCOPED" not in pinned

    # Empty JOB_BUILT_MEMBERS with a packages/ directory renders empty native args.
    monkeypatch.setattr(_render, "answer", lambda _r, _q: {})
    assert _render._native_members(root) == ()

    # toolroom.lock without tools.uv or without [tools] falls back cleanly.
    (root / "toolroom.lock").write_text("[tools.ruff]\nversion = '0.1'\n")
    assert _render._locked_uv_version(root) == ""
    (root / "toolroom.lock").write_text("schema = 1\n")
    assert _render._locked_uv_version(root) == ""


def test_windows_batch_launchers_cover_pwsh_fallback_and_git_bash(
    tmp_path: Path,
) -> None:
    root = _workspace(tmp_path / "win", '["launchers"]')

    ps1 = _render.setup_ps1(root)
    assert ps1 is not None
    assert "XDG_DATA_HOME" in ps1
    assert "'.local'" in ps1 and "'share'" in ps1
    assert "LOCALAPPDATA" not in ps1

    pwsh_bat = _render.shell_pwsh_bat(root)
    assert pwsh_bat is not None
    assert "where pwsh.exe" in pwsh_bat
    assert "where powershell.exe" in pwsh_bat
    assert "where wt.exe" in pwsh_bat
    assert "LIVERY_LAUNCHER_ROOT" in pwsh_bat
    assert "setup.ps1" in pwsh_bat
    assert "[char]10" in pwsh_bat
    assert '"`n"' not in pwsh_bat
    # Windows Terminal parses `;` as a subcommand separator unless escaped.
    wt_line = next(line for line in pwsh_bat.splitlines() if r"\;" in line)
    fallback_line = next(
        line
        for line in pwsh_bat.splitlines()
        if "-Command " in line and r"\;" not in line
    )
    assert "Set-Location" in wt_line
    assert "Set-Location" in fallback_line

    bash_bat = _render.shell_bash_bat(root)
    assert bash_bat is not None
    assert "CLAUDE_CODE_GIT_BASH_PATH" in bash_bat
    assert "CHERE_INVOKING=1" in bash_bat
    assert "where git.exe" in bash_bat
    assert r"Git\bin\bash.exe" in bash_bat
    assert "System32" not in bash_bat
    assert "source ./setup.sh" in bash_bat
    assert "IFS=; cd -- $LIVERY_LAUNCHER_ROOT" in bash_bat
    assert 'cd "$LIVERY_LAUNCHER_ROOT"' not in bash_bat
    assert r"IFS=\;" in bash_bat

    vscode_bat = _render.vscode_bat(root)
    assert vscode_bat is not None
    assert "where pwsh.exe" in vscode_bat
    assert "where powershell.exe" in vscode_bat
    assert "Microsoft VS Code" in vscode_bat
    assert "setup.ps1" in vscode_bat

    # setup-ps1 = false in vscode.bat and shell-pwsh.bat also avoids nested quotes.
    (root / "workshop.toml").write_text(
        CONTRACT + 'extensions = ["launchers"]\n[launchers]\nsetup-ps1 = false\n',
        encoding="utf-8",
    )
    vscode_no_ps1 = _render.vscode_bat(root)
    assert vscode_no_ps1 is not None
    assert "[char]10" in vscode_no_ps1
    assert '"`n"' not in vscode_no_ps1
    pwsh_no_ps1 = _render.shell_pwsh_bat(root)
    assert pwsh_no_ps1 is not None
    assert "[char]10" in pwsh_no_ps1
    assert '"`n"' not in pwsh_no_ps1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch execution test")
def test_windows_launchers_execute_with_spaces_in_checkout_path(
    tmp_path: Path,
) -> None:
    import re

    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "my checkout", '["launchers"]')
    deliver(root)

    marker = tmp_path / "marker.txt"
    (root / "setup.ps1").write_text(
        f"Set-Content -LiteralPath '{marker}' -Value ((Get-Location).Path + '|ps1')\n",
        encoding="utf-8",
    )
    (root / "setup.sh").write_text(
        f'printf "%s|sh\\n" "$(pwd -W)" > "{marker.as_posix()}"\nreturn 0\n',
        encoding="utf-8",
    )

    # Extract the unescaped fallback -Command payload from shell-pwsh.bat and
    # execute it (without -NoExit) under both pwsh.exe and powershell.exe.
    pwsh_bat = (root / "shell-pwsh.bat").read_text(encoding="utf-8")
    pwsh_match = re.search(r'-Command "([^"\r\n]+)"', pwsh_bat.split(") else (")[1])
    assert pwsh_match is not None
    ps_payload = pwsh_match.group(1)
    env = {**os.environ, "LIVERY_LAUNCHER_ROOT": str(root)}
    for shell_exe in ("pwsh.exe", "powershell.exe"):
        exe = shutil.which(shell_exe)
        if exe is None:
            continue
        marker.unlink(missing_ok=True)
        cmd_line = (
            f'"{exe}" -NoLogo -NoProfile -ExecutionPolicy Bypass'
            f' -Command "{ps_payload}"'
        )
        res = subprocess.run(
            cmd_line,
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"{shell_exe}: {res.stderr}"
        assert (
            marker.read_text(encoding="utf-8").strip().lower() == f"{root}|ps1".lower()
        )

    # Extract the unescaped fallback -c payload from shell-bash.bat and execute
    # it in Git Bash with a fake `fm` that records `shell bash` handoff.
    git_exe = shutil.which("git.exe")
    git_bash = (
        Path(git_exe).parent.parent / "bin" / "bash.exe"
        if git_exe is not None
        else None
    )
    if git_bash is not None and git_bash.is_file():
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        fm_marker = tmp_path / "fm-marker.txt"
        (fake_bin / "fm").write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" > "{fm_marker.as_posix()}"\n',
            encoding="utf-8",
        )
        bash_bat = (root / "shell-bash.bat").read_text(encoding="utf-8")
        bash_match = re.search(r'-c "([^"\r\n]+)"', bash_bat.split(") else (")[1])
        assert bash_match is not None
        bash_payload = bash_match.group(1)
        marker.unlink(missing_ok=True)
        bash_env = {
            **env,
            "CHERE_INVOKING": "1",
            "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        }
        res = subprocess.run(
            f'"{git_bash}" --login -c "{bash_payload}"',
            cwd=str(tmp_path),
            env=bash_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert (
            Path(marker.read_text(encoding="utf-8").strip().split("|")[0]).resolve()
            == root.resolve()
        )
        assert fm_marker.read_text(encoding="utf-8").strip() == "shell bash"


def test_posix_launchers_pass_bash_syntax_check(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None or sys.platform == "win32":
        pytest.skip("POSIX bash syntax check runs on macOS and Linux")
    root = _workspace(tmp_path / "posix", '["launchers"]')
    for name, fn in (
        ("shell.command", _render.shell_command),
        ("vscode.command", _render.vscode_command),
        ("shell.sh", _render.shell_sh),
        ("vscode.sh", _render.vscode_sh),
    ):
        text = fn(root)
        assert text is not None
        script = root / name
        script.write_text(text, encoding="utf-8")
        checked = subprocess.run(
            [bash, "-n", str(script)], capture_output=True, text=True, check=False
        )
        assert checked.returncode == 0, f"{name}: {checked.stderr}"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell execution test")
def test_posix_launchers_execute_with_spaces_in_checkout_path(
    tmp_path: Path,
) -> None:
    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "my checkout", '["launchers"]')
    deliver(root)

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    marker = tmp_path / "invoked.txt"

    # Fake setup.sh exports a sentinel variable proving environment inheritance.
    (root / "setup.sh").write_text(
        'export LAUNCHER_TEST_ENV="from-setup"\nreturn 0\n', encoding="utf-8"
    )
    # Fake `code` records its argument and inherited env var.
    code_bin = fake_bin / "code"
    code_bin.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s|%s\\n" "$1" "$LAUNCHER_TEST_ENV" > "{marker}"\n',
        encoding="utf-8",
    )
    code_bin.chmod(0o755)
    # Fake `fm` records `fm shell` handoff and inherited env var.
    fm_bin = fake_bin / "fm"
    fm_bin.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s|%s\\n" "$*" "$LAUNCHER_TEST_ENV" > "{marker}"\n',
        encoding="utf-8",
    )
    fm_bin.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "_LIVERY_IN_TERMINAL": "1",
    }

    for launcher in ("vscode.command", "vscode.sh"):
        marker.unlink(missing_ok=True)
        res = subprocess.run(
            [str(root / launcher)], env=env, capture_output=True, text=True, check=False
        )
        assert res.returncode == 0, res.stderr
        assert marker.read_text(encoding="utf-8").strip() == f"{root}|from-setup"

    for launcher in ("shell.command", "shell.sh"):
        marker.unlink(missing_ok=True)
        res = subprocess.run(
            [str(root / launcher)], env=env, capture_output=True, text=True, check=False
        )
        assert res.returncode == 0, res.stderr
        assert marker.read_text(encoding="utf-8").strip() == "shell|from-setup"


def test_ensure_executable_noop_on_win32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._fragment_engine import _ensure_executable

    sample = tmp_path / "script.sh"
    sample.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("livery.workshop._fragment_engine.sys.platform", "win32")
    _ensure_executable(sample)
