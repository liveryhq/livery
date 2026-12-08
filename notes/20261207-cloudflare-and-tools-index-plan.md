# Cloudflare destinations (`livery-extensions-cloudflare`) and live `tools.livery.sh` publishing

Status: Phases 1, 2, and 3a implemented and audited (2026-12-07); Phase 3b awaits Willem's interactive hardware-key ceremony. Follows Core Vocabulary Track 3B
Status: Phases 1 and 2 implemented and audited (2026-12-07); Phase 3a queued next; Phase 3b awaits Willem's interactive hardware-key ceremony. Follows Core Vocabulary Track 3B
Status: Phases 1, 2, 3a, and 3b implemented and audited locally (2026-12-08); post-merge live HTTP and consumer checks run immediately after the first `tools-publish` workflow run on `main`. Follows Core Vocabulary Track 3B
(`#2062`: `livery-extensions-pages`, `fm credential.status`/`credential.setup`,
unified registries) and closes Open items 1 and 3 of
`notes/20261206-toolroom-registry-plan.md` plus the temporary Workers Builds
scaffold in `notes/20261206-livery-sh-website-plan.md`.

## The goal

1. Ship `packages/extensions/cloudflare/` (`livery-extensions-cloudflare`) as a
   reusable, pure-stdlib Python workshop destination extension supporting all
   three Cloudflare static/object targets over one scoped
   `CLOUDFLARE_API_TOKEN`:
   - **R2 (`[[cloudflare.r2]]`)** — incremental content-addressed and directory
     publishing with immutable object caching and atomic pointer-last ordering.
   - **Workers Static Assets (`[[cloudflare.workers]]`)** — Cloudflare's
     recommended target for static sites and SPAs (replacing the temporary
     Git-connected Workers Builds scaffold for `packages/website` / `livery.sh`).
   - **Pages (`[[cloudflare.pages]]`)** — direct-upload deployments for
     existing Cloudflare Pages projects.
2. Publish `https://tools.livery.sh` live on a Cloudflare R2 bucket with custom
   domain, backed by a real offline Ed25519 root key ceremony (replacing the
   unprovenanced placeholder `DEFAULT_INDEX_KEY`) and a Tier-1 isolated
   `build -> artifact -> isolated sign & publish` workflow on `main`.

## Ground-truth contracts (do not violate)

1. **Zero changes to `livery-workshop` core for Cloudflare or `tools.livery.sh`.**
   `livery-extensions-cloudflare` uses only public `extension.toml` hooks
   (`[contract.*]`, `[credentials.*]`, `[ci.jobs.*]`, `[queries]`, `plugin`).
   No Cloudflare knowledge enters `packages/workshop/`.
2. **Pure-stdlib Tier-1 isolated publishing.** Every CI deploy job runs in
   Tier-1 isolation (`uv run --isolated --no-project --with ... -- python3 -I
   -m ...`) with zero `npm`, `wrangler`, or third-party HTTP/SDK dependencies
   in the privileged publish job, and `privileged_paths(root)` automatically
   guards `packages/extensions/cloudflare/` in `CODEOWNERS` when dogfooding.
3. **One credential surface (`fm credential.*`).** `livery-extensions-cloudflare`
   declares `[credentials.cloudflare]` (`CLOUDFLARE_API_TOKEN`, `access =
   "write"`, protected environment `cloudflare`) so `fm credential.status`,
   `fm credential.setup cloudflare`, and `fm security.check` govern it with zero
   repository-level secrets on GitHub.
4. **Atomic pointer-last ordering on R2.** When syncing a strongroom index (or
   any tree declaring `last = ["keys.json", "pointer.json"]`), every immutable
   object under `objects/` uploads first (skipping already-present keys via R2
   object listing, with `Cache-Control: public, max-age=31536000, immutable`).
   If any object upload fails, `keys.json` and `pointer.json` are never
   overwritten — readers never observe a partial tree. Pointer files upload last
   with short cache TTL (`Cache-Control: public, max-age=60`).
