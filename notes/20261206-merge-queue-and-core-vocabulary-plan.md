# Merge queue and core vocabulary execution plan

Status: drafted 2026-12-06. Pre-flight rulings recorded in this note and in
`notes/20261023-core-vocabulary.md`. Uncommitted in the Wave 1A worktree, to
be committed with Wave 1's first change.

## Goal and strategy

Deliver a forge-neutral, zero-LLM-token merge queue (working across GitHub
Personal Free, GitHub Organizations, GitLab Free/CE, GitLab Paid, and Gitea)
alongside the remaining Core Vocabulary plans (`notes/20261023-core-vocabulary.md`)
and core slimming (`notes/20261122-core-inventory.md`), structured for parallel
agent execution:

- **Immediate relief in Wave 1 (Slice 1):** ship the pure deterministic serial
  queue state machine (`queue_tick(repo)`) and local CLI (`fm queue watch`) in
  a standalone `packages/extensions/queue/` extension so 10+ parallel agents
  stop burning orchestrator LLM tokens immediately.
- **Fastest zero-rework path to CI-hosted queue (Slice 2):** keep the critical
  path to Slice 2 at three sequential steps (`Track 1A -> Track 2A -> Track 3A`)
  by completing only the trigger rename (Plan 1) and the lean CI-model +
  forge CI-host split (Plan 2 core) before emitting the isolated CI queue
  workflow once in its permanent schema.
- **Zero throwaway work:** `queue_tick(repo)` written in Wave 1 is invoked
  verbatim by the isolated CI entry in Wave 3; permanent extension seams
  (`RepoConfig` data declarations, `submit` arming, `fm status`, and
  `ci.balance.proposals`) built in Wave 2 are reused directly by Plan 7's
  workflow extraction.
- **Opinionated 95% default preserved:** the default preset continues to
  deliver the trunk-based + PR + release-train workflow out of the box, while
  making issues, merge queues, destinations, and alternate workflows swappable
  extensions.

## Ground-truth contracts (do not violate)

1. **No throwaway workflow emitters.** Do not emit `queue.yml` or `main-check`
   branching into the legacy `_points.py` / `_ci_generate.py` model. Emit them
   once on Plan 2's trigger, `access`, and CI-host backend architecture.
2. **Untrusted code receives `minimal` access only.** Pull request jobs never
   advance or merge the queue and never receive `automation`, `admin`, or
   `org` credentials.
3. **Static Tier 1 isolation and automatic `privileged_paths`.** Every isolated
   Tier 1 job runs via a single `fm sync`-emitted `uv run --isolated --no-project`
   command with explicit `--with` entries (from `uv.lock`) under `python3 -I`,
   never inline `uv.lock` walker heredocs, never `setup.sh`, `tasks.py`, or
   `.repo.env`. `privileged_paths(root)` automatically derives root `CODEOWNERS`
   guards from the union of all editable `./packages/...` directories appearing
   in any isolated job's `--with` closure.
4. **Governance contributions are static data.** Extensions requesting labels,
   branch protection toggles (such as `strict`), or repo features (such as
   issues) declare pure static data; `govern` never imports extension Python.
5. **Solo-maintainer velocity stays frictionless.** `[owners] approvals = 0`
   remains supported (`solo/unprotected mode`), keeping `CODEOWNERS` and
   `privileged_paths` drift-checked while allowing green PRs touching Tier 1
   code to auto-merge without manual approval until contributors join.
6. **Uniform forge surface and identity roles.** Forge identity roles are
   `default` (omitted default: ephemeral job token in CI, everyday token at the
   desk), `automation` (`environment: automation`, `FORGE_TOKEN`), `admin`
   (`FORGE_ADMIN_TOKEN`), and `org` (`FORGE_ORG_TOKEN`). CI tasks declare
   `access` (`minimal` default, `write`, `admin`), never `role`. New
   `livery.forge` primitives (`pr.remove_label`, `pr.update_branch`) work on
   GitHub, GitLab, and Gitea with `FakeDriver` parity and recorded cassettes.
