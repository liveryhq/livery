# Extensible Registries and Unified Destinations Seam

Status: Complete 2026-12-11 — all five phases merged and gate-green (`#2132`, `#2137`, `#2138`, `#2140`, and Phase 5 audit).
Follows `notes/20261209-lodges-plan.md` (complete 2026-12-10) and `notes/20261207-cloudflare-and-tools-index-plan.md`.
Consolidates the open destination/deploy work and closes the registry-extensibility gap identified on 2026-12-10.

## Problem and what exists today

Read in the code on 2026-12-10:

- **Artifact registry kinds are hardcoded in three layers.**
  - `packages/forge/src/livery/forge/_types.py` closes `RegistryKind` to `Literal["python", "conan", "container", "cargo"]`, and `_gitea.py:registry_url` switches on those four names even though Gitea serves 25+ package protocols (`pypi`, `npm`, `cargo`, `conan`, `nuget`, `maven`, `go`, `helm`, `rubygems`, `composer`, `generic`, `debian`, `rpm`, `alpine`, `pub`, `swift`, OCI) over the uniform `{host}/api/packages/{owner}/{protocol}` pattern.
  - `packages/workshop/src/livery/workshop/registries.toml` and `contract.toml` hardcode those four kinds in core, forcing `packages/workshop/tests/test_workshop_vocabulary.py` to carve out `RegistryKind` as an exception to core's ecosystem-neutral vocabulary. Although `_registries.py` exposes `register_registry_kind()`, extensions cannot declare registry kinds declaratively in `extension.toml`.
  - `packages/lodge/src/livery/lodge/_config.py` hardcodes a single `[[enforced.registries.python]]` block in every lodge's `workshop-config/config.toml`. A workspace using `conan`, `cargo`, `container`, or any third-party language extension (`npm`, `go`, `nuget`) does not automatically redirect to the lodge's local forge registry.
- **Deployment destinations have no shared seam — four separate mechanisms exist.**
  1. `[[registries.<kind>]]` (`packages/workshop/src/livery/workshop/_registries.py`) handles versioned package/OCI registries with an ordered resolution ladder.
  2. `[docs] publish` (`packages/extensions/docs/src/livery/extensions/docs/_site.py`) switches directly on `"pages" | "container" | "ssh" | "none"` inside `docs.publish`.
  3. `livery-extensions-pages` (`packages/extensions/pages/src/livery/extensions/pages/extension.toml`) declares `[pages]`, inspects `[docs] publish`, contributes host-keyed `merge.gate` + `merge.pages` (`deploy = true`), and exposes `fm pages.status` with no deploy verb.
  4. `livery-extensions-cloudflare` (`packages/extensions/cloudflare/src/livery/extensions/cloudflare/extension.toml`) declares `[cloudflare]` + `[[cloudflare.r2]]`, `[[cloudflare.workers]]`, `[[cloudflare.pages]]`, contributes a Tier-1 isolated `merge.cloudflare` job (`deploy = true`), and exposes `fm cloudflare.*.deploy`.
  - **Live bug found in `cloudflare`:** `packages/extensions/cloudflare/src/livery/extensions/cloudflare/_entry.py:49` (`_read_raw_contract`) reads `workshop.toml` with raw `tomllib.loads` instead of `load_contract_unjudged`, so Tier-1 Cloudflare deploy jobs ignore `workshop-config` overrides completely (unlike `_govern_entry.py`, `_publish_entry.py`, and `queue/_entry.py`).
- **Lodges currently disable deploys instead of exercising them locally.**
  - `packages/lodge/src/livery/lodge/_config.py` emits `[enforced.ci] deploy = false`, which skips every CI job marked `deploy = true`. That prevents accidental production deploys, but makes end-to-end deployment testing (docs sites, Astro sites, strongroom/R2 indices, custom deploy extensions) impossible inside a lodge.

## Ground-truth contracts (do not violate)