5. **Hardware-backed offline root key stays strictly off CI and off git.** The
   offline root private key(s) live solely on Willem's hardware security key(s)
   (supporting both FIDO2 `sk-ssh-ed25519` via `ssh-keygen -Y sign` and YubiKey
   5.7+ PIV raw `ed25519`, with primary + backup root keys pinned in
   `DEFAULT_INDEX_KEYS` so a lost token never strands clients). Only root
   public keys and the root-signed `keys.json` (delegating a rotating online CI
   signing key with an expiry timestamp) are committed to git. The CI signing
   seed (`TOOLROOM_SIGNING_SEED`) lives solely in the protected `tools-publish`
   GitHub Environment.
6. **Immutable published digests enforced before upload.** The unprivileged
   index build compares against the currently published `https://tools.livery.sh`
   pointer (or `--previous`) and refuses any digest mutation of an existing
   `(tool, version, host)` before any artifact reaches the isolated sign &
   publish job.
7. **Unlisted cost is zero.** Workspaces that do not list `"cloudflare"` in
   `[workspace] extensions` import none of `livery.extensions.cloudflare` and
   render zero Cloudflare CI jobs or credentials.

## Phases

Each phase lands gate-green, audited (`phase-audit`), and mergeable alone.
Refusals and edge cases are tested before happy paths.

### Phase 1: `livery-extensions-cloudflare` foundation and R2 destination (`[[cloudflare.r2]]`) — DONE (2026-12-07)

Scaffold the extension and ship the pure-stdlib Cloudflare REST client + R2
incremental publisher + Tier-1 isolated publish entry point.

**Deliverables:**
- Scaffold `packages/extensions/cloudflare/` (`livery-extensions-cloudflare`,
  entry point `cloudflare = "livery.extensions.cloudflare"`, `[coverage] floor =
  100`, `[docs] name = "workshop.extensions.cloudflare"`).
- `packages/extensions/cloudflare/src/livery/extensions/cloudflare/`:
  - `extension.toml`:
    - `[contract.root.cloudflare]` (`account-id`, `environment`) and
      `[[cloudflare.r2]]` (`name`, `bucket`, `path`, `prefix`, `immutable`,
      `last`, `cache-immutable`, `cache-mutable`, `delete-stale`, `environment`).
    - `[credentials.cloudflare]` (`reads-as = "CLOUDFLARE_API_TOKEN"`,
      `secret = "CLOUDFLARE_API_TOKEN"`, `access = "write"`,
      `create = "https://dash.cloudflare.com/profile/api-tokens"`).
    - Isolated Tier-1 merge publish job (`access = "write"`,
      `isolated = "livery.extensions.cloudflare._entry"`,
      `isolated-package = "livery-extensions-cloudflare"`).
  - `_api.py`: pure-stdlib `urllib.request` client over Cloudflare's REST v4
    API (`GET/PUT/DELETE /accounts/{account_id}/r2/buckets/{bucket_name}/objects`,
    with `Content-Type`, `Cache-Control`, pagination, and structured
    `CloudflareError` refusals that never echo bearer tokens).
  - `_r2.py`: incremental directory & strongroom-index sync engine — lists
    existing bucket keys, skips existing immutable `objects/*` entries, uploads
    new/mutable files first, aborts without touching `last` files on any error,
    then uploads `last` files (`keys.json`, `pointer.json`) with short TTL.
  - `_entry.py` and `_tasks.py`: Tier-1 isolated entry point (`python3 -I -m
    livery.extensions.cloudflare._entry`) and desk verbs (`fm cloudflare.status`,
    `fm cloudflare.r2.deploy --dry-run`).
- `packages/extensions/cloudflare/tests/`:
  - Refusal tests first: missing `CLOUDFLARE_API_TOKEN` or `account-id`,
    missing local source directory, HTTP 401/403/500 error without leaking
    token, failed object upload leaves `pointer.json` untouched.
  - Happy-path tests: incremental skip of existing `objects/*`, deterministic
    upload order (`objects/*` before `keys.json` before `pointer.json`),
    correct `Content-Type` and `Cache-Control` headers, dry-run report, and
    workshop extension conformance kit passing at 100% coverage.
