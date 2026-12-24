# Build & CI Optimisation

Out-of-the-box defaults for Python packages in a workshop workspace, designed
so most repositories get fast, sound incremental CI with zero configuration.

## Active defaults

- **Native-manifest dependency edges:** `graph.manifest-edges` extracts
  `runtime`, `build`, `test`, and `extra:<name>` sibling edges straight from
  `pyproject.toml`. Duplicate same-ecosystem `[[depends]]` blocks in
  `workshop.toml` are refused.
- **Manifest-only version stamping:** Release stamps update `pyproject.toml`
  alone and never mutate `src/**/__init__.py`. Package `__version__` values
  resolve through `importlib.metadata.version(...)`.
- **Piece-granularity digests:** `pyproject.toml` (`interface`,
  `dependency-names`, and dotted sections), `uv.lock` (per-member resolved
  closures with local editable versions stripped), and `.py`/`.pyi` public API
  surfaces (`interface`) are digested independently so version stamps, floor
  bumps, and unrelated root keys wake zero unrelated checks.
- **Interface vs source narrowing:** Static typecheckers (`basedpyright`, `mypy`,
  `pyrefly`, `ty`) and API documentation (`mkdocstrings`) declare
  `dependency-surface = "interface"`. Editing a private function body in a
  dependency skips downstream static checks while still waking downstream
  runtime tests.
- **Autodetected plugin and harness isolation:** `[project.entry-points]`
  entries under `footman.tasks`/`footman.builtin` isolate plugin modules into
  dedicated sub-targets so host changes do not invalidate library consumers;
  `pytest11` / `livery.test_harness` entries isolate test harnesses.
- **Immediate hermeticity enforcement:** Observed pytest runs record reads,
  directory listings, and checkout writes, failing immediately on out-of-reach
  reads (including `.vscode/**`) or writes outside `.pytest_cache` and
  `.workshop/`.

## Tuning and overrides

- **Cold-checkout narrowing:** On first runs without recorded footprints,
  Python AST `references()` scans narrow extra/plugin dependency changes to the
  test files that actually import the changed module.
- **Opt out of item selection:** Set `[tests] selection = "off"` in a
  package's `workshop.toml` when tests depend on non-Python external state that
  the Python observer cannot trace.