7. **Policy tuning never silently auto-merges.** `ci.balance.proposals`
   separates performance proposals (shard counts, safe under `auto-balance`)
   from policy/safety proposals (such as `[ci] main-check = "never"`, which
   mark `auto_merge = False` and require either active queue or `strict = true`
   protection before being suggested).

## Phases

Each track is gate-green and mergeable alone. Tracks within the same wave touch
disjoint packages/modules and are designed to run in parallel across agents.

### Wave 1 — Foundation, Slice 1 local queue, and independent Core Vocabulary

#### Track 1A (Critical path): Core Vocabulary Plan 1 — Rename and store migration
**Status:** Done (2026-12-06, ready for review/commit on `feat/wave-1a-core-vocabulary-rename`).

**Deliverables:**
- Rename `nightly` -> `scheduled`, `[[ci.schedule]]` -> `[[ci.tasks]]`, and
  points -> triggers (`gate` -> `pull-request`, `merge`, `scheduled`, `release`)
  across `packages/workshop/src/livery/workshop/_points.py`, `_ci_tasks.py`,
  `_ci_generate.py`, `_series.py`, `_traces.py`, `contract.toml`,
  `workshop.toml`, rendered workflows, and docs.
- Rename default environment `bot` -> `automation` and role label `run` ->
  `default` across `_governance.py`, `_ci_generate.py`, `_security.py`,
  `packages/workshop/docs/security.md`, and workflows.
- Add a temporary one-off hidden migration task (`ci.migrate-scheduled`) to
  migrate existing store series carrying `nightly` (`durations/nightly-*`,
  `metrics` rows, trace refs), run once after merge and removed in the
  follow-up cleanup PR.

**Acceptance:**
- [x] `fm sync --offline`, `fm format --fix`, `fm lint`, `fm typecheck`, `fm typecomplete`, `fm layering` exit 0.
- [x] `fm drift.check` exits 0.
- [x] `fm security.check --offline` exits 0 and reports `environment 'automation'`.
- [x] `pytest packages/workshop/tests/test_workshop_points.py packages/workshop/tests/test_workshop_traces.py packages/workshop/tests/test_workshop_templates.py packages/workshop/tests/test_workshop_migrate_scheduled.py` (plus full `packages/workshop/tests`, touched extension tests, and root `tests/`) exits 0.

#### Track 1B (Immediate relief): Merge Queue Slice 1 — Forge primitives and local queue extension
**Deliverables:**
- `packages/forge`: add `pr.remove_label(number, name)` and
  `pr.update_branch(number)` to `PullRequests` protocol, GitHub, GitLab, Gitea
  backends, and `FakeDriver`, with conformance tests and cassettes.
- New extension `packages/extensions/queue/`:
  - `extension.toml` declaring `[contract.root.queue]` (`label = "ci:queued"`,
    `mode = "serial"`, `poll-seconds = 15`).
  - Pure deterministic state machine `queue_tick(repo, *, label, ...)` handling
    FIFO ordering, behind-base branch update (`pr.update_branch`), waiting on
    pending `gate`, squash-merge when up-to-date and green (`pr.merge_now`),
    and eviction (comment + `pr.remove_label`) on merge conflict or red `gate`.
  - Footman plugin verbs: `fm queue tick`, `fm queue watch`, `fm queue status`,
    `fm queue add <pr>`, `fm queue drop <pr>`.

**Acceptance:**
- `pytest packages/forge/tests` exits 0 (including `remove_label` and
  `update_branch` conformance tests on `FakeDriver` and local containers/cassettes).
- `pytest packages/extensions/queue/tests` exits 0, proving serial FIFO advance,
  conflict eviction, red-CI eviction, up-to-date merge, and idempotent re-ticks.
- `fm check` exits 0.

#### Track 1C (Parallel CV): Core Vocabulary Plan 5 — Composition
**Deliverables:**
- Remove step `replaces`/`deletes` and file `[replaces]`/`[deletes]` in
  `packages/workshop/src/livery/workshop/_steps.py` and `_declaration.py`.
