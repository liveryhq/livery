# livery-extensions-scikit-build-core

Native Python extension modules built with `scikit-build-core` and CMake,
without requiring Conan or `nanobind`. Listed as `scikit-build-core` in a
package's `workshop.toml`:

```toml
extensions = ["scikit-build-core"]

[scikit-build-core]
wheel-platforms = ["ubuntu-latest", "macos-latest", "windows-latest"]
wheel-builder = "cibuildwheel"   # or "host"
allow-pure-fallback = false      # true for optional-CUDA pure fallbacks
```

Provides:

- Deferred native install in `setup.sh` via `job-built-members` so toolroom
  `cmake` and `ninja` are on `PATH` before compiling.
- Pre-test editable freshness check and automatic rebuild in
  `phases.build.scikit-build-core-editable`, tracking both the package's own
  C/C++/CUDA/CMake sources and those of declared workspace sibling dependencies
  (such as `python-cmake-library` packages).
- Per-item pytest read-set invalidation via `python.test.extra-reads` when any
  native source in the package or its sibling dependencies changes.
- Release wheel matrix (`scikit-build-wheels`) supporting both `cibuildwheel`
  and `host` (`uv build --wheel`) builders and optional pure-Python fallbacks.
- Two `fm new.package` presets: `scikit-build-module` and
  `python-cmake-library`.
