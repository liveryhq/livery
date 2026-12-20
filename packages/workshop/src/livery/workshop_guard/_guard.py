"""The workshop's test guard: what an extension mount writes goes back after every test.

Registered under footman's ``footman.test_guards`` entry-point group from
the PEP 420 namespace ``livery.workshop_guard`` (which has no
``__init__.py``), so footman's pytest plugin calls
[guard][livery.workshop_guard._guard.guard] without importing
``livery.workshop`` into unrelated test sessions. Nothing here imports
pytest, and nothing imports ``livery.workshop`` unless a test actually
loads one of the workshop's mount modules.

What an extension mount writes is put back after every test: the steps
the listed extensions declare, the CI jobs they contribute and join,
the task tree a run keeps, and the mount's record of what it found.
Each of the modules that hold them saves and restores its own state.
These registries are the workshop's own, so footman's registry guard
does not hold them. Without the guard, a step one test mounted would
judge the changes of every later test in the worker. Registries the
test loaded itself go back as a process starts with them, and a
session that loads none of them imports nothing from ``livery.workshop``.
"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager

#: The variable the job runner sets for every entry it spawns, naming
#: the check leg (``check-ubuntu-latest-3.14``).
LEG_VARIABLE = "WORKSHOP_LEG"

#: The environment variable naming the CI trigger a process runs at:
#: ``pull-request``, ``merge``, ``scheduled`` or ``release``.
TRIGGER_VARIABLE = "WORKSHOP_TRIGGER"

#: The workshop modules that hold what an extension mount writes.
MOUNT_MODULES = (
    "livery.workshop._destinations",
    "livery.workshop._extensions",
    "livery.workshop._registries",
    "livery.workshop._steps",
    "livery.workshop._triggers",
)

#: Outer CI job-payload and published-snapshot variables scrubbed around each
#: test body and restored afterward. ``CI`` and ``GITHUB_ACTIONS`` are kept
#: intact because the desk test runner deliberately sets both
#: (``RUNNER_VARIABLES``) so desk and runner suites share one baseline; these
#: runner-specific job, event-payload, snapshot, and alternate-forge variables
#: are absent on desk and otherwise leak the outer job's state into unit tests.
SCRUBBED_CI_VARIABLES = (
    "WORKSHOP_TRIGGER",
    "WORKSHOP_SNAPSHOT",
    "WORKSHOP_DEFERRED_SYNC",
    "WORKSHOP_SKIP_NATIVE_SYNC",
    "WORKSHOP_SKIP_TOOLS",
    "WORKSHOP_SYNC_TOOLS",
    "WORKSHOP_CHECK_ROLE",
    "WORKSHOP_COLLAPSED_CHECK",
    "WORKSHOP_PINNED_DEGRADED",
    "WORKSHOP_PINNED_SCOPE",
    "GITEA_ACTIONS",
    "GITLAB_CI",
    "GITHUB_ACTOR",
    "GITHUB_EVENT_NAME",
    "GITHUB_EVENT_PATH",
    "GITHUB_RUN_ID",
    "GITHUB_RUN_NUMBER",
    "GITHUB_RUN_ATTEMPT",
    "GITHUB_REF",
    "GITHUB_SHA",
    "GITHUB_HEAD_REF",
    "GITHUB_BASE_REF",
    "GITHUB_JOB",
    "GITHUB_REPOSITORY",
    "GITHUB_WORKFLOW",
    "CI_PIPELINE_ID",
    "CI_PIPELINE_SOURCE",
    "CI_COMMIT_REF_NAME",
    "CI_COMMIT_SHA",
    "CI_MERGE_REQUEST_IID",
    "CI_MERGE_REQUEST_TITLE",
    "CI_MERGE_REQUEST_LABELS",
    "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME",
    "CI_MERGE_REQUEST_TARGET_BRANCH_NAME",
    "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH",
    "CI_MERGE_REQUEST_PROJECT_PATH",
    "CI_PROJECT_PATH",
    "CI_PROJECT_DIR",
)


def guard(**facts: object) -> Callable[[], AbstractContextManager[None]]:
    """Drop the check leg's label, and hand footman the mount guard.

    The job runner names the leg, its shard included, to every child it
    spawns, and a test that drives the gate in-process would otherwise
    run as that shard and leave every step without the flag to the first
    one. A test that wants a leg sets the variable itself.

    Args:
        **facts: What footman knows about the session: ``data_dir``,
            ``cache_dir`` and ``config_dir``, the runner's directories
            after it pointed them away. The guard reads none of them.

    Returns:
        [mount_state_stays][livery.workshop_guard._guard.mount_state_stays],
        which footman enters around every test.
    """
    del facts
    os.environ.pop(LEG_VARIABLE, None)
    return mount_state_stays


def _mount_loaded() -> bool:
    """Whether this process has loaded any module a mount writes into."""
    return any(name in sys.modules for name in MOUNT_MODULES)


def _clear_walk_caches() -> None:
    """Clear process-wide walk caches for modules already loaded in this process."""
    entries = sys.modules.get("livery.footman._entries")
    if entries is not None:
        clear = getattr(entries, "clear_entry_points_cache", None)
        if callable(clear):
            clear()
    contract = sys.modules.get("livery.workshop._contract")
    if contract is not None:
        forget = getattr(contract, "forget_contracts", None)
        if callable(forget):
            forget()
    categories = sys.modules.get("livery.workshop._categories")
    if categories is not None:
        clear_cats = getattr(categories, "clear_category_caches", None)
        if callable(clear_cats):
            clear_cats()
    declaration = sys.modules.get("livery.workshop._declaration")
    if declaration is not None:
        clear_decls = getattr(declaration, "clear_declaration_caches", None)
        if callable(clear_decls):
            clear_decls()
    git_ops = sys.modules.get("livery.git._ops")
    if git_ops is not None:
        clear_sparse = getattr(git_ops, "_clear_sparse_checkout_cache", None)
        if callable(clear_sparse):
            clear_sparse()


def _mount_reset() -> None:
    """Put the mount's registries back as a process starts with them."""
    from livery.workshop import (
        _destinations,
        _extensions,
        _registries,
        _steps,
        _triggers,
    )

    _steps.restore(_steps.snapshot(initial=True))
    _triggers.restore(_triggers.snapshot(initial=True))
    _extensions.restore(_extensions.snapshot(initial=True))
    _registries.restore(_registries.snapshot(initial=True))
    _destinations.restore(_destinations.snapshot(initial=True))
    _clear_walk_caches()