- Implement typed step outputs (`python-distributions`, `conan-package`), the
  "requiring extension wins" resolution rule for competing outputs and
  single-owner files, static refusal for unsatisfied reads, and `fm explain`
  reporting for steps skipped due to missing providers.
- Port `packages/extensions/nanobind/` (`#1729`) onto typed outputs.

**Acceptance:**
- `pytest packages/workshop/tests/test_workshop_extension_mount.py packages/extensions/nanobind/tests` exits 0.
- `grep -rn 'replaces\|deletes' packages/extensions/*/src/livery/extensions/*/extension.toml` returns no step/file replacement tables.
- `fm check` exits 0.

#### Track 1D (Parallel CV): Core Vocabulary Plan 6 — Delivery
**Deliverables:**
- Fix `#1309` (unmounted extension cleans up rendered files).
- Extend `packages/workshop/src/livery/workshop/_fragments.py` with
  written-once fragments tracked in per-root and per-package committed receipts,
  plus `when = "<answer>"` guards replacing whitespace-only renders.
- Fold seeds and package templates in `_new_project.py` into presets (extension
  list, fixed answers, non-extension starter files) delivered by `fm sync`.

**Acceptance:**
- `pytest packages/workshop/tests/test_workshop_fragments.py packages/workshop/tests/test_workshop_new_project.py packages/workshop/tests/test_workshop_new_project_birth.py` exits 0.
- Deleting a written-once delivered file and running `fm sync` leaves it deleted.
- `fm check` exits 0.

#### Track 1E (Small enabler): Footman task-level override
**Deliverables:**
- Support `@task(override=True)` in `packages/footman` task composition so an
  extension plugin can wrap or override a base/core task while calling through
  to the original task; workspace `tasks.py` continues to win over extensions.

**Acceptance:**
- `pytest packages/footman/tests` exits 0 with unit tests for extension task
  override, call-through, conflict refusal without `override=True`, and
  `tasks.py` precedence.
- `fm check` exits 0.

---

### Wave 2 — Lean CI model, permanent extension seams, and optional work tracking

Starts once Tracks 1A, 1B, and 1E merge.

#### Track 2A (Critical path): Core Vocabulary Plan 2 (Lean) — CI model and forge CI-host split
**Status:** Done (2026-12-06, `feat/wave-2a-ci-model`).

**Deliverables:**
- Split `livery.forge` into repository-host backends (`github`, `gitlab`,
  `gitea`) and CI-host backends (`github-actions`, `gitlab-ci`,
  `gitea-actions`), moving workflow rendering and action pin tables out of
  `packages/workshop/src/livery/workshop/_ci_generate.py`.
- Implement per-task `access` (`minimal` default, `write`, `admin`), derived
  jobs grouped by access and matrix, declared extension credentials + OIDC
  audiences, and `workflow_run` / queue-advance triggers.
- Replace inline `uv.lock` walker heredocs in isolated Tier 1 jobs with static
  `fm sync`-emitted `uv run --isolated --no-project --with ... -- python3 -I -m ...`
  commands, and generalize `privileged_paths(root)` to guard the union of all
  editable `./packages/...` members referenced by any isolated job.
- Defer `pages` extraction to Track 3B so Track 2A unblocks Slice 2 promptly.

**Acceptance:**
- [x] `fm sync --offline && fm drift.check && fm security.check --offline` exits 0.
- [x] Rendered `.github/workflows/ci.yml` and `.github/workflows/release.yml`
  contain single-line static `uv run --isolated --no-project --with ...` calls
  with zero inline `tomllib` heredocs.
- [x] Adding a test isolated job pointing at an editable workspace package
  automatically adds that package's transitive editable closure to
  `privileged_paths(root)` and rendered `CODEOWNERS`.
- [x] `pytest packages/forge/tests packages/workshop/tests/test_workshop_templates.py packages/workshop/tests/test_workshop_governance.py packages/workshop/tests/test_workshop_security.py` exits 0.
- [x] Full `fm check` exits 0.

#### Track 2B (Queue seams): Permanent extension hooks for queue and workflow
**Status:** Done (2026-12-06, `feat/wave-2b-queue-seams`).

