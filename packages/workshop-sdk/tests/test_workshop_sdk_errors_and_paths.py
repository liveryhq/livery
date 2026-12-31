"""Unit tests for SdkError, pickle preservation, and workspace path validation."""

from __future__ import annotations

import pickle
from typing import Any

import pytest

from livery.workshop_sdk import (
    ALL_SDK_ERROR_CODES,
    SdkError,
    SdkErrorCode,
    normalize_relpath,
)
from livery.workshop_sdk._path import validate_series_name


def test_sdk_error_codes_repr_and_pickle_roundtrip() -> None:
    expected: set[SdkErrorCode] = {
        "unbound_host",
        "capability_denied",
        "invalid_path",
        "tool_denied",
        "exec_failed",
        "exec_timeout",
        "invalid_payload",
    }
    assert expected == ALL_SDK_ERROR_CODES

    for code in sorted(ALL_SDK_ERROR_CODES):
        err = SdkError(f"boom for {code}", code=code)
        assert err.code == code
        assert str(err) == f"boom for {code}"
        assert repr(err) == f"SdkError('boom for {code}', code={code!r})"

        restored = pickle.loads(pickle.dumps(err))
        assert isinstance(restored, SdkError)
        assert restored.code == code
        assert str(restored) == str(err)


def test_sdk_error_rejects_unknown_runtime_code() -> None:
    bad_code: Any = "not_a_valid_code"
    with pytest.raises(ValueError, match="unknown SdkError code"):
        SdkError("bad", code=bad_code)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (".", "."),
        ("./.", "."),
        ("a/b/..", "a"),
        ("a/..//.", "."),
        (
            "packages/ci/src/livery/ci/__init__.py",
            "packages/ci/src/livery/ci/__init__.py",
        ),
        ("./packages//ci/./README.md/", "packages/ci/README.md"),
        ("packages/foo/../bar/baz.toml", "packages/bar/baz.toml"),
        (".workshop/observatory/dist", ".workshop/observatory/dist"),
        ("ab:cd/file.txt", "ab:cd/file.txt"),
        ("1:/file.txt", "1:/file.txt"),
    ],
)
def test_normalize_relpath_canonicalizes_valid_paths(raw: str, expected: str) -> None:
    assert normalize_relpath(raw) == expected


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        123,
        None,
        "foo\x00bar",
        "packages\\ci\\README.md",
        "\\UNC\\share",
        "/etc/passwd",
        "/packages/ci",
        "C:/Windows/System32",
        "c:relative.txt",
        "a:b/file.txt",
        "..",
        "../outside",
        "packages/../../outside",
    ],
)
def test_normalize_relpath_rejects_invalid_or_escaping_paths(bad_path: Any) -> None:
    with pytest.raises(SdkError) as exc_info:
        normalize_relpath(bad_path)
    assert exc_info.value.code == "invalid_path"


@pytest.mark.parametrize(
    "series",
    [
        "metrics",
        "queue/state",
        "proved/batches",
        "observatory/index",
    ],
)
def test_validate_series_name_accepts_clean_names(series: str) -> None:
    assert validate_series_name(series) == series


@pytest.mark.parametrize(
    "bad_series",
    [
        "",
        None,
        42,
        "metrics\x00bad",
        "queue\\state",
        "/metrics",
        "metrics/",
        "queue//state",
        ".",
        "..",
        "queue/./state",
        "queue/../state",
    ],
)
def test_validate_series_name_rejects_malformed_names(bad_series: Any) -> None:
    with pytest.raises(SdkError) as exc_info:
        validate_series_name(bad_series)
    assert exc_info.value.code == "invalid_payload"
