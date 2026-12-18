# Website and documentation roadmap

Status: active roadmap created 2026-12-18 against `main` (`78e17a017c`,
following PR #2305's launch of `extensions.livery.sh` and the split-pane
`tools.livery.sh` upgrade). Consolidates livery's public web presence,
product pages, interactive directories, onboarding, and documentation
direction across `livery.sh`, `livery.sh/start/`, `tools.livery.sh`,
`extensions.livery.sh`, `examples.livery.sh`, `docs.livery.sh`, and the
shared chrome layer. Detailed execution plans and companion roadmaps
live beside this roadmap:

- Live `https://tools.livery.sh` R2 deployment and Cloudflare setup
  (complete): `notes/20261207-cloudflare-and-tools-index-plan.md`
- Live example repositories and status feed (in progress; Track A
  Phases 1 to 4 complete, Phases 5 to 7 pending):
  `notes/20261214-example-repos-and-supply-chain-cooldown.md`
- Companion product roadmaps: `notes/20261217-toolroom-roadmap.md`,
  `notes/20261217-workshop-roadmap.md`

## Where the web estate stands (2026-12-18)

- **Six live public surfaces:**
  - `https://livery.sh/` (`packages/website`, Astro, deployed
    automatically on `main` to Cloudflare Workers Static Assets
    `livery-sh`): ecosystem landing page, three-product overview
    (`toolroom`, `footman`, `workshop`), and interactive onboarding
    wizard at `https://livery.sh/start/` (currently tagged `alpha`).
  - `https://tools.livery.sh/` (`packages/tools-site`, Astro, hosted on
    Cloudflare R2 bucket `tools-livery-sh`): verified tool index
    visualising 61 tools from signed `pointer.json` and
    content-addressed objects, with viewport-bound split-pane browsing,
    keyboard navigation (`/` and `ArrowUp`/`ArrowDown`), single-click
    and Shift+click multi-source filtering, typed CLI explorer,
    SHA-256 copy, and GitHub emoji shortcode rendering.
  - `https://extensions.livery.sh/` (`packages/extensions-site`, Astro,
    hosted on Cloudflare R2 bucket `extensions-livery-sh`): searchable
    extension directory built from
    `packages/extensions/*/src/**/extension.toml`, `pyproject.toml`,
    and `src/data/community.json` (`[]` at launch) plus static
    `/catalog.json`, listing 30 official extensions across 18 core
    tags, with viewport-bound split-pane browsing, single-click and
    Shift+click tag filtering, and a third-party submission modal with
    live fuzzy tag matching.
  - `https://examples.livery.sh/` (`livery-examples/example-web`, Astro,
    deployed automatically on `main` to Cloudflare R2 bucket
    `examples-livery-sh`, plus scheduled `/status/latest.json` and
    `/status/history.jsonl` collector): live example fleet proof
    dashboard across GitHub, work Gitea, and GitLab.com.
  - `https://docs.livery.sh/` (Zensical built from root `docs/`,
    `packages/*/docs/`, `overrides/partials/`, and
    `docs/assets/site.{css,js}`, deployed automatically on `main` to
    GitHub Pages): unified ecosystem docs, generated task reference,
    coverage reports, mkdocstrings API reference, and the interactive
    Footman Playground (`/packages/footman/playground/`).
  - **Brand assets:** `docs/assets/og-card.{svg,png}` and the monochrome
    mark shared across the `liveryhq` GitHub organisation, PyPI
    organisation, and OpenGraph cards across all sites.
- **What is working well:**
  - Consistent visual language (`#faf9f6` warm light and `#0e1014` dark
    surfaces, `76rem` container width, clean top-level nav without
    alpha/beta badges, shared tristate `system`/`light`/`dark` theme
    switcher synced across all `*.livery.sh` hosts via a `.livery.sh`
    cookie including `docs.livery.sh`).
  - Pure static hosting with zero origin servers, zero tracking scripts,
    strict Cloudflare security response headers (`X-Frame-Options:
    DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`), and
    Linux-narrowed Astro CI gates (`typecheck.astro`, `build.astro`,
    `lint.astro-links`).
