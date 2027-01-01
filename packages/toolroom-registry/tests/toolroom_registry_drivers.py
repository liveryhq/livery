"""A driver for a named tool."""

from __future__ import annotations

from livery.toolroom_registry import _drivers


def driver_for(key: str) -> _drivers.Driver:
    found = _drivers.find(key)
    assert found is not None, key
    return found
