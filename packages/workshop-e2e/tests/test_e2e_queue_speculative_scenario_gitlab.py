"""The whole ``--scenario=queue-speculative`` rehearsal, in the GitLab lane.

Each lane has a file of its own, so CI runs the two at the same time.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from workshop_e2e_speculative_scenario import prove_the_speculative_scenario


def test_prove_queue_speculative_scenario_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prove_the_speculative_scenario("gitlab", monkeypatch, tmp_path, capsys)
