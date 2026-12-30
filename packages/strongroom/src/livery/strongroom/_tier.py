"""Unified `object_store`-shaped tier backend contract and errors."""

from __future__ import annotations

import builtins
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Protocol

from livery.strongroom._errors import StoreError


class PolicyDenied(StoreError):
    """A remote tier denied access (HTTP 401, 403, or 451); abort without fallback."""

    _default_code: ClassVar[str] = "policy_denied"
    CODES: ClassVar[tuple[str, ...]] = ("policy_denied",)

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.status = status


@dataclass(frozen=True)
class TierCapabilities:
    """Operations and filesystem semantics supported by a `TierBackend`."""

    random_read: bool = True
    conditional_put: bool = True
    list_prefix: bool = True
    local_path: bool = False
    network_fs: bool = False


@dataclass(frozen=True)
class Grant:
    """Opaque authorization headers threaded through backend operations."""

    headers: tuple[tuple[str, str], ...] = ()

    def to_header_dict(self) -> dict[str, str]:
        """Return a mutable copy of the grant headers."""
        return dict(self.headers)


@dataclass(frozen=True)
class ObjectMeta:
    """Object key and byte length returned by `head` and `list`."""

    key: str
    size: int


def validate_tier_key(key: str) -> str:
    """Validate a canonical relative slash-separated tier object key."""
    if not key or key.startswith("/") or key.endswith("/") or "\\" in key:
        raise ValueError(f"invalid tier key {key!r}")
    if "\x00" in key:
        raise ValueError(f"tier key {key!r} contains NUL")
    for part in key.split("/"):
        if not part or part in (".", ".."):
            raise ValueError(f"tier key {key!r} contains invalid segment {part!r}")
    return key


class TierBackend(Protocol):
    """Storage tier interface mirroring `object_store`."""

    capabilities: TierCapabilities

    def get(self, key: str, *, grant: Grant | None = None) -> bytes: ...

    def get_range(
        self,
        key: str,
        offset: int,
        length: int,
        *,
        grant: Grant | None = None,
    ) -> bytes: ...

    def get_ranges(
        self,
        key: str,
        ranges: Sequence[tuple[int, int]],
        *,
        grant: Grant | None = None,
    ) -> builtins.list[bytes]: ...

    def head(self, key: str, *, grant: Grant | None = None) -> ObjectMeta: ...

    def list(
        self, prefix: str = "", *, grant: Grant | None = None
    ) -> builtins.list[ObjectMeta]: ...

    def put(
        self,
        key: str,
        data: bytes,
        *,
        if_none_match: bool = False,
        grant: Grant | None = None,
    ) -> bool: ...

    def delete(self, key: str, *, grant: Grant | None = None) -> None: ...

    def path(self, key: str) -> Path | None: ...
