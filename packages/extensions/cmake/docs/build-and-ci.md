# Build & CI Optimisation

Out-of-the-box defaults for C, C++, CMake, Conan, and native Python binding
packages (`nanobind`, `scikit-build-core`) in a workshop workspace.

## Active defaults

- **Interface vs source separation:** `cpp` classifies exported headers
  (`include/**`, `src/**/*.{h,hh,hpp,hxx,cuh,inl,ipp}`) as the `interface` part
  and implementation files (`.c`, `.cc`, `.cpp`, `.cxx`, `.cu`) as `source`.
  Header `"interface"` digests strip `//` and `/* */` comments while preserving
  string and character literals; implementation `"interface"` digests remain
  constant.
- **Downstream static check narrowing:** `lint.clang-tidy` (and Python static
  typecheckers for `nanobind` / `scikit-build-core` packages) declare
  `dependency-surface = "interface"`. Editing a `.cpp` body without changing
  headers or `_native.pyi` skips downstream `clang-tidy` and Python typecheckers
  while still waking downstream `build.compile`, `test.ctest`, and
  `test.pytest`.
- **Native Conan manifest & lock pieces:** `conan` extracts sibling edges
  directly from `conanfile.py`, strips `version` stamps and requirement version
  ranges from `conanfile.py`'s `"interface"` piece digest, and digests
  `conan.lock` per package closure so unrelated version bumps wake zero
  unrelated consumers.
- **Incremental Ninja gate builds:** `build.configure` and `build.compile` run
  against `build/gate` with the Ninja generator and emit `compile_commands.json`
  for `clang-tidy`.
- **Single-home dependency closures:** `scikit-build-core` editable freshness
  tracking reuses `livery.workshop_sdk.dependencies_closure` so native dependency
  changes invalidate the same transitive set as the rest of the graph.

## Tuning and overrides

- **CMake flags:** Pass extra configure or build arguments after `--`, e.g.
  `fm build.configure -- -DACME_FAST=ON`.
- **Editable rebuild control:** Set `auto-rebuild = false` on
  `build.scikit-build-core-editable` to fail loudly instead of rebuilding stale
  editable extensions before tests.