1. **Zero concrete artifact or deployment kinds in `livery-workshop` core.** `livery-workshop` stays ecosystem-neutral: it owns the generic `[[registries.<kind>]]` ladder and the generic `[[destinations.<kind>]]` envelope, CI wiring, `fm deploy` / `fm deploy.status` verbs, and `workshop-config` enforcement rules. Language/package extensions own their registry kinds; deploy extensions own their destination kinds and providers.
2. **Base workshop names no plugin or extension.** `livery-workshop` never imports or names `livery-lodge`, `cloudflare`, `pages`, `python`, `conan`, `cargo`, `site`, or `bucket` in core logic.
3. **`livery.forge` stays stdlib-only and protocol-oriented.** `Forge.registry_url(protocol, owner)` maps forge-supported package protocol names to URLs and raises `Unsupported` when a forge does not host or cannot derive that protocol. No extension or language ecosystem logic moves into `livery-forge`.
4. **Safe local takeover in lodges (fail closed by default, read-write registries, simple folder sink for deploys).**
   - For **registries**, `[enforced.registries] source = "forge"` (with `oidc = false`) redirects *every* declared registry kind to the current forge's real read-write hosted registry (so publish, version probing, and install/verify all work end-to-end against Gitea/GitLab; falling back to forge releases when `releases-fallback = true`), and refuses rather than falling through to public ecosystem defaults (PyPI, crates.io, npmjs).
   - For **destinations**, `livery-workshop` ships one universal built-in local folder sink used when `[enforced.deploy] mode = "local"` and `local-root` are set: any path-based target copies its built `path` into `<local-root>/<repo>/<name>/` (honouring portable `prefix` / `immutable` / `last` / `delete-stale` if declared, ignoring production `options` and cloud credentials, and working identically in host runners and bind-mounted Docker runners without installing `livery-lodge` in the repo). Any extension listed in the repo may optionally register its own `local = true` provider to override the folder sink for non-file kinds; any target with neither a `path` nor a `local = true` provider is skipped with an explicit narrowing notice and never reaches production.
