# Toolroom supply-chain and cryptography hardening (Plan 1B)

Status: in progress 2026-12-17 (Phases T1 and T2 complete; T3 and T4 pending; follow-up to `notes/20261217-ci-and-credential-security-plan.md`; derived from `../livery-review/REVIEW.md`, `toolroom-env.md`, `registry-publish.md`, and `forge-github.md` against `1aa11abf`, started on `42b5faf0`).

## Design principles

- **Verify what the lock pins, never trust ambient state:** `toolroom.lock` is the contract for both download deployments (`locked.hosts[host]`) and delegated dependency graphs (`locked.graph`). Installs refuse mismatched digests before touching disk, views never overwrite another deployment's tree, and `[toolroom] index-key` applies uniformly across standalone `toolroom` and `fm`.
- **Delegate cryptography to PyCA libraries, keep extras minimal:** Never roll cryptographic primitives in Python (`docs/ethos.md`). `livery-toolroom-env` uses PyCA `pynacl` (libsodium, same tiny wheel already used by `livery-forge[github-secrets]`) for constant-time Ed25519 signing, verification, and small-order key rejection. `livery-forge` remains stdlib-only at import time and lazily loads PyCA `cryptography` behind an optional `livery-forge[github-app]` extra only when a repository declares a GitHub App identity.
- **Machinery first, registry records next:** This plan hardens the verification, ingest, refresh, signing, rollback, and gate machinery. Adding per-tool `allowed-origins`, upstream `verify` rules, and drivers across the 20 unverified download records and 13 driverless records is explicitly a separate follow-up Registry Quality pass.

## Ground-truth contracts (do not violate)

1. **Every tool install matches its lock pin and never clobbers a sibling deployment:** `Toolenv.create` verifies `deployment.digest() == locked.hosts[host]` before supplying and refuses mismatches naming the tool, both digests, and the verb that moves the pin. Store refs and views include the deployment digest alongside `name@version` so distinct deployments of one version coexist write-once without replacing files under another checkout. Delegated tool installs (`pypi`, `npm`, `dotnet`) record and check a graph-digest marker installed via atomic scratch-directory rename, and `with_graphs` / `resolve_graph` propagate `[dependencies] exclude-newer` (`uv pip compile --exclude-newer`, `npm --before`).
2. **`[toolroom] index-key` and offline reads work uniformly across `toolroom` and `fm`:** `Catalogue.from_table` passes `index_key` through (or refuses a reader that drops a configured key), and `livery.workshop._tools._read_catalogue` forwards `index_key` and includes it in its per-process cache key. Verified `pointer.json` and `keys.json` documents are cached in `Home` on online reads so `--offline` verifies from local cache without touching the network.
3. **Record layouts and origins are strictly contained:** `_relative_path_fault` validates `root` (post-version substitution), `file`, `paths`, `entry_points`, and both sides of `shims` in both `Record` validation and `Deployment.from_json`, with resolution checks enforced in `_engine.py`. Non-identifier `env` keys are refused. `allowed-origins` requires `https://` and exact origin/path-prefix boundaries (trailing `/` or host boundary), mirrored in `record.schema.json`.
4. **Zero hand-rolled cryptographic primitives:** `livery.toolroom.env._signing` delegates all Ed25519 key generation, signing, verification, and public-key point validation (rejecting small-order keys such as the identity point) to PyCA `pynacl` while keeping wire compatibility with `ed25519:`, `ssh-ed25519`, and FIDO2 `sk-ssh-ed25519` SSHSIG envelopes. `livery.forge` imports only the Python standard library at module import time; `_github_app.py` lazily loads `cryptography` behind `livery-forge[github-app]` for PEM parsing and RS256 JWT signing, and `fm sync` wires `[github-app]` into Tier 1 isolated jobs automatically when `[forge.identity.*] source = "app"` is configured.
5. **Signed indexes resist replay/rollback and warn before key expiry:** `pointer.json` carries signed monotonic `version` and RFC 3339 UTC `expires`; `keys.json` carries signed monotonic `version`. Consumers persist a per-index high-water mark `(keys_version, pointer_version)` in `Home` and refuse lower versions or expired pointers. `fm toolroom.index.delegate --append` verifies the existing `keys.json` against pinned roots before carrying keys forward. A gate check warns/fails before the active delegated key in `keys.json` expires.
6. **Registry verification, ingest, refresh, and immutability fail closed:** `verify_artifact` never accepts an unsigned attestation bundle (always runs `gh attestation verify`, passing `--bundle` when present and `--signer-workflow` when declared). `toolroom.refresh` runs `_ingest.verify` on every fresh download version (failing on hostless versions), executes observed upstream binaries in an explicit allowlisted environment with zero tokens, applies a minimum release-age cooldown in `_plan_gather`, and catches `FetchError` per tool. Artifact immutability is gate-checked against a committed append-only ledger, live `pointer.json` 404 refuses without `--bootstrap`, and `fm toolroom.yank` replaces mutation.
7. **Package boundaries and test-first proof stay intact:** `livery.forge` stays stdlib-only at import time (two declared optional crypto extras: `pynacl` behind `[github-secrets]` and `cryptography` behind `[github-app]`), `livery.git` stays free of `footman`, `livery.lodge` stays free of `workshop`, no `livery/__init__.py` is created, every refusal and bypass gets a test beside the fix, and every phase lands gate-green (`fm check`).

