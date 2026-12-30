"""Multi-threaded GIL-release and handle-sharing tests for ``livery.os``."""

from __future__ import annotations

import concurrent.futures
import threading
from pathlib import Path

import livery.os as los


def test_multithreaded_gil_release_on_lockfile_and_shared_reads(tmp_path: Path) -> None:
    """Blocking LockFile acquisition in a worker thread must release the GIL.

    A main-thread lock holder waits on a threading.Event set right before a
    worker enters blocking ``LockFile.acquire``, sleeps briefly, and releases
    the lock. If ``LockFile.acquire`` held the GIL while waiting, or if shared
    ``SharedFile`` reads raced unsafely, the threads would deadlock or corrupt
    reads.
    """
    pack = tmp_path / "pack.bin"
    payload = bytes(i % 251 for i in range(4096))
    los.atomic_write(pack, payload)

    lock_path = tmp_path / "contended.lock"
    initial_guard = los.LockFile(lock_path, token=b"main-holder")
    entering = threading.Event()
    active = 0
    active_guard = threading.Lock()

    with los.open_readonly_shared(pack) as shared:

        def _worker(worker_id: int) -> int:
            nonlocal active
            if worker_id == 0:
                los.set_background_qos()
                entering.set()
            with los.LockFile(
                lock_path,
                token=f"worker-{worker_id}".encode(),
                timeout=5.0,
                initial_backoff=0.001,
                max_backoff=0.005,
            ):
                with active_guard:
                    assert active == 0
                    active += 1
                off = (worker_id * 97) % (4096 - 64)
                chunk = shared.read_exact_at(off, 64)
                assert chunk == payload[off : off + 64]
                buf = bytearray(32)
                assert shared.read_into_at(off, buf) == 32
                assert bytes(buf) == payload[off : off + 32]
                with active_guard:
                    active -= 1
            return worker_id

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(_worker, idx) for idx in range(4)]
            assert entering.wait(timeout=5.0)
            assert initial_guard.release() is True
            results = [f.result(timeout=10.0) for f in futures]
            assert sorted(results) == [0, 1, 2, 3]
