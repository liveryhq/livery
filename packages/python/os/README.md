# livery-os

Cross-platform OS and filesystem foundation primitives for Python, compiled in Rust on
top of the `livery-os` crate with PyO3 (`abi3-py311` and free-threaded `gil_used = false`).

Every path argument accepts `pathlib.Path` (or any `str | os.PathLike[str]`), every
path getter or directory resolver returns `pathlib.Path`, blocking syscalls release the
GIL, and errors raise `livery.os.OsError` (a `OSError` subclass carrying a closed
`snake_case` `.code`).

```python
from pathlib import Path
import livery.os as los

root = Path("/tmp/livery-os-demo")
with los.LockFile(root / "repo.lock"):
    ts = los.UtcTimestamp.now()
    los.atomic_write(root / "blob.bin", b"header-payload", durability="os")
    los.seal_readonly(root / "blob.bin")
    rung = los.clone_file(root / "blob.bin", root / "view" / "blob.bin", mode="readonly")

    with los.open_readonly_shared(root / "view" / "blob.bin") as sf:
        assert sf.read_exact_at(7, 7) == b"payload"
        assert len(str(ts)) == los.UtcTimestamp.LEN

los.remove_sealed_all(root)
```