## Scope and deferred items

Explicitly out of scope here (handled in dedicated follow-up plans):
- Populating `allowed-origins` and upstream `verify` rules on the 20 driver-backed download records and adding refresh drivers for the 13 driverless download records (`registry-publish` #5; dedicated Registry Quality pass).
- Lock-pinned dependency graphs for `bun` tools (`claude`, `cspell`, `markdownlint`; tracked under Open below).
- Re-keying `toolroom` / `fm` shared home directories on macOS (`toolroom-env` minor) and tool-store sweeper (`toolroom-env` minor).
- Reducing unchanged R2 uploads during index publish (`registry-publish` #11; performance follow-up).
- Global `--dry-run` safety (Plan 2), gate unit-key / `checks.status` pagination soundness (Plan 3), and release upload/receipt recovery (Plan 4).

## Phases

Each phase is small enough to land gate-green and merge alone.

### Phase T1: Consumer lock enforcement, deployment-keyed views, `[toolroom] index-key`, layout containment, and graph soundness

**Deliverables:**
- `packages/toolroom-env/src/livery/toolroom/env/_toolenv.py`, `_lock.py`, `packages/workshop/src/livery/workshop/_reconcile.py`, `_tools.py`:
  - In `Toolenv.create`, compare `deployment.digest()` against `locked.hosts[host]` before supplying; refuse on mismatch naming the tool, expected lock digest, actual catalogue digest, and the verb to update the lock.
  - Fix `Toolenv.check` `DRIFT` message ordering (lock digest vs receipt digest) and update `resolve_lock(keep=...)` to record a note when a kept version's deployment digest moved in the catalogue.
  - Replace the version-and-dir-only check in `workshop/_reconcile.py:tools_current` with `Toolenv.check` so `fm sync` repairs deployment drift reported by `fm env.check`.
- `packages/toolroom-env/src/livery/toolroom/env/_engine.py` and `_home.py`:
  - Key store refs and view directories by deployment digest as well as `name@version` (for example `<name>@<version>-<short-digest>`) so two checkouts/worktrees pinning different deployments of the same version coexist write-once without replacing each other's files.
  - Stage views into a sibling scratch directory and rename into place (or clean up interrupted half-made views marked with an intent file) so an interrupted supply never wedges `tools/` permanently (`toolroom-env` #5).
- `packages/toolroom-env/src/livery/toolroom/env/_catalogue.py` and `packages/workshop/src/livery/workshop/_tools.py`:
  - Pass `index_key` through `Catalogue.from_table` into `read_catalogue` (or refuse when a caller supplies a reader that omits a configured `index-key`).
  - Thread `index_key` into `workshop/_tools.py:_read_catalogue` and include it in `_CATALOGUES` / `_LAYERED_CATALOGUES` cache keys so `fm` honours `[toolroom] index-key` for both local and HTTP(S) indexes.
- `packages/toolroom-env/src/livery/toolroom/env/_record.py`, `_engine.py`, and `packages/toolroom-registry/records/record.schema.json`:
  - Apply `_relative_path_fault` to `root` (after version substitution), `file`, `paths`, `entry_points`, and both sides of `shims` in `_incomplete` and `Deployment.from_json`.
  - Enforce path containment inside `into` / `tool_dir` in `_engine.py` (`_unpack`, `_apply_shims`, file copy) matching `_apply_renames`.
  - Reject `env` keys that do not match `^[A-Za-z_][A-Za-z0-9_]*$`.
  - Require `https://` on artifact URLs in `allowed-origins` validation and match origin/path boundaries cleanly (preventing `https://example.test` from admitting `https://example.test.evil.example/...`); tighten `record.schema.json` to match.
- `packages/toolroom-env/src/livery/toolroom/env/_engine.py`, `_toolenv.py`, `_graph.py`, and `packages/workshop/src/livery/workshop/_tools.py`:
  - Write a completion marker holding the graph digest last into a scratch install directory and atomically rename into place for delegated tools (`pypi`, `npm`, `dotnet`); require the marker and match `locked.graph.digest` in `_probe_delegated` and `ToolReceipt.deployment` (`toolroom-env` #7).
  - Add an `exclude_newer: str = ""` (ISO-8601 UTC cutoff) parameter to `with_graphs`, `resolve_graph`, `resolve_pypi_graph`, and `resolve_npm_graph`, passing `--exclude-newer <cutoff>` to `uv pip compile` and `--before <cutoff>` to `npm install --package-lock-only`, wired from workshop's `[dependencies] exclude-newer` setting (`toolroom-env` #9).

**Acceptance:**
- [x] `fm test packages/toolroom-env packages/workshop` exits 0 with new tests proving: `Toolenv.create` refuses a deployment digest mismatch against `locked.hosts[host]` before supplying; two checkouts with different deployments of the same `<name>@<version>` coexist without clobbering each other's views; `fm` enforces `[toolroom] index-key` (refuses unsigned local index when `index-key` is set and accepts self-hosted HTTP index signed by `index-key`); `root = "../../../victim"`, `file = "../x"`, `shims = {"../../x": "/bin/sh"}`, `entry_points = ["/bin/sh"]`, shell-injected `env` keys, and prefix-bypass `allowed-origins` are all refused; delegated tools re-supply when `locked.graph` changes and ignore partial installs without the marker; `with_graphs` passes `--exclude-newer` to `uv` and `--before` to `npm`.
- [x] `fm check` exits 0.

### Phase T2: Replace hand-rolled Ed25519 (`pynacl`) and RS256 (`cryptography` optional extra)

**Deliverables:**
- `packages/toolroom-env/pyproject.toml`, `packages/toolroom-env/src/livery/toolroom/env/_signing.py`, and `packages/toolroom-env/spec/index.md`:
  - Add `pynacl>=1.5` to `livery-toolroom-env`'s runtime dependencies.
  - Delete all hand-rolled field and Edwards25519 curve arithmetic from `_signing.py`, delegating key derivation, signing, and verification to `nacl.bindings` (`crypto_sign_seed_keypair`, `crypto_sign_detached`, `crypto_sign_verify_detached`) and public-key point validation to `crypto_core_ed25519_is_valid_point`.
  - Reject small-order public keys (including the identity point `01 00..00`) in both `validate_public_key` and `ed25519_verify`, while keeping full compatibility with `ed25519:`, `ssh-ed25519`, and FIDO2 `sk-ssh-ed25519` SSHSIG verification.
  - Update `_signing.py` docstring and `packages/toolroom-env/spec/index.md` to document PyCA `pynacl` delegation accurately.
- `packages/forge/pyproject.toml`, `packages/forge/src/livery/forge/_github_app.py`, `packages/workshop/src/livery/workshop/_isolated.py`, `_ci_generate.py`, `packages/extensions/python/tests/test_python_workspace_invariants.py`, `AGENTS.md`, and `pyproject.toml`:
  - Keep `livery.forge` stdlib-only at import time; add optional extra `github-app = ["cryptography>=42"]` beside `github-secrets = ["pynacl>=1.5"]` in `packages/forge/pyproject.toml` (and include `cryptography>=42` in `livery-forge[test]` and workspace dev group so RS256 tests run real verification).
  - Delete hand-rolled ASN.1 DER parsing (`_read_der_tlv`, `_read_der_int`, `_parse_pkcs1`, `_parse_pkcs8`) and `pow(m, d, n)` RS256 signing in `_github_app.py`; lazily import `cryptography` inside the signing helper (`serialization.load_pem_private_key`, `padding.PKCS1v15()`, `hashes.SHA256()`), raising an actionable `ForgeError` naming `livery-forge[github-app]` when the extra is missing.
  - Update `_isolated.py` and `_ci_generate.py` so any Tier 1 isolated job whose workspace declares `[forge.identity.<role>] source = "app"` automatically resolves and pins `livery-forge[github-app]` in `.workshop-pins/<closure>.txt` (matching how `[sigstore]` is attached for `publish`).
  - Run `fm sync` to update `uv.lock` and `.workshop-pins/*.txt` (including `pynacl` + `cffi` in `tools-publish`'s hash-pinned closure).

**Acceptance:**
- [x] `fm test packages/toolroom-env packages/forge packages/workshop packages/extensions/python` exits 0 with tests proving: `validate_public_key` and `ed25519_verify` reject the small-order identity point `01 00..00` and accept existing `ed25519:`, `ssh-ed25519`, and FIDO2 `sk-ssh-ed25519` test vectors (including `packages/toolroom-registry/keys.json`); `livery.forge` still imports only the stdlib at module import time; `sign_app_jwt` signs valid RS256 JWTs verifiable with `cryptography` (PKCS#1 and PKCS#8 PEMs) and raises an actionable `ForgeError` naming `livery-forge[github-app]` when `cryptography` is absent; `_isolated.py` includes `[github-app]` in Tier 1 pin files when an App identity is declared.
- [x] `fm check` exits 0 (including `drift.check` and `security.check`).

### Phase T3: Signed index rollback protection, offline pointer cache, key-expiry gate, and safe `index.delegate --append`

**Deliverables:**
- `packages/toolroom-env/src/livery/toolroom/env/_signing.py`, `_catalogue.py`, `_home.py`, and `packages/toolroom-env/spec/index.md`:
  - Support signed monotonic `version` (positive integer) and RFC 3339 UTC `expires` on `pointer.json`, and signed monotonic `version` on `keys.json` (signed inside the canonical payload alongside `tools` / `keys`).
  - Persist verified `pointer.json`, `keys.json`, and per-index high-water state `(keys_version, pointer_version)` atomically under `Home` (`<home>/indexes/<index-hash>/`). Refuse any lower `keys.json` version, any lower `pointer.json` version, any expired `pointer.json` (`expires <= now`), or an unversioned document once a high-water mark `>= 1` has been observed for that index.
  - Serve cached verified `pointer.json` and `keys.json` under `--offline` without calling `download()` (`toolroom-env` #10), refusing cleanly if no cached verified pointer exists yet.
  - Add `SSH_SIGNATURE_ALG` (`"ssh-ed25519"`) to `_needs_keys_doc` (`_catalogue.py:871`), and surface distinct error messages for expired delegated keys, expired pointers, version rollbacks, and HTTP 5xx while fetching `keys.json` (instead of folding all of them into `"no signature matches a trusted active key"`).
- `packages/toolroom-registry/src/livery/toolroom/registry/_index.py`, `_tasks.py`, `_publish_entry.py`, and `extension.toml`:
  - Update `build_index` / `_publish_entry.py` to stamp monotonic `version = prior_version + 1` and `expires = now + TTL` (default 30 days) onto `pointer.json` before signing.
  - Update `fm toolroom.index.delegate --append` to: verify the existing `keys.json` signature against pinned roots (`DEFAULT_INDEX_KEYS` or `--root-key`) before copying any existing entries; bump `version = prior_version + 1`; validate `--expires` before prompting/signing; print every key ID and expiry being signed; and refuse `toolroom.index.keygen --out` targeting a path inside a git repository.
  - Register a gate check step in `toolroom-registry` (`extension.toml`) that inspects `packages/toolroom-registry/keys.json` and fails if the active delegated `pointer` key is expired or within 30 days of expiry (or has no valid signature against `DEFAULT_INDEX_KEYS`).

**Acceptance:**
- [ ] `fm test packages/toolroom-env packages/toolroom-registry` exits 0 with new tests proving: replaying an older signed `pointer.json` or an older `keys.json` (including a revoked delegated key) after observing a newer version is refused; an expired `pointer.json` is refused with a clear expiry message; HTTP 503 on `keys.json` reports the fetch failure rather than a generic key mismatch; `_needs_keys_doc` returns True for delegated `ssh-ed25519` signatures; `Catalogue.at(http_url, home=home, offline=True)` succeeds from cached verified `pointer.json` without calling `download()`; `index.delegate --append` refuses a tampered `keys.json` and bumps `version`; `index.keygen --out` inside a git repo is refused; the key-expiry gate step fails when a delegated key is within 30 days of expiry.
- [ ] `fm check` exits 0.

### Phase T4: Registry verification, ingest-on-all-versions, refresh allowlist + cooldown, and gated immutability

**Deliverables:**
- `packages/toolroom-registry/src/livery/toolroom/registry/_verify.py` and `packages/toolroom-registry/tests/test_verify_and_ingest.py`:
  - Remove the unsigned `_verify_offline_attestation_bundle` bypass in `_verify.py`. Always verify `method = "attestation"` through `gh attestation verify` (passing `--bundle <path>` when a companion `.sigstore.json` / `.attestation.json` / `.intoto.jsonl` file is fetched so bundle signatures, certificates, and transparency/trust-root policy are cryptographically verified) and pass `--signer-workflow <value>` whenever `rule["signer_workflow"]` is set.
  - Replace the test pinning unsigned attestation acceptance with a refusal test proving an unsigned DSSE bundle is rejected.
  - Thread `version=` into `verify_artifact` calls in `_artifacts.py` and `_ingest.py` so rules containing `{version}` render properly.
- `packages/toolroom-registry/src/livery/toolroom/registry/_tasks.py`, `_artifacts.py`, `_ingest.py`, `_toolhelp.py`, `_drivers.py`, `_toolfetch.py`:
  - Run `_ingest.verify` on every fresh version of a download record (not only versions whose `--help` surface changed), treat a fresh download version with zero hosts as a failing finding, submit refresh PRs whenever any new version was recorded (listing all updated tools and the count of versions checked), and catch `FetchError` beside `OSError` in `record_version` (`registry-publish` #10).
  - Build the environment for observed upstream tool binaries (`_toolhelp.py`, `_drivers.py`, `_toolfetch.py`, `_tasks.py`) from an explicit OS/runtime plumbing allowlist (zero `GH_TOKEN`, `FORGE_TOKEN`, or developer secrets), restricting `GH_TOKEN` strictly to GitHub release-listing API calls.
  - Add a minimum release-age cooldown check (default configurable, matching workspace `[dependencies] exclude-newer` where available or an explicit flag/default) to `_plan_gather` so brand-new upstream releases wait before being downloaded and executed during automated refreshes.
- `packages/toolroom-registry/src/livery/toolroom/registry/_index.py`, `_tasks.py`, `_publish_entry.py`, `extension.toml`, and `packages/toolroom-registry/records/immutability.jsonl` (or ledger file):
  - Commit an append-only provenance/immutability ledger of published `(tool, version, host, sha256, published-at)` tuples, updated when versions are added/published and enforced automatically by a gate check in `fm check` (catching digest mutation, delete-and-readd with different bytes, and `published-at` tampering at PR time before merge).
  - In `_index.py` / `_publish_entry.py`, verify `pointer.json`'s signature when reading the live index, fail on HTTP 404 unless an explicit `--bootstrap` flag is passed, and stop leaking the build machine's absolute path in `build.json`.
  - Add `fm toolroom.yank <tool> <version> --reason=...` so compromised releases are yanked cleanly instead of mutated.

**Acceptance:**
- [ ] `fm test packages/toolroom-registry` exits 0 with new tests proving: an unsigned `.sigstore.json` bundle is refused and `gh attestation verify` receives `--signer-workflow` (and `--bundle` when present); a fresh download version with unchanged `--help` still runs `_ingest.verify` and a hostless fresh download version fails ingest; `record_version` turns `FetchError` into `ArtifactError` without aborting sibling tools; observed tool binaries during `gather`/`refresh` receive an allowlisted environment with zero `GH_TOKEN`/`FORGE_TOKEN`; `_plan_gather` skips releases newer than the cooldown window; the immutability gate check refuses both in-place digest mutation and delete-then-readd with different bytes; live `pointer.json` 404 refuses without `--bootstrap`; `fm toolroom.yank` marks a version yanked without altering its digest.
- [ ] `fm check` exits 0 (including the new immutability and key-expiry gate steps).

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| Unversioned `schema = 1` tolerance for indexes with no high-water mark `>= 1` (Phase T3) | First post-T3 `tools-publish` run (`pointer.json` `version = 1` + `expires`) and one-time offline `fm toolroom.index.delegate --append` re-sign of `packages/toolroom-registry/keys.json` (`version = 1`) | Immediately after Phase T3 merges and publishes live |

## Decision record

- **2026-12-17 (Willem):** Chose Option 2 for cryptography replacement: `livery-toolroom-env` delegates Ed25519 to PyCA `pynacl` (matching `livery-forge[github-secrets]`, tiny libsodium wheel, minimal overlap), and `livery-forge` stays stdlib-only at import time while lazily loading PyCA `cryptography` behind optional extra `livery-forge[github-app]` only when a GitHub App identity is declared.
- **2026-12-17 (Willem):** Scoped Plan 1B to security and supply-chain **machinery only** (deferring per-record `allowed-origins`, upstream `verify` rules, and drivers for the 20 + 13 tool records to a dedicated Registry Quality pass), and confirmed folding in `toolroom-env` #7 (delegated tool graph-digest marker + atomic install) and #9 (propagating `[dependencies] exclude-newer` into `with_graphs` / `resolve_graph`).
- **2026-12-17 (Phase T1 audit):** Verified all Phase T1 acceptance criteria and ground-truth contracts 1, 2, 3, and 7. Evidence: `fm -C=.claude/worktrees/supply-chain-t1 layering.graph` exited 0; `fm -C=.claude/worktrees/supply-chain-t1 test.pytest packages/workshop/tests/test_tools_materialise.py packages/toolroom-env` exited 0 (259 tests in `toolroom-env`, 0 uncovered diff lines, 30 tests in `test_tools_materialise.py`); full `fm -C=.claude/worktrees/supply-chain-t1 check` exited 0 (380/380 units proved green in 3m05s, including `drift.check`, `security.check`, all 5 typecheckers, `lint.ruff`, `lint.doclinks`, `lint.docrefs`, `lint.docstrings`, `lint.path-sort`, and `test.pytest`). Note on delegated installs: graph-pinned delegated directories are qualified by the 12-hex graph digest (`<name>@<version>-<short12>`) and guarded by an atomic `.toolroom-complete` marker written last (preserving absolute Python venv shebangs and Windows `.exe`/`.cmd` launchers instead of relocating venvs across paths). Temporary-scaffold sweep: none introduced in Phase T1; no drift found.
- **2026-12-17 (Phase T2 audit):** Verified all Phase T2 acceptance criteria and ground-truth contracts 4 and 7. Evidence: `fm -C=.claude/worktrees/supply-chain-t2 layering` exited 0 (all 6 layering rules green, confirming `livery-forge` remains stdlib-only at import time with optional extras `github-secrets` and `github-app`); `fm -C=.claude/worktrees/supply-chain-t2 drift.check` and `security.check` exited 0; `fm -C=.claude/worktrees/supply-chain-t2 test.pytest packages/toolroom-env packages/forge packages/extensions/python` and `packages/workshop/tests/test_workshop_isolated.py` exited 0 (259 tests in `toolroom-env` with 0 uncovered diff lines, 606 in `forge`, 147 in `extensions/python`, 16 in `test_workshop_isolated.py`); full `fm -C=.claude/worktrees/supply-chain-t2 check` exited 0 (428/428 units proved green in 4m20s). Note on `pynacl` bindings: PyNaCl exposes `crypto_sign_seed_keypair`, `crypto_sign` (first 64 bytes), `crypto_sign_open`, and `crypto_core_ed25519_is_valid_point` (no detached wrapper), and `_isolated.py:isolated_job_extras` unifies `sigstore` and `github-app` extra wiring across both `isolated_pin_files` and `_ci_generate.py` (including extension isolated jobs and consumer `pyproject.toml` via `_templates._extension_requirements`). Temporary-scaffold sweep: none introduced in Phase T2; no drift found.

## Open

1. **Delegated dependency graphs for `bun` tools (`claude`, `cspell`, `markdownlint`)** (Owner: Willem): `bun` tools currently do not emit a lock graph in `toolroom.lock` (`_graph.py:135-136`). Tracked as a follow-up once `bun`'s lockfile format/install workflow is wired into `toolroom-env`.
2. **One-time offline root re-sign of `packages/toolroom-registry/keys.json` after Phase T3 lands** (Owner: Willem): run `fm toolroom.index.delegate --append` with the offline root key to bump `keys.json` from unversioned to `version = 1`, activating hard `keys.json` rollback protection for all consumers on the next `tools-publish`.
