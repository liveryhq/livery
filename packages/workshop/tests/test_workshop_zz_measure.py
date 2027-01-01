"""A throwaway profile of two slow tests on the Windows runner; never merged."""

from __future__ import annotations

import cProfile
import io
import os
import pstats
import sys
from pathlib import Path

import pytest

from workshop_new_project_rig import (  # noqa: F401
    _birth,
    birth_rig_fixture,
)

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or "CI" not in os.environ, reason="the Windows runner only"
)


def _report(profile: cProfile.Profile) -> str:
    text = io.StringIO()
    stats = pstats.Stats(profile, stream=text)
    stats.sort_stats("tottime").print_stats(30)
    stats.sort_stats("cumtime").print_stats(70)
    return "\n".join(
        line[-170:] for line in text.getvalue().splitlines() if line.strip()
    )


def test_what_a_birth_costs_on_this_runner(tmp_path: Path) -> None:
    profile = cProfile.Profile()
    profile.enable()
    _birth()
    profile.disable()
    raise AssertionError("measured:\n" + _report(profile))
