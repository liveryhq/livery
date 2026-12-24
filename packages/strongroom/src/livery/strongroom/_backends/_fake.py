"""Programmable in-memory `TierBackend` with fault injection and read counters."""

from __future__ import annotations

import builtins
import threading
from collections.abc import Sequence
from pathlib import Path

from livery.strongroom._errors import IntegrityError, MissingObject
from livery.strongroom._tier import (
    Grant,
    ObjectMeta,
    PolicyDenied,
    TierCapabilities,
    validate_tier_key,
)


class FakeTierBackend:
    """In-memory backend supporting arbitrary capabilities and injected faults."""

    def __init__(
        self,
        *,
        capabilities: TierCapabilities | None = None,
    ) -> None:
        self.capabilities: TierCapabilities = (
            capabilities if capabilities is not None else TierCapabilities()
        )
        self._lock = threading.Lock()
        self.objects: dict[str, bytes] = {}
        self.faults: dict[str, Exception] = {}
        self.torn_ranges: set[str] = set()
        self.gets: int = 0
        self.range_gets: int = 0
        self.heads: int = 0
        self.puts: int = 0
        self.deletes: int = 0
        self.last_grants: list[Grant | None] = []

    def inject_fault(self, key: str, error: Exception) -> None:
        with self._lock:
            self.faults[key] = error

    def inject_policy_denied(self, key: str, status: int = 403) -> None:
        self.inject_fault(key, PolicyDenied(f"HTTP {status} denied access to {key!r}"))

    def _check_fault(self, key: str, grant: Grant | None) -> None:
        self.last_grants.append(grant)
        fault = self.faults.get(key)
        if fault is not None:
            raise fault

    def get(self, key: str, *, grant: Grant | None = None) -> bytes:
        validate_tier_key(key)
        with self._lock:
            self.gets += 1
            self._check_fault(key, grant)
            data = self.objects.get(key)
            if data is None:
                raise MissingObject(f"object {key!r} is absent")
            return data

    def get_range(
        self,
        key: str,
        offset: int,
        length: int,
        *,
        grant: Grant | None = None,
    ) -> bytes:
        validate_tier_key(key)
        if offset < 0 or length < 0:
            raise ValueError("offset and length must be non-negative")
        with self._lock:
            self.range_gets += 1
            self._check_fault(key, grant)
            data = self.objects.get(key)
            if data is None:
                raise MissingObject(f"object {key!r} is absent")
            chunk = data[offset : offset + length]
            if key in self.torn_ranges and chunk:
                chunk = chunk[:-1]
            if len(chunk) != length:
                raise IntegrityError(
                    f"short range read for {key!r} at {offset}:"
                    f" {len(chunk)} != {length}"
                )
            return chunk

    def get_ranges(
        self,
        key: str,
        ranges: Sequence[tuple[int, int]],
        *,
        grant: Grant | None = None,
    ) -> builtins.list[bytes]:
        return [
            self.get_range(key, offset, length, grant=grant)
            for offset, length in ranges
        ]

    def head(self, key: str, *, grant: Grant | None = None) -> ObjectMeta:
        validate_tier_key(key)
        with self._lock:
            self.heads += 1
            self._check_fault(key, grant)
            data = self.objects.get(key)
            if data is None:
                raise MissingObject(f"object {key!r} is absent")
            return ObjectMeta(key=key, size=len(data))

    def list(
        self, prefix: str = "", *, grant: Grant | None = None
    ) -> builtins.list[ObjectMeta]:
        del grant
        with self._lock:
            return sorted(
                (
                    ObjectMeta(key=k, size=len(v))
                    for k, v in self.objects.items()
                    if k.startswith(prefix)
                ),
                key=lambda meta: meta.key,
            )

    def put(
        self,
        key: str,
        data: bytes,
        *,
        if_none_match: bool = False,
        grant: Grant | None = None,
    ) -> bool:
        validate_tier_key(key)
        with self._lock:
            self.puts += 1
            self._check_fault(key, grant)
            if if_none_match and key in self.objects:
                return False
            self.objects[key] = data
            return True

    def delete(self, key: str, *, grant: Grant | None = None) -> None:
        validate_tier_key(key)
        with self._lock:
            self.deletes += 1
            self._check_fault(key, grant)
            self.objects.pop(key, None)

    def path(self, key: str) -> Path | None:
        del key
        return None
