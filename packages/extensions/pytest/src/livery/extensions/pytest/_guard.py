"""Refuse direct pytest runs outside the workshop's runner or configured editor.

Registered through livery-extensions-pytest's ``pytest11`` entry point,
so every pytest this venv starts carries it. A run passes the guard
when ``--as-livery`` is on the command line (passed by the ``test`` and
``examples`` steps and by the VS Code settings ``fm sync`` renders) or
when ``LIVERY_PYTEST`` is set in the environment (inherited by xdist
workers and nested test sessions once an outer run is admitted, and set
by isolated release verification runs). Without either, ``pytest``
refuses before collection with the commands that wrap it; ``--help``
still prints usage.
"""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path

import pytest

#: The option the workshop's test steps and rendered VS Code settings pass.
FLAG = "--as-livery"

#: The environment variable an admitted run exports for xdist workers,
#: nested test sessions, and isolated release verification runs.
VARIABLE = "LIVERY_PYTEST"


def pytest_addoption(
    parser: pytest.Parser,
    pluginmanager: pytest.PytestPluginManager,
) -> None:
    """Add ``--as-livery``, admitting a run started by the workshop or editor.

    When ``cacheprovider`` is disabled (for example via ``-p no:cacheprovider``
    in single-file item runs), also register ``cache_dir`` so the rendered
    ``pytest.toml`` key does not trigger ``PytestConfigWarning`` or fail
    strict configuration validation.
    """
    parser.addoption(
        FLAG,
        action="store_true",
        default=False,
        help="run pytest under the workshop's guard; fm test and VS Code pass it",
    )
    if not pluginmanager.has_plugin("cacheprovider"):
        parser.addini(
            "cache_dir",
            "cache directory path",
            default=".pytest_cache",
        )


def pytest_configure(config: pytest.Config) -> None:
    """Refuse a bare pytest run; export the variable once admitted."""
    if config.getoption("help", default=False):
        return
    if config.getoption(FLAG, default=False) or os.environ.get(VARIABLE):
        os.environ[VARIABLE] = "1"
        return
    raise pytest.UsageError(
        "pytest must run through `fm test` or `fm check`, never directly. "
        f"Pass `{FLAG}` only from an editor integration configured by `fm sync` "
        f"(or set {VARIABLE}=1 in a harness that wraps pytest)."
    )


def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Restore owner-write bits on sealed `0o555` directories in ``tmp_path``."""
    funcargs: object = getattr(item, "funcargs", None)
    tmp = funcargs.get("tmp_path") if isinstance(funcargs, dict) else None
    if isinstance(tmp, Path) and tmp.is_dir():
        for root, _dirs, _files in os.walk(tmp):
            with contextlib.suppress(OSError):
                os.chmod(root, os.stat(root).st_mode | stat.S_IWUSR)
