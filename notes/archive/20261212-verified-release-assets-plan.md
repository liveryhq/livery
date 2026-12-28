# Verified release assets: manifests, signing, and multi-target release stores

Status: complete 2026-12-12 (Phases 1–4 done). Continues and supersedes Phases 3–6 of
`notes/20260927-releases-as-a-target.md` against the current codebase
(after `[[registries.<kind>]]` array-of-tables, `store = "releases"`,
Tier-1 isolated publish, extensible registries/destinations, and
`livery-lodge` landed).

## Problem and what exists today

Read in the code on 2026-12-12:

- **Declaration and resolution are already in place (Phases 1–2 partial):**
  - `packages/workshop/src/livery/workshop/_registries.py` already resolves
    `[[registries.<kind>]]` as an ordered tuple of `RegistryTarget` entries
    supporting `store = "releases"`, foreign read-only `repository = "owner/repo"`,
    per-entry `token-env`, `oidc = true`, and `[registries] source = "forge"`
    enforcement in lodges.
  - `packages/extensions/python/src/livery/extensions/python/_backend.py`
    has a bare `publish_to_releases`, and
    `packages/extensions/conan/src/livery/extensions/conan/_package.py`
    has `publish_to_releases`, `ConanRegistry`, and `restore_from_releases`.
- **Four concrete gaps remain:**
  1. **No shared release-store upload/probe/restore or bound manifest.**
     `python.publish_to_releases` and `conan.publish_to_releases` each
     walk past assets by filename only (ignoring changed bytes),
     `ConanRegistry` probes by filename prefix rather than an atomic
     completion marker, `conan.restore_from_releases` refuses foreign
     repositories, and Python has no `restore_from_releases` helper.
  2. **No integrity verification on Gitea or GitLab.** Only the GitHub
     backend populates `Asset.digest`; on Gitea and GitLab a restore
     prints `"carries no digest on the release; not verified"` and trusts
     unverified bytes.
  3. **Tier-1 isolated publish (`isolated_publish_release` in `_publish.py`)
     and `publish_release` do not support multi-target probing or
     `store = "releases"`.** `isolated_publish_release` currently resolves
     only `writable[0]`, fails when `publish_url` is empty (blocking
     releases-only Python targets), and probes only `SimpleRegistry`.
  4. **No release signing or consumer verification policy.** Nothing signs
     the release manifest (key-based SSHSIG for all forges, or opt-in
     keyless Sigstore OIDC for OIDC-capable forges) and `[[registries.<kind>]]`
     entries cannot declare a verification policy.

## Ground-truth contracts (do not violate)

1. **`livery.forge` stays stdlib-only and untouched.** No strongroom,
   SSHSIG, or Sigstore dependency enters `packages/forge/`.
2. **Releases stay in `[[registries.<kind>]]`, separate from `[[destinations.<kind>]]`.**
   Versioned, tag-bound, read+write+probe package publication belongs in
   `_registries.py` and `_release_store.py`; continuous mutable deploys
   stay in `_destinations.py`.
3. **One digest grammar (`livery.strongroom`).** Strongroom's `ALGORITHMS`
   registry is the allowlist and `Digest` / `digest_of` is the parser and
   hasher. `sha256` is always written; optional algorithms (such as
   `blake3`) are accepted when registered and never forced onto consumers.
4. **Write-once immutable releases; re-running an interrupted wave is the
   recovery procedure.** Every upload compares SHA-256 digests from the
   in-memory buffer (walking past matching bytes and **refusing loudly**
   when an already-attached asset or sealed manifest has different bytes —
   never overwriting published bytes under a version tag, staying
   compatible with GitHub Immutable Releases). Artifacts upload first,
   signature sidecars next (over the in-memory manifest bytes), and
   `livery-release-manifest.json` **very last** as the atomic immutable
   seal so a half-uploaded wave never reads as served.
5. **A receipt is the tag plus every writable target's proof.** A member
   waits until every writable target's probe serves the version before
   finishing; a tag pushed before assets exist never short-circuits an
   incomplete release.