- `packages/extensions/cloudflare/docs/index.md` and `nav.toml`.

**Acceptance:**
- `fm check` exits 0 with 100% coverage on `packages/extensions/cloudflare`.
- `fm credential.status` (in a test workspace enabling `"cloudflare"`) lists
  `cloudflare` under `write` access with `CLOUDFLARE_API_TOKEN`.
- `fm layering.graph`, `fm lint.doclinks`, and `fm docs.build` exit 0.

**Phase 1 audit (2026-12-07):**
- `fm -C=.claude/worktrees/cloudflare-destination check`: exit 0 (`1m12s`; all
  linters, mypy, basedpyright, typecomplete 100%, pyrefly, ty, layering,
  doclinks, docrefs, docstrings, drift, provenance, and pytest green).
- Branch coverage on `packages/extensions/cloudflare`: 468/468 statements (100%),
  148/148 branches (100%) across 24 tests including `CLAUSES` conformance,
  localhost HTTP fake R2 server, token redaction, atomic abort before
  `keys.json`/`pointer.json`, incremental skip, and CI + `all_credentials`
  verification.
- `fm -C=.claude/worktrees/cloudflare-destination layering.graph`: exit 0 (`0.6s`).
- `fm -C=.claude/worktrees/cloudflare-destination docs.build`: exit 0 (`3m08s`,
  1,009 pages, 6 API pages + task reference for `extensions/cloudflare`, zero
  issues).
- Contracts 1, 2, 3, 4, 7 verified intact: zero edits to `packages/workshop/`,
  pure-stdlib HTTP client, `[credentials.cloudflare]` wired onto Tier-1 isolated
  `cloudflare` merge job, pointer-last ordering verified, unlisted workspace emits
  zero Cloudflare job or credential. No undeclared temporaries left.

### Phase 2: Workers Static Assets (`[[cloudflare.workers]]`) and Pages (`[[cloudflare.pages]]`) destinations — DONE (2026-12-07)

Complete Cloudflare site hosting support using the same pure-stdlib REST client
and `[credentials.cloudflare]` declaration.

**Deliverables:**
- `packages/extensions/cloudflare/src/livery/extensions/cloudflare/`:
  - Extend `extension.toml` and `_contract.py` with:
    - `[[cloudflare.workers]]` (`name`, `script`, `path`, `environment`,
      `compatibility-date`, `assets-only`): deploys static assets via
      Cloudflare's Assets Upload Session API
      (`POST /accounts/{account_id}/workers/scripts/{script_name}/assets-upload-session`)
      with manifest hashing and incremental missing-file batch uploads.
    - `[[cloudflare.pages]]` (`name`, `project`, `path`, `branch`,
      `environment`): deploys via Cloudflare's Pages Direct Upload API
      (`POST /accounts/{account_id}/pages/projects/{project_name}/deployments`).
  - `_workers.py` and `_pages.py`: pure-stdlib deploy engines + desk verbs
    (`fm cloudflare.workers.deploy`, `fm cloudflare.pages.deploy`), each
    supporting `--dry-run`.
  - Wire `_entry.py` so one isolated Tier-1 publish job can dispatch configured
    `r2`, `workers`, and `pages` targets cleanly.
- Optional cutover in `workshop.toml`: configure `[[cloudflare.workers]]` for
  `packages/website` (`livery.sh`), retiring the temporary Git-connected
  Workers Builds scaffold from `notes/20261206-livery-sh-website-plan.md` once
  verified.
- `packages/extensions/cloudflare/tests/`: refusal + happy-path tests for both
  Workers Static Assets upload sessions and Pages direct uploads (100%
  coverage).

**Acceptance:**
- `fm check` exits 0 with 100% coverage on `packages/extensions/cloudflare`.
- Fake-API conformance tests prove Workers Static Assets skips already-uploaded
  file hashes and Pages direct upload sends manifest + files cleanly.