- **Main gaps right now:**
  - **Manual R2 frontend deploys for `tools.livery.sh` and
    `extensions.livery.sh`:** `livery.sh`, `docs.livery.sh`, and
    `examples.livery.sh` deploy automatically on `main`, while
    `packages/tools-site/dist` and `packages/extensions-site/dist` are
    not yet declared as `[[destinations.bucket]]` entries in root
    `workshop.toml`.
  - **Duplicated chrome across repositories and doc engines:**
    `livery-examples/example-web` carries a copied `src/chrome/`
    directory (waiting on npm extraction and publishing), and
    `docs.livery.sh` (`overrides/partials/` and `docs/assets/site.css`)
    still maintains hand-synced header/footer markup and diverges from
    the Astro sites in layout polish.
  - **No dedicated product pages yet:** `livery.sh` tells the entire
    three-product story on a single landing page, leaving `footman`,
    `toolroom`, and `workshop` without focused product homes and
    leaving the Footman Playground linked from the global footer where
    it has no context for `workshop` users.
  - **Documentation narrative lags recent architecture:** several
    `docs.livery.sh` entry pages predate standalone `toolenv`/toolroom,
    await the Stage 2 `livery-tools` / `livery-toolroom` /
    `livery-toolroom-registry` split, and do not yet mirror the
    consumer onboarding flow on `livery.sh/start/`.
  - **Onboarding wizard (`/start/`) is still `alpha`:** covers Python,
    C++/CMake/Conan/nanobind/scikit-build-core, and Astro presets, but
    its emitted `workshop.toml` is not yet validated against workshop's
    live contract schema in CI, and upcoming presets (multi-resolve,
    containers, Rust, `fm adopt`) are not represented yet.
  - **Manual third-party extension onboarding and client-side tool
    hydration:** `extensions.livery.sh` relies on manual edits to
    `community.json` from review issues, and `tools.livery.sh` falls
    back to per-tool client fetches until `tools-publish.yml` emits a
    pre-built `catalog.json` (needed before the catalogue scales to
    ~900 tools).
  - **No cross-site search or automated visual/accessibility checks**
    across the five web properties.

## Ground-truth contracts (do not violate)

1. **Static by default, zero origin servers, zero trackers.** Every
   public `*.livery.sh` property serves static assets from Cloudflare
   Workers Static Assets, Cloudflare R2, or GitHub Pages. No analytics
   beacons, no third-party cookies, and no login walls.
2. **Consumer copy speaks to users, never internal plumbing.** Public
   pages use lowercase `livery` and accessible wording ("reproducible",
   "verified"; never "pinned"), and never expose storage or backend
   implementation details ("Cloudflare R2", "strongroom") to consumers.
   Architecture and internals live in `docs.livery.sh` and `notes/`.
3. **One shared chrome and theme contract across every `*.livery.sh`
   host.** All subdomains share the same top navigation order (`Home`,
   `Start`, `Tools`, `Extensions`, `Examples`, `Docs`), footer links,
   `76rem` content width, brand link back to `https://livery.sh/` with
   a section sub-link, and tristate (`system` / `light` / `dark`) theme
   switcher synced across `.livery.sh`. Top-level navigation stays free
   of alpha/beta badges.
4. **Directories generate from source truth, never hand-maintained
   lists.** `tools.livery.sh` reads signed `pointer.json` and published
   objects directly; `extensions.livery.sh` reads
   `packages/extensions/*/src/**/extension.toml` and `pyproject.toml`
   at build time alongside reviewed `community.json`;
   `examples.livery.sh` renders live collector receipts;
   `livery.sh/start/` validates emitted `workshop.toml` output against
   workshop's contract schema.
5. **Origin and trust metadata are registry-owned.** Extension `origin`
   (`official` vs `third-party`) and tool verification badges are
   assigned by the index or registry, never self-declared in authored
   `extension.toml` or tool files.
6. **Web packages stay Linux-only in CI and gate-checked by
   `fm check`.** Static site packages narrow CI to Linux and pass
   `typecheck.astro`, `build.astro`, and `lint.astro-links` on every
   pull request.
