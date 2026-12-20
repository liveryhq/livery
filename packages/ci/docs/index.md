# livery.ci

Host-neutral CI workflow compiler for GitHub Actions, Gitea Actions, and
GitLab CI.

## Design rules

- Structured expressions only: every reference, interpolation, and
  condition uses AST nodes ([livery.ci.OutputRef][],
  [livery.ci.MatrixRef][], [livery.ci.InputRef][],
  [livery.ci.EventRef][], [livery.ci.FormatExpr][], and condition
  combinators). Constructors reject raw host expression tokens so host
  syntax cannot leak between backends.
- Honest capabilities: each [livery.ci.Backend][] declares the set of
  capabilities it supports and raises [livery.ci.Unsupported][] when a
  caller asks for a feature the backend does not provide.
- Deterministic output: rendering the same [livery.ci.PipelineSpec][]
  always produces identical bytes.
- Stdlib-only runtime: `livery.ci` imports only the Python standard
  library and loads backends lazily on first access.

## Built-in backends

- [livery.ci.GithubActions][]: renders `.github/workflows/*.yml` with
  commit-SHA-pinned actions, dynamic `fromJSON` matrices, action caches,
  permissions, deployment environments, OIDC, and Pages deployment.
- [livery.ci.GiteaActions][]: renders `.gitea/workflows/*.yml` for Gitea
  28.0 or later with dynamic `fromJSON` matrices, pinned v4 actions, and
  explicit `shell: bash` on POSIX helper steps.
- [livery.ci.GitlabCI][]: renders `.gitlab-ci.yml` and dynamic child
  pipelines (`render_child`) for GitLab 18.2 Free/CE or later with typed
  `spec: inputs:` bound strictly into `variables:`, interruptible
  auto-cancellation, guarded `rules: changes:` compacted to at most 50
  patterns, single-job `pages: { publish: }`, and `strategy: mirror`
  child triggers.

## Extending and testing

Register custom backends with [livery.ci.register_backend][] and look
them up through [livery.ci.backend][] or [livery.ci.default_backend][].
Run [livery.ci.testing.run_backend_conformance][] against any backend to
verify capability honesty, determinism, path compaction, and isolation
from foreign expression syntax.