- `fm docs.build` and `fm layering.graph` exit 0.

**Phase 2 audit (2026-12-07):**
- `fm -C=.claude/worktrees/cloudflare-destination-p2 check`: exit 0 (`47s`; all
  linters, mypy, basedpyright, typecomplete 100%, pyrefly, ty, layering,
  doclinks, docrefs, docstrings, drift, provenance, and pytest green).
- Branch coverage on `packages/extensions/cloudflare`: 847/847 statements
  (100%), 278/278 branches (100%) across 29 tests including localhost fake
  Cloudflare Workers Static Assets Upload Session and Pages Direct Upload
  servers (proving cached-hash skipping, multipart `_headers`/`_redirects`,
  multi-target CLI dispatch, and `fm cloudflare.{workers,pages}.deploy` verbs).
- `fm -C=.claude/worktrees/cloudflare-destination-p2 layering.graph`: exit 0 (`0.6s`).
- `fm -C=.claude/worktrees/cloudflare-destination-p2 docs.build`: exit 0 (`3m21s`,
  1,017 pages, 8 API pages + task reference for `extensions/cloudflare`, zero
  issues).
- Contracts 1, 2, 3, 7 verified intact: zero edits to `packages/workshop/`,
  pure-stdlib multipart + JSON client, single `[credentials.cloudflare]` token
  surface, and `packages/website` (`livery.sh`) left on Workers Builds pending
  Open #2. No undeclared temporaries left.

### Phase 3a: Hardware-key verification (`sk-ssh-ed25519`), multi-root trust anchors, and signing/publish entry points (no hardware key required) — DONE (2026-12-07)
### Phase 3a: Hardware-key verification (`sk-ssh-ed25519`), multi-root trust anchors, and signing/publish entry points (no hardware key required)

Everything in Phase 3 that lands and proves itself without touching the
physical hardware key.

**Deliverables:**
- `packages/toolroom-env/src/livery/toolroom/env/_signing.py` and
  `_catalogue.py`:
  - Add pure-stdlib `sk-ssh-ed25519` FIDO2 SSHSIG verification on top of
    `ed25519_verify` (zero third-party deps, Rust-portable), alongside raw
    `ed25519` (YubiKey 5.7+ PIV or software seed).
  - Support multiple pinned root public keys (`DEFAULT_INDEX_KEYS` tuple /
    comma-or-list `[toolroom] index-key`, 1-of-N accepted for `keys.json`) so a
    primary + backup hardware security key can be pinned from day one.
  - Update `packages/toolroom-env/spec/index.md` and
    `packages/toolroom-env/spec/vectors/signing.json` with `sk-ssh-ed25519` and
    multi-root golden vectors.
- `packages/toolroom-registry/src/livery/toolroom/registry/_tasks.py` and
  `_publish_entry.py`:
  - Add `fm toolroom.index.keygen` (generates a rotating online CI Ed25519
    signing seed to a `0600` file outside the repo, printing only its public
    key and `keyid`, never echoing private bytes).
  - Add `fm toolroom.index.delegate` (writes root-signed `keys.json` using
    either a FIDO2 hardware key via `ssh-keygen -Y sign -n
    livery-toolroom-keys` or a raw Ed25519 seed/PIV signature, verifying the
    resulting `keys.json` before saving).
  - Add Tier-1 isolated publish entry `livery.toolroom.registry._publish_entry`
    combining `sign_document` + `verify_pointer` (against pinned root key(s) +
    `keys.json`) and delegating incremental R2 sync (`objects/*` first,
    `keys.json` + signed `pointer.json` last) through the isolated
    `livery.extensions.cloudflare._entry` CLI boundary (keeping
    `livery-toolroom-registry` free of direct workshop extension imports).

**Acceptance:**
- `fm check`, `fm layering.graph`, `fm lint.doclinks`, and `fm docs.build` exit
  0 with 100% coverage on `_signing.py` and `_publish_entry.py`.