@contextlib.contextmanager
def mount_state_stays() -> Generator[None, None, None]:
    """Put back what an extension mount wrote, and scrub outer CI runner variables.

    The job runner exports ``WORKSHOP_TRIGGER``, ``WORKSHOP_SNAPSHOT``,
    and the forge's ``GITHUB_*``, ``GITEA_ACTIONS``, or ``GITLAB_CI``/``CI_*``
    variables for every entry it spawns. Clearing `SCRUBBED_CI_VARIABLES`
    around each test rather than at configure keeps collection, xdist, and
    session finish reading the outer run while every test starts as an
    isolated desk run (and reads no live runner snapshot file) unless it
    populates CI variables itself.

    The registries go back as they were before the test. When the test
    loaded them itself, they go back as a process starts with them. A
    session that loads none of them imports nothing from ``livery.workshop``.
    """
    scrubbed = (
        SCRUBBED_CI_VARIABLES
        if TRIGGER_VARIABLE in SCRUBBED_CI_VARIABLES
        else (TRIGGER_VARIABLE, *SCRUBBED_CI_VARIABLES)
    )
    saved_env = {name: os.environ.pop(name) for name in scrubbed if name in os.environ}
    try:
        if not _mount_loaded():
            try:
                yield
            finally:
                if _mount_loaded():
                    _mount_reset()
            return
        from livery.workshop import (
            _destinations,
            _extensions,
            _registries,
            _steps,
            _triggers,
        )

        steps, jobs, record, regs, dests = (
            _steps.snapshot(),
            _triggers.snapshot(),
            _extensions.snapshot(),
            _registries.snapshot(),
            _destinations.snapshot(),
        )
        try:
            yield
        finally:
            _steps.restore(steps)
            _triggers.restore(jobs)
            _extensions.restore(record)
            _registries.restore(regs)
            _destinations.restore(dests)
    finally:
        _clear_walk_caches()
        for name in scrubbed:
            if name in saved_env:
                os.environ[name] = saved_env[name]
            else:
                os.environ.pop(name, None)