**Deliverables:**
- **Static data-only `RepoConfig` contributions:** extensions declare labels
  and branch-protection requirements statically in `extension.toml` / contract
  data; `_governance.py` and isolated `_govern_entry.py` merge them as pure
  data without importing extension Python.
- **`submit` arming seam:** allow `queue` (via `@task(override=True)` or
  workspace query) to intercept `fm submit --armed` and apply `ci:queued`
  instead of calling `pr.arm()`.
- **`fm status` / verdict query:** allow extensions to contribute PR states
  (e.g. `queued (#2)` in `packages/extensions/queue/`).
- **`ci.balance.proposals` query:** add `Proposal(name, summary, apply, needs_sync, auto_merge)`
  in `packages/workshop/src/livery/workshop/_balance.py`, migrating the builtin
  shard balancer onto it and enforcing `auto_merge = False` for policy
  proposals.

**Acceptance:**
- [x] `pytest packages/workshop/tests/test_workshop_balance.py packages/workshop/tests/test_workshop_governance.py packages/workshop/tests/test_workshop_isolated.py packages/extensions/queue/tests` exits 0.
- [x] Isolated `govern` reconciles `queue`'s declared `ci:queued` label without
  installing or importing `livery-extensions-queue`.
- [x] `fm check` exits 0.

#### Track 2C (Parallel CV): Core Vocabulary Plan 7a — Optional work-tracking extension
**Status:** Done (2026-12-07, `feat/wave-2c-issues`).

**Deliverables:**
- Extract `issue.*` verbs, issue-linked `start`/merge closing, and the
  enable-issues governance flag into `packages/extensions/issues/` using
  `@task(override=True)` (Track 1E) and data-only governance contributions
  (Track 2B).
- When `issues` is not listed in `[workspace] extensions`, `issue.*` verbs do
  not mount and `govern` leaves the repository's issues setting untouched.

**Acceptance:**
- [x] `pytest packages/extensions/issues/tests packages/workshop/tests/test_workshop_issue.py` exits 0.
- [x] Test workspace without `issues` listed exposes no `issue.*` tasks and passes
  `fm check`.
- [x] `fm check` exits 0.

---

### Wave 3 — Merge Queue Slice 2 lands + remaining Core Vocabulary

Starts once Tracks 2A and 2B merge.

#### Track 3A (Target milestone): Merge Queue Slice 2 — CI-hosted isolated queue, `[ci] main-check`, and loud narrowing check
**Status:** Done (2026-12-07, `feat/wave-3a-ci-queue`).

**Deliverables:**
- Declare the isolated CI queue task in `packages/extensions/queue/src/livery/extensions/queue/extension.toml`
  on Plan 2's schema: `access = "write"`, `environment = "automation"`,
  isolated entry `livery.extensions.queue._entry` calling `queue_tick(repo)`
  across GitHub, GitLab, and Gitea, triggered on `push` (`main`),
  `pull_request_target` (`labeled`), `workflow_run` (`ci` `completed`), and
  `workflow_dispatch`, with non-cancelling concurrency group `merge-queue`.
- Add `[ci] main-check = "always" | "if-unproved" | "never"`: defaults
  automatically to `"never"` when `queue` is enabled in `[workspace] extensions`
  and `"if-unproved"` otherwise, with any explicit `[ci] main-check` taking
  precedence. When effective `"never"`, `merge` skips `legs` and `check`
  across GitHub Actions, Gitea Actions, and GitLab CI, and `gate` promotes
  proved + coverage records directly.
- In queue mode with explicit `[ci] main-check` (`"if-unproved"` or `"always"`),
  raise a loud error on `merge` if `proved/trees` narrowing does not hold on
  `main` (superseded the old `ci.balance` threshold proposal per Willem's
  2026-12-07 ruling).
- Dogfood on `livery`: enable `"queue"` in `[workspace] extensions` and set
  explicit `[ci] main-check = "if-unproved"` during queue development so any
  narrowing break on `main` fails loudly.

