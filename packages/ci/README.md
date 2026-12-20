# livery-ci

Host-neutral CI workflow compiler for GitHub Actions, Gitea Actions, and
GitLab CI.

Callers build a typed, host-neutral `PipelineSpec` using structured
expression and condition nodes rather than raw host syntax. Each
registered `Backend` renders that specification into its own workflow
files and declares its capabilities honestly.

- Built-in backends: `GithubActions`, `GiteaActions` (Gitea 28.0 or
  later), and `GitlabCI` (GitLab 18.2 Free/CE or later).
- Open registry: `register_backend` lets any caller add another CI
  backend and verify it against the conformance suite in
  `livery.ci.testing`.
- Runtime dependencies: the Python standard library, nothing else.

Part of the [livery monorepo](https://github.com/liveryhq/livery).
