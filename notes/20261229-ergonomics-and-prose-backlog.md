# Post-Rust ergonomics, structured task returns, and prose backlog

Status: proposed (deferred until after Stage 5 Rust crates land)

Captures the broad, cross-repository ergonomics and prose-hygiene items from the
2026-12-15 repository review that are intentionally deferred until after Stage 5
Rust (`livery-os`, `livery-strongroom`, `livery-toolroom`, `livery-footman`)
lands so wide mechanical diffs across Python packages do not collide with active
Rust porting.

## Deferred items

### 1. Configurable trunk branch (`M8`, `D12`)

- **Current state:** `"main"` is hardcoded across ~171 sites in `packages/workshop`
  and `packages/extensions/*` (`_sync.py`, `_rebase.py`, `_triggers.py`,
  `workflow`, `queue`, `issues`), while `git.default_branch(root)` in
  `packages/git/src/livery/git/_ops.py` queries `origin/HEAD`.
- **Target design:** Introduce `[workspace] default-branch` (defaulting to
  `"main"`, falling back to `git.default_branch(root)` where unconfigured) and
  thread one canonical trunk-branch accessor through Workshop, CI trigger
  compilation, workflow verbs, and the merge queue so `trunk` or `master`
  repositories work without code changes.

### 2. Structured return values across all `@task` functions (`M5`)

- **Current state:** 36 of 172 `@task` functions across `packages/` declare a
  structured return type (`dict`, `dataclass`, `NamedTuple`) for `fm --json`,
  leaving 136 tasks returning `None`.
- **Target design:** Audit the remaining `@task` entry points after `livery-footman`
  and `livery-toolroom` CLI surfaces settle, adding typed summary return models
  for machine-consumed verbs (`status`, `deploy.*`, `ci.*`, `release.*`,
  `env.*`, `lodge.*`, `drift.*`) and documenting the stable JSON schemas.

### 3. CLI help, error voice, and reference polish (`C3`, `C6`, `C8`, `C9`, `C11`, `FD5`, `FD11`, `FD12`)

- **Current state:** Minor help-text, parameter-naming, and documentation polish
  items across `footman` and `workshop` (`--dry-run` vs `--rehearse` phrasing in
  older doc examples, verb summary consistency, `footman` tutorial/manpage polish,
  and uniform CLI error-hint formatting).
- **Target design:** Run one cohesive CLI UX and docs consistency pass once the
  Rust `fm` / `toolroom` front-ends are in place.

### 4. Legacy em-dash sweep and `lint.prose` gate (`DC12`)

- **Current state:** Approximately 5,089 legacy em-dashes remain across older
  docstrings, comments, and site markdown (`packages/footman`,
  `packages/toolroom-registry`, `packages/tools`, `docs/`), even though all newly
  touched code and notes follow the zero-em-dash house style.
- **Target design:** Sweep remaining em-dashes package-by-package after active
  Python-to-Rust file churn subsides, then add a fast `lint.prose` gate check
  preventing regressions in prose and docstrings.

## Decision record

- **2026-12-29 (Decision `5A`):** Park `M8`/`D12`, `M5`, broad CLI polish
  (`C3`/`C6`/`C8`/`C9`/`C11`/`FD5`/`FD11`/`FD12`), and the repo-wide em-dash +
  `lint.prose` sweep (`DC12`) here until Stage 5 Rust crates have landed, while
  executing all operational bugs immediately via
  `notes/20261229-releases-queue-and-ci-hardening-plan.md`.
