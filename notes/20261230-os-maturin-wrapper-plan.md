# Python maturin wrapper for livery-os

Status: complete

Build and land `packages/python/os` (PyPI distribution `livery-os` `0.1.0`, import
`livery.os`, native module `livery.os._native`) wrapping `packages/rust/os`
(`livery-os` `0.1.0`) via PyO3 `0.27` and `maturin` (`abi3-py311` and free-threaded
`gil_used = false`), following
[20261229-rust-architecture-and-performance.md](20261229-rust-architecture-and-performance.md)
and [20261230-cbor-maturin-wrapper-plan.md](20261230-cbor-maturin-wrapper-plan.md).

## Ground-truth contracts (do not violate)

1. **Pure-Rust `livery-os` unchanged and thin 1:1 FFI delegation:** Do not edit
   `packages/rust/os`. Keep `packages/python/os` a thin PyO3 FFI boundary delegating
   directly to `livery_os` primitives without duplicating OS algorithms, retry math, or
   framing parsers in the wrapper crate.
2. **Parallel-session isolation:** Do not edit `packages/strongroom`, `packages/toolroom`,
   `packages/rust/cbor`, or `packages/python/cbor`.
3. **Safety, GIL release, and style:** `#![forbid(unsafe_code)]`,
   `#![deny(missing_docs)]`, `[lints] workspace = true`, `gil_used = false`, every
   blocking filesystem/process/lock call executed inside `py.detach(|| ...)`, no
   `livery/__init__.py`, zero em-dashes in repo files, and `100.0%` combined Python and
   Rust LLVM coverage on `packages/python/os`.
4. **Pythonic `pathlib.Path`, `OsError(OSError)`, and context-manager ergonomics:**
   Every path parameter accepts `str | os.PathLike[str]`, every path-returning function
   or property returns `pathlib.Path`, `OsError` subclasses Python's built-in `OSError`
   (preserving `.code` 1:1 with `livery_os::OsError::code()` alongside `.errno`,
   `.winerror`, `.filename`, `.filename2`, and `pickle` round-tripping), and stateful
   handles (`SharedFile`, `AtomicFile`, `AtomicDir`, `LockFile`) are `#[pyclass(frozen)]`
   with deterministic `__enter__` / `__exit__` lifecycle management.
5. **Co-release wheel readiness:** Because `livery-os` `0.1.0` publishes to Cargo in the
   same batched release wave rather than pre-existing on `crates.io`, prove the host
   `abi3` wheel build (`build_wheels(..., builder="host")`, `assert_wheels_valid`,
   `abi3audit`, and `cargo_paths_aside`) against a packaged `livery-os-0.1.0.crate`
   wave archive.

## Phases

### Phase 1: `packages/python/os` maturin wrapper, boundary tests, docs, and `abi3` wheel proof

- Status: landed
- Depends on: none
- Deliverables:
  - Scaffold `packages/python/os` via `fm new.package.maturin-module python/os`,
    configure `Cargo.toml` (`livery-os-native` cdylib wrapping
    `livery-os = { path = "../../rust/os", version = "0.1.0" }` and `pyo3 = "0.27"`),
    `pyproject.toml` (`name = "livery-os"`, `module-name = "livery.os._native"`), and
    `workshop.toml`, and register `livery-os` / `livery.os` in `CORE_ECOSYSTEM_DISTS`
    and root workspace invariant tests (`test_docs_workspace_invariants.py`,
    `test_mkdocstrings_workspace_invariants.py`, `test_namespaces.py`).
  - Implement `livery.os` (`OsError(OSError)`, `SharedFile`, `open_readonly_shared`,
    `AtomicFile`, `AtomicDir`, `atomic_write`, `atomic_write_if_absent`,
    `replace_atomic`, `read_bytes_retry`, `unlink_retry`, `CloneCache`, `clone_file`,
    `clone_tree`, `seal_readonly`, `remove_sealed_all`, `LockFile`, `process_alive`,
    `process_start_time`, `Host`, `current_host`, `resolve_platform_data_dir`,
    `resolve_xdg_data_dir`, `resolve_xdg_cache_dir`, `resolve_xdg_config_dir`,
    `set_background_qos`, plus constants and `Literal` type aliases) with complete
    `_native.pyi` stubs and `py.typed`.
  - Author `README.md`, `docs/index.md`, and focused FFI-boundary `pytest` suites
    (`test_os_package.py`, `test_os_primitives.py`, `test_os_concurrency.py`) reaching
    `100.0%` combined Python + Rust LLVM coverage.