- Golden vectors prove `sk-ssh-ed25519` verification and tampered/wrong-key
  refusals, plus 1-of-2 primary/backup root key acceptance.
- End-to-end fixture test proves `keygen -> delegate -> index.build ->
  _publish_entry` signs and syncs an index to a fake R2 endpoint with
  pointer-last ordering, and `Catalogue.of_index` verifies the published
  pointer.

**Phase 3a audit (2026-12-07):**
- `fm -C=.claude/worktrees/toolroom-hardware-keys check`: exit 0 (`1m27s`; all
  linters, mypy, basedpyright, typecomplete 100%, pyrefly, ty, layering,
  `tests/test_extension_imports.py`, doclinks, docrefs, docstrings, drift,
  provenance, and pytest green).
- Statement & branch coverage: `_signing.py` 418/418 statements (100%) and
  140/140 branches (100%); `_catalogue.py` 510/510 statements (100%);
  `_publish_entry.py` 118/118 statements (100%).
- Golden vectors in `packages/toolroom-env/spec/vectors/signing.json` prove
  `fido2-sk-ssh-ed25519-multi-root-backup-anchor` (1-of-2 backup root anchor),
  `fido2-sk-ssh-ed25519-missing-user-presence`, and
  `fido2-sk-ssh-ed25519-wrong-namespace`.
- End-to-end test in `packages/toolroom-registry/tests/test_publish_entry.py`
  proves `keygen -> FIDO2 delegate -> _index.build -> _publish_entry` (invoking
  `python3 -I -m livery.extensions.cloudflare._entry` against a localhost fake
  R2 + public HTTP server) uploads `objects/*` before `keys.json` before
  `pointer.json`, skips cached immutable blobs on re-run, and verifies live
  over HTTP via `Catalogue.of_index(..., index_key=(primary_root, backup_root))`.
- `fm -C=.claude/worktrees/toolroom-hardware-keys layering.graph`: exit 0 (`0.6s`).
- `fm -C=.claude/worktrees/toolroom-hardware-keys lint.doclinks`: exit 0 (`0.4s`).
- `fm -C=.claude/worktrees/toolroom-hardware-keys docs.build`: exit 0 (`2m43s`,
  1,022 pages, 16 API pages for `toolroom-registry`, zero issues).
- Contracts 1, 2, 4, 5, 7 verified intact: zero edits to `packages/workshop/`,
  pure-stdlib FIDO2 SSHSIG verification in `livery-toolroom-env`, zero direct
  extension imports in `livery-toolroom-registry`, and unprovenanced
  `DEFAULT_INDEX_KEY` preserved until Willem's Phase 3b hardware-key ceremony.

### Phase 3b: Offline root key ceremony, `tools.livery.sh` R2 provisioning, and live Tier-1 cutover — DONE (2026-12-08; live HTTP verification post-merge)

Requires Willem's interactive confirmation for the offline root key ceremony,
Cloudflare R2 provisioning, and protected GitHub Environment setup.

**Deliverables:**
- Add pure-stdlib `ssh-ed25519` SSHSIG verification (`verify_ssh_sshsig`,
  `build_ssh_sshsig_blob`, `attach_sshsig`, `SSH_SIGNATURE_ALG`) alongside
  `sk-ssh-ed25519` and raw `ed25519` so an offline Ed25519 root key held in
  1Password's SSH agent signs `keys.json` via `ssh-keygen -Y sign` without the
  root private key ever touching disk.
- Run the offline root key ceremony with Willem: replace the unprovenanced
  placeholder `DEFAULT_INDEX_KEY` in
  `packages/toolroom-env/src/livery/toolroom/env/_catalogue.py` with Willem's
  1Password Ed25519 SSH root public key
  (`ed25519:RLS4fj7vehx1VOumCsoSftUR7utRUF0SvFXQF0+rftQ=`), commit root-signed
  `packages/toolroom-registry/keys.json` (`alg: "ssh-ed25519"`) delegating the
  365-day rotating online CI key
  (`ed25519:9aCjiyORF+dQRjF6wNuRrFovfVPH7MaRORFO2LRK62A=`), and store
  `TOOLROOM_SIGNING_SEED` + scoped `CLOUDFLARE_API_TOKEN` in protected GitHub
  Environment `tools-publish`.
