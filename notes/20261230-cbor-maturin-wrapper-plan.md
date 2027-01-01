# Python maturin wrapper for livery-cbor

Status: complete

Build and land `packages/python/cbor` (PyPI distribution `livery-cbor` `0.1.0`, import
`livery.cbor`, native module `livery.cbor._native`) wrapping `packages/rust/cbor`
(`livery-cbor` `0.3.0`) via PyO3 `0.27` and `maturin` (`abi3-py311` and free-threaded
`gil_used = false`).

## Ground-truth contracts (do not violate)

1. **Pure-Rust core unchanged:** Do not edit `packages/rust/cbor` or call APIs added
   after `0.3.0` (`head_len`, `ConstWriter`) so `floor = "0.3.0"` builds cleanly
   against `crates.io` during `cargo_paths_aside` and `floor_legs`.
2. **Strongroom unchanged:** Do not edit `packages/strongroom`; its zero-dependency
   pure-Python `livery.strongroom.cbor` stays intact until Strongroom moves to
   `maturin`.
3. **Safety and style:** `#![forbid(unsafe_code)]`, `#![deny(missing_docs)]`,
   `[lints] workspace = true`, no `livery/__init__.py`, no em-dashes in repo files,
   and `100.0%` combined Python and Rust LLVM coverage.
4. **Canonical parity:** Full compliance with `packages/rust/cbor/spec/cbor.md` and
   all `77` positive cases and `56` refusals in
   `packages/rust/cbor/spec/vectors/cbor.json`.
5. **Docs ownership:** On `maturin` packages holding both `rust` and `python`,
   `docs.rustdoc` yields `docs/_generated/api/` and `nav.api.toml` to
   `docs.mkdocstrings`.

## Phases

### Phase 1: `packages/python/cbor` wrapper, `docs.rustdoc` and PyO3 coverage fixes, tests, and live `abi3` wheel proof

Status: landed
Depends on: none

Deliverables:
- Fix `packages/extensions/rust/src/livery/extensions/rust/_docs.py` (`_owns_api_docs`)
  so `maturin` packages yield API docs to `docs.mkdocstrings`, with regression test in
  `packages/extensions/rust/tests/test_rust_docs.py`.
- Filter uninstantiated PyO3 `#[pymethods]` generic stub spans (1-character attribute
  markers with count 0) in
  `packages/extensions/coverage/src/livery/extensions/coverage/_readings.py`
  (`from_llvm_json`), with unit test in
  `packages/extensions/coverage/tests/test_coverage_readings.py`.
- Widen `LOCK_FILES` in `packages/workshop/src/livery/workshop/_sync.py` to include
  `packages/*/*/pyproject.toml`, and fix two `mypy 2.5.0` findings in
  `packages/workshop/src/livery/workshop/_tools.py` and
  `packages/workshop/tests/test_workshop_sync_install.py`.
- Mount `"maturin"` in root `workshop.toml` (canonical list without redundant
  `"python"`), configure `[subtrees."packages/python".docs] prefix = "python"`,
  scaffold and configure `packages/python/cbor` (`livery-cbor-native` cdylib wrapping
  `livery-cbor = "0.3.0"`), and update `CORE_ECOSYSTEM_DISTS` plus root invariant tests.
- Implement `livery.cbor` (`encode`, `encode_into`, `encoded_len`, `decode`,
  `validate`, `Raw`, `Reader`/`ArrayReader`/`MapReader`,
  `Writer`/`ArrayWriter`/`MapWriter`, `CodecError`, and canonical key helpers), using
  monotonic `frame_id` guards on streaming container handles to reject stale-handle
  access across sibling containers.
- Add docs, pinned package tests, full golden vector tests, edge-case codec tests, and
  streaming/concurrency/stale-handle tests reaching `100.0%` combined Python + Rust
  coverage.

