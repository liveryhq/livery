"""The SDK host ends a tool that outlives its timeout.

A process that is ended records no reads. Such a file runs on every change to
anything the workshop depends on, so this one holds no other test.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import livery.workshop_sdk as sdk
from livery.workshop import _sdk_host
from livery.workshop_sdk import ExecRequest, SdkError


def test_a_tool_that_outlives_its_timeout_is_ended(tmp_path: Path) -> None:
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n', encoding="utf-8"
    )
    with (
        _sdk_host.bind_workshop_host(tmp_path, allowed_tools=("python3",)),
        pytest.raises(SdkError) as timed_out,
    ):
        sdk.exec(
            ExecRequest(("python3", "-c", "import time; time.sleep(2)"), timeout=0.02)
        )
    assert timed_out.value.code == "exec_timeout"
