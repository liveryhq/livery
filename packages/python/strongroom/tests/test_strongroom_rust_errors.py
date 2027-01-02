"""Every refusal has the right class and code, and Python exceptions pass unchanged."""

from __future__ import annotations

import errno
import pickle
from pathlib import Path
from typing import get_args

import pytest

import livery.strongroom_rust as sr
from livery.strongroom_rust._errors import _rebuild
from livery.strongroom_rust._native import _format_error_codes
from python_strongroom_helpers import DictTier, new_store, set_ref

CLASSES: dict[str, type[sr.StoreError]] = {
    "digest_mismatch": sr.IntegrityError,
    "io": sr.StoreIOError,
    "lock_timeout": sr.LockTimeout,
    "manifest_error": sr.ManifestError,
    "not_fast_forward": sr.NotFastForward,
    "object_erased": sr.ErasedObject,
    "object_missing": sr.MissingObject,
    "policy_denied": sr.PolicyDenied,
    "ref_conflict": sr.RefConflict,
    "ref_protected": sr.RefProtected,
    "source_unavailable": sr.Unreachable,
    "store_error": sr.StoreError,
    "unknown_namespace": sr.UnknownNamespace,
    "write_once_refused": sr.WriteOnceRefused,
}


def test_the_format_codes_are_those_of_the_crate() -> None:
    assert sorted(_format_error_codes()) == sorted(get_args(sr.FormatErrorKind))


@pytest.mark.parametrize(("code", "kind"), CLASSES.items())
def test_each_code_has_its_class(code: sr.ErrorCode, kind: type[sr.StoreError]) -> None:
    error = _rebuild("why", code, None, None, None)
    assert type(error) is kind
    assert kind("why").code == code
    assert str(error) == "why"


@pytest.mark.parametrize("code", get_args(sr.FormatErrorKind))
def test_each_format_code_makes_a_format_error(code: sr.FormatErrorKind) -> None:
    error = _rebuild("why", code, None, None, None)
    assert type(error) is sr.FormatError
    assert error.code == code


@pytest.mark.parametrize(
    "error",
    [
        sr.PolicyDenied("no", status=403),
        sr.FormatError("bad", code="bad_magic"),
        sr.LockTimeout("slow", path="/lock"),
        sr.StoreIOError("disk", errno=errno.ENOSPC, filename="/file"),
    ],
)
def test_pickle_keeps_every_attribute(error: sr.StoreError) -> None:
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error)
    assert str(copy) == str(error)
    for name in ("code", "status", "path", "errno", "filename"):
        assert getattr(copy, name, None) == getattr(error, name, None)


def test_a_race_can_be_caught_by_its_base_class() -> None:
    assert issubclass(sr.WriteOnceRefused, sr.RefConflict)
    assert issubclass(sr.NotFastForward, sr.RefConflict)
    assert issubclass(sr.StoreIOError, OSError)


def test_an_io_error_says_which_file(tmp_path: Path) -> None:
    missing = tmp_path / "absent"
    with new_store(tmp_path / "store") as store, store.batch() as batch:
        with pytest.raises(OSError, match="absent") as caught:
            batch.put_file(missing)
        batch.abort()
    assert isinstance(caught.value, sr.StoreIOError)
    assert caught.value.errno == errno.ENOENT
    assert caught.value.filename == str(missing)


def test_a_directory_without_a_store_is_refused(tmp_path: Path) -> None:
    with pytest.raises(sr.ManifestError):
        sr.Store.open(tmp_path)


def test_unknown_names_are_refused_with_the_choices(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="'sha256', 'blake3'"):
        sr.Store.create(tmp_path / "s", "md5")  # type: ignore[arg-type]
    assert not (tmp_path / "s").exists()


@pytest.mark.parametrize("method", ["get", "put", "list", "cas", "capabilities"])
def test_an_exception_from_a_tier_passes_unchanged(method: str) -> None:
    tier = DictTier()
    tier.fail_on = method
    with pytest.raises(ZeroDivisionError, match="from the tier") as caught:
        store = sr.Store.create_in(
            tier,
            namespaces=[sr.Namespace("main", sr.NamespaceConfig(mutation="volatile"))],
        )
        with store.batch() as batch:
            blob = batch.put(b"data")
            batch.commit()
        set_ref(store, "x", blob)
        store.objects()
        pytest.fail("the tier did not stop the store")
    assert caught.value is tier.failure


def test_keyboard_interrupt_passes_a_tier() -> None:
    tier = DictTier()
    store = sr.Store.create_in(tier)
    tier.failure = KeyboardInterrupt()
    tier.fail_on = "put"
    with pytest.raises(KeyboardInterrupt), store.batch() as batch:
        batch.put(b"data")


@pytest.mark.parametrize(
    "error",
    [
        sr.IntegrityError("x"),
        sr.ErasedObject("x"),
        sr.ManifestError("x"),
        sr.StoreError("x"),
        sr.RefConflict("x"),
        sr.WriteOnceRefused("x"),
        sr.NotFastForward("x"),
        sr.RefProtected("x"),
        sr.PolicyDenied("x", status=403),
        sr.Unreachable("x", status=500),
        sr.FormatError("x", code="truncated"),
        sr.UnknownNamespace("x"),
        sr.LockTimeout("x"),
        sr.StoreIOError("x", errno=errno.EIO),
    ],
)
def test_a_store_error_from_a_tier_keeps_its_meaning(error: sr.StoreError) -> None:
    tier = DictTier()
    store = sr.Store.create_in(tier)
    tier.failure = error
    tier.fail_on = "put"
    with pytest.raises(type(error)) as caught, store.batch() as batch:
        batch.put(b"data")
    assert caught.value.code == error.code
    assert caught.value.status == error.status


def test_a_status_that_is_no_number_is_left_out() -> None:
    tier = DictTier()
    store = sr.Store.create_in(tier)
    tier.failure = sr.PolicyDenied("no", status="closed")  # type: ignore[arg-type]
    tier.fail_on = "put"
    with pytest.raises(sr.PolicyDenied) as caught, store.batch() as batch:
        batch.put(b"data")
    assert caught.value.status is None


def test_a_lock_that_stays_taken_says_which_file(tmp_path: Path) -> None:
    refused: list[sr.LockTimeout] = []

    def clock() -> int:
        # The sweep asks for the time while it has the lock. The time limit is short
        # because this call can never get it.
        if (tmp_path / "s" / sr.MANIFEST_NAME).exists():
            other = sr.Store.open(tmp_path / "s", index_lock_timeout=0.01)
            try:
                with other.batch() as batch:
                    batch.put(b"data")
            except sr.LockTimeout as error:
                refused.append(error)
        return 1_700_000_000_000_000_000

    store = sr.Store.create(tmp_path / "s", clock_ns=clock)
    store.sweep()
    assert refused
    assert refused[0].code == "lock_timeout"
    assert refused[0].path is not None
    assert Path(refused[0].path).is_relative_to(tmp_path / "s")