- Acceptance:
  - [x] `fm -C=<worktree> format.rustfmt --fix` (`0.6s`) and
    `fm -C=<worktree> format.ruff --fix` (`1.1s`) exit 0.
  - [x] `fm -C=<worktree> lint.ruff` (`2.8s`), `fm -C=<worktree> lint.clippy` (`1.5s`),
    and `fm -C=<worktree> lint.rustdoc` (`2.7s`) exit 0.
  - [x] `fm -C=<worktree> typecheck packages/python/os packages/workshop` (`22s`,
    including `ty`, `pyrefly`, `mypy`, `basedpyright`, and `typecheck.maturin-stubtest`)
    and `fm -C=<worktree> typecomplete.basedpyright packages/python/os` (`1.4s`) exit 0.
  - [x] `fm -C=<worktree> test packages/python/os` (`42s`) exits 0 and
    `fm -C=<worktree> coverage.report packages/python/os` reports
    `100.0% (913/913) - no missing lines or branches`.
  - [x] `fm -C=<worktree> lint.docstrings` (`3.5s`), `fm -C=<worktree> lint.docrefs`
    (`13s`), `fm -C=<worktree> lint.doclinks` (`0.6s`), `fm -C=<worktree> docs.build`
    (`2m29s`, 924 pages, `No issues found`), `fm -C=<worktree> layering.graph` (`2.4s`),
    `fm -C=<worktree> drift.check` (`4.2s`), `fm -C=<worktree> security.check --offline`
    (`1.3s`), and `fm -C=<worktree> check` exit 0.
  - [x] Host `abi3` wheel smoke build (`build_wheels(..., builder="host",
    wave_crates={"livery-os": ...})`) passes `assert_wheels_valid`, `abi3audit`, and
    `cargo_paths_aside` against packaged `livery-os-0.1.0.crate` (`10s`, producing
    `livery_os-0.1.0-cp311-abi3-macosx_11_0_arm64.whl`).

**Audit (2026-12-30):**
- Verified fresh in `/Users/willem/.local/share/footman/worktrees/livery/feat-os-maturin-wrapper`:
  - `fm -C=... lock` (`13s`) and `fm -C=... sync --offline` (`23s`): exit 0.
  - `fm -C=... format.rustfmt --fix` (`0.6s`) and `fm -C=... format.ruff --fix` (`1.1s`): exit 0.
  - `fm -C=... lint.ruff` (`2.8s`), `fm -C=... lint.clippy` (`1.5s`), `fm -C=... lint.rustdoc` (`2.7s`), `fm -C=... lint.docstrings` (`3.5s`), `fm -C=... lint.docrefs` (`13s`), `fm -C=... lint.doclinks` (`0.6s`), `fm -C=... layering.graph` (`2.4s`), `fm -C=... drift.check` (`4.2s`), `fm -C=... security.check --offline` (`1.3s`): all exit 0.
  - `fm -C=... typecheck packages/python/os packages/workshop` (`22s`; `ty` `0.5s`, `pyrefly` `0.6s`, `mypy` `0.8s`, `maturin-stubtest` `4.2s`, `basedpyright` `21s`) and `fm -C=... typecomplete.basedpyright packages/python/os` (`1.4s`): exit 0.
  - `fm -C=... test packages/python/os` (`42s`) and `fm -C=... coverage.report packages/python/os`: `100.0% (913/913) - no missing lines or branches`.
  - `fm -C=... test tests/test_workshop_workspace_invariants.py tests/test_mkdocstrings_workspace_invariants.py tests/test_docs_workspace_invariants.py tests/test_namespaces.py tests/test_python_workspace_invariants.py`: exit 0 (`31s`).
  - `fm -C=... docs.build`: exit 0 (`2m29s`, `924` pages, `No issues found`, `docs.rustdoc` scoped to `rust/cbor, rust/os`).
  - Host `abi3` wheel proof (`build_wheels(..., builder="host", wave_crates={"livery-os": crate_tarball})`): exit 0 (`10s`), built `livery_os-0.1.0-cp311-abi3-macosx_11_0_arm64.whl`, passed `abi3audit`, `assert_wheels_valid`, PEP 420 namespace check, and `cargo_paths_aside`.
- Contracts checked: `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`, `[lints] workspace = true`, `gil_used = false`, all blocking I/O and lock calls inside `py.detach`, `pathlib.Path` returned from all path getters and resolvers, `OsError` subclasses `OSError`, no `livery/__init__.py`, zero em-dashes across added/modified files, and `packages/rust/os`, `packages/rust/cbor`, `packages/python/cbor`, `packages/strongroom`, and `packages/toolroom` untouched.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| None | - | - |

## Decision record

- **2026-12-30:** Place the wrapper at `packages/python/os` (symmetric with
  `packages/rust/os` and `packages/python/cbor`, under `[subtrees."packages/python".docs]
  prefix = "python"`).
- **2026-12-30:** Subclass Python's built-in `OSError` for `livery.os.OsError` (mapping
  `livery_os::OsError::code()` 1:1 to `.code` while populating `.errno`, `.winerror`,
  `.filename`, and `.filename2` from underlying `std::io::Error` and path fields), accept
  `str | os.PathLike[str]` everywhere, return `pathlib.Path` from all path getters and
  resolvers, and release the GIL via `py.detach(|| ...)` around all blocking OS and
  filesystem calls.
- **2026-12-30:** Keep wrapper tests focused on the Python <-> Rust FFI boundary
  (package/free-threaded contract, `Path`/`PathLike` and buffer marshaling, `OsError`
  mapping and `pickle` round-trips, `with` context-manager commit/abort/release and
  use-after-close safety, one smoke call per primitive, and multi-threaded GIL-release
  contention) rather than duplicating `packages/rust/os`'s internal unit and Kani suites.

## Open

1. Willem: Batch-release `livery-os` `0.1.0` (Cargo) and `livery-os` `0.1.0` (PyPI)
   alongside `livery-cbor` `0.4.0` and `packages/python/cbor` `0.1.0`.
