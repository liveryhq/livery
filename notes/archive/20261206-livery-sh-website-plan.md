# livery.sh website, `livery-extensions-astro`, and first-two-clicks docs

Status: Complete 2026-12-06. Phase 1 merged (PR #2035, first-two-clicks docs and `docs.livery.sh` domain cutover); Phase 2 merged (PR #2036, `livery-extensions-astro`); Phases 3 and 4 merged (PR #2037, `packages/website` Astro site); Phase 5 deployed (`livery.sh` live on Cloudflare Free Workers Static Assets with `www.livery.sh` 301 redirect and `docs.livery.sh` live on GitHub Pages). Also fixed `_pages_job` in `packages/workshop/src/livery/workshop/_ci_generate.py` so GitHub Actions deploys `docs.livery.sh` when `check` is skipped on a proved push to `main`, and replaced the hero panel's dead `hero-*-cast.svg` image URLs (since `fm footman.pages` does not generate PTY casts yet) with an interactive `<Tab>` completion preview matching `packages/footman/docs/examples/index.py`.

## The problem

`livery.sh` is registered, and the generated Zensical reference site is not a suitable front door:

1. **Outsiders cannot parse livery from the inside out.** Leading with an eight-package architecture or a 2,000-line extension specification loses first-time visitors before they see what any single tool does for them. The natural adoption ladder is `footman` (typed Python task runner, Beta) -> `toolroom` (typed CLI handles and SHA-256 pinned binaries, Alpha) -> `workshop` (composable multi-forge devkit for people and coding agents, Pre-Alpha), with `forge`, `strongroom`, `git`, and the 19 extensions presented below as zero-dependency foundations.
2. **The first two clicks after a landing page had stale entry points.** Before Phase 1, `README.md` and `docs/index.md` listed only `forge` and `workshop`, `packages/workshop/docs/index.md` opened straight into the extension-model specification with no quickstart, and `footman`/`toolroom` docs still showed pre-namespace PyPI install names (`footman`, `toolroom` instead of `livery-footman`, `livery-toolroom`).
3. **livery uses what it builds.** The `livery.sh` landing site belongs in this monorepo as a workspace package (`packages/website`) built through a reusable workshop extension (`livery-extensions-astro`), proving that `workshop` gates a web package alongside Python and C++ without adding a second JavaScript runtime to CI or blocking the remaining work in `notes/20261023-core-vocabulary.md`.

### Domain map

| Host | Serves | Publisher |
| --- | --- | --- |
| `livery.sh` | Bespoke one-page front door (`packages/website`) | Cloudflare Free (Workers Static Assets) |
| `docs.livery.sh` | Generated Zensical docs and Pyodide playgrounds | GitHub Pages via `fm docs.publish` (`CNAME` DNS-only in Cloudflare) |
| `tools.livery.sh` | Published toolroom strongroom catalogue | Out of scope for this plan; linked from `livery.sh` when live |

## Ground-truth contracts (do not violate)

1. **Zero changes to `livery-workshop` core for web or Cloudflare support.** `livery-extensions-astro` uses only existing public `extension.toml` hooks (`[toolroom]`, `[categories]`, `[phases]`, `[queries]`, `[fragments]`, `[templates]`). No Astro, Node, or Cloudflare knowledge enters `packages/workshop/`.
2. **Core-vocabulary safe by construction (`notes/20261023-core-vocabulary.md`).**
   - `livery-extensions-astro` owns building, checking, linting, cleaning, and local preview alone. It declares no deployment target, no Cloudflare settings, no credentials, and no custom `[[ci.point]]` or CI job grants.
   - Its build step provides a distinct named output (`astro-site`), never a shared `dist` key, and uses zero `replaces` or `deletes` declarations.
   - Its `astro-site` template stays flat and minimal so its starter files fold cleanly into written-once fragments under core vocabulary's Delivery plan.
3. **One JavaScript runtime in `toolroom.lock`.** `livery-extensions-astro` requires `node` alone (`[toolroom] requires = ["node"]`), reusing the pinned `node` already locked for `basedpyright` across all six hosts, and invokes npm through `livery.toolroom.store.npm_cli(node)`. It never pulls `bun` into the lock or modifies `node.jsonl` to restore excluded `bin/npm` wrappers.
4. **No unpinned installs and idempotent sync.** `sync.astro` refuses loudly when `package-lock.json` is absent rather than running `npm install`. When `package-lock.json` is unchanged since the last recorded install stamp, `sync.astro` is a no-op.
5. **Single source of truth for landing page claims.** Package versions, tested Python snippets (`packages/footman/docs/examples/index.py`), and shell recordings are read from the repository at build time rather than hand-copied into Astro markup.
6. **Zero runtime client framework bloat and instant load.** `packages/website` ships static HTML/CSS with minimal vanilla JS for interactive preview tabs, copy buttons, and theme toggle. The Pyodide playground stays on `docs.livery.sh` (one click away) and never downloads on `livery.sh` page load.
7. **Honest claims on maturity and idempotency.** `livery.sh` labels each entry point's real status (`footman` Beta, `toolroom` Alpha, `workshop` Pre-Alpha) and scopes "safe to run twice" strictly to built-in workflow verbs, while recommending idempotency for user-defined `footman` tasks.
8. **Unlisted cost is zero.** Workspaces that do not list `astro` import none of `livery.extensions.astro`, install no `node_modules`, and run zero Astro steps.

## Phases

Each phase lands gate-green and mergeable alone. Exceptional paths and refusals are tested before happy paths.

### Phase 1: First-two-clicks documentation and install-name cleanup

Status: Implemented in working tree (2026-12-06); `fm check` exited 0 (`2m14s`, 261 units proved green). Ready to commit on a branch.

**Deliverables:**
- Update PyPI install commands and badge URLs from `footman`/`toolroom` to `livery-footman`/`livery-toolroom`:
  - `packages/footman/docs/index.md`, `packages/footman/docs/getting-started.md`, `packages/footman/docs/design.md`, `packages/footman/README.md`, `packages/footman/src/livery/footman/_pytest_plugin.py`
  - `packages/toolroom/docs/index.md`, `packages/toolroom/README.md`
- Add `## Make tasks safe to run twice` to `packages/footman/docs/getting-started.md` explaining why user-defined tasks should check state before acting.
- Split `packages/workshop/docs/index.md`: move the 2,017-line specification to `packages/workshop/docs/reference.md`, replace `index.md` with a concise overview, add `packages/workshop/docs/getting-started.md` (5-minute local workspace walkthrough using `fm new.project --local`), and register both in `packages/workshop/docs/nav.toml`.
- Refresh root `README.md` and `docs/index.md` to open with the `footman` -> `toolroom` -> `workshop` ladder followed by the foundations.

**Acceptance:**
- `grep -rn "install footman\|--dev footman\|install toolroom\|add toolroom" packages/footman/docs packages/toolroom/docs packages/footman/README.md packages/toolroom/README.md` returns zero matches.
- `.venv/bin/fm check` exits 0 (including `lint.doclinks`, `lint.docrefs`, `lint.docstrings`).

### Phase 2: `livery-extensions-astro` workshop extension

**Deliverables:**
- Scaffold `packages/extensions/astro/` via `fm new.package.workshop-extension astro` (distribution `livery-extensions-astro`, entry point `astro = "livery.extensions.astro"`, PEP 420 namespace, `workshop.toml` with `[coverage] floor = 100`, `[docs] name = "workshop.extensions.astro"`).
- `packages/extensions/astro/src/livery/extensions/astro/extension.toml`:
  - `[toolroom] requires = ["node"]`.
  - `[categories]`: `source` covering `src/**`, `public/**`, `astro.config.*`, `tsconfig.json`, `package.json`, `package-lock.json`.
  - `[phases.sync.astro]` (`scope = "package"`, `extensions = ["astro"]`): resolves pinned `node` and `livery.toolroom.store.npm_cli(node)`, refuses when `package-lock.json` is missing, skips when `.workshop/.cache/astro/<pkg>.lock-sha256` matches, otherwise runs `node <npm_cli> ci --no-audit --no-fund` in the package directory and writes the stamp.
  - `[phases.typecheck.astro]` (`extensions = ["astro"]`): runs `node <pkg>/node_modules/astro/astro.js check`, refusing loudly if `node_modules` is absent and naming `fm sync`.
  - `[phases.build.astro]` (`isolated = false`, `provides = { "astro-site" = "path" }`): runs `node <pkg>/node_modules/astro/astro.js build` and provides the built output directory path under `astro-site`.
  - `[phases.lint.astro-links]` (`extensions = ["astro"]`, `after = ["build.astro"]`): stdlib `html.parser` check over the built HTML tree verifying every internal `href`/`src` and `#fragment` resolves inside the built directory.
  - `[phases.clean.astro]`: removes `dist/` and `.astro/`.
  - `[queries.executables]` + `[phases.run.astro]`: exposes `dev` (`astro dev`) and `preview` (`astro preview`) for `fm run <pkg>` / `fm run <pkg>:preview`.
  - `[queries.editor-extensions]`: recommends `astro-build.astro-vscode`.
  - `[fragments.".gitignore"]`: ignores `node_modules/` and `.astro/` for Astro packages.
  - `[templates.astro-site]`: minimal flat starter (`package.json`, `astro.config.mjs`, `tsconfig.json`, `src/pages/index.astro`).
- `packages/extensions/astro/tests/`:
  - Refusal tests first: missing `package-lock.json` refused naming the file; missing `node_modules` on `build`/`typecheck` refused naming `fm sync`; broken internal link and missing `#anchor` refused by `lint.astro-links` naming the HTML file and target; missing `astro` binary refused cleanly.
  - Happy-path and idempotency tests: `sync.astro` skips second run when lockfile digest is unchanged and re-runs when lockfile changes; `build.astro` provides `astro-site`; `run.astro` resolves `dev` and `preview`; workshop extension conformance kit passes on `livery-extensions-astro`.
- `packages/extensions/astro/docs/index.md` and `nav.toml`.

**Acceptance:**
- `.venv/bin/pytest --as-livery packages/extensions/astro/tests` exits 0 with 100% coverage.
- `.venv/bin/fm check` exits 0 (including `typecomplete.basedpyright`, `mypy`, `pyrefly`, `ty`, `layering.*`, `lint.docstrings`).

### Phase 3: `packages/website` Astro package for `livery.sh`

**Deliverables:**
- Add `"astro"` to `[workspace] extensions` in root `workshop.toml` and run `fm sync`.
- Create `packages/website/` (`workshop.toml` listing `extensions = ["astro"]`, `name = "livery-website"`, `[docs] api = false`, `[owners] users = ["willemkokke"]`), included in `docs.livery.sh`'s Packages tree with its own `packages/website/docs/index.md` and `nav.toml`.
- Port the approved visual and content prototype into clean Astro components under `packages/website/src/`:
  - `src/lib/repo.ts`: build-time reader pulling live package versions and status classifiers from `packages/*/pyproject.toml` and the real `tasks.py` hero example from `packages/footman/docs/examples/index.py` (strips `--8<--` region markers, fails the build if a source path or marker moves).
  - `src/layouts/Base.astro`: Swiss editorial light ("Paper") and dark ("Slate") theme system honoring `prefers-color-scheme` with a persisted manual toggle, clean OG/Twitter meta tags, zero external CDN dependencies.
  - `src/components/`: `Header.astro`, `HeroWorkbench.astro` (3-tab switcher for `footman` / `toolroom` / `workshop`, copyable install command), `AdoptionLadder.astro`, `WorkshopBeforeAfter.astro`, `AgentsAndRefusals.astro` (interactive taught refusals + honest built-in vs user-task idempotency scope note), `ReceiptsAndEthos.astro` (measured comparison bars + ethos cards), `StackExplorer.astro` (interactive downward-only dependency stack), `Footer.astro` (`livery.sh`, `docs.livery.sh`, `tools.livery.sh`, GitHub, MIT).
- Commit `packages/website/package.json` and `packages/website/package-lock.json` (minimal dependencies: `astro`, `@astrojs/check`, `typescript`; zero UI component frameworks).
- Verify `packages/website` builds cleanly on Linux, macOS, and Windows under `fm check` without slowing unrelated PRs (verify `affected-legs` skips `packages/website` when only unrelated packages change).

**Acceptance:**
- `.venv/bin/fm sync` exits 0 and a second `.venv/bin/fm sync` skips `npm ci`.
- `.venv/bin/fm build packages/website` exits 0 and writes `packages/website/dist/index.html`.
- `.venv/bin/fm check` exits 0 (including `typecheck.astro`, `build.astro`, `lint.astro-links`, `lint.doclinks`).
- `.venv/bin/fm run website:preview` serves the built landing page locally with zero console errors.

### Phase 4: Live shell cast SVGs and `docs.livery.sh` domain cutover

**Deliverables:**
- Reuse footman's existing docs cast generation (`fm footman.pages`, which writes `packages/footman/docs/_generated/shots/hero-<shell>-cast.svg` and `tree.svg` once on the docs build and publishes them at `https://docs.livery.sh/packages/footman/shots/`) with zero duplicate shell-cast recording in CI:
  - In `packages/website`, serve the live-recorded `hero-{fish,zsh,bash,pwsh,nushell}-cast.svg` and `tree.svg` from `https://docs.livery.sh/packages/footman/shots/` (or inline local copies from `packages/footman/docs/_generated/shots/` when present during local preview) so `astro build` needs no PTY shells on Windows or Cloudflare Workers Builds and adds zero CI recording time.
  - Any additional cast `livery.sh` wants later is added to the existing `fm footman.pages` / `fm docs.cast` generator rather than a second cast runner.
- Once Cloudflare DNS for `docs.livery.sh` is active and GitHub Pages custom domain + HTTPS is verified:
  - Update `[docs] site-url = "https://docs.livery.sh/"` in `workshop.toml`.
  - Update `livery.willem.net` references in authored docs (`packages/footman/`, `packages/toolroom/`, `packages/workshop/`) to `docs.livery.sh` (keeping `PUBLISHED_INDEX` in `packages/workshop/src/livery/workshop/_new_project.py` tracked separately until `tools.livery.sh` is live).
  - Run `fm sync` and `fm docs.build` to verify generated `zensical.toml`, `overrides/main.html`, and `llms.txt` emit `https://docs.livery.sh/`.

**Acceptance:**
- `.venv/bin/fm docs.build` exits 0 with `site_url = "https://docs.livery.sh/"` in `zensical.toml` and zero `lint.doclinks` warnings.
- `.venv/bin/fm check` exits 0.
- `curl -fsSI https://docs.livery.sh/` and `curl -fsSI https://docs.livery.sh/packages/footman/shots/hero-fish-cast.svg` return HTTP 200 with valid TLS.

### Phase 5: Cloudflare Free deployment for `livery.sh`

**Deliverables:**
- Add `packages/website/wrangler.jsonc` configured for Cloudflare Workers Static Assets (`"assets": { "directory": "./dist" }`, `"name": "livery-sh"`, no Worker runtime script required) with security/caching headers (`packages/website/public/_headers`).
- Connect Cloudflare Workers Builds (Free tier) to `liveryhq/livery` (`main` branch, root directory `packages/website`, build command `npm ci && npm run build`) and bind `livery.sh` as Custom Domain, plus a Cloudflare `301` Redirect Rule from `www.livery.sh/*` to `https://livery.sh/${1}`.
  - This puts zero Cloudflare credentials and zero temporary deploy jobs into GitHub Actions or `livery-workshop` core, keeping core CI untouched until core vocabulary's Destinations plan lands.
- Verify `livery.sh` end to end: HTTPS, canonical URL, OG card, `www.livery.sh` redirect, all outbound links to `docs.livery.sh` and `github.com/liveryhq/livery` return HTTP 200, and light/dark rendering on desktop and mobile viewports.

**Acceptance:**
- `curl -fsSI https://livery.sh/` returns HTTP 200 with valid TLS and `content-type: text/html`.
- `curl -sI https://www.livery.sh/` returns HTTP 301 redirecting to `https://livery.sh/`.
- `.venv/bin/fm check` exits 0.

## Temporary, replaced by

| Scaffold | Replaced by | Trigger |
| --- | --- | --- |
| Cloudflare Workers Builds Git-connected deploy for `packages/website` | `livery-extensions-cloudflare` destination extension (`access = "write"`, declared `[credentials.cloudflare]`, consuming `astro-site`) | Plan 4 (Destinations) of `notes/20261023-core-vocabulary.md` lands |
| `PUBLISHED_INDEX = "https://docs.livery.sh/tools/"` in `packages/workshop/src/livery/workshop/_new_project.py` (and `DEFAULT_INDEX` in `packages/toolroom-store/src/livery/toolroom/store/_catalogue.py`) | `https://tools.livery.sh/` | `tools.livery.sh` hosting goes live |

## Decision record

- **2026-12-05 (Willem):** Position `livery.sh` as a bespoke landing page separate from the generated docs site, leading with the widest-appeal adoption order: `footman`, then `toolroom`, then `workshop`.
- **2026-12-05 (Willem):** Scope the "every verb is safe to run twice" claim to built-in workflow verbs; strongly recommend idempotency for user-defined `footman` tasks and explain why.
- **2026-12-05 (Willem):** Domain layout is `livery.sh` (landing page, Cloudflare Free) + `docs.livery.sh` (generated Zensical docs), with `tools.livery.sh` reserved for the toolroom index.
- **2026-12-05 (Willem):** Keep the landing site inside this monorepo as a workspace package (`packages/website`) built through a specialised workshop extension (`livery-extensions-astro`).
- **2026-12-05 (Willem):** Reuse the pinned `node` already locked in `toolroom.lock` (used by `basedpyright`) rather than adding `bun` to the lock.
- **2026-12-05 (Willem):** Start with Phase 1 (first-two-clicks docs fixes) first; keep the future extension strictly compatible with implementing the remainder of `notes/20261023-core-vocabulary.md`.
- **2026-12-06 (Willem):** Approved the visual prototype (`livery-sh-prototype.html`) as the visual and content direction for `packages/website`; proceed to write this plan while DNS nameservers propagate.
- **2026-12-06 (Willem):** Name the package `packages/website` (`livery-website`) and include it in `docs.livery.sh`'s Packages tree; reuse the existing footman shell-cast generation infrastructure so CI pays zero duplicate cast-recording time.

## Open

None.
