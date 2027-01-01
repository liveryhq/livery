"""Leg, shard, and test-package naming helpers shared by CI metrics and folding.

The timing rows ([livery.workshop._metrics][]), the gate job's shard fold
([livery.workshop._fold][]), and `fm ci.timings` agree on one spelling
for a check leg's label, a shard's platform display name, and the
workspace package a pytest node id belongs to.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from livery.workshop._roots import (
    PACKAGE_TREES as PACKAGE_TREES,
)
from livery.workshop._roots import (
    PACKAGES_DIR as PACKAGES_DIR,
)
from livery.workshop._roots import (
    package_of as package_of,
)
from livery.workshop._roots import (
    raw_package_roots as raw_package_roots,
)
from livery.workshop._shard import ONE, Shard

_DISPLAY = re.compile(
    r"^(?P<job>[^ (]+) \((?P<os>[^,]+), (?P<python>[^,)]+)(?:, (?P<shard>[^)]+))?\)$"
)

#: A shard of a leg that names no platform: ``base (1of2)``.
_BARE_SHARD_DISPLAY = re.compile(r"^(?P<job>[^ (]+) \((?P<shard>\d+of\d+)\)$")

#: GitLab lists a job that runs as ``parallel: matrix`` by its key and
#: the matrix value: ``check: [2of4]``. Dynamic child-pipeline jobs use
#: slugified ``test-<runner>-<py>-2of4`` names instead.
_GITLAB_DISPLAY = re.compile(r"^(?P<job>[^ :\[]+): \[(?P<shard>[^\]]+)\]$")
_GITLAB_SLUG_SHARD = re.compile(r"^(?P<job>[A-Za-z0-9_.-]+)-(?P<shard>\d+of\d+)$")


def leg_label(display: str) -> str:
    """The leg label of a matrix job's display name; a plain name stands.

    ``check (ubuntu-latest, 3.14)`` is the leg ``check-ubuntu-latest-3.14``
    and ``check (windows-latest, 3.14, 2of4)`` the shard leg
    ``check-windows-latest-3.14-2of4``, the spelling the job runner gives
    every entry it spawns.
    """
    bare = _BARE_SHARD_DISPLAY.match(display)
    if bare is not None:
        return f"{bare['job']}-{bare['shard']}"
    match = _DISPLAY.match(display)
    if match is None:
        return display
    parts = (match["job"], match["os"], match["python"], match["shard"])
    return "-".join(part for part in parts if part)


def display_shard(display: str) -> Shard:
    """The shard a job's display name spells; `ONE` when it spells none.

    ``check (windows-latest, 3.14, 2of4)`` and ``base (2of4)`` on GitHub
    and Gitea, ``check: [2of4]`` on GitLab. A tail that is not spelled
    ``<i>of<n>`` names no shard, so a matrix with another third value
    reads as one shard of one.
    """
    match = (
        _DISPLAY.match(display)
        or _BARE_SHARD_DISPLAY.match(display)
        or _GITLAB_DISPLAY.match(display)
        or _GITLAB_SLUG_SHARD.match(display)
    )
    spelled = match["shard"] if match else None
    if not spelled:
        return ONE
    try:
        return Shard.parse(spelled)
    except ValueError:
        return ONE


def platform_display(display: str) -> str:
    """The display name of a shard's platform: *display* without its shard.

    ``check (windows-latest, 3.14, 2of4)`` gives ``check (windows-latest,
    3.14)`` and ``check: [2of4]`` gives ``check``; a name that spells no
    shard stands. The gate job's fold names a platform's folded row by
    it, and the collect joins that row with the forge's jobs.
    """
    if display_shard(display) == ONE:
        return display
    match = _DISPLAY.match(display)
    if match is not None:
        # The shard follows a comma and a space; what comes before is
        # the platform's own name, closed again.
        return f"{display[: match.start('shard') - 2]})"
    named = (
        _BARE_SHARD_DISPLAY.match(display)
        or _GITLAB_DISPLAY.match(display)
        or _GITLAB_SLUG_SHARD.match(display)
    )
    return named["job"] if named is not None else display


def forge_shard_row(job: str, row: Mapping[str, Any]) -> bool:
    """Whether *job*'s *row* is the forge's own row of a shard: no scope, a shard named.

    The gate job folds a platform's shards into one row under the
    platform's display name, and the collect keeps the forge's rows of
    the shards beside it for ``fm ci.timings``; those carry the forge's
    times and no scope. The verified stamp and CI metrics skip them,
    since the folded row carries what they read.
    """
    return "scope" not in row and display_shard(job) != ONE


def leg_of(job: str, row: Mapping[str, Any]) -> str:
    """The leg a run's job row measured: the row's own label, or the name's.

    A check leg writes its label (``check-ubuntu-latest-3.14``) into
    its row under ``scope.leg``, and that spelling holds on every
    forge; the job's display name carries the matrix on GitHub and
    Gitea alone, and on GitLab is the bare ``check``.
    """
    scope = row.get("scope")
    label = str(scope.get("leg") or "") if isinstance(scope, Mapping) else ""
    return label or leg_label(job)