Acceptance:
- [x] `fm format.rustfmt --fix` and `fm format.ruff --fix` exit 0.
- [x] `fm lint.ruff`, `fm lint.clippy`, and `fm lint.rustdoc` exit 0.
- [x] `fm typecheck packages/python/cbor packages/extensions/coverage packages/extensions/rust packages/workshop` exits 0 (including `typecheck.maturin-stubtest` and `typecomplete.basedpyright`).
- [x] `fm test packages/python/cbor` exits 0 and `fm coverage.report packages/python/cbor` reports `100.0%`.
- [x] `fm test packages/extensions/rust/tests/test_rust_docs.py`, `fm test packages/extensions/coverage/tests/test_coverage_readings.py`, and root invariant tests exit 0.
- [x] `fm lint.docstrings`, `fm lint.docrefs`, `fm docs.build`, `fm layering.graph`, `fm drift.check`, and `fm security.check --offline` exit 0.
- [x] Host `abi3` wheel smoke build (`build_wheels(..., builder="host")`) passes `assert_wheels_valid`, `abi3audit`, and `cargo_paths_aside` against `livery-cbor` `0.3.0`.

Audit:
- `fm sync --offline`: exit 0 (`14s`).
- `fm test packages/python/cbor`: exit 0 (`27s`, `build.cargo` `1.1s`, `test.nextest` `2.2s`, `build.maturin-editable` `11s`, `test.pytest` `26s`).
- `fm coverage.report packages/python/cbor`: `100.0% (2369/2369) - no missing lines or branches` (`8.5s`).
- `fm format.rustfmt --fix` (`0.6s`), `fm format.ruff --fix` (`1.5s`): exit 0.
- `fm lint.ruff` (`4.8s`), `fm lint.clippy` (`1.4s`), `fm lint.rustdoc` (`0.9s`), `fm lint.docstrings` (`2.0s`), `fm lint.docrefs` (`7.8s`), `fm layering.graph` (`1.1s`), `fm drift.check` (`4.3s`), `fm security.check --offline` (`1.5s`): all exit 0.
- `fm typecheck packages/python/cbor packages/extensions/coverage packages/extensions/rust packages/workshop`: exit 0 (`11s`; `pyrefly` `0.5s`, `ty` `0.5s`, `maturin-stubtest` `3.1s`, `mypy` `4.8s`, `basedpyright` `11s`).
- `fm typecomplete.basedpyright packages/python/cbor`: exit 0 (`0.9s`).
- `fm test packages/extensions/coverage/tests/test_coverage_readings.py`: exit 0 (`7.2s`, no uncovered hints on changed lines).
- `fm test packages/extensions/rust/tests/test_rust_docs.py`: exit 0 (`16s`).
- `fm test tests/test_workshop_workspace_invariants.py tests/test_mkdocstrings_workspace_invariants.py tests/test_namespaces.py tests/test_extension_imports.py tests/test_session_guards.py`: exit 0 (`26s`).
- `fm test packages/workshop/tests/test_workshop_sync_install.py`: exit 0 (`12s`).
- `fm docs.build`: exit 0 (`2m45s`, `921` pages, `No issues found`, `Build finished in 106.39s`; `docs.rustdoc` covered only `rust/cbor` and `rust/os`).
- Host `abi3` wheel proof (`build_wheels(..., builder="host")`): exit 0 (`22s`), produced `['livery_cbor-0.1.0-cp311-abi3-macosx_11_0_arm64.whl']`, passed `assert_wheels_valid`, `abi3audit`, and `cargo_paths_aside` against live `crates.io` `livery-cbor 0.3.0`.
- Full-gate follow-up fixes:
  - `packages/extensions/rust/src/livery/extensions/rust/extension.toml`: narrowed `[categories] source` from `["src/**", "build.rs"]` to `["src/**/*.rs", "build.rs"]` so `.py`/`.pyi` files under `src/` on `maturin` packages stay owned by `python`.
  - `packages/extensions/python/src/livery/extensions/python/_wheels.py`: prepended `package.directory / "src"` to `MYPYPATH` in `verify_native_stubs` so `mypy 2.5.0` `stubtest` checks `.pyi` stubs even when `py.typed` is absent.
  - `packages/workshop/tests/test_workshop_vocabulary.py`: updated `RUNTIME[("_sync", "pyproject.toml")]` from `2` to `3` to cover `LOCK_FILES`'s `packages/*/*/pyproject.toml` entry.
  - `tests/test_docs_workspace_invariants.py`: added `"python/cbor": "python.cbor"` to the package tree golden.
  - `tests/test_python_workspace_invariants.py`: accounted for `"rust"` contributing `Cargo.toml` to `VERSION_FILES` and `REQUIREMENTS` on `maturin` packages.
  - `packages/footman/tests/test_sections.py`: typed `_item` return binding for `mypy 2.5.0` `no-any-return`.
  - `packages/extensions/maturin/src/livery/extensions/maturin/_coverage.py`: updated `_merge_and_export` to export per binary and skip uninstrumented `.so` binaries reporting `no coverage data found` (e.g. after `uv sync` rebuilds a package without `-C instrument-coverage`), with regression test in `packages/extensions/maturin/tests/test_maturin_edge_cases.py`.
  - `packages/extensions/maturin/src/livery/extensions/maturin/content/package/.gitignore`: added `*.so`, `*.pyd`, and `*.pdb` so compiled editable native binaries are never committed (preventing Windows `llvm-cov` from reading a macOS `.so`).
