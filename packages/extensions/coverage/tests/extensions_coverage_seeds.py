"""The pushed clone the coverage suites start from, and how they read the store.

A suite hands the function that makes its clone to
[livery.git.testing.seeded][], which runs it once in the process and
copies the result for each test.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from livery import git

#: Writes the files of a seed's first commit into the clone it is given.
Fill = Callable[[Path], None]


def pushed(base: Path, *, clone: str = "work", fill: Fill | None = None) -> Path:
    """Make a bare origin under *base* and a clone of it whose main is pushed.

    The clone has one commit. Returns the clone, which sits at
    `base / clone`, beside `base / "origin.git"`.

    Args:
        base: the directory the origin and the clone are made under.
        clone: the clone's directory name, which a suite asserting on
            paths chooses to read well in its own messages.
        fill: writes the first commit's files into the clone. The
            default writes one `seed.txt`, which a test may edit and
            commit with `-a`.
    """
    origin = base / "origin.git"
    _git(base, "init", "-q", "--bare", "--initial-branch=main", str(origin))
    repo = base / clone
    _git(base, "clone", "-q", str(origin), str(repo))
    if fill is None:
        (repo / "seed.txt").write_text("seed\n")
    else:
        fill(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "chore: seed")
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def read_files(store: git.StateStore, ref: str) -> dict[str, str] | None:
    """Read *ref*'s files; a read that cannot answer fails the test with its reason.

    [livery.git.read][] returns no files both for an absent ref and for
    a read the transport could not answer, so a test that compares the
    files alone takes a failed fetch for a dropped ref. Here ``None``
    means the ref is absent.
    """
    found = git.read(store, ref)
    if found.failed:
        pytest.fail(f"the read of {ref} failed: {found.reason}")
    return found.files
