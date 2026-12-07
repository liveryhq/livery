# Toolroom central registry and supply-chain verification

Status: **code & fixture tests merged** (2026-12-06; Phases 1-3); live
deployment & operational items tracked in `## Open` (audited 2026-12-07).
Replaces Phases 5-7 of `notes/20261006-toolenv-plan.md`, split out from the
client/toolenv plan (`notes/20261206-toolenv-client-plan.md`). Starts after
Client Plan Phase 5 freezes `packages/toolroom-env/spec/`.

## The goal

Operate a public central tool index (`https://tools.livery.sh`) that hosts
records (never artifact binaries), verifies upstream vendor provenance **at
ingestion time**, publishes immutable trees behind a **signed pointer**, lets
upstream projects publish updates without per-release PRs while keeping trust
anchors pinned in the registry, and lets any future supply-chain protection
gateway sit cleanly between clients and upstream with zero client-side verifier
dependencies.

No backwards compatibility with the existing prototype index is required: this
plan may freely clean up the record, pointer, and index schemas before the
first external lock.

## Why verification belongs at the registry, not `Store.ensure`

Because the index is a **list of observed SHA-256 digests** (not a live rule
evaluated on the consumer machine), checking GitHub attestations, cosign,
minisign, or vendor checksum files inside `Store.ensure` would pull heavy
external tools onto every consumer machine and break offline installs.

Splitting verification cleanly gives both low client hassle and strong trust:

1. **At ingestion (registry side):** before admitting a new version to the
   index, the ingestion pipeline verifies the upstream artifact against the
   record's declarative `verify` rule (GitHub attestation, cosign identity and
   issuer, minisign key, or vendor checksum file) and records the verification
   evidence alongside the version.