6. **Verify signature before trusting manifest contents, never fetch trust
   anchors from the release, and never silently downgrade.**
   - Consumer `allowed_signers` files are read strictly from consumer
     config (or git's `gpg.ssh.allowedSignersFile` fallback), never from
     release assets.
   - A policy requiring `sigstore` refuses a release carrying only an
     `ssh` signature; a policy requiring any scheme refuses an unsigned
     manifest.
   - With no verification policy declared, restore verifies manifest
     digests and prints one explicit `"integrity only"` line.
7. **Keyless Sigstore is opt-in and optional.** `sigstore` is an optional
   extra on `livery-workshop`, lazy-imported only when requested, and
   never inferred as a default because Rekor publicly discloses private
   repository names, refs, and workflow paths.
8. **Kebab-case TOML keys and verbatim refusals.** Every new key is
   kebab-case with strict schema validation; forge and verification
   errors surface verbatim with zero secrets leaked (`Secret` redaction).
9. **Refusals and exceptional paths are tested first.** Every phase
   tests tamper, mismatch, missing-trust-anchor, unlisted-asset, and
   downgrade refusals before happy paths.

## Architecture and design

### Bound release manifest (`livery-release-manifest.json`)

Attached **last** to every forge release by `packages/workshop/src/livery/workshop/_release_store.py`:

```json
{
  "schema": 1,
  "algorithm": "sha256",
  "binding": {
    "repository": "owner/repo",
    "tag": "packages/foo/v1.2.3",
    "package": "foo",
    "version": "1.2.3",
    "commit": "<40-char sha>"
  },
  "assets": {
    "foo-1.2.3-py3-none-any.whl": "sha256:<hex>",
    "foo-1.2.3.tar.gz": "sha256:<hex>"
  }
}
```

- Signature sidecars (`livery-release-manifest.json.ssh.sig`,
  `livery-release-manifest.json.sigstore.json`) are excluded from `assets`
  (they sign the exact manifest bytes) and recognized as permitted
  sidecars during unlisted-asset checks.
- `ReleaseRegistry` (implementing `_publish.Registry`) treats a version
  as served only when the release tag exists, `livery-release-manifest.json`
  is attached, parses cleanly, and its `binding` matches `(package, version, tag)`.

### Signing schemes

- **Scheme 1 (`ssh`, works on GitHub, Gitea, GitLab, and lodges):**
  - Standard OpenSSH SSHSIG envelope in namespace `livery-release`,
    attached as `livery-release-manifest.json.ssh.sig`.
  - **Signing and verification both delegate to OpenSSH `ssh-keygen -Y sign`
    / `ssh-keygen -Y verify`** (constant-time, audited C implementation;
    zero hand-rolled cryptography; full `allowed_signers` support including
    key lifetimes, `ssh-ed25519`, `ecdsa`, `rsa`, and FIDO2 hardware keys).
  - Reads `RELEASE_SIGNING_KEY` (as a `Secret`) on the publish side and
    writes it to a mode-`0o600` temporary file (cleaned up in `finally`)
    for `ssh-keygen -Y sign -n livery-release`.
- **Scheme 2 (`sigstore`, opt-in on OIDC-capable forges):**
  - Attached as `livery-release-manifest.json.sigstore.json`.
  - Enabled only when `[release] sign` includes `"sigstore"` (`"sigstore"`
    or `"both"`), which adds `id-token: write` to the Tier-1 publish job.
  - Verified offline against the pinned Sigstore trust root matching
    `verify-issuer` and `verify-workflow` (plus the release tag ref).

### Contract keys

- Root `[release]` in `packages/workshop/src/livery/workshop/contract.toml`:
  - `sign`: `"none"` (default) | `"ssh"` | `"sigstore"` | `"both"`.
- Per-entry keys on `[[registries.<kind>]]` (`_declaration.py` + `_registries.py`):
  - `verify-scheme`: `"ssh"` | `"sigstore"`
  - `verify-signers`: path to committed `allowed_signers` file (for `"ssh"`)
  - `verify-principal`: expected signer principal / identity (for `"ssh"`, optional)
  - `verify-issuer`: OIDC issuer URL (for `"sigstore"`)
  - `verify-workflow`: expected workflow identity `<owner>/<repo>/<workflow-path>` (for `"sigstore"`)

## Phases

Each phase lands alone, gate-green, in a day or two.

### Phase 1: Shared release store, bound manifest, atomic probe, and multi-target publish

Status: done 2026-12-12.

**Deliverables:**
- `docs/ethos.md`:
  - Amend the "As few third-party dependencies as possible" rule with the
    explicit cryptography exception: never roll your own cryptographic
    primitives; delegate to a vetted cryptographic library or an audited
    system tool such as OpenSSH `ssh-keygen`.
- `packages/workshop/workshop.toml` & `packages/workshop/pyproject.toml`:
  - Promote `packages/strongroom` (`livery-strongroom>=0.5.1`) from test
    dependency to runtime dependency (matching newest release tag
    `packages/strongroom/v0.5.1`).
- `packages/workshop/src/livery/workshop/_release_store.py`:
  - `RELEASE_MANIFEST_ASSET = "livery-release-manifest.json"`.
  - `ReleaseManifest` dataclass, `build_release_manifest(...)`,
    `parse_release_manifest(...)` using `livery.strongroom.ALGORITHMS`
    and `Digest` / `digest_of`.
  - `upload_release_assets(root, *, package, version, commit, files, body="")`:
    ensures release exists, compares SHA-256 of in-memory bytes against
    existing assets (walking past matching digests and refusing loudly on
    mismatched bytes or a differing sealed manifest), uploads all
    artifacts first, and uploads `livery-release-manifest.json` **last**
    as the atomic write-once seal.
  - `ReleaseRegistry(root, *, repository="", owner="", repo_name="")`:
    ecosystem-neutral probe checking manifest presence and binding.
  - `restore_release_assets(root, *, target, package_name, version, tag="", dest)`:
    downloads manifest, validates binding (`repository`, `tag`, `package`,
    `version`), rejects unlisted non-sidecar assets, downloads assets,
    verifies every asset's digest against the manifest AND against forge
    `Asset.digest` when reported (printing witness status when the forge
    omits digests).
- `packages/extensions/python/src/livery/extensions/python/_backend.py`:
  - Delegate `publish_to_releases` to `_release_store.upload_release_assets`.
  - Add `restore_from_releases(root, name, version, *, dest)` downloading
    verified wheels/sdists for `--find-links` installation (supporting
    own and foreign `repository = "owner/repo"` entries).
- `packages/extensions/conan/src/livery/extensions/conan/_package.py`:
  - Delegate `publish_to_releases` to `_release_store.upload_release_assets`,
    `ConanRegistry`'s releases arm to `ReleaseRegistry`, and
    `restore_from_releases` to `_release_store.restore_release_assets`
    (lifting the workspace-member-only restriction so foreign release
    entries work).
- `packages/workshop/src/livery/workshop/_publish.py`:
  - Update `publish_release` and Tier-1 `isolated_publish_release` to support
    multiple writable targets per ecosystem (HTTP index + `store = "releases"`),
    probe every writable target before stamping receipts, and allow
    releases-only Python targets without requiring an HTTP `publish` URL.

**Acceptance:**
- [x] `fm test packages/workshop packages/extensions/python packages/extensions/conan` exits 0, including tests written first for:
  - [x] `test_manifest_naming_absent_asset_or_wrong_tag_binding_refuses`
  - [x] `test_unregistered_digest_algorithm_refuses_naming_it`
  - [x] `test_unlisted_asset_on_release_and_forge_digest_disagreement_refuse`
  - [x] `test_rerun_walks_past_matching_bytes_refuses_mismatch_and_uploads_manifest_last`
  - [x] `test_forge_without_asset_digest_verifies_from_manifest_and_names_witness`
  - [x] `test_release_probe_and_restore_serve_python_find_links_and_foreign_conan`
  - [x] `test_isolated_and_standard_waves_support_releases_only_and_multi_target_probing`
- [x] `fm check` exits 0 (including layering checks confirming `livery-strongroom` declared runtime edge and zero `forge` imports).

### Phase 2: SSHSIG key-based signing and consumer verification policy

Status: done 2026-12-12.

**Deliverables:**
- `packages/workshop/src/livery/workshop/contract.toml`, `_declaration.py`, and `_registries.py`:
  - Add `[release] sign` (`"none" | "ssh" | "sigstore" | "both"`, default `"none"`).
  - Add `verify-scheme`, `verify-signers`, `verify-principal` on
    `[[registries.<kind>]]` entries with strict validation (refusing
    invalid combinations or misspelled keys).
- `packages/workshop/src/livery/workshop/_release_store.py`:
  - `SSH_SIG_ASSET = "livery-release-manifest.json.ssh.sig"` and
    namespace `RELEASE_SSHSIG_NAMESPACE = "livery-release"`.
  - Sign manifest bytes via `ssh-keygen -Y sign -n livery-release`
    when signing is enabled, always reading `RELEASE_SIGNING_KEY` as a
    `Secret` so it never prints.
  - Verify `livery-release-manifest.json.ssh.sig` via
    `ssh-keygen -Y verify -f <allowed_signers> -I <principal> -n livery-release`
    (reading `allowed_signers` strictly from `verify-signers` or git's
    `gpg.ssh.allowedSignersFile` fallback), verifying signature *before*
    reading digests, refusing unnamed signers or unsigned releases under
    a policy, and printing `"integrity only"` when no policy is declared.
- `packages/workshop/src/livery/workshop/_ci_generate.py` & `_security.py`:
  - Wire `RELEASE_SIGNING_KEY` into the Tier-1 isolated `publish` job
    only when `[release] sign` includes `"ssh"`, guarded by protected
    environment checks in `fm security.check`.

**Acceptance:**
- [x] `fm test packages/workshop` exits 0, including tests written first for:
  - [x] `test_signature_by_unnamed_signer_or_wrong_principal_refuses`
  - [x] `test_policy_with_missing_signature_or_missing_allowed_signers_refuses`
  - [x] `test_tampered_manifest_fails_signature_before_digest_check`
  - [x] `test_no_policy_verifies_integrity_only_and_says_so`
  - [x] `test_ssh_signing_roundtrip_verifies_via_ssh_keygen_and_redacts_key`
- [x] `fm check` exits 0.

### Phase 3: Keyless Sigstore OIDC signing and offline verification (opt-in extra)

Status: done 2026-12-12.

**Deliverables:**
- `packages/workshop/pyproject.toml`:
  - Add optional extra `sigstore = ["sigstore>=3.0"]` (lazy-imported only
    when keyless signing or `verify-scheme = "sigstore"` runs).
- `packages/workshop/src/livery/workshop/_declaration.py` & `_registries.py`:
  - Add `verify-issuer` and `verify-workflow` keys on
    `[[registries.<kind>]]` entries (required when `verify-scheme = "sigstore"`,
    refused under `"ssh"`).
- `packages/workshop/src/livery/workshop/_release_store.py`:
  - `SIGSTORE_BUNDLE_ASSET = "livery-release-manifest.json.sigstore.json"`.
  - Keyless signing path and offline bundle verification against pinned
    trust root matching exact `(issuer, repository, ref, workflow)`.
  - Explicit refusal when the `sigstore` extra is missing (naming
    `livery-workshop[sigstore]`) and explicit refusal on downgrade
    (SSH-only release under a `sigstore` policy).
- `packages/workshop/src/livery/workshop/_ci_generate.py`:
  - Emit `id-token: write` on the Tier-1 isolated `publish` job when
    `[release] sign` includes `"sigstore"` (never by default).

**Acceptance:**
- [x] `fm test packages/workshop` exits 0, including tests written first for:
  - [x] `test_sigstore_bundle_from_wrong_workflow_or_issuer_refuses`
  - [x] `test_ssh_signature_does_not_satisfy_sigstore_policy`
  - [x] `test_missing_sigstore_extra_refuses_naming_extra`
  - [x] `test_sigstore_bundle_verifies_offline_against_pinned_root`
  - [x] `test_ci_emit_adds_id_token_write_only_when_sigstore_sign_enabled`
- [x] `fm check` exits 0 (including layering lint confirming zero `sigstore` imports in `packages/forge/`).

### Phase 4: Live lodge E2E proof and documentation

Status: done 2026-12-12.

**Deliverables:**
- `packages/workshop-e2e/`:
  - Prove the key-signed `store = "releases"` publish + manifest +
    SSHSIG verify + consumer restore path live against a Gitea lodge
    (including refusal on tampered/unsigned asset).
- `packages/workshop/docs/releases.md` & `packages/workshop/docs/security.md`:
  - Document `store = "releases"`, the bound manifest schema, SSH signing
    setup (`RELEASE_SIGNING_KEY` + `allowed_signers`), keyless Sigstore
    setup (including the public Rekor transparency-log disclosure notice
    for private repositories), and consumer verification policies.

**Acceptance:**
- [x] `fm test packages/workshop-e2e` exits 0.
- [x] Live Gitea lodge E2E proof of SSH-signed release publish and consumer restore exits 0 (`fm lodge.up --name=verified-release-proof --forge=gitea --mode=host --offline` + `LIVERY_LIVE_LODGE_PROOF=1 LIVERY_LIVE_LODGE_NAME=verified-release-proof fm test.pytest -- -v packages/workshop-e2e/tests/test_e2e_verified_releases.py`, 3/3 passed in 5.0s, followed by `fm lodge.rm verified-release-proof --force`).
- [x] `fm docs.build` exits 0 with zero broken links or warnings.
- [x] `fm check` exits 0.

## Temporary, replaced by

| Scaffolding | Replaced by |
| --- | --- |
| Phase 3 fabricated/recorded Sigstore bundle fixture | Live keyless Sigstore release from the first hosted example repo (`notes/20261017-github-lane.md`) |
| `sha256` as the sole written manifest algorithm | Additional `livery.strongroom` registry algorithms when enabled |

## Decision record

- 2026-09-27, Willem (carried from `notes/20260927-releases-as-a-target.md`):
  publishing to releases is an option for any package kind (instead of
  or alongside a registry), `livery.forge` stays stdlib-only, digest
  policy is `livery.strongroom`'s (`sha256` written, `blake3` optional),
  both key-based and keyless signing are supported, verification policy
  lives on the `[[registries.<kind>]]` entry, and keyless Sigstore is
  opt-in only.
- 2026-12-12, Willem: confirmed releases stay in `[[registries.<kind>]]`
  (separate from `[[destinations.<kind>]]`) and approved moving forward
  with verified release assets.
- 2026-12-12, Willem: amended the dependency rule in `docs/ethos.md` to
  carve out cryptography explicitly ("never roll your own cryptographic
  primitives"); Phase 2 delegates SSH signing and verification to OpenSSH
  `ssh-keygen -Y sign` / `ssh-keygen -Y verify`, and Phase 3 delegates
  keyless signing/verification to the official `sigstore` library behind
  the optional `livery-workshop[sigstore]` extra.
- 2026-12-12, Willem: release assets are strictly write-once / immutable
  (walk past matching digests, refuse mismatched bytes or mutating a
  sealed manifest, upload artifacts -> signatures -> manifest very last),
  keeping `livery.forge` untouched here while noting
  `Releases.delete_asset` as a separate `livery-forge` library follow-up.

## Open

1. ~~**SSHSIG pure-Python verification & seed support (Phase 2):**~~
   **Resolved 2026-12-12 (Willem):** delegate both signing and
   verification to OpenSSH `ssh-keygen -Y sign` / `ssh-keygen -Y verify`
   under the updated ethos rule ("no third-party dependencies except for
   cryptography"). *(Follow-up outside this plan: audit replacing
   `toolroom-env/_signing.py`'s hand-rolled Ed25519 scalar multiply with
   a vetted crypto library or `ssh-keygen`.)*
