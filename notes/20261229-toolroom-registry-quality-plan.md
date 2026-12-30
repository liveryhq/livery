# Toolroom registry verification, origins, and driver quality pass

Status: active

Companion to `notes/20261229-tools-and-registry-machinery-plan.md` and
`notes/20261217-toolroom-roadmap.md`. Closes `RG5` from
`notes/20261229-toolroom-review.md` across all committed records in
`packages/toolroom-registry/records/` and brings `packages/toolroom-registry` to
a `100`% coverage floor. Workflows follow
`notes/20260830-development-workflows.md`.

## Ground-truth contracts (do not violate)

1. **Records remain pure data:** Every `verify` rule and `allowed_origins` list
   uses the declarative schema frozen by
   `notes/20261229-toolroom-architecture-and-spec-freeze-plan.md` (`attestation`
   with `repo` and `signer_workflow`, `checksum` / `checksum_url`, `cosign`,
   `minisign`, `gpg`, or `pin-on-first-sight`). Zero scripts or custom Python
   verifiers per tool.
2. **Strongest upstream provenance wins:** Each download record must adopt the
   strongest cryptographic provenance its upstream release publishes (GitHub
   Artifact Attestations / Sigstore with pinned `signer_workflow` > signed
   checksums via `minisign` / `cosign` / `gpg` > upstream release `checksum_url`
   > explicit `pin-on-first-sight` with documented rationale when upstream
   publishes zero verification artifacts).
3. **Published `(tool, version, host)` digests are immutable:** Backfilling
   `verify` and `allowed_origins` metadata on existing records must never mutate
   any already-published `(tool, version, host)` deployment `sha256` recorded in
   `packages/toolroom-registry/immutability.jsonl`.
4. **Standalone bare `fm` execution:** Every task and gate runs as standalone
   bare `fm ...` or `fm -C=<worktree> ...`.

## Phases

### Phase 1: Backfill `allowed_origins` and strongest upstream `verify` rules across all download records

- Status: pending
- Depends on: `notes/20261229-tools-and-registry-machinery-plan.md` Phase 3
- Deliverables:
  - **`allowed_origins` completeness:** Populate tight HTTPS `allowed_origins` on
    all 23 download records currently lacking them so every `kind = "download"`
    record in `packages/toolroom-registry/records/*.jsonl` enforces an explicit
    origin allowlist at ingestion and client fetch time.
  - **Upstream `verify` rule backfill:** Audit upstream release artifacts and
    configure declarative `verify` blocks across all 27 download records
    currently lacking `verify` (`bun`, `cargo_nextest`, `cmake`, `cmake_conan`,
    `conan`, `dotnet`, `eclint`, `gh`, `git_cliff`, `git_lfs`, `gitea`,
    `gitea_runner`, `gitlab_runner`, `kani`, `llvm_tools`, `ninja`, `node`,
    `prek`, `pwsh`, `pyrefly`, `ruff`, `rumdl`, `rust`, `tea`, `ty`, `typos`,
    `uv`), using `pin-on-first-sight` only where upstream publishes no signature,
    attestation, or checksum manifest.
  - **Registry schema lint:** Add a gate assertion in
    `packages/toolroom-registry/tests/` requiring every `kind = "download"`
    record in `records/*.jsonl` to declare non-empty `allowed_origins` and an
    explicit `verify` rule so future conversions or manual additions cannot land
    unverified download records silently.
- Acceptance:
  - `fm test --select=livery-toolroom-registry` passes with the new all-records
    `verify` + `allowed_origins` invariant test green across every
    `records/*.jsonl` file and `immutability.jsonl` intact.
  - `fm check` passes.

### Phase 2: Driver coverage, host verification, and automated upstream polling for all records

- Status: pending
- Depends on: Phase 1
- Deliverables:
  - **Cover the 19 driverless records (`RG5`):** Add `Driver` definitions in
    `packages/toolroom-registry/src/livery/toolroom_registry/_drivers.py` (or
    explicitly classify non-CLI SDK/bundle records if any cannot execute a probe
    command) for `abi3audit`, `actionlint`, `cargo_nextest`, `codex`, `gitea`,
    `gitea_runner`, `gitlab_runner`, `helm`, `jq`, `kani`, `llvm_tools`,
    `opencode`, `pkgconf`, `pnpm`, `ripgrep`, `rust`, `shellcheck`, `terraform`,
    and `yq`, verifying `--version` and `--help` surface extraction where
    supported.
  - **Wire or retire `poll_upstream` / `ingest_release`:** Connect
    `poll_upstream` and `ingest_release` in
    `packages/toolroom-registry/src/livery/toolroom_registry/_ingest.py` into
    `fm toolroom.refresh` so scheduled refreshes advance download-backed records
    through verified upstream ingestion (or collapse duplicate refresh paths into
    one verified pipeline with zero dead functions in `_ingest.py`).
  - **Registry driver completeness test:** Add a test in
    `packages/toolroom-registry/tests/test_bench_drivers.py` asserting every
    committed record in `records/*.jsonl` either has a registered `Driver` or is
    listed in a small, justified non-executable allowlist.
- Acceptance:
  - `fm test --select=livery-toolroom-registry` passes with 100% of committed
    records covered by `test_bench_drivers.py` and refresh pipeline tests.
  - `fm check` passes.

### Phase 3: Close remaining `livery-toolroom-registry` test gaps and raise coverage floor to `100`

- Status: pending
- Depends on: Phase 2
- Deliverables:
  - Add deterministic unit tests (using cassettes/stubs with zero live network in
    `fm test`) covering remaining uncovered branches in
    `packages/toolroom-registry/src/livery/toolroom_registry/` (`_ingest.py`,
    `_tasks.py`, `_provision.py`, `_convert.py`, `_publish_entry.py`).
  - Raise `[coverage] floor` in `packages/toolroom-registry/workshop.toml` from
    `89` to `100`.
- Acceptance:
  - `fm test --select=livery-toolroom-registry --coverage` achieves `100%` line
    and branch coverage against `floor = 100`.
  - `fm check` passes.

## Temporary, replaced by

| Scaffold | Replaced by | Status |
| --- | --- | --- |
| `[coverage] floor = 89` in `packages/toolroom-registry/workshop.toml` | `floor = 100` in Phase 3 | Active until Phase 3 |

## Decision record

- **2026-12-17 & 2026-12-29 (Decision `3A`):** Execute the per-tool security
  provenance (`verify`, `allowed_origins`) and `--help` / `Driver` quality sweep
  as its own focused plan after the converter, surface-folding, and incremental
  pack machinery in `notes/20261229-tools-and-registry-machinery-plan.md` is in
  place.

## Open

None.