- Em-dash check across all added/modified files: `0` matches.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| `livery-cbor` standalone `maturin` wrapper (proves the `maturin` path) | `livery-strongroom` native `maturin` wheel linking `livery-cbor` directly (optional; both can coexist) | active |

## Decision record

- 2026-12-30, Willem: Defer `livery-cbor 0.4.0` Cargo release until after proving the
  `maturin` wrapper with an ergonomic Python API.
- 2026-12-30, Willem: Place the wrapper at `packages/python/cbor` (symmetric with
  `packages/rust/cbor`, clean `packages/python/cbor/v0.1.0` tag stream away from
  retired `packages/cbor/v0.0.0`) and add `[subtrees."packages/python".docs] prefix =
  "python"`.
- 2026-12-30, Willem: Track declarative per-package wheel target control, `musllinux`
  compilation, and Alpine container wheel testing (paired with a future `docker`
  extension) in issue `#2539` (`https://github.com/liveryhq/livery/issues/2539`).
- 2026-12-30: Keep `packages/python/cbor` pinned to `livery-cbor` `0.3.0` APIs
  (`version = "0.3.0"`) so release wheel floor checks resolve against the
  already-published `crates.io` crate without requiring a preliminary Cargo release.
  Remove the redundant `[[depends]]` edge from `packages/python/cbor/workshop.toml`
  since `Cargo.toml` owns that edge.
- 2026-12-30: Strip uninstantiated PyO3 `#[pymethods]` 1-char zero-count stub spans in
  `maturin._coverage._strip_pyo3_pymethod_stubs` (keeping `coverage` PyO3-agnostic) so
  every `maturin` package can meet the `100.0%` coverage floor honestly without
  excluding real source lines.
- 2026-12-30: Applied zero-copy review polish in `packages/python/cbor/src/`:
  `EncodedAtom::Bytes(&'a [u8])`, unified `py.detach` across `validate_py` and
  `PyRaw::from_validated_vec`, `&'a str` borrowed `key_cache` entries in
  `decode_slice`, and `PyBackedStr` keys in `collect_sorted_dict_entries`,
  `is_canonical_key_order_py`, and `canonical_sort_keys_py`.
- 2027-01-01, Willem: The workshop reads and writes CBOR with `livery.cbor`
  directly, and never turns it into JSON on the way. It depends on the release
  on PyPI, not on `packages/python/cbor`. uv refuses an index source for a
  workspace member, so `use-release = true` in the package's `workshop.toml`
  keeps the package out of the uv members. Its own tests, type checks and stub
  check still run on its source, which they put first on `PYTHONPATH`.
  `fm workflow.update` takes a newer release.
  Decoding CI's 7,673 stored records (135 MB) took 1.47 s instead of 6.76 s, and
  encoding them 0.65 s instead of 5.56 s, with the same values and bytes.
  `livery.toolroom`, `livery.toolroom_registry` and `livery.strongroom` still
  use `livery.strongroom.cbor`.

## Open

1. Willem: After this PR merges, decide whether to release `livery-cbor` `0.4.0`
   (Cargo) and `livery-cbor` `0.1.0` (PyPI).
2. Willem: `livery-cbor` `0.1.0` has wheels for macOS arm64, Linux x86-64 and
   Windows x86-64, and a source distribution. On Linux arm64, macOS x86-64 and
   Windows arm64 an install of the next `livery-workshop` release builds it with
   Rust. Decide whether to release `livery-cbor` with wheels for those three
   before the next `livery-workshop` release.