2. **At publish (registry side):** the index build enforces strict immutability
   (a published version's digest may never change) and signs `pointer.json`.
3. **At install (client side):** `toolroom` verifies only
   `(index URL, trust anchor) -> signed pointer -> immutable strongroom tree ->
   artifact SHA-256`. 100% offline-verifiable, zero external crypto binaries,
   trivial to port to Rust.
4. **In between (future supply-chain gateway):** an enterprise or paid proxy
   can mirror or curate the public index, apply policy (CVE gates, quarantine
   windows, allowlists, internal artifacts, SBOMs), and publish its own signed
   pointer speaking the exact same `spec/index.md` protocol. Clients point
   `[toolroom] index` and trust anchor at the gateway with zero client changes.

## Ground-truth contracts (do not violate)

1. **The public index hosts records, never content.** A record names upstream
   artifact URLs, digests, layouts, and ingestion verification rules.
2. **Records are pure data.** No install hooks, no scripts, no plugins.
3. **Published versions are immutable (yank, never mutate).** A refresh adds
   versions and never alters an existing version's artifact digest; the index
   build refuses any mutation. Compromised releases are marked `yanked` with a
   reason rather than overwritten.
4. **Trust anchors stay in the registry, even for upstream-maintained records.**
   External repositories may maintain their own declarative release records
   polled by the registry, but tool name ownership, allowed download URL
   origins, and pinned verification identities (`verify`) live strictly in the
   central registry (changed only by reviewed PR). An upstream repo can add new
   verified versions without a registry PR, and can never redirect downloads to
   a new origin, weaken verification, or alter an already-published version.
5. **Consumer installs stay zero-dependency and offline-verifiable.** Pointer
   signature verification uses either a pinned public key or an offline
   Sigstore bundle; never require `cosign`, `gh`, or `minisign` on consumer
   machines to run `toolroom create`.
6. **The pointer trust anchor is configurable per index.** Default pins the
   official registry's identity/key for `https://tools.livery.sh`; pointing
   `[toolroom] index` at a custom or enterprise gateway pins that gateway's
   key/identity (and local directory indexes stay unsigned for
   authoring/testing).
7. **Admin-secret isolation applies to index publishing.** Index builds and
   signing run under the Tier 1 split (`build -> artifact -> isolated publish`
   on protected `main`), never exposing signing credentials to PRs or
   workspace code.

## Phases

Each phase lands gate-green and mergeable alone. Starts after
`notes/20261206-toolenv-client-plan.md` Phase 5 lands.

### Phase 1: Index format freeze, immutability, and signed pointer

Status: **complete** (2026-12-06). Everything that would break external locks
once consumers lock against the published central index.

**Deliverables:**
- `packages/toolroom-env/src/livery/toolroom/env/_record.py` and `_catalogue.py`:
  - Update `DEFAULT_INDEX` to `https://tools.livery.sh`.
  - Clean-slate `schema = 1` record and index format (no backwards-compat
    with the earlier prototype index):
    - **Separate core tool data from CLI surface/stub data:**
      - Core index blob (one content-addressed blob per tool): versions,
        `published-at` (RFC 3339 timestamp for future `--exclude-newer` /
        cooldown policy), optional `yanked` marker + reason, host deployments
        (URLs, SHA-256, layout, `rename`), and ingestion `provenance`. At
        1,000 tools: ~1,001 static files (~2-4 MiB gzipped) and 1 HTTP GET
        per tool on `toolroom lock`.
      - Optional surface blob (separate per-tool blob with version
        checkpoints, or per-version fetchable endpoint on `tools.livery.sh`):
        CLI verbs, options, help text, and parser metadata. Never fetched by
        `toolroom lock` or `toolroom create`; fetched only when generating
        typed Python stubs.
    - `rename` layout key (an asset's executable landing under another name
      on PATH, needed by ~9 mise/aqua tools).
    - Declarative `verify` trust anchor (method + identity: GitHub attestation
      repository, cosign identity/issuer, minisign public key, checksum file,
      or `pin-on-first-sight`) and `allowed-origins` URL prefix list.
- `packages/toolroom-registry/src/livery/toolroom/registry/_index.py`:
  - Enforce immutability in `fm toolroom.index.build`: compare against the
    previous published index and refuse any change to an existing version's
    artifact digest, naming tool, version, and both digests.
  - Emit `THIRD-PARTY-LICENSES` in the built index.
  - Sign `pointer.json` using a **two-level Ed25519 key hierarchy** with an
    **algorithm-tagged, multi-signature envelope**
    (`signatures: [{alg, keyid, sig}]`, starting with `ed25519` and key format
    `ed25519:<base64>`): an **offline root key** (kept strictly off CI) signs
    `keys.json` delegating a rotating **online CI signing key** (held in the
    Tier 1 protected publish environment) with an expiry date, and CI signs
    `pointer.json` on each publish. Routine rotation or emergency CI key
    revocation requires zero client release, and future post-quantum
    algorithms (e.g. ML-DSA / SLH-DSA) can be added via dual-signing with zero
    format break.
- `packages/toolroom-env/src/livery/toolroom/env/_catalogue.py` and
  `_table.py`:
  - Verify `pointer.json`'s Ed25519 signature in `Catalogue.of_index` using
    zero-dependency stdlib verification against the pinned public key
    (defaulting to `https://tools.livery.sh`'s key, overridable via
    `[toolroom] index-key` for enterprise/gateway indexes, bypassed only for
    local filesystem directories).
  - Refuse tampered or unsigned remote pointers clearly.
- `packages/toolroom-env/spec/`:
  - Update `record.md`, `index.md`, and `spec/vectors/` with the split
    core/surface layout, `rename`, `published-at`, `yanked`,
    `verify`/`provenance` fields, immutability rules, and Ed25519 pointer
    signature vectors.

**Acceptance:**
- `fm check` exits 0.
- `fm toolroom.index.build` refuses a record edit that changes a published
  version's digest (pinned by test).
- `Catalogue.of_index` refuses a pointer signed by a wrong key or tampered
  after signing (pinned by test).
- `rename` layout key installs and links a renamed executable on POSIX and
  Windows (pinned by test).

### Phase 2: Automated vendor verification and ingestion on the registry side

Status: **code & fixture tests merged** (2026-12-06; live host-matrix refresh
run and Tier-1 `tools.livery.sh` isolated publish deferred to `## Open`).
Automate release discovery and cryptographic verification on the registry side
before versions are admitted to the index.

**Deliverables:**
- `packages/toolroom-registry/src/livery/toolroom/registry/_ingest.py` and
  `_verify.py`:
  - Support declarative discovery rules per record (upstream release source,
    asset pattern per version range, checksum/attestation rule) **and**
    upstream-maintained records polled from a registered repository's protected
    default branch / release tag.
  - Enforce the registry trust pin on every polled upstream update: reject any
    version whose download URL falls outside `allowed-origins`, whose artifact
    fails the registry-pinned `verify` rule, or that attempts to mutate an
    already-published version's digest.
  - Parse untrusted upstream records under strict size and schema limits before
    downloading any artifact.
  - Record `published-at` and verification `provenance` on every admitted
    version; leave failing releases out of the index with an explicit report.
  - Support **extensible registry-side surface parsers** (pluggable parser
    drivers contributed to `livery-toolroom-registry` for non-standard CLI
    option grammars, run only on the registry side, never on consumer installs)
    plus a **declarative hand-authored surface escape hatch** (a plain surface
    file in `[toolroom] records` or an upstream repo using the exact same
    schema as an extracted surface, requiring zero parser code).
  - Support **download-only records** (no `--help` surface extraction unless
    a parser or declarative surface is configured) so bulk tools do not
    multiply CI matrix cost.
- `packages/toolroom-registry` / `toolroom` CLI:
  - `fm toolroom.audit` (and optional `toolroom audit`): report lag between
    upstream latest and locked/indexed versions, and show each tool's recorded
    verification method (`attestation`, `cosign`, `minisign`, `checksum`, or
    `pin-on-first-sight`).
- Scheduled refresh workflow running on protected branches (`build -> artifact
  -> isolated publish`).

**Acceptance:**
- `fm check` exits 0.
- Fixture test with a fake upstream vendor: `fm toolroom.gather` discovers a new
  release, verifies it against its rule, `fm toolroom.assemble` folds it in, and
  `fm toolroom.index.build` publishes it.
- Fixture test: a release whose artifact fails its `verify` check is refused,
  named, and omitted from the built index.
- One manually dispatched refresh run succeeds on the host matrix (run ID
  recorded here).

### Phase 3: Bulk conversion from mise and aqua

Status: **converter merged** (2026-12-06; live bulk conversion waves tracked in
`## Open`). Convert download-only tool records from mise and aqua into
`packages/toolroom-registry/records/` so the registry ships broad tool coverage
out of the box (keeping everything in the `livery` monorepo; only split out to a
separate repository if repo size later warrants it).

**Deliverables:**
- `packages/toolroom-registry/src/livery/toolroom/registry/_convert.py`:
  - `fm toolroom.convert` reading mise's registry and the aqua registry for
    download backends only (`aqua`, `github`, `gitlab`, `http`, `packslip`).
  - Convert as **download-only records** (no `--help` surface extraction
    until reviewed and opted in later).
  - Refuse any record whose backend is a plugin (`asdf`, `vfox`), script, or
    language package installer, naming the backend.
  - Preserve upstream source attribution, `allowed-origins`, and verification
    rules; mark records lacking vendor verification explicitly as
    `pin-on-first-sight`.
  - Include both MIT license texts in `THIRD-PARTY-LICENSES`.

**Acceptance:**
- `fm check` exits 0.
- `fm toolroom.convert --only=ruff` produces a record accepted by
  `fm toolroom.verify` and lockable across hosts.
- Refusal test: converter refuses plugin/script/language-installer backends
  naming the backend.
- `fm toolroom.index.build` writes `THIRD-PARTY-LICENSES` containing both MIT
  texts (pinned by test).

## Temporary, replaced by

| Scaffold | Replaced by | Trigger |
| --- | --- | --- |
| Unsigned `pointer.json` | Signed `pointer.json` | Phase 1 (still unsigned in `docs/tools/` until `tools.livery.sh` isolated publish lands) |
| Hand-maintained records alone | Automated verified ingestion and converter | Phases 2-3 |
| Pinned `DEFAULT_INDEX_KEY` in `packages/toolroom-env/src/livery/toolroom/env/_catalogue.py` (unrecorded key provenance) | Willem's real offline root key + signed `keys.json` ceremony | Before first live `tools.livery.sh` publish |
| `[docs] generators = [{ verb = "toolroom.index.build", outputs = ["docs/tools/"] }]` in `packages/toolroom-registry/workshop.toml` | Tier-1 isolated `build -> artifact -> isolated publish` workflow targeting `tools.livery.sh` | Destination Plan (Track 3B) + `tools.livery.sh` deploy |

## Decision record

- 2026-10-06, Willem: central index hosts records only (no content), no
  scripts/plugins, supply chain awareness is a first-class input.
- 2026-12-06, Willem: split registry work into this separate plan; verify
  vendor attestations/signatures at ingestion time on the registry side and
  keep consumer installs strictly `signed pointer -> tree -> SHA-256` so an
  intermediary supply-chain protection product fits cleanly between client and
  upstream.

- 2026-12-06, Willem: rename `toolroom-store` -> `toolroom-env` and
  `toolroom-bench` -> `toolroom-registry`.
- 2026-12-06, Willem: canonical registry URL is `https://tools.livery.sh`; no
  backwards compatibility required with the prototype index (clean-slate schema
  is fine); explore upstream-repo-maintained records polled regularly by the
  registry.
- 2026-12-06, Willem: separate CLI surface/help history from core version and
  download data (supporting single-state/range fetching), keep stub generation
  in `livery-toolroom` rather than workshop core, and support both contributed
  non-standard option parsers (registry-side) and a declarative surface escape
  hatch.

- 2026-12-06, Willem: use a two-level key hierarchy (offline root key kept
  locally signing `keys.json` to delegate a rotating online CI signing key)
  with algorithm-tagged multi-signature envelopes starting on Ed25519.
- 2026-12-06, Willem: bulk-convert mise/aqua download tools as download-only
  records (review for `--help` extraction later) and keep records inside the
  `livery` monorepo, splitting only if repo size later warrants it.
- 2026-12-07, phase-audit (Phases 1–3 at `8da7fe7211`):
  - **Verified:**
    - `fm check` exited 0 (`4m38s`; `livery-toolroom-registry`: 468 tests /
      100.0% local coverage; `livery-toolroom-env`: 237 tests / 100.0% local
      coverage; `drift.check`, `lint.doclinks`, `lint.docrefs`, `layering.*`
      all green).
    - `fm layering.graph` exited 0 (`1.2s`).
    - `fm docs.build` exited 0 (`3m12s`, ran `toolroom.index.build` generator).
    - Phase 1 pinned tests passed fresh: digest immutability refusal
      (`test_index_build_refuses_mutating_a_published_artifact_digest`),
      Ed25519 two-level signing & wrong/tampered pointer refusal
      (`test_store_signing.py`, `spec/vectors/signing.json`), and `rename`
      layout on POSIX/Windows (`test_rename_layout_installs_links_and_refuses_missing_or_escaping_paths`,
      `test_aqua_rename_and_pin_on_first_sight_verify_and_install`).
    - Phase 2 fixture tests passed fresh: fake-vendor gather -> verify ->
      assemble -> index build pipeline and tampered-release omission
      (`test_fake_vendor_gather_verify_assemble_and_index_build_pipeline`,
      `test_verify_and_ingest.py`).
    - Phase 3 fixture tests passed fresh: `toolroom.convert --only=ruff`
      verifiable & lockable (`test_convert_only_ruff_produces_verifiable_and_lockable_record`),
      non-download backend refusals naming the backend (`test_convert.py`),
      and `THIRD-PARTY-LICENSES` containing both mise & aqua MIT texts
      (`test_index_build_writes_third_party_licenses_with_mise_and_aqua_mit`).
    - Contracts 1–6 hold in code and tests.
  - **Drift found (reported, not silently fixed):**
    - **Contract 7 & Phase 2 Deliverable/Acceptance gap:** No Tier-1 isolated
      publish workflow (`build -> artifact -> isolated publish`) for
      `tools.livery.sh` is emitted yet (`workshop.toml` still schedules
      `toolroom.refresh --submit` on `scheduled.yml`, and
      `packages/toolroom-registry/workshop.toml` still builds an unsigned index
      into `docs/tools/` via `[docs] generators`), and Phase 2 acceptance item
      4 (`One manually dispatched refresh run succeeds on the host matrix (run
      ID recorded here)`) has **no recorded run ID** despite the plan being
      marked `Status: complete` with `## Open: None`.
    - **Undeclared temporary / unverified key provenance:**
      `DEFAULT_INDEX_KEY = "ed25519:xut3YHF0O4eMnra9aquA2Sh9vVLM9fIUGCnzrnDm2fM="`
      in `packages/toolroom-env/src/livery/toolroom/env/_catalogue.py:72` was
      added in Phase 1 (`6e4d7ef00c`) with no recorded key-ceremony provenance;
      confirm whether Willem holds its offline root private key or replace it
      before `tools.livery.sh` goes live (added to Temporary table above).
    - **Phase 3 bulk records not yet populated:** The converter implementation
      landed, but `packages/toolroom-registry/records/` still contains only the
      48 pre-existing records and `toolroom.convert --only=ruff` has so far
      only been proven against local fixtures, not live upstream mise/aqua.
    - **Verb namespace doc drift:** This plan,
      `packages/toolroom-registry/docs/index.md:51`, and
      `packages/toolroom-registry/src/livery/toolroom/registry/__init__.py:6`
      refer to `fm tools.*`, whereas the mounted footman namespace is
      `fm toolroom.*`.
- 2026-12-07, audit follow-up: fixed `fm tools.*` -> `fm toolroom.*` across
  this plan, `packages/toolroom-registry/docs/index.md`, and
  `packages/toolroom-registry/src/livery/toolroom/registry/__init__.py`, and
  moved deferred operational items honestly into `## Open`.

## Open

1. **Tier-1 isolated `tools.livery.sh` publish workflow (Contract 7 / Phase 2)**
   (blocked on Core Vocabulary Track 3B — Identities and Destinations): wire
   the `build -> artifact -> isolated publish` workflow signing `pointer.json`
   via `fm toolroom.index.sign` and deploying to `tools.livery.sh`, replacing
   the unsigned `docs/tools/` generator scaffold.
2. **Manual host-matrix refresh run ID (Phase 2 Acceptance)** (Willem / agent):
   dispatch one live refresh run on the host matrix and record its run ID here.
3. **Offline root key ceremony for `tools.livery.sh`** (Willem, before live
   publish): confirm or replace `DEFAULT_INDEX_KEY` in
   `packages/toolroom-env/src/livery/toolroom/env/_catalogue.py` with Willem's
   offline root key and publish the root-signed `keys.json` delegating the
   rotating CI signing key.
4. **Live bulk conversion from mise and aqua (Phase 3)** (agent): populate
   download-only records in `packages/toolroom-registry/records/` starting with
   the top 10 most popular download-only tools (skipping existing curated
   records).