- Provision Cloudflare R2 bucket `tools-livery-sh` + custom domain
  `https://tools.livery.sh` on the `livery.sh` zone.
- Wire `.github/workflows/tools-publish.yml` (Tier-1 isolated `build ->
  artifact -> isolated sign & publish` on `main`), retire the temporary
  unsigned `docs/tools/` generator scaffold in
  `packages/toolroom-registry/workshop.toml`, and close Open items 1, 3, and 4
  in `notes/20261206-toolroom-registry-plan.md`.

**Acceptance:**
- `fm check`, `fm drift.check`, `fm security.check --offline`, and
  `fm layering.graph` exit 0.
- `curl -fsSI https://tools.livery.sh/pointer.json` and
  `curl -fsSI https://tools.livery.sh/keys.json` return HTTP 200 with valid TLS
  and `Cache-Control: public, max-age=60`.
- `curl -fsSI https://tools.livery.sh/THIRD-PARTY-LICENSES` returns HTTP 200
  containing both mise and aqua MIT license texts.
- End-to-end consumer proof in a clean scratch directory with no `[toolroom]
  index` or `index-key` override (relying on `DEFAULT_INDEX =
  "https://tools.livery.sh"` and `DEFAULT_INDEX_KEYS`): `toolroom lock` +
  `toolroom create` + `toolroom run -- jq --version` succeeds, verifying the
  two-level signature and SHA-256 artifact digest.

**Phase 3b audit (2026-12-08):**
- `fm -C=.claude/worktrees/tools-live-cutover sync --offline`: exit 0 (`7.5s`).
- `fm -C=.claude/worktrees/tools-live-cutover check`: exit 0 (`1m58s`; all
  linters, mypy, basedpyright, typecomplete 100%, pyrefly, ty, layering,
  doclinks, docrefs, docstrings, drift, provenance, and pytest green;
  `test_the_checked_in_records_build_and_keys_verify_against_the_default_root`
  proves checked-in `packages/toolroom-registry/keys.json` chains cleanly to
  `DEFAULT_INDEX_KEYS`).
- `fm -C=.claude/worktrees/tools-live-cutover drift.check`: exit 0 (`1.3s`).
- `fm -C=.claude/worktrees/tools-live-cutover security.check --offline`: exit 0
  (`0.2s`; all 21 privileged paths guarded in `.github/CODEOWNERS`, Tier-1
  workflows isolated).
- `fm -C=.claude/worktrees/tools-live-cutover layering.graph`: exit 0 (`0.7s`).
- `fm -C=.claude/worktrees/tools-live-cutover docs.build`: exit 0 (`3m15s`,
  1,020 pages, zero issues; `generators: footman.pages, toolroom.docs` confirms
  retirement of temporary unsigned `docs/tools/` generator).
- Tier-1 isolated publish invocation verified locally (`uv run --isolated
  --no-project --offline --with ... -- python3 -I -m
  livery.toolroom.registry._publish_entry --help`, exit 0).
- Infrastructure verified live: R2 bucket `tools-livery-sh` + custom domain
  `https://tools.livery.sh` (SSL active, ownership active, TLS 1.2) on account
  `f358c854f4f7b3fb4c55b9ef3a399560`; GitHub protected Environment
  `tools-publish` (`Protected branches only`) provisioned with
  `CLOUDFLARE_API_TOKEN` and `TOOLROOM_SIGNING_SEED`.