7. **Intentional non-goals:** hosted user accounts or SaaS dashboards,
   third-party hosted search clusters (Algolia or similar), comment
   systems, or marketing blogs detached from engineering truth.

## Stages

Each stage maps to one or more small, gate-green execution plans in
`notes/`.

### Stage 1: Automated R2 deploys and `docs.livery.sh` theme parity (next)

Removes manual upload steps for the new R2 sites and brings
`docs.livery.sh` visually into line with the Astro properties.

**Deliverables:**
- **Automated CI deploys for `tools.livery.sh` and
  `extensions.livery.sh`:** declare `[[destinations.bucket]]` entries
  in root `workshop.toml` for `packages/tools-site/dist` (bucket
  `tools-livery-sh`, `delete-stale = false` so signed `pointer.json`,
  `keys.json`, and `objects/sha256/*` remain untouched) and
  `packages/extensions-site/dist` (bucket `extensions-livery-sh`,
  uploading `index.html` and `catalog.json` last), so every merge to
  `main` deploys through Tier-1 `deploy-cloudflare-r2`.
- **Cloudflare host rule consistency:** document and verify the URL
  rewrite (`/ -> /index.html`) and security response header ruleset
  entries across `tools.livery.sh`, `extensions.livery.sh`, and
  `examples.livery.sh`.
- **`docs.livery.sh` Zensical visual polish:** refine
  `overrides/partials/` and `docs/assets/site.css` (scoped strictly to
  the `livery` repository, keeping `livery-extensions-docs` generic for
  other users) so typography, sidebar rhythm, code blocks, callouts,
  and header/footer alignment match `livery.sh` in light and dark
  modes, while keeping the Footman Playground and shared assets intact.
- **Example fleet completion on `examples.livery.sh`:** finish Phases 5
  to 7 of `notes/20261214-example-repos-and-supply-chain-cooldown.md`
  so all four `livery-examples` repositories report green across
  GitHub, work Gitea, and GitLab.com.

**Acceptance:**
- Merging a commit touching `packages/tools-site` or
  `packages/extensions-site` deploys live via `deploy-cloudflare-r2`
  with zero manual uploads and without disturbing `tools.livery.sh`
  index objects.
- `fm check` and `fm docs.build` exit 0.
- Visual verification confirms `docs.livery.sh` and the Footman
  Playground match `livery.sh` chrome across `system`, `light`, and
  `dark` themes.

### Stage 2: Dedicated product sites (`footman.livery.sh`, `toolroom.livery.sh`, `workshop.livery.sh`) and docs overhaul

Runs immediately after Toolroom Stage 2
(`notes/20261217-toolroom-roadmap.md`: `livery-tools`,
`livery-toolroom`, `livery-toolroom-registry`, `.toolroom/`), so
dedicated product sites, playgrounds, and rewritten docs land once on
the final product names and layout.

**Deliverables:**
- **Dedicated product subdomains beside the `livery.sh` overview:**
  keep `livery.sh` as a concise ecosystem overview and launch focused
  sites giving each product its own story, install path, and
  interactive surfaces (sharing chrome and `.livery.sh` theme state):
  - **`footman.livery.sh`:** standalone Python task runner and CLI
    framework, owning the **Footman Playground** as a first-class
    interactive demo and removing the contextless global `playground`
    link from unrelated sites.
  - **`toolroom.livery.sh`:** standalone verified developer-tool
    manager, linking directly into `tools.livery.sh` and introducing a
    **Toolroom Playground** (interactive `toolroom.toml`, lockfile,
    and CLI explorer tailored to toolroom).
  - **`workshop.livery.sh`:** workspace contract, cross-forge CI, merge
    queue, and extension ecosystem, linking directly into the
    onboarding wizard (`/start/`, keeping `livery.sh/start/`
    redirecting or bridged cleanly), `extensions.livery.sh`, and
    `examples.livery.sh`, without dragging along unrelated playgrounds.
- **Consumer-first `docs.livery.sh` restructure:** rewrite the docs
  landing page and top-level guides around the three-product entry
  story (`toolroom` as the standalone entry point for most developers,
  `footman` as the task runner, `workshop` as the workspace contract),
  separating consumer guides from contributor internals.
