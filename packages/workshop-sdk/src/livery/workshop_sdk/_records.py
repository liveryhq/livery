"""The frozen records that cross the host boundary as they are."""

from __future__ import annotations

from typing import TypeVar

_T = TypeVar("_T")

#: Every class marked with `value_record`.
_RECORDS: set[type] = set()


def value_record(cls: type[_T]) -> type[_T]:
    """Mark the frozen class *cls* as data a question may be asked and answered with.

    Nothing can change a marked record after it is made, so a question
    passes it on without a copy.
    """
    _RECORDS.add(cls)
    return cls


def is_value_record(value: object) -> bool:
    """Whether *value* is an instance of a class `value_record` marks."""
    return type(value) in _RECORDS
