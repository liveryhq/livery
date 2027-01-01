"""Fixtures for every package: no signing agent, no resolver, no leaked exports."""

from __future__ import annotations

import socket
import sys
from collections.abc import Generator

import pytest

#: pytest's own plugin for running an inner pytest, which the workshop's
#: plugin tests drive; pytest accepts this declaration in the root
#: conftest alone.
pytest_plugins = ("pytester",)


@pytest.fixture(autouse=True)
def _unsigned_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn commit and tag signing off for every git the suite spawns.

    The seeds and the verbs under test commit with the developer's
    global config. A `commit.gpgsign` there hands every one of those
    commits to the signing agent, which fails when it is locked and
    waits for a person when it is not; twelve workers then wait
    together. The overlay reaches every git child through the
    documented `GIT_CONFIG_COUNT` environment; a helper that adds keys
    of its own appends after the ones already set.
    """
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "tag.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "false")


#: The addresses a test's own server binds, which `socket.getfqdn` names
#: here without the resolver.
_LOOPBACK = frozenset({"", "0.0.0.0", "127.0.0.1", "::", "::1", "localhost"})


@pytest.fixture(autouse=True, scope="session")
def _loopback_names_need_no_resolver() -> Generator[None]:
    """Name the loopback addresses without asking the machine's resolver.

    `http.server.HTTPServer` calls `socket.getfqdn` on the address it
    binds. On a machine whose resolver has no answer for `127.0.0.1`,
    which the hosted macOS runners are, that reverse lookup blocks for
    35 seconds before the server takes its first request. Every other
    name still goes to the real function.
    """
    real = socket.getfqdn

    def getfqdn(name: str = "") -> str:
        return "localhost" if name in _LOOPBACK else real(name)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "getfqdn", getfqdn)
        yield


def clear_leaked_lazy_exports() -> None:
    """Drop lazy ``_EXPORTS`` names that ``monkeypatch`` cached on ``__dict__``."""
    for name, module in list(sys.modules.items()):
        if not name.startswith("livery.") or module is None:
            continue
        exports = module.__dict__.get("_EXPORTS")
        if not isinstance(exports, dict):
            continue
        for exported in exports:
            module.__dict__.pop(exported, None)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown() -> Generator[None]:
    """Remove lazy ``_EXPORTS`` names pytest's ``monkeypatch`` wrote on teardown.

    Livery packages serve ``_EXPORTS`` through PEP 562 ``__getattr__``
    without caching in ``module.__dict__``, so patching an underlying
    private module is visible through the public package. ``pytest``'s
    ``MonkeyPatch.setattr`` reads ``getattr(pkg, name)`` and writes that
    value directly into ``pkg.__dict__`` on undo, which shadows
    ``__getattr__`` for every later test in the same process.

    A hook and not a fixture: a plugin's fixture may request
    ``monkeypatch`` before any fixture of this file is set up, and the
    undo then runs after this file's fixtures have finished.
    """
    try:
        return (yield)
    finally:
        clear_leaked_lazy_exports()