**Acceptance:**
- [x] `fm sync --offline && fm drift.check && fm security.check --offline` exits 0;
  rendered `.github/workflows/queue.yml` runs isolated under
  `uv run --isolated --no-project` + `python3 -I` with `environment: automation`,
  and `privileged_paths(root)` automatically guards `/packages/extensions/queue/`
  in `.github/CODEOWNERS`.
- [x] `fm test.pytest -- packages/extensions/queue/tests packages/workshop/tests/test_workshop_balance.py packages/workshop/tests/test_workshop_proved_trees.py packages/workshop/tests/test_workshop_ci_model.py` exits 0.
- [x] Full `fm check` exits 0.
- [ ] Live verification on `livery` (post-merge): queued PRs advance and
  squash-merge unattended in CI with zero LLM tokens and zero HTTP 403s.

#### Track 3B (Remaining CV): Core Vocabulary Plans 3 and 4 — Identities and Destinations
**Status:** Done (2026-12-07, `feat/wave-3b-identities-destinations`).

**Deliverables:**
- **Plan 3 (Identities):** `[forge.identity.{automation,admin,org}]` contract
  tables, pure-stdlib GitHub App RS256 JWT + installation access token minting
  and `org` credential role in `packages/forge` and `packages/workshop`,
  identity-aware `fm security.check`, and unified `fm credential.setup <name>`
  / `fm credential.status` across core and extensions.
- **Plan 4 (Destinations):** extract `pages` into `packages/extensions/pages/`
  (removing `_PAGES_GRANT` / `_PAGES_DEPLOY` and Pages branches from core),
  unify `[[registries.<kind>]]` destinations (including `cargo`, `store = "releases"`,
  foreign read-only repos, `token-env`, and `oidc`), and wire Python/Cargo
  trusted publishing settings.

**Acceptance:**
- [x] `fm test.pytest -- packages/forge/tests packages/extensions/pages/tests packages/extensions/docs/tests packages/extensions/python/tests` exits 0.
- [x] `fm credential.status` and `fm security.check --offline` exit 0.
- [x] `fm check` exits 0.

#### Track 3C (Remaining CV): Core Vocabulary Plan 7b — Extract `ci.e2e` loop and Workflow extension
**Status:** Done (2026-12-07, `feat/wave-3c-workflow`).

**Deliverables:**
- Move `fm ci.e2e`, devenv, and scale bench out of core (removing ~10.4% of
  core from consumer installs) into `packages/workshop-e2e/` (`livery-workshop-e2e`),
  mounted only in `livery` itself.
- Split `_verdict.py` (run-watcher stays in core; PR classifier moves with the
  workflow) and expose public `change.send` and `sync.branch` workspace seams
  for `ci.balance`, `_new_project`, and `_sync`.
- Extract Willem's default trunk-based + release-PR workflow (`start`, `commit`,
  `submit`, `integrate`, `abandon`, `finish`, `status`, `workflow.*`, `release.*`,
  merged-worktree sweep, static `[governance]`, and `rules.workflow.md`) into
  `packages/extensions/workflow/` (`livery-extensions-workflow`), required by
  `issues` so the default preset and `livery` carry it automatically.
- Prove composability by testing one contrasting workflow (direct-push trunk +
  tag-triggered releases) built from the neutral core blocks alone.

**Acceptance:**
- [x] `fm test.pytest -- packages/extensions/workflow/tests packages/workshop/tests` exits 0,
  including `test_workflow_conformance.py` exercising the contrasting direct-push +
  tag-release workflow.
- [x] `fm test.pytest -- packages/extensions/issues/tests packages/extensions/queue/tests packages/workshop-e2e/tests` exits 0.
- [x] `fm check` exits 0.

## Temporary, replaced by

| Temporary artifact | Introduced in | Replaced / removed by |
| --- | --- | --- |
| One-off store migration task (`nightly` -> `scheduled`) | Track 1A | Removed in Track 3A hardening PR after origin's `nightly` refs migrated |
| `bot` -> `automation` environment fallback warning in `fm security.check` | Track 1A | Removed once `livery` and active consumer repos rename `bot` to `automation` |
| Local-only `fm queue watch` as primary queue driver | Track 1B | Remains useful for local/offline/private-free runs; Track 3A adds unattended CI execution on top of the same `queue_tick` |