- Contracts 1–7 intact; Contract 5 uses a native 1Password Ed25519 SSH key
  (`ed25519:RLS4fj7vehx1VOumCsoSftUR7utRUF0SvFXQF0+rftQ=`) signing via
  1Password's SSH agent (`alg: "ssh-ed25519"` SSHSIG) per Willem's 2026-12-08
  decision (YubiKey 5 NFC firmware 5.1.2 predates `ed25519-sk`), so the root
  private key never touches disk, with 1-of-N `DEFAULT_INDEX_KEYS` ready to
  add a hardware root key later without stranding clients.
- Branch coverage on `packages/toolroom-env/src/livery/toolroom/env/_signing.py`:
  471/471 statements (100%), 156/156 branches (100%), including real
  `ssh-keygen -Y sign` interoperability and `ssh-ed25519` golden vectors.
- Post-merge verification remaining: run `curl -fsSI` checks on
  `https://tools.livery.sh/{pointer.json,keys.json,THIRD-PARTY-LICENSES}` and
  end-to-end `toolroom lock` + `toolroom create` + `toolroom run` after the
  first `tools-publish.yml` workflow run completes on `main`.

## Temporary, replaced by

| Scaffold | Replaced by | Trigger |
| --- | --- | --- |
| Unprovenanced placeholder `DEFAULT_INDEX_KEY` in `packages/toolroom-env/src/livery/toolroom/env/_catalogue.py` | Willem's 1Password Ed25519 SSH root public key (`ed25519:RLS4fj7vehx1VOumCsoSftUR7utRUF0SvFXQF0+rftQ=`) | Done (Phase 3b, 2026-12-08) |
| Unsigned `docs/tools/` generator in `packages/toolroom-registry/workshop.toml` | Tier-1 isolated `.github/workflows/tools-publish.yml` sign & R2 publish to `https://tools.livery.sh` | Done (Phase 3b, 2026-12-08) |
| Git-connected Workers Builds deploy for `packages/website` (`livery.sh`) | `[[cloudflare.workers]]` in `livery-extensions-cloudflare` | Phase 2 (optional cutover) |

## Decision record

- 2026-12-07, Willem: confirmed `DEFAULT_INDEX_KEY`
  (`ed25519:xut3YHF0O4eMnra9aquA2Sh9vVLM9fIUGCnzrnDm2fM=`) has unknown origin
  and must be replaced via a real offline root key ceremony before live publish.
- 2026-12-07, Willem: build proper Cloudflare / R2 / Pages destination support
  (`livery-extensions-cloudflare`) and publish `https://tools.livery.sh` live.
- 2026-12-07, Willem: store the offline root key on a hardware security key;
  proceed autonomously with Phases 1, 2, and 3a (everything that does not
  require the physical hardware-key touch) while the hardware key is located.
- 2026-12-08, Willem: YubiKey 5 NFC firmware 5.1.2 lacks `ed25519-sk` (added in
  5.2.3), so add `ssh-ed25519` SSHSIG support and anchor `DEFAULT_INDEX_KEYS`
  with a native 1Password Ed25519 SSH root key
  (`ed25519:RLS4fj7vehx1VOumCsoSftUR7utRUF0SvFXQF0+rftQ=`), delegating a 365-day
  rotating online CI key (`ed25519:9aCjiyORF+dQRjF6wNuRrFovfVPH7MaRORFO2LRK62A=`)
  in checked-in `packages/toolroom-registry/keys.json` via 1Password's SSH agent
  so the root private key never touches disk.
- 2026-12-08, Willem: use R2 bucket `tools-livery-sh` with custom domain
  `https://tools.livery.sh`, protected GitHub Environment `tools-publish`
  (`Protected branches only`, legacy `bot` environment deleted), and per-service
  Cloudflare token fallback (`CLOUDFLARE_{R2,WORKERS,PAGES}_TOKEN` →
  `CLOUDFLARE_API_TOKEN`) so one scoped token works across all three targets.

## Open

1. **`livery.sh` cutover timing** (Willem, optional): whether to switch
   `packages/website` (`livery.sh`) from Git-connected Workers Builds onto
   `[[cloudflare.workers]]` now that `livery-extensions-cloudflare` is merged
   or keep Workers Builds until after `tools.livery.sh` is live.
