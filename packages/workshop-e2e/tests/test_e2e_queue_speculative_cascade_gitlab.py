"""A red speculative train cancels, bisects and rebuilds, in the GitLab lane.

Each lane has a file of its own, so CI runs the two at the same time.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from workshop_e2e_speculative_cascade import prove_the_cascade


def test_e2e_speculative_cascade_cancel_bisect_and_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prove_the_cascade("gitlab", tmp_path, monkeypatch)
