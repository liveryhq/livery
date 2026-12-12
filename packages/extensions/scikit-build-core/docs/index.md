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
  module compiled via `scikit-build-core` and CMake (exporting
  `compile_commands.json` so `clang-tidy` lints its sources automatically).
- `fm new.package.python-cmake-library`: C++-first CMake library
  (`extensions = ["cmake", "scikit-build-core"]`, root `CMakeLists.txt`,
  `include/`, `cmake/`, and `tests/test_<slug>.cpp` for `ctest` and
  `clang-tidy`) bundled into a pure-Python wheel via `hatchling`
  `force-include` with `include_dir()` and `cmake_dir()` so native modules
  share C++ code through normal workspace and isolated wheel dependencies.

## Editable freshness, compile commands, and narrowing

`build.scikit-build-core-editable` runs before `test.pytest` during `fm check`.
It fingerprints the package's own C/C++/CUDA/CMake files and those of its
declared workspace dependencies, skipping quickly when current and rebuilding
stale editable installations automatically (or failing loudly when
`auto-rebuild = false`). Compiled modules also answer the `compile-commands`
query from their editable build directory so `clang-tidy` lints them cleanly
(yielding to `cmake` when a package lists both). When `pytest` is listed,
`python.test.extra-reads` adds those native source paths to per-item test
read-sets so native edits invalidate proved test units for the module and its
Python dependents.