- **Post-split terminology and snippet sweep:** update `livery.sh`,
  `footman.livery.sh`, `toolroom.livery.sh`, `workshop.livery.sh`,
  `tools.livery.sh` (Python snippets to `from livery.tools import ...`,
  `toolroom.toml`, `.toolroom/`), `extensions.livery.sh`, and
  `docs.livery.sh` in the same wave, removing retired `toolroom-env`,
  `.toolenv/`, and `toolroom.store` references.
- **Extension authoring and submission guide:** publish a dedicated
  guide on `docs.livery.sh` covering `extension.toml`, `[extension]
  tags`, the core tag vocabulary, `fm extensions` querying, and how
  third-party extensions get reviewed and listed on
  `extensions.livery.sh`.

**Acceptance:**
- `footman.livery.sh`, `toolroom.livery.sh`, and `workshop.livery.sh`
  are live with shared chrome and `.livery.sh` theme sync, with the
  Footman Playground anchored to `footman.livery.sh`, the Toolroom
  Playground and `tools.livery.sh` anchored to `toolroom.livery.sh`,
  and the onboarding wizard, `extensions.livery.sh`, and
  `examples.livery.sh` anchored to `workshop.livery.sh`.
- `fm lint.doclinks`, `fm lint.astro-links`, `fm docs.build`, and
  `fm check` exit 0.
- Grep across `packages/website`, `packages/tools-site`,
  `packages/extensions-site`, and consumer `docs/` pages finds zero
  stale `toolroom-env` or `.toolenv/` references.

### Stage 3: Published shared chrome package (`@livery/chrome`)

Unblocked once `npm` support is extracted from
`livery-extensions-astro` and npm publishing is configured (paired with
Workshop Stage 4 TypeScript/JS extension support).

**Deliverables:**
- **Extract and publish chrome package:** move
  `packages/website/src/chrome/` (`Base.astro`, `Header.astro`,
  `Footer.astro`, `chrome.css`, `theme.ts`) into a dedicated
  publishable package (`packages/chrome`) released to npm, exporting
  Astro components, CSS tokens, and a generated HTML/CSS/JS partial
  bundle for Zensical (`docs.livery.sh`).
- **Consume across all repositories:** switch `packages/website`,
  `packages/tools-site`, `packages/extensions-site`, and
  `livery-examples/example-web` to depend on the published npm package,
  deleting the copied `src/chrome/` directory in `example-web` (and
  configuring an npm scope allowlist beside `exclude-newer` so
  `example-web` receives chrome updates without a 30-day wait).

**Acceptance:**
- Updating a top-level navigation item in `packages/chrome` propagates
  to `livery.sh`, `tools.livery.sh`, `extensions.livery.sh`,
  `examples.livery.sh`, and `docs.livery.sh` via dependency update and
  `fm sync`, with zero hand-copied chrome files in `example-web`.
- `fm check` exits 0 across `livery` and `livery-examples/example-web`.

### Stage 4: Onboarding wizard graduation (`/start/`) and schema validation

Graduates `https://livery.sh/start/` out of `alpha` and turns it into a
contract-checked front door for both greenfield and brownfield
repositories.

**Deliverables:**
- **Contract-checked wizard output:** add a build/test check that
  validates every preset combination emitted by `livery.sh/start/`
  against `.workshop/schema/workshop.json` and `livery-workshop`'s
  contract parser, so generated `workshop.toml` snippets can never
  drift from workshop.
- **Expanded tracks matching Workshop Stages 2 to 4 and 7:** add
  guided options for multi-resolve Python workspaces, OCI container
  and test service containers, Rust (`rust`, `maturin`), TypeScript/JS,
  and Go presets, plus a "migrate an existing repository (`fm adopt`)"
  path alongside greenfield setup.
- **Direct hand-off to directories and CLI:** deep-link selected
  extensions to `https://extensions.livery.sh/#<name>`, selected tools
  to `https://tools.livery.sh/#<name>`, emit copyable `toolroom` /
  `fm new` bootstrap commands, and remove the `alpha` badge once the
  flows settle.

