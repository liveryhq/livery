"""Zstd compression, dictionary training, prefix deltas, and bypass policy.

`compression.zstd` (Python 3.14+) or `backports.zstd` (Python < 3.14)
loads lazily via `importlib.import_module` so the module stays importable
and cleanly typed against the Python 3.11 floor without suppressions.
"""

from __future__ import annotations

import hashlib
import importlib
import threading
from collections.abc import Sequence
from typing import Final, Protocol, cast

from livery.strongroom._errors import FormatError

ENCODING_PLAIN: Final = 0
ENCODING_ZSTD: Final = 1
ENCODING_ZSTD_DICT: Final = 2
ENCODING_ZSTD_DELTA: Final = 3

VALID_ENCODINGS: Final[frozenset[int]] = frozenset(
    {ENCODING_PLAIN, ENCODING_ZSTD, ENCODING_ZSTD_DICT, ENCODING_ZSTD_DELTA}
)

DEFAULT_ZSTD_LEVEL: Final = 3
DEFAULT_MIN_SAVINGS_PCT: Final = 5


class _ZstdDictProto(Protocol):
    @property
    def dict_content(self) -> bytes: ...

    @property
    def as_prefix(self) -> object: ...


class _ZstdModuleProto(Protocol):
    ZstdError: type[Exception]

    def ZstdDict(
        self, dict_content: bytes, /, *, is_raw: bool = False
    ) -> _ZstdDictProto: ...

    def compress(
        self,
        data: bytes,
        level: int | None = None,
        options: object | None = None,
        zstd_dict: object | None = None,
    ) -> bytes: ...

    def decompress(
        self,
        data: bytes,
        zstd_dict: object | None = None,
        options: object | None = None,
    ) -> bytes: ...

    def train_dict(
        self, samples: Sequence[bytes], dict_size: int
    ) -> _ZstdDictProto: ...


_MODULE_LOCK = threading.Lock()
_ZSTD_MODULE: _ZstdModuleProto | None = None
_DICT_CACHE_LOCK = threading.Lock()
_DICT_CACHE: dict[bytes, _ZstdDictProto] = {}
_PREFIX_CACHE: dict[bytes, _ZstdDictProto] = {}


def _import_zstd_module() -> object:
    try:
        return importlib.import_module("compression.zstd")
    except ModuleNotFoundError:
        return importlib.import_module("backports.zstd")


def _zstd() -> _ZstdModuleProto:
    global _ZSTD_MODULE
    with _MODULE_LOCK:
        if _ZSTD_MODULE is None:
            _ZSTD_MODULE = cast(_ZstdModuleProto, _import_zstd_module())
    return _ZSTD_MODULE


def cached_dict(dict_bytes: bytes) -> _ZstdDictProto:
    """Return a cached decoded `ZstdDict` keyed by the SHA-256 of its bytes."""
    key = hashlib.sha256(dict_bytes).digest()
    existing = _DICT_CACHE.get(key)
    if existing is not None:
        return existing
    compiled = _zstd().ZstdDict(dict_bytes, is_raw=False)
    with _DICT_CACHE_LOCK:
        _DICT_CACHE.setdefault(key, compiled)
        return _DICT_CACHE[key]


def cached_prefix(prefix_bytes: bytes) -> _ZstdDictProto:
    """Return a cached raw prefix `ZstdDict` keyed by the SHA-256 of its bytes."""
    key = hashlib.sha256(prefix_bytes).digest()
    existing = _PREFIX_CACHE.get(key)
    if existing is not None:
        return existing
    compiled = _zstd().ZstdDict(prefix_bytes, is_raw=True)
    with _DICT_CACHE_LOCK:
        _PREFIX_CACHE.setdefault(key, compiled)
        return _PREFIX_CACHE[key]


def clear_caches() -> None:
    """Clear decoded dictionary and prefix caches."""
    with _DICT_CACHE_LOCK:
        _DICT_CACHE.clear()
        _PREFIX_CACHE.clear()


def compress_zstd(data: bytes, *, level: int = DEFAULT_ZSTD_LEVEL) -> bytes:
    """Compress *data* as a standalone zstd frame."""
    return _zstd().compress(data, level=level)


def decompress_zstd(data: bytes) -> bytes:
    """Decompress a standalone zstd frame."""
    mod = _zstd()
    try:
        return mod.decompress(data)
    except mod.ZstdError as error:
        raise FormatError(
            f"zstd decompression failed: {error}", code="compression_error"
        ) from None


def compress_with_bypass(
    data: bytes,
    *,
    level: int = DEFAULT_ZSTD_LEVEL,
    min_savings_pct: int = DEFAULT_MIN_SAVINGS_PCT,
) -> tuple[int, bytes]:
    """Compress *data* with zstd unless savings fall below *min_savings_pct*.

    Empty payloads and payloads where zstd does not save at least
    *min_savings_pct* percent are returned untouched with `ENCODING_PLAIN`.
    """
    if not data:
        return (ENCODING_PLAIN, data)
    compressed = compress_zstd(data, level=level)
    if len(compressed) * 100 > len(data) * (100 - min_savings_pct):
        return (ENCODING_PLAIN, data)
    return (ENCODING_ZSTD, compressed)


def train_dictionary(samples: Sequence[bytes], *, dict_size: int = 32768) -> bytes:
    """Train a zstd dictionary from *samples* and return its raw bytes."""
    if not samples:
        raise FormatError(
            "dictionary training requires at least one sample",
            code="empty_collection",
        )
    if dict_size <= 0:
        raise FormatError("dictionary size must be positive", code="out_of_range")
    try:
        trained = _zstd().train_dict(samples, dict_size)
    except (_zstd().ZstdError, ValueError) as error:
        raise FormatError(
            f"zstd dictionary training failed: {error}", code="compression_error"
        ) from None
    return trained.dict_content


def compress_zstd_dict(
    data: bytes, dict_bytes: bytes, *, level: int = DEFAULT_ZSTD_LEVEL
) -> bytes:
    """Compress *data* against a trained zstd dictionary."""
    zdict = cached_dict(dict_bytes)
    return _zstd().compress(data, level=level, zstd_dict=zdict)


def decompress_zstd_dict(data: bytes, dict_bytes: bytes) -> bytes:
    """Decompress *data* against a trained zstd dictionary."""
    mod = _zstd()
    zdict = cached_dict(dict_bytes)
    try:
        return mod.decompress(data, zstd_dict=zdict)
    except mod.ZstdError as error:
        raise FormatError(
            f"zstd dictionary decompression failed: {error}",
            code="compression_error",
        ) from None


def compress_zstd_delta(
    data: bytes, prefix_bytes: bytes, *, level: int = DEFAULT_ZSTD_LEVEL
) -> bytes:
    """Compress *data* as a zstd frame referencing *prefix_bytes* as raw prefix."""
    prefix = cached_prefix(prefix_bytes)
    return _zstd().compress(data, level=level, zstd_dict=prefix.as_prefix)


def decompress_zstd_delta(data: bytes, prefix_bytes: bytes) -> bytes:
    """Decompress a zstd raw-prefix delta against *prefix_bytes*."""
    mod = _zstd()
    prefix = cached_prefix(prefix_bytes)
    try:
        return mod.decompress(data, zstd_dict=prefix.as_prefix)
    except mod.ZstdError as error:
        raise FormatError(
            f"zstd delta decompression failed: {error}", code="compression_error"
        ) from None
