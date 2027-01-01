"""Every pytest with livery-git installed gives its git a config of the session's own.

Registered through the `livery-git-isolation` `pytest11` entry point under
the PEP 420 namespace ``livery.git_pytest`` (which has no ``__init__.py``),
so every session in an environment with livery-git carries it without
importing ``livery.git.__init__`` into unrelated tests. Before the first
test, every test's git reads `GIT_CONFIG` as its global config, from a fresh
directory in the system's temporary folder: one identity, so a repository a
test creates commits without a config of its own, and none of the desk's
settings, a signer among them. A `GIT_CONFIG_GLOBAL` the outer environment
already set is kept, since an outer redirect is a redirect. The identity
variables git reads ahead of every config leave the session's environment,
so a colleague's clone a test configures commits as the colleague. Every
repository a test creates or clones starts from an empty template directory
beside that config, so its `.git` holds none of git's sample hooks. Git starts
no maintenance after a commit, a fetch or a push in the session. The
session's end removes the directory and the variable it set; a session that
is killed leaves the directory in the temporary folder.

`-p no:livery-git-isolation` turns the plugin off for one session.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path, PurePath

import pytest

#: The global git config every test's git reads in place of the
#: developer's. A test that needs a second author, a colleague's
#: clone, configures that clone, and the clone's own config wins over
#: this one as it would over a person's.
#:
#: The last section turns automatic maintenance off. Git otherwise
#: starts one more process after each commit, fetch and push, and the
#: receiving side of a push another, to find that a test's few objects
#: need no packing. It also detaches that process, which can still hold
#: a file open when the test's directory is deleted. The setting is in
#: this file and not in the environment, because the receiving side of a
#: push drops every setting the environment carries.
GIT_CONFIG = (
    "[user]\n\tname = tester\n\temail = tester@example.invalid\n"
    "[core]\n\tautocrlf = input\n"
    "[maintenance]\n\tauto = false\n"
)

#: The identity variables git reads ahead of every config. livery-git's
#: footman plugin sets them for a verb's task when the machine has no
#: identity, and the session's children would inherit them, where they
#: would beat the config a test gives a colleague's clone.
IDENTITY_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)

#: The directory beside the session's config that git copies into
#: every repository a test creates or clones, in place of git's own
#: templates. It is empty, so a new `.git` gets none of the sample
#: hooks, `description` or `info/exclude`: sixteen of the eighteen
#: files a fresh `git init` writes, which no test reads and deleting
#: the test's directory would cost.
TEMPLATES = "templates"


def session_config(templates: PurePath) -> str:
    """Return the text of the session's global git config.

    The config is `GIT_CONFIG`, and *templates* as git's template
    directory. The path is written with forward slashes, which git
    reads on every platform, since a backslash in a config value is
    an escape.

    Args:
        templates: The empty directory new repositories start from.

    Returns:
        The config's text.
    """
    return f'{GIT_CONFIG}[init]\n\ttemplateDir = "{templates.as_posix()}"\n'


#: The session's directory and any null-device global config pin it replaced.
_HOME = pytest.StashKey[str]()
_PREV_GLOBAL = pytest.StashKey[str | None]()

_NULL_CONFIGS = frozenset({"", os.devnull, "/dev/null", "NUL", "nul"})


def pytest_configure(config: pytest.Config) -> None:
    """Drop the identity variables, and point git at the session's own config."""
    for name in IDENTITY_VARIABLES:
        os.environ.pop(name, None)
    existing = os.environ.get("GIT_CONFIG_GLOBAL")
    if existing is not None and existing not in _NULL_CONFIGS:
        return
    home = Path(tempfile.mkdtemp(prefix="livery-git-isolation-"))
    templates = home / TEMPLATES
    templates.mkdir()
    gitconfig = home / "gitconfig"
    gitconfig.write_text(session_config(templates), "utf-8")
    os.environ["GIT_CONFIG_GLOBAL"] = str(gitconfig)
    config.stash[_HOME] = str(home)
    config.stash[_PREV_GLOBAL] = existing


def pytest_unconfigure(config: pytest.Config) -> None:
    """Remove the session's config, and restore or drop ``GIT_CONFIG_GLOBAL``."""
    home = config.stash.get(_HOME, "")
    if home:
        prev = config.stash.get(_PREV_GLOBAL, None)
        if prev is None:
            os.environ.pop("GIT_CONFIG_GLOBAL", None)
        else:
            os.environ["GIT_CONFIG_GLOBAL"] = prev
        shutil.rmtree(home, ignore_errors=True)