5. **Tier-1 isolation and credential discipline are preserved.** Every production deploy provider that requires write credentials runs in Tier-1 isolation (`uv run --isolated --no-project --with ... -- python3 -I -m ...`), declares its credentials through `[credentials.*]`, and reads the workspace contract via `load_contract_unjudged` so `workshop-config` enforcement always wins over an untrusted PR's `workshop.toml`.
6. **Portable target facts stay separate from provider-specific options.** `[[destinations.<kind>]]` holds portable target identity and inputs (`name`, `path`, `provider`, `environment`, `enabled`, plus kind-level portable keys declared by the kind). Provider-specific knobs live in a nested `options = { ... }` table (or the provider extension's own top-level table), which a swapped-in `local = true` provider cleanly ignores.
7. **Unlisted cost is zero.** Workspaces that declare no `[[destinations.*]]` entries and list no deploy extensions import none of the deploy extensions and render zero deploy CI jobs or credentials.
8. **Refusals and fallbacks are tested first.** Unknown destination kinds, unknown providers, missing credentials, unsupported forge protocols, missing local providers under `mode = "local"`, and invalid `options` are all tested before happy paths.

## Architecture and design

### 1. Declarative, extension-owned registries (`livery.forge` + `livery.workshop`)

- **Open protocol lookup in `livery.forge`:**
  - Broaden `RegistryKind` (keep as `str` alias for compatibility while documenting standard protocol names: `"pypi"`, `"conan"`, `"cargo"`, `"oci"`, `"npm"`, `"go"`, `"nuget"`, `"maven"`, `"helm"`, `"rubygems"`, `"generic"`, etc., with `"python"` → `"pypi"` and `"container"` → `"oci"` aliases preserved).
  - `GiteaForge.registry_url(protocol, owner)`: map `"oci"`/`"container"` → `{bare}/{owner}`, `"python"` → `{host}/api/packages/{owner}/pypi`, and every other Gitea-supported package protocol → `{host}/api/packages/{owner}/{protocol}` (validating against Gitea's documented package protocol set and raising `Unsupported` for unknown strings).
  - `GithubForge.registry_url(protocol, owner)`: map `"oci"`/`"container"` → `ghcr.io/{owner}`, `"npm"` → `https://npm.pkg.github.com` (where applicable), raising `Unsupported` for unsupported protocols.
  - `GitlabForge.registry_url(protocol, owner)`: keep honest `Unsupported` for project-ID-addressed registries (or support group-level endpoints where derivable and documented).
  - `Admin.list_packages` / `Admin.delete_package_version`: accept the same open protocol string instead of a closed 4-value literal.
- **Declarative `[registries.<kind>]` in `extension.toml`:**
  - Add `[registries.<kind>]` to `extension.toml` (validated in `contract.toml` and read without importing the extension by `_declaration.py`), supporting:
    - `protocol` (forge protocol name, e.g. `"pypi"`, `"conan"`, `"cargo"`, `"oci"`, `"npm"`; defaults to `<kind>`),
    - `env-vars`, `credential-var`, `ecosystem-read`, `ecosystem-publish`, `oidc-audience`, `oidc-reads-as`, `forge-simple-suffix`, `releases-fallback`.
  - Composing an extension automatically registers both its `RegistryKindSpec` and its `[[registries.<kind>]]` contract schema (generated from one shared entry schema in `_contract_keys.py`, removing the duplicated four blocks in `contract.toml` and removing `registries.toml`).
  - Move `python` into `packages/extensions/python/src/livery/extensions/python/extension.toml`, `conan` into `packages/extensions/conan/src/livery/extensions/conan/extension.toml`, and `container` into `packages/extensions/docs/src/livery/extensions/docs/extension.toml` (until a dedicated `container`/`docker` extension exists). Remove `cargo` from core until a Rust extension lands, while keeping `GiteaForge.registry_url("cargo", owner)` supported in `livery.forge`.
- **Universal forge-hosted registry policy in `workshop-config`:**
  - Add optional policy keys directly on `[registries]` in `contract.toml`:
    - `source = "default" | "forge"` (default `"default"`): when `"forge"`, `resolve_registries(root, kind)` skips committed external URLs and public ecosystem defaults and resolves *every* kind directly against the active forge's `registry_url(spec.protocol, owner)` (falling back to forge releases only when `spec.releases_fallback` is true, and refusing cleanly otherwise — never leaking to PyPI/crates.io/npmjs).
    - `oidc = false` (optional boolean): overrides per-entry `oidc = true` across all kinds when enforced by a forge/lodge that lacks OIDC.
  - Update `livery-lodge` (`_config.py`) to emit `[enforced.registries]\nsource = "forge"\noidc = false` (plus GitLab group URL overrides only where GitLab cannot derive them), removing the hardcoded `[[enforced.registries.python]]` special case.

### 2. Neutral destinations seam (`livery.workshop`)

- **Declaration in `extension.toml` (read without importing the extension):**
  - `[destinations.kinds.<kind>]` — declares a destination kind:
    - `doc` (one-line description),
    - `fields` (optional table of portable kind-level keys on `[[destinations.<kind>]]`, judged with the exact same `types`/`values`/`doc` grammar as `[contract.*]`).
    - When two mounted extensions both declare the same kind name, identical kind schemas merge cleanly; conflicting schemas refuse at mount naming both extensions.
  - `[destinations.providers.<provider>]` — registers a deploy provider:
    - `kind` (the destination kind it serves, e.g. `"site"`, `"bucket"`, or `"*"` for a universal local sink),
    - `doc` (one-line description),
    - `local` (bool, default `false` — `true` marks a sandbox-safe local/lodge provider),
    - `hosts` (optional list of supported CI hosts, e.g. `["github-actions", "gitlab-ci"]` for `pages`),
    - `isolated` + `isolated-package` (Tier-1 isolated entry module `module` / distribution name, e.g. `livery.extensions.cloudflare._entry`, or `main = "module:function"` for in-process / local providers, or `ci-jobs` for host-native actions like GitHub/GitLab Pages),
    - `options` (optional schema table for keys allowed inside `[destinations.<kind>.options]`, judged only when that provider is selected so swapping to a `local = true` provider ignores production-only keys),
    - `credentials` (list of `[credentials.<name>]` names required when this provider runs in production; never required when a `local = true` provider takes over).
- **Workspace contract (`workshop.toml`):**
  ```toml
  [[destinations.site]]
  name = "docs"
  path = "site"
  provider = "pages"

  [[destinations.bucket]]
  name = "tools-index"
  path = "dist/tools-index"
  provider = "cloudflare-r2"
  environment = "tools-publish"
  prefix = ""
  immutable = ["objects/**"]
  last = ["keys.json", "pointer.json"]
  [destinations.bucket.options]
  bucket = "livery-tools"
  ```
  - Universal envelope keys on every `[[destinations.<kind>]]` entry (owned by core `contract.toml`): `name`, `path`, `provider`, `environment`, `enabled`, `options`.
  - `[deploy]` table in core `contract.toml`:
    - `mode = "normal" | "local" | "off"` (default `"normal"`),
    - `local-root = "..."` (base directory for local providers, e.g. set by a lodge's `workshop-config`),
    - `local-url = "..."` (base preview URL served by a lodge for local deploys),
    - `providers = { <kind> = "<local-provider>" }` (optional explicit per-kind provider override in `workshop-config`).
- **Resolution & override rules (`_destinations.py`):**
  1. Load contract through `load_contract` (or `load_contract_unjudged` in Tier-1 isolated CI entries) so `[enforced.deploy]` from `workshop-config` always wins.
  2. If `deploy.mode == "off"` (or `[ci] deploy = false`): skip all targets with a narrowing notice.
  3. If `deploy.mode == "local"`:
     - If `[deploy.providers]` names an override for `<kind>`, resolve that provider (must be `local = true`, else refuse).
     - Otherwise, if a listed extension registered a `local = true` provider for `<kind>`, use it (refusing if multiple are mounted without `[deploy.providers]` disambiguation).
     - Otherwise, if the target declares a built `path` and `[deploy] local-root` is set, run `livery-workshop`'s universal built-in local folder sink (copying `path` into `<local-root>/<repo>/<name>/`, honouring portable `prefix`/`immutable`/`last`/`delete-stale` if present, writing a small receipt manifest, and ignoring production `options` and cloud credentials).
     - Otherwise (non-file kind with no `local = true` provider), mark the target `skipped (no local provider for kind <kind>)` — fail closed.
  4. If `deploy.mode == "normal"`: resolve the target's declared `provider`, verify CI host compatibility (`hosts`), and validate `options` against that provider's schema.
- **Verbs & CI generation:**
  - `fm deploy [target] [--kind=<kind>] [--dry-run]` — runs the resolved provider for matching destination target(s) locally or in CI.
  - `fm deploy.status` — prints every declared destination target, its resolved provider, mode (`normal` / `local` / `skipped`), credentials status, and preview URL (when deployed locally in a lodge).
  - CI merge-point generation emits one isolated deploy job per `(provider, environment)` (or host-native Pages job for host-only providers) after `gate` passes — replacing per-extension ad-hoc CI job wiring in `pages` and `cloudflare`.

### 3. Local lodge deploy preview (`livery-lodge`)

- Because `livery-workshop` ships the universal local folder sink directly, `livery-lodge` needs **no** `lodge-deploy` extension and **no** presence inside a repo's `workshop.toml`, `pyproject.toml`, or CI virtualenv.
- `lodge.up` creates `<lodge>/deploys/` (bind-mounted at the same path into Docker runners alongside the shared cache) and optionally runs a tiny stdlib static HTTP preview server serving `<lodge>/deploys/` at `http://localhost:<preview-port>/` (with `preview_port` recorded in `lodge.toml`).
- `lodge.up` writes `[enforced.deploy]` (`mode = "local"`, `local-root = "<lodge>/deploys"`, `local-url = "http://localhost:<preview-port>"`) into `<org>/workshop-config/config.toml` instead of disabling deploys with `[enforced.ci] deploy = false`.
- Third-party extensions defining non-file kinds (e.g. `database`, `rpc`) still opt into lodge E2E by registering a `local = true` provider inside their own extension (already listed in `workshop.toml`), or fail closed when none exists.
- `fm lodge.open`, `fm lodge.ls`, and `fm deploy.status` surface deployed local paths and preview URLs alongside the lodge's forge web URL.

## Phases

Each phase is self-contained, gate-green, audited (`phase-audit`), and mergeable alone. Refusals and edge cases are written and tested first in every phase.

### Phase 1: Protocol-open `livery.forge` registries and declarative extension registry kinds — DONE (2026-12-11)

Move registry kind ownership out of `livery-workshop` core into the extensions that speak each ecosystem, open `livery.forge` to any forge-supported protocol, and replace `livery-lodge`'s hardcoded Python registry override with generic `[enforced.registries] source = "forge"`.

**Deliverables:**
- `packages/forge/`:
  - Generalize `RegistryKind` (`_types.py`) and `Forge.registry_url` (`_protocol.py`, `_gitea.py`, `_github.py`, `_gitlab.py`, `testing/_fake.py`) to accept open protocol names (`pypi`/`python`, `conan`, `cargo`, `oci`/`container`, `npm`, `go`, `nuget`, `maven`, `helm`, `rubygems`, `generic`, etc.), raising `Unsupported` where the forge does not host or cannot derive the protocol.
  - Generalize `Admin.list_packages` / `Admin.delete_package_version` to accept the same protocol strings.
  - Unit tests in `packages/forge/tests/test_registry.py` and `test_admin.py` covering refusals (unknown protocol, unsupported forge) and multi-protocol Gitea/GitHub resolution.
- `packages/workshop/`:
  - Support `[registries.<kind>]` declarations in `extension.toml` (`_declaration.py`, `_contract_keys.py`, `_extensions.py`, `_registries.py`) so mounted extensions register both `RegistryKindSpec` and `[[registries.<kind>]]` contract keys dynamically without editing `contract.toml`.
  - Add `[registries] source = "default" | "forge"` and `[registries] oidc = false` policy keys to `contract.toml` and `_registries.py`; when `source = "forge"`, fail closed rather than falling through to public ecosystem defaults.
  - Remove hardcoded `python`/`conan`/`cargo`/`container` registry entries from `registries.toml` and `contract.toml` (moving `python` into `packages/extensions/python/src/livery/extensions/python/extension.toml`, `conan` into `packages/extensions/conan/src/livery/extensions/conan/extension.toml`, `container` into `packages/extensions/docs/src/livery/extensions/docs/extension.toml`, and removing `cargo` from core until a Rust extension lands).
  - Tighten `packages/workshop/tests/test_workshop_vocabulary.py` so `RegistryKind` is no longer an exception in core.
- `packages/lodge/`:
  - Update `_config.py:render_workshop_config` to emit `[enforced.registries]\nsource = "forge"\noidc = false` (keeping GitLab fallback only where `GitlabForge.registry_url` cannot derive group URLs) and update tests in `packages/lodge/tests/test_lodge.py`.

**Acceptance:**
- `fm check` green across the workspace, including `test_workshop_vocabulary.py` with zero `RegistryKind` carve-out.
- `fm drift.check` green.
- `fm test.pytest -- packages/forge/tests packages/workshop/tests/test_workshop_registries.py packages/lodge/tests` proves: a synthetic custom `npm` extension declaring `[registries.npm]` resolves against `GiteaForge.registry_url("npm", owner)` under `[enforced.registries] source = "forge"` without touching `livery-workshop`, `livery-forge`, or `livery-lodge`, and refuses cleanly when the forge does not support the protocol.

### Phase 2: Neutral destinations contract, provider registry, and `fm deploy` in `livery-workshop` (DONE 2026-12-11)

Introduce the ecosystem-neutral destinations seam in `livery-workshop` with zero concrete kinds or providers in core.

**Deliverables:**
- `packages/workshop/src/livery/workshop/`:
  - `_declaration.py` & `_contract_keys.py`: parse and validate `[destinations.kinds.<kind>]` and `[destinations.providers.<provider>]` in `extension.toml` (including `local = true|false`, `hosts`, `options` schema, `credentials`, and conflict detection across extensions).
  - `contract.toml`: add neutral `[deploy]` (`mode`, `local-root`, `local-url`, `providers`) and dynamic `[[destinations.<kind>]]` envelope schema (`name`, `path`, `provider`, `environment`, `enabled`, `options`).
  - `_destinations.py`: resolution engine (`resolve_destinations(root, *, live=False)`), enforcing `deploy.mode` (`normal` / `local` / `off`), `workshop-config` `[enforced.deploy]` overrides, fail-closed skipping when no `local = true` provider exists under `mode = "local"`, host capability checks, and provider `options` validation.
  - `_deploy_tasks.py`: mount `fm deploy [target] [--kind=<kind>] [--dry-run]` and `fm deploy.status`.
  - `_ci_generate.py` & `_points.py`: synthesize Tier-1 isolated (or host-only) merge deploy jobs from resolved `[[destinations.*]]` targets, honouring `deploy.mode = "off"` / `[ci] deploy = false` and `deploy.mode = "local"`.
  - `_doctor.py` & `_env_tasks.py`: report active `[enforced.deploy]` overrides and skipped targets (no local provider) alongside `workshop-config` provenance.
- `packages/workshop/tests/test_workshop_destinations.py`: refusal-first suite covering unknown kind, unknown provider, conflicting kind schemas, missing credentials, unsupported CI host, invalid `options`, fail-closed `mode = "local"` without a local provider, automatic `local = true` takeover ignoring production `options`, and synthetic third-party kind + local provider end-to-end.

**Acceptance:**
- `fm check` and `fm drift.check` green.
- `fm test.pytest -- packages/workshop/tests/test_workshop_destinations.py` green with `packages/workshop` coverage >= 90.0%.
- `packages/workshop/tests/test_workshop_vocabulary.py` confirms zero concrete destination kind or provider names exist in `packages/workshop/src/`.

### Phase 3: Migrate `pages`, `cloudflare`, and `docs` onto the destinations seam (DONE 2026-12-11)

Move all existing deploy extensions onto `[destinations.kinds.*]` and `[destinations.providers.*]`, fix `cloudflare._entry` bypassing `workshop-config`, and unify `docs` publishing onto `[[destinations.site]]`.

**Deliverables:**
- `packages/extensions/pages/`:
  - Register `[destinations.kinds.site]` and `[destinations.providers.pages]` (`kind = "site"`, `hosts = ["github-actions", "gitlab-ci"]`) in `extension.toml`.
  - Remove legacy `[pages]` table keys (clean cutover, emitting a clear migration refusal pointing to `[[destinations.site]]` if old keys are seen) and replace `fm pages.status` or keep it as a thin view over `resolve_destinations(root, kind="site")`.
- `packages/extensions/cloudflare/`:
  - Fix `_entry.py:_read_raw_contract` to use `load_contract_unjudged` so Tier-1 Cloudflare deploy jobs honour `workshop-config` enforcement.
  - Register `[destinations.kinds.site]`, `[destinations.kinds.bucket]` (portable fields: `prefix`, `immutable`, `last`, `cache-immutable`, `cache-mutable`, `delete-stale`), and providers `cloudflare-r2` (`kind = "bucket"`), `cloudflare-workers` (`kind = "site"`), `cloudflare-pages` (`kind = "site"`) in `extension.toml`.
  - Clean cutover off legacy `[[cloudflare.r2]]`, `[[cloudflare.workers]]`, and `[[cloudflare.pages]]` (no dual-read; refuse with a migration message pointing to `[[destinations.bucket]]` / `[[destinations.site]]`); keep `[cloudflare]` for account-level defaults (`account-id`, `environment`) and route `fm deploy` (plus thin `fm cloudflare.*` wrappers if retained) to the pure-stdlib engines.
- `packages/extensions/docs/`:
  - Register `docs-ssh` and `docs-container` as `kind = "site"` providers (consuming `[[registries.container]]` for `docs-container`).
  - Clean cutover off `[docs] publish` (refuse with a migration message pointing to `[[destinations.site]]`); bind the built `site/` output to `[[destinations.site]]` (defaulting to a `site` destination for `docs` when a `site` provider is listed), replacing the hardcoded `if seam == ...` branch in `_site.py:docs_publish`.
- Root `workshop.toml` & monorepo dogfood: migrate `livery`'s own docs/site/tools-index declarations, run `fm sync`, and verify rendered `.github/workflows/ci.yml` matches expected Tier-1 isolation and Pages deploy jobs.

**Acceptance:**
- `fm check` and `fm drift.check` green across all packages (100% coverage floor maintained on `pages`, `cloudflare`, `docs`).
- `fm deploy.status` in the monorepo lists `livery`'s `site` destination(s) cleanly.
- `fm test.pytest -- packages/extensions/pages/tests packages/extensions/cloudflare/tests packages/extensions/docs/tests` proves `cloudflare._entry` honours `[enforced.deploy]` from `workshop-config` and never runs against production when `mode = "local"` or `"off"` is enforced.

### Phase 4: Lodge local deploys and static preview server (DONE 2026-12-11)

Wire `livery-lodge` to `livery-workshop`'s universal `deploy.mode = "local"` folder sink with a lightweight static preview server and Docker runner bind-mount, replacing `[enforced.ci] deploy = false` with real end-to-end local deploys.

**Deliverables:**
- `packages/lodge/`:
  - `_preview.py`: minimal stdlib static HTTP preview server serving `<lodge>/deploys/` at `http://localhost:<preview-port>/`, managed cleanly by host/Docker lodge lifecycle (`up`/`down`/`rm`/`ls`/`logs`) with `preview_port` recorded in `lodge.toml`.
  - `_docker.py`: bind-mount `<lodge>/deploys` at the same path into Docker runner containers so container runners write directly to the lodge's deploy directory without needing `livery-lodge` installed.
  - `_config.py:render_workshop_config`: emit `[enforced.deploy]` (`mode = "local"`, `local-root = "<lodge>/deploys"`, `local-url = "http://localhost:<preview-port>"`) and remove `[enforced.ci] deploy = false` (retaining fail-closed skipping for non-file kinds without a `local = true` provider).
  - `_lifecycle.py`: surface deployed preview URLs in `fm lodge.open` / `fm lodge.ls` alongside the forge web URL.
- Tests & live proof:
  - Unit tests in `packages/lodge/tests/test_lodge_deploy.py` proving `site` and `bucket` targets deploy via `livery-workshop`'s local folder sink into `<lodge>/deploys/` (including `prefix`, `immutable`, `last` ordering, `delete-stale`), fail-closed skip for a non-file custom kind without a `local = true` provider, and automatic pickup of a synthetic third-party kind that ships its own `local = true` provider.
  - Live lodge E2E verification: `fm lodge.create` on a workspace with a `site` destination and a `bucket` destination, run `fm deploy` (and real merge CI inside the lodge), and `HTTP 200` verify the served preview URLs.

**Acceptance:**
- `fm check` and `fm drift.check` green (`packages/lodge` coverage >= 80.0%, `test_lodge.py` stays `unrecorded=False`).
- `fm test.pytest -- packages/lodge/tests` green.
- Live dogfood run in a disposable lodge proves `fm deploy` publishes both a `site` and a `bucket` to `<lodge>/deploys/`, serves them over HTTP 200 at the lodge preview URL, and never touches external networks or cloud credentials.

### Phase 5: Audit test durations, coverage, and narrowing efficiency (DONE 2026-12-11)

Audit every new and modified test file across `forge`, `workshop`, `lodge`, `pages`, `cloudflare`, and `docs` to ensure the new seams introduce zero test-narrowing blow-up, no `unrecorded=True` regressions, healthy coverage headroom above each package's floor, and tight test wall times.

**Deliverables:**
- Run `fm ci.narrowing` across every touched package and inspect widened blast radii, cross-package reads, and any `unrecorded=True` test files; split workspace-scanning invariant tests from isolated `tmp_path` unit tests where needed.
- Inspect per-package test durations (`speed` lines) and optimize slow fixtures (e.g. redundant git/sync subprocesses or heavy imports at module top level).
- Verify comfortable coverage headroom above each package's floor (`forge`, `workshop`, `lodge`, `pages`, `cloudflare`, `docs`, `python`, `conan`) across both isolated package runs and full `fm check`.
- Fix any narrowing, duration, or coverage findings in place and record before/after metrics in the plan audit.

**Audit findings & before/after metrics (2026-12-11):**
- **Zero `unrecorded=True` regressions:** None of the new or modified test files across Phases 1–4 are `unrecorded=True`. `packages/lodge/tests/test_lodge_deploy.py` measured locally at `unrecorded=False`, `1.8s`, `111` files (`0` non-`extension.toml` foreign extension reads), and `packages/workshop/tests/test_workshop_destinations.py` has `0` non-`extension.toml` extension code reads.
- **Four narrowing fixes applied in place (measured via isolated pytest observer):**

  | Test file | Files (before → after) | Foreign non-TOML ext files (before → after) | Time (before → after) | Root cause fixed |
  | --- | --- | --- | --- | --- |
  | `packages/extensions/conan/tests/test_conan_publish.py` | 231 → 156 (-75) | 71 → 15 (`cmake`+`cpp` only) | 5.0s → 4.3s | Removed `project_facts(ROOT)` call that scanned every `workshop.toml` across 31 packages solely for 3 author/year strings |
  | `packages/workshop/tests/test_workshop_registries.py` | 134 → 108 (-26) | 18 → 0 | 0.9s → 0.8s | Removed unnecessary `extensions = ["python", "conan", "docs"]` from temp `workshop.toml` fixtures now that `[registries.*]` contract keys register under `BASE` |
  | `packages/extensions/pages/tests/test_pages.py` | 169 → 149 (-20) | 19 → 0 | 1.1s → 1.0s | Defaulted `_write_workspace` to `extensions=("pages",)` (and `no_pages` to `()`) instead of pulling in `docs`+`coverage`, and removed unnecessary `sets=(("python",),)` from `Subject(...)` |
  | `packages/extensions/cloudflare/tests/test_cloudflare.py` | 165 → 153 (-12) | 10 → 0 | 2.7s → 2.7s | Removed unnecessary `sets=(("python",),)` from `Subject("livery.extensions.cloudflare", steps=())` |

- **Per-package test durations & coverage headroom (isolated 8-package baseline run, 3,008 tests in 1m11s wall time):**
  - `packages/extensions/cloudflare`: `5.7s` (31 tests), `100.0%` (floor `100.0%`)
  - `packages/extensions/pages`: `2.4s` (24 tests), `100.0%` (floor `95.0%`, `+5.0%` headroom)
  - `packages/lodge`: `6.5s` (42 tests), `83.1%` (floor `80.0%`, `+3.1%` headroom)
  - `packages/forge`: `62.3s` (567 tests), `92.3%` (floor `87.0%`, `+5.3%` headroom)
  - `packages/extensions/conan`: `28.8s` (118 tests), `99.4%` local / `100.0%` CI union (floor `100.0%`)
  - `packages/extensions/docs`: `25.3s` (214 tests), `99.8%` local / `100.0%` CI union (floor `100.0%`)
  - `packages/extensions/python`: `20.9s` (143 tests), `99.0%` local / `100.0%` CI union (floor `100.0%`)
  - `packages/workshop`: `513.0s` CPU sum (1,869 tests; `test_workshop_destinations.py` + `test_workshop_registries.py` = `2.6s` over 46 tests), `86.9%` local / `>90%` CI union (floor `90.0%`)
- **CI observation noted for follow-up (outside plan scope):** When `legs` shrinks `check-macos-latest-3.14` to 1 shard (e.g. on a small follow-up commit or merge-queue batch where `test.pytest` selects only a handful of items), `coverage.leg` still recomputes uncached closures serially inside that single shard (~15–25m on macOS when `packages/workshop` changed). Tracked separately from this plan.

**Acceptance:**
- `fm ci.narrowing` reports zero `unrecorded=True` regressions and clean package-scoped blast radii for every touched test file.
- `fm check` and `fm drift.check` green with every touched package comfortably above its coverage floor and zero speed budget regressions.

## Temporary, replaced by

| Temporary scaffold | Replaced by | Removed in |
| --- | --- | --- |
| `packages/workshop/src/livery/workshop/registries.toml` and hardcoded `contract.toml` registry blocks | Extension-declared `[registries.<kind>]` in each language extension's `extension.toml` | Phase 1 |
| `[registries.container]` hosted in `packages/extensions/docs/extension.toml` | Dedicated `container`/`docker` extension when introduced | Future |
| `livery-lodge` hardcoded `[[enforced.registries.python]]` in `_config.py` | Generic `[enforced.registries] source = "forge"` + `oidc = false` | Phase 1 |
| `livery-lodge` `[enforced.ci] deploy = false` blanket suppression | `[enforced.deploy] mode = "local"` with fail-closed skip for kinds without a `local = true` provider | Phase 4 |
| Ad-hoc `[docs] publish`, `[pages]`, and raw `[[cloudflare.*]]` CI wiring | Unified `[[destinations.<kind>]]` contract + provider registry + `fm deploy` | Phase 3 |

## Decision record

- **2026-12-10 — Clean unified destinations seam over per-extension override shims:** Willem chose a clean `[[destinations.<kind>]]` seam early rather than patching per-extension hooks, because custom deploy extensions will be one of the primary reasons users write extensions and the repo is early enough to migrate cleanly.
- **2026-12-10 — Zero concrete kinds in core; extensions own both registry kinds and destination kinds:** Willem flagged that Gitea natively serves many package registry protocols and registry kinds belong in their respective language extensions, not hardcoded in core. Combined both seams into one plan so `livery-workshop` stays ecosystem-neutral for both registries and destinations.
- **2026-12-10 — Inversion of control for lodge compatibility (`local = true` providers):** Rather than hardcoding kinds inside `livery-lodge`, any extension registering a destination kind can also ship a `local = true` sandbox-safe provider (while `livery-lodge` ships local providers for common kinds like `site` and `bucket`), and lodges fail closed for any kind without a local provider.
- **2026-12-10 — `container` in `docs`, `cargo` deferred to Rust extension, plus Phase 5 efficiency audit:** Willem selected Option A for Phase 1 (`[registries.container]` in `docs` until a dedicated container extension lands; `cargo` removed from core while keeping Gitea `cargo` protocol support in `livery.forge`) and added Phase 5 to audit test durations, coverage, and narrowing efficiency.

- **2026-12-10 — Clean cutover in Phase 3 (no dual-read compatibility):** Willem confirmed pre-1.0 clean cutover off `[docs] publish`, `[pages]`, and `[[cloudflare.r2|workers|pages]]` onto `[[destinations.*]]`, with clear migration refusal messages if legacy keys are encountered.
- **2026-12-11 — Built-in universal local folder sink for deploys + read-write forge registries:** Willem caught that requiring a `lodge-deploy` extension inside repos/runners was unnecessary complexity. Every path-based destination uses one built-in `livery-workshop` local folder sink under `[enforced.deploy] mode = "local"` (bind-mounted into Docker runners, served statically by the lodge), while package registries remain read-write against the lodge's real forge registry (`[enforced.registries] source = "forge"`).
- **2026-12-11 — Extension-declared `[registries.<kind>]` contract keys registered under `BASE` via two-pass judging:** Fresh workspaces with `extensions = []` (such as pure-C++ repos or bootstrap `fm sync`) legitimately configure `[[registries.python]]` for `uv`'s root `pyproject.toml` index before `"python"` is listed. Keeping `[registries.<kind>]` specs inside each extension's `extension.toml` while registering their `root` contract keys under `BASE` through `_contract_keys.py`'s two-pass `within` path preserves zero hardcoded registry kinds in core, zero narrowing blow-up, and strict validation against typos/undeclared kinds.

## Open

None. All five phases are complete.