## Decision record

- 2026-12-06, Willem: reopen all 11 rulings listed in
  `notes/20261023-core-vocabulary.md`.
- 2026-12-06, Willem: trigger names are `pull-request`, `merge`, `scheduled`,
  and `release`.
- 2026-12-06, Willem: forge identity role names are `default` (renaming `run`;
  implicit when omitted), `automation` (renaming `bot`; `environment: automation`),
  `admin`, and `org`. CI tasks declare `access` (`minimal` default, `write`,
  `admin`), not `role`.
- 2026-12-06, Willem: Tier 1 isolation uses `uv run --isolated --no-project` +
  `python3 -I` with `fm sync` emitting static `--with` entries per isolated
  job, and `privileged_paths(root)` derives root `CODEOWNERS` guards
  automatically from every editable package referenced by any isolated job.
- 2026-12-06, Willem: keep `[owners] approvals = 0` (`solo/unprotected mode`)
  so solo high-velocity work on Tier 1 code requires no manual review until
  contributors join.
- 2026-12-06, Willem: build a forge-neutral merge queue as an extension
  (`packages/extensions/queue/`) rather than relying on GitHub Org / GitLab
  Paid native queues, shipping Slice 1 (local `fm queue watch`) in Wave 1 and
  Slice 2 (isolated CI queue + `[ci] main-check` + `ci.balance.proposals`)
  immediately after Lean Plan 2 with zero throwaway work.
- 2026-12-06, Willem: keep the default preset delivering Willem's trunk-based +
  PR + release-train workflow for 95% of users while extracting workflow blocks
  out of core; park Formalized Agent Sessions (`notes/20261122-sessions.md`)
  until `workshop` settles.
- 2026-12-07, Willem: `[ci] main-check` defaults automatically to `"never"`
  whenever `queue` is enabled in `[workspace] extensions` (and `"if-unproved"`
  otherwise), unless explicitly overridden in `workshop.toml` — superseding the
  consecutive-run `ci.balance.proposals` threshold. When `queue` is enabled and
  `[ci] main-check` is explicitly set (e.g. `"if-unproved"` or `"always"`, as
  configured on `livery` during queue dogfooding), any `merge` commit landing on
  `main` whose tree is not already proved in `proved/trees` emits a loud error.
- 2026-12-07, Willem: forge identity configuration tables live under
  `[forge.identity.automation]`, `[forge.identity.admin]`, and
  `[forge.identity.org]` in `workshop.toml` (resolving Open #1).
- 2026-12-07, Willem: **postpone (not forget)** splitting
  `packages/extensions/release/` out of `packages/extensions/workflow/`
  (keeping `conventional-release` inside `workflow` for now, with the
  intent to split it later into a swappable release strategy alongside
  future `tag-release`, `changeset-release`, and `continuous-release`
  extensions).

## Open

1. ~~**Table placement for `automation` config:**~~ Resolved 2026-12-07:
   `[forge.identity.automation]`, `[forge.identity.admin]`, and
   `[forge.identity.org]` (see Decision record).
2. ~~**`main-check` recommendation threshold**~~ — **Resolved (2026-12-07, Willem):**
   `[ci] main-check` defaults automatically to `"never"` whenever `queue` is
   enabled (no consecutive-run threshold proposal needed), and explicit
   `[ci] main-check` in queue mode fails loudly if `proved/trees` narrowing does
   not hold on `main`.
3. **Batched/speculative queue mode (v2):** whether to add read-set-disjoint
   batching (`main + A + B + C`) as a follow-up after serial Slice 2 proves
   itself in daily 10-agent runs. Owner: Willem (post-Wave 3).
4. **Release strategy split (postponed, not forgotten):** split
   `packages/extensions/release/` (e.g., `conventional-release` as a swappable
   release strategy alongside future `tag-release`, `changeset-release`, and
   `continuous-release`) out of `packages/extensions/workflow/` once the
   workflow seams settle. Owner: Willem (recorded 2026-12-07).