**Acceptance:**
- Automated test matrix parses and validates every wizard preset
  combination against `livery-workshop` with zero schema errors.
- `alpha` pill removed from `livery.sh/start/`.
- `fm check` exits 0.

### Stage 5: Scaling `tools.livery.sh` and automating `extensions.livery.sh`

Prepares both live directories for broad ecosystem scale (paired with
Toolroom Stages 3 and 4 and external third-party extension authors).

**Deliverables:**
- **Pre-built `catalog.json` for `tools.livery.sh`:** emit a compact
  static `catalog.json` during `tools-publish.yml` so `tools.livery.sh`
  loads ~900+ converted `mise`/`aqua` tools in a single HTTP request
  rather than falling back to per-tool client hydration.
- **Supply-chain and runtime visibility on `tools.livery.sh`:** add
  verification-method filters (`attestation`, `cosign`, `minisign`,
  `checksum`, `pin-on-first-sight`), `musl` platform badges,
  multi-component runtime displays (Python, Go, Rust, Java, Deno, Zig),
  and clear `yanked` release notices.
- **Automated third-party extension review workflow:** add a GitHub
  Action triggered when Willem approves a submission issue from
  `extensions.livery.sh` that fetches the candidate repository's
  `extension.toml` and `pyproject.toml`, validates kebab-case tags,
  `api-version`, licence, and PyPI package existence, rejects any
  self-declared `origin`, surfaces fuzzy tag suggestions, and opens a
  PR updating `packages/extensions-site/src/data/community.json`.
- **Scheduled community extension health checks:** periodically check
  PyPI latest versions, compatible `api-version`, and repository
  reachability for listed third-party extensions and surface status
  cleanly without breaking builds.

**Acceptance:**
- `tools.livery.sh` renders a 1,000-tool `catalog.json` fixture in a
  single initial fetch with responsive filtering and keyboard
  navigation.
- End-to-end test exercises the third-party extension validator
  against valid and malformed fixture repositories and verifies
  `origin` is always assigned by the registry.
- `fm check` exits 0.

### Stage 6: Unified client-side search, UI verification, and 1.0 launch

Polishes navigation, regression coverage, and public 1.0 documentation
surfaces (paired with Toolroom Stage 6 and Workshop Stage 7).

**Deliverables:**
- **Cross-site static search (`Cmd+K`):** evaluate and ship a
  lightweight client-side static index (such as Pagefind for
  `docs.livery.sh` plus the static `catalog.json` feeds from
  `tools.livery.sh` and `extensions.livery.sh`) so users can jump
  between docs, tools, and extensions from one shortcut without hosted
  search servers.
- **Automated visual, keyboard, and accessibility checks:** add
  headless browser smoke tests in CI verifying light/dark/system theme
  persistence across pages, keyboard shortcuts (`/` search,
  `ArrowUp`/`ArrowDown` selection, `Escape` modal close), mobile
  responsive collapse, and colour contrast across all Astro sites and
  `docs.livery.sh`.
- **1.0 public launch surfaces:** publish the written stability
  guarantee page, publish reproducible polyglot monorepo and tool
  benchmarks (comparing against Pants v2 and `mise`), and remove
  Pre-Alpha disclaimers across `livery.sh` and `docs.livery.sh`.

**Acceptance:**
- Automated browser smoke suite passes in CI across all sites in light
  and dark themes.
- Stability and benchmark pages are published and link-checked.
- `fm check` exits 0.

## Temporary, replaced by

