"""What a driver reads from a tool it starts in a clean environment.

Such a child records no reads, so this file runs on every change to anything
the registry depends on. The tests whose reads are recorded are in
`test_toolspec.py`.
"""

from __future__ import annotations

import sys

from livery.toolroom_registry import _drivers, _toolhelp
from toolroom_registry_readings import repository_records  # noqa: F401


def test_reads_spawn_off_the_callers_console():
    """Reads spawn in a fresh hidden console rather than the caller's terminal.

    A tool that interrogates the terminal at start-up (tea ≤ 0.14.2 sent
    an OSC theme query) hangs a captured read under a VT-capable terminal —
    the hang follows whatever window the walk was launched from. A fresh
    hidden console has default (VT-off) modes and nothing worth
    interrogating, while console-hosted runtimes keep working — fully
    detached, pwsh dies at start-up and git-bash goes mute. POSIX passes 0,
    which subprocess accepts as "no flags".
    """
    import subprocess

    # `sys.platform` in statement form rather than `os.name`: same truth,
    # but a platform guard the type checkers understand, so the win32-only
    # constant is only analysed where it exists.
    if sys.platform == "win32":
        want: int = subprocess.CREATE_NO_WINDOW
    else:
        want = 0
    assert want == _toolhelp.NO_CONSOLE_WINDOW
    # And run_help actually works with it — the read below spawns that way.
    text = _toolhelp.run_help([sys.executable, "-c", "print('usage: x [--ok]')"])
    assert "--ok" in text


def test_the_reader_settles_which_builder_docker_describes():
    """Pin `DOCKER_BUILDKIT=1` so `docker build` always describes buildx.

    `docker build` is buildx wherever buildx is installed — which is why
    the driver installs it — but with `DOCKER_BUILDKIT` unset the CLI only
    routes `build` that way for a Linux daemon, and a reader has no daemon.

    Linux and macOS read buildx; Windows fell back to the pre-2019 builder,
    and one verb was stored as two surfaces with twelve options recorded as
    a per-platform difference no user has. So the opt-in is pinned for the
    read, like `COLUMNS` and `help.format` before it.
    """
    code = "import os; print('usage: x [--ok]', os.environ.get('DOCKER_BUILDKIT'))"
    assert "1" in _toolhelp.run_help([sys.executable, "-c", code])


def test_run_help_reads_utf8_not_the_locale_codec():
    """Decode help output as UTF-8 rather than the locale codec.

    git-cliff's help is UTF-8. Decoded with Windows cp1252 the reader
    thread died mid-decode, stdout came back None, and ten releases were
    recorded as holes on a platform where the tool describes itself fine.
    """
    code = (
        "import sys; "
        "sys.stdout.buffer.write('usage: x [--flag] \\u03cf\\n'.encode('utf-8'))"
    )
    text = _toolhelp.run_help([sys.executable, "-c", code])
    assert "Ϗ" in text  # decoded as UTF-8, crashed nothing


def test_every_installed_driver_reports_a_readable_version(capsys):
    """Verify every installed curated driver reports a readable version.

    A version-keyed history is only as good as this: a tool whose version
    can't be read would append events under an empty key, silently.

    Tools this machine lacks are skipped *and named*, the same doctrine
    `audit` follows — a check that quietly covered three of thirteen would be
    worse than no check.
    """
    read, unreadable, absent = [], [], []
    present = [d for d in _drivers.DRIVERS if _drivers._resolve(d.name) is not None]
    absent = [d.key for d in _drivers.DRIVERS if _drivers._resolve(d.name) is None]
    answers = _drivers.read_versions([d.name for d in present])
    for driver in present:
        found, why = answers[driver.name]
        if found:
            read.append(f"{driver.key} ({found})")
        else:
            # The diagnosis is the whole point: a bare em-dash here left
            # every hypothesis standing when this tripped on CI.
            unreadable.append(f"{driver.key}: {why}")

    with capsys.disabled():
        print(f"\n  version read from {len(read)}/{len(_drivers.DRIVERS)} drivers")
        if absent:
            print(f"  not installed here: {', '.join(absent)}")
    assert not unreadable, f"no version could be read from: {', '.join(unreadable)}"
    assert read, "no curated tool was installed — this check proved nothing"
