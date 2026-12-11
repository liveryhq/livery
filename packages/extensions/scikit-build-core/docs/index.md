# livery-extensions-scikit-build-core

Native Python extension modules built with `scikit-build-core` and CMake,
decoupled from Conan and `nanobind`.

```toml
extensions = ["scikit-build-core"]

[scikit-build-core]
wheel-platforms = ["ubuntu-latest", "macos-latest", "windows-latest"]
wheel-builder = "cibuildwheel"
allow-pure-fallback = false
```

## Contract keys

- `[scikit-build-core] kind`: `"module"` (default) for compiled extension
  modules built into platform wheels, or `"library"` for pure-Python sibling
  packages bundling shared C/C++ headers and `Config.cmake` (no wheel matrix
  required).
- `[scikit-build-core] wheel-platforms`: required non-empty list of CI runner
  labels for `kind = "module"` packages that build platform wheels during
  releases.
- `[scikit-build-core] wheel-builder`: `"cibuildwheel"` (default) builds and
  repairs wheels through `cibuildwheel`; `"host"` runs `uv build --wheel`
  directly on each runner (useful on self-hosted CUDA or host runners).
- `[scikit-build-core] allow-pure-fallback`: `false` (default) refuses any
  `none-any` wheel; `true` accepts a pure-Python fallback wheel when an
  optional native toolchain (such as CUDA) is absent.

## Presets

- `fm new.package.scikit-build-module`: Python package with a C/C++ extension
  module compiled via `scikit-build-core` and CMake.
- `fm new.package.python-cmake-library`: Pure-Python sibling package bundling
  shared C/C++ headers and `<slug>Config.cmake` (with `include_dir()` and
  `cmake_dir()`) so native modules share C++ code through normal workspace
  dependencies rather than an ambient root directory.

## Editable freshness and narrowing

`build.scikit-build-core-editable` runs before `test.pytest` during `fm check`.
It fingerprints the package's own C/C++/CUDA/CMake files and those of its
declared workspace dependencies, skipping quickly when current and rebuilding
stale editable installations automatically (or failing loudly when
`auto-rebuild = false`). When `pytest` is listed, `python.test.extra-reads`
adds those native source paths to per-item test read-sets so native edits
invalidate proved test units for the module and its Python dependents.