| Scaffold | Replaced by | Target |
| --- | --- | --- |
| Manual R2 uploads for `tools.livery.sh` and `extensions.livery.sh` | `[[destinations.bucket]]` entries in root `workshop.toml` deployed via `deploy-cloudflare-r2` | Stage 1 |
| Single `livery.sh` landing page plus generic global `playground` footer link | Ecosystem overview on `livery.sh` plus dedicated `footman.livery.sh`, `toolroom.livery.sh`, and `workshop.livery.sh` sites owning their own playgrounds and directories | Stage 2 |
| Pre-split docs references (`toolroom-env`, `.toolenv/`, `toolroom.store`) | Rewritten consumer docs aligned with `livery-tools`, `livery-toolroom`, and `.toolroom/` | Stage 2 |
| Workspace-local `packages/website/src/chrome`, copied `example-web` chrome, and hand-synced Zensical partials | Published `@livery/chrome` npm package and generated Zensical partial/CSS bundle | Stage 3 |
| `alpha` `/start/` wizard with hand-maintained config templates | Schema-validated `/start/` covering full polyglot presets and `fm adopt` | Stage 4 |
| Client-side per-tool hydration fallback in `tools.livery.sh` (capped at 120 tools) | Pre-built static `catalog.json` emitted by `tools-publish.yml` | Stage 5 |
| Manual `community.json` PRs from GitHub review issues | Automated third-party submission validator workflow and scheduled health check | Stage 5 |

## Decision record

- **2026-12-06, Willem:** build `livery.sh` as a static Astro site on
  Cloudflare Workers Static Assets; keep lowercase `livery` branding;
  commit OpenGraph and org brand assets under `docs/assets/`; avoid
  internal terms ("pinned", "Cloudflare R2", "strongroom") in
  consumer-facing copy in favour of "reproducible" and "verified".
- **2026-12-08, Willem:** build `tools.livery.sh` as a static Astro
  frontend hosted on Cloudflare R2 (`tools-livery-sh`) reading signed
  `pointer.json` and strongroom objects directly; disable Cloudflare
  preview deployments on Astro sites.
- **2026-12-14, Willem:** launch the interactive onboarding wizard at
  `livery.sh/start/` with an `alpha` badge; deploy `examples.livery.sh`
  from `livery-examples/example-web` to Cloudflare R2
  (`examples-livery-sh`) reporting release and `main` CI proofs rather
  than queue wake-up noise.
- **2026-12-15, Willem:** unify header, footer, `76rem` page width,
  clean top-level navigation (no alpha/beta badges), logo linking back
  to `livery.sh` with section sub-link, and tristate
  `system`/`light`/`dark` theme switcher synced across all
  `*.livery.sh` hosts via a `.livery.sh` cookie including
  `docs.livery.sh`.
- **2026-12-16, Willem:** customise the Zensical theme for
  `docs.livery.sh` in the `livery` repository only (`overrides/partials/`
  and `docs/assets/site.{css,js}`); defer the full docs rewrite until
  the `toolroom` package split settles.
- **2026-12-18, Willem:** launch `extensions.livery.sh` as a separate
  subdomain (`extensions-livery-sh` R2 bucket) for official and future
  third-party extensions; add lowercase kebab-case `[extension] tags`
  with a documented core set; adopt viewport-bound split-pane browsing
  with single-click / Shift+click multi-filtering on both
  `extensions.livery.sh` and `tools.livery.sh`; publish shared chrome
  to npm once `npm` is extracted from `astro` and publishing is wired
  up; give `footman.livery.sh`, `toolroom.livery.sh`, and
  `workshop.livery.sh` dedicated product subdomains beside the
  `livery.sh` overview so playgrounds belong to `footman` and
  `toolroom` rather than `workshop`; track web and documentation
  direction in this roadmap alongside the toolroom and workshop
  roadmaps.

## Open

1. **Top-level navigation layout across product and directory
   subdomains (Stage 2, Owner: Willem):** how the shared header groups
   or orders the three product subdomains (`footman.livery.sh`,
   `toolroom.livery.sh`, `workshop.livery.sh`) alongside the directory
   subdomains (`tools.livery.sh`, `extensions.livery.sh`,
   `examples.livery.sh`) and `docs.livery.sh` without overcrowding the
   top bar.
2. **npm scope and Zensical export shape for shared chrome (Stage 3,
   Owner: Willem):** whether to publish under `@livery/chrome` or
   `@liveryhq/chrome` (depending on npm org availability) and whether
   the Zensical header/footer partials generate from the same package
   at sync time.
3. **Third-party extension listing criteria (Stage 5, Owner: Willem):**
   minimum bar for approving a community extension into
   `src/data/community.json` (OSI licence, published PyPI release,
   passing `api-version = 1` conformance, and maintainer contact).
