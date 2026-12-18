import type { ExtensionRecord } from "./catalog";

interface CatalogPayload {
  core_tags: string[];
  extensions: ExtensionRecord[];
}

interface TagAnalysis {
  raw: string;
  kind: "ok" | "warn" | "err" | "new";
  message: string;
  suggestion: string | null;
}

const TAG_SYNONYMS: Record<string, string> = {
  py: "python",
  py3: "python",
  "c++": "cpp",
  cxx: "cpp",
  "c-cpp": "cpp",
  md: "markdown",
  lint: "linter",
  linting: "linter",
  format: "formatter",
  formatting: "formatter",
  fmt: "formatter",
  typecheck: "typechecker",
  "type-check": "typechecker",
  "type-checker": "typechecker",
  typing: "typechecker",
  types: "typechecker",
  test: "testing",
  tests: "testing",
  cov: "coverage",
  doc: "docs",
  documentation: "docs",
  deployment: "deploy",
  publish: "deploy",
  publishing: "deploy",
  hosting: "deploy",
  package: "packaging",
  wheel: "packaging",
  wheels: "packaging",
  binding: "bindings",
  ffi: "bindings",
  agent: "ai",
  agents: "ai",
  llm: "ai",
  ci: "workflow",
  release: "workflow",
  queue: "workflow",
  devex: "dx",
};

const PHASE_LABELS: Record<string, string> = {
  format: "Formatting",
  lint: "Linting",
  typecheck: "Type checking",
  typecomplete: "API type completeness",
  test: "Tests",
  examples: "Doc examples",
  build: "Build",
  sync: "Setup & sync",
  stamp: "Version stamping",
  publish: "Publishing",
  verify: "Release verification",
  run: "Local dev / run",
  clean: "Cleanup",
  layering: "Import boundaries",
  docs: "Docs generation",
  deploy: "Site deploy",
};

function esc(value: unknown): string {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function copyText(text: string, btn: HTMLElement): void {
  navigator.clipboard
    ?.writeText(text)
    .then(() => {
      const orig = btn.textContent;
      btn.textContent = "Copied";
      window.setTimeout(() => {
        btn.textContent = orig;
      }, 1200);
    })
    .catch(() => {});
}

function levenshtein(a: string, b: string): number {
  const m = a.length;
  const n = b.length;
  const dp: number[][] = Array.from({ length: m + 1 }, (_, i) => [i]);
  for (let j = 1; j <= n; j++) dp[0][j] = j;
  for (let i = 1; i <= m; i++) {
    for (let j = 1; j <= n; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      dp[i][j] = Math.min(dp[i - 1][j] + 1, dp[i][j - 1] + 1, dp[i - 1][j - 1] + cost);
    }
  }
  return dp[m][n];
}

export function mountExtensionsApp(): void {
  const dataEl = document.getElementById("extensions-catalog-data");
  if (!dataEl?.textContent) return;
  const payload = JSON.parse(dataEl.textContent) as CatalogPayload;
  const CORE_TAGS = payload.core_tags;
  const EXTENSIONS = payload.extensions;

  const initialHash = decodeURIComponent(window.location.hash.replace(/^#/, ""));
  const hasHashMatch = EXTENSIONS.some((e) => e.name === initialHash);

  const state: {
    query: string;
    origin: "all" | "official" | "third-party";
    selectedTags: Set<string>;
    onlyPackageTypes: boolean;
    sort: "official" | "name" | "package-types";
    selectedName: string;
    snippetTab: "toml" | "uv" | "cli";
    detailTab: "overview" | "toml" | "trust";
  } = {
    query: "",
    origin: "all",
    selectedTags: new Set(),
    onlyPackageTypes: false,
    sort: "official",
    selectedName: hasHashMatch
      ? initialHash
      : EXTENSIONS.some((e) => e.name === "ruff")
        ? "ruff"
        : (EXTENSIONS[0]?.name ?? ""),
    snippetTab: "toml",
    detailTab: "overview",
  };

  function filteredExtensions(): ExtensionRecord[] {
    const q = state.query.trim().toLowerCase();
    let list = EXTENSIONS.filter((ext) => {
      if (state.origin !== "all" && ext.origin !== state.origin) return false;
      if (state.onlyPackageTypes && ext.package_types.length === 0) return false;
      for (const t of state.selectedTags) {
        if (!ext.tags.includes(t)) return false;
      }
      if (!q) return true;
      const hay = [
        ext.name,
        ext.dist,
        ext.author,
        ext.description,
        ...ext.tags,
        ...ext.package_types.flatMap((s) => [s.id, s.desc]),
        ...ext.requires,
        ...ext.tools,
        ...Object.keys(ext.phases).map((p) => PHASE_LABELS[p] ?? p),
        ...Object.values(ext.phases).flat(),
      ]
        .join(" ")
        .toLowerCase();
      return q.split(/\s+/).every((part) => hay.includes(part));
    });

    if (state.sort === "name") {
      list = [...list].sort((a, b) => a.name.localeCompare(b.name));
    } else if (state.sort === "package-types") {
      list = [...list].sort(
        (a, b) => b.package_types.length - a.package_types.length || a.name.localeCompare(b.name),
      );
    } else {
      list = [...list].sort((a, b) => {
        const ao = a.origin === "official" ? 0 : 1;
        const bo = b.origin === "official" ? 0 : 1;
        return ao - bo || a.name.localeCompare(b.name);
      });
    }
    return list;
  }

  function toggleTag(tag: string, multi: boolean): void {
    if (multi) {
      if (state.selectedTags.has(tag)) state.selectedTags.delete(tag);
      else state.selectedTags.add(tag);
    } else if (state.selectedTags.size === 1 && state.selectedTags.has(tag)) {
      state.selectedTags.clear();
    } else {
      state.selectedTags.clear();
      state.selectedTags.add(tag);
    }
    renderAll();
  }

  function selectExtension(name: string, scrollRow = false): void {
    state.selectedName = name;
    try {
      window.history.replaceState(null, "", `#${encodeURIComponent(name)}`);
    } catch {
      // Ignore history errors in restricted contexts.
    }
    renderList();
    renderInspector();
    if (scrollRow) {
      const active = document.querySelector(`.ext-row[data-ext="${CSS.escape(name)}"]`);
      active?.scrollIntoView({ block: "nearest" });
    }
  }

  function renderTagBar(): void {
    const counts = new Map<string, number>();
    for (const ext of EXTENSIONS) {
      if (state.origin !== "all" && ext.origin !== state.origin) continue;
      for (const t of ext.tags) counts.set(t, (counts.get(t) ?? 0) + 1);
    }
    const coreEntries = CORE_TAGS.filter((t) => counts.has(t)).map(
      (t) => [t, counts.get(t) ?? 0] as const,
    );
    const customEntries = [...counts.entries()]
      .filter(([t]) => !CORE_TAGS.includes(t))
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));

    const bar = document.getElementById("tag-bar");
    if (!bar) return;
    bar.innerHTML = `<span class="tag-bar-label mono" title="Click a tag to filter; Shift+click to combine multiple tags">Tags</span>`;

    const addChip = (tag: string, count: number, isCustom: boolean): void => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "chip mono" + (isCustom ? " community-tag" : "");
      b.setAttribute("aria-pressed", String(state.selectedTags.has(tag)));
      b.title = (isCustom ? "Community tag" : "Core tag") + " · Shift+click to combine";
      b.textContent = `${tag} (${count})`;
      b.addEventListener("click", (e) => {
        toggleTag(tag, e.shiftKey);
      });
      bar.appendChild(b);
    };

    for (const [t, c] of coreEntries) addChip(t, c, false);
    if (customEntries.length > 0) {
      const sep = document.createElement("span");
      sep.className = "chip-sep";
      bar.appendChild(sep);
      for (const [t, c] of customEntries) addChip(t, c, true);
    }
  }

  function renderList(): void {
    const list = filteredExtensions();
    const countEl = document.getElementById("results-count");
    if (countEl) countEl.textContent = `${list.length} of ${EXTENSIONS.length} extensions`;

    const clearBtn = document.getElementById("clear-filters");
    const hasFilter = Boolean(
      state.query || state.origin !== "all" || state.selectedTags.size > 0 || state.onlyPackageTypes,
    );
    if (clearBtn) clearBtn.style.display = hasFilter ? "inline-flex" : "none";

    const el = document.getElementById("ext-list");
    if (!el) return;
    if (list.length === 0) {
      if (state.origin === "third-party" && !EXTENSIONS.some((e) => e.origin === "third-party")) {
        el.innerHTML = `<div class="empty-state">No third-party extensions listed yet.<br /><span style="font-size:0.78rem;">Use <strong>+ Submit extension</strong> above to propose a public repository for review.</span></div>`;
      } else {
        el.innerHTML = `<div class="empty-state">No extensions match those filters.<br /><span style="font-size:0.78rem;">Try removing a tag or clearing your search.</span></div>`;
      }
      return;
    }

    el.innerHTML = list
      .map((ext) => {
        const active = ext.name === state.selectedName ? " active" : "";
        const originBadge =
          ext.origin === "official"
            ? `<span class="badge official">official</span>`
            : `<span class="badge third-party">third-party</span>`;
        const pkgTypeBadge = ext.package_types.length
          ? `<span class="badge pkg-type" title="Defines a package type for fm new.package">package type</span>`
          : "";
        const tagHtml = ext.tags
          .map(
            (t) =>
              `<span class="tag-pill-sm${state.selectedTags.has(t) ? " matched" : ""}">${esc(t)}</span>`,
          )
          .join("");
        return `
          <button type="button" class="ext-row${active}" data-ext="${esc(ext.name)}">
            <div class="ext-row-top">
              <span class="ext-name-wrap">
                <span class="ext-name">${esc(ext.name)}</span>
                ${originBadge}
                ${pkgTypeBadge}
              </span>
              <span class="mono tabular muted" style="font-size:0.71rem;">v${esc(ext.version)}</span>
            </div>
            <div class="ext-row-desc">${esc(ext.description)}</div>
            <div class="ext-row-foot">
              <span class="tag-row-sm">${tagHtml}</span>
              <span class="mono">${esc(ext.origin === "official" ? "" : ext.author)}</span>
            </div>
          </button>
        `;
      })
      .join("");

    el.querySelectorAll<HTMLButtonElement>(".ext-row").forEach((row) => {
      row.addEventListener("click", () => {
        if (row.dataset.ext) selectExtension(row.dataset.ext, false);
      });
    });
  }

  function snippetFor(ext: ExtensionRecord): string {
    if (state.snippetTab === "uv") {
      return `uv add --dev ${ext.dist}\nfm sync`;
    }
    if (state.snippetTab === "cli") {
      const primaryTag = ext.tags[0] ?? "python";
      return `fm extensions --all --tag=${primaryTag}\nfm extensions --search=${ext.name}`;
    }
    const list = [...ext.requires, ext.name].map((n) => `"${n}"`).join(", ");
    return `[workspace]\nextensions = [${list}]`;
  }

  function tomlPreviewFor(ext: ExtensionRecord): string {
    const lines = [
      `[extension]`,
      `description = ${JSON.stringify(ext.description)}`,
      `tags = [${ext.tags.map((t) => `"${t}"`).join(", ")}]`,
      `api-version = ${ext.api_version}`,
    ];
    if (ext.requires.length) {
      lines.push(`requires = [${ext.requires.map((r) => `"${r}"`).join(", ")}]`);
    }
    if (ext.dormant_until) {
      lines.push(`dormant-until = ${JSON.stringify(ext.dormant_until)}`);
    }
    if (ext.tools.length) {
      lines.push("", "[toolroom]", `requires = [${ext.tools.map((t) => `"${t}"`).join(", ")}]`);
    }
    if (ext.package_types.length) {
      for (const s of ext.package_types) {
        lines.push("", `[presets.${s.id}]`, `doc = ${JSON.stringify(s.desc)}`, `extensions = ["${ext.name}"]`);
      }
    }
    return lines.join("\n");
  }

  function renderInspector(): void {
    const ext = EXTENSIONS.find((e) => e.name === state.selectedName) ?? EXTENSIONS[0];
    const box = document.getElementById("inspector");
    if (!ext || !box) return;
    const snippet = snippetFor(ext);

    const originBadge =
      ext.origin === "official"
        ? `<span class="badge official">official &middot; livery</span>`
        : `<span class="badge third-party">third-party &middot; ${esc(ext.author)}</span>`;

    let bodyHtml = "";
    if (state.detailTab === "overview") {
      const runItems = Object.entries(ext.phases).map(([ph, steps]) => ({
        label: PHASE_LABELS[ph] ?? ph,
        detail: steps.join(", "),
      }));

      const cards: string[] = [];

      cards.push(`
        <div class="cap-card${runItems.length > 3 ? " full" : ""}">
          <div class="cap-head">
            <span class="cap-lbl">Extension points</span>
            <span class="mono muted" style="font-size:0.68rem;">${runItems.length ? "fm check / lifecycle" : "commands &amp; config"}</span>
          </div>
          <div class="cap-hint">${
            runItems.length
              ? "Integrates into your workspace checks and lifecycle."
              : "Adds fm commands, configuration, or deployment targets rather than check steps."
          }</div>
          <div class="pill-wrap">
            ${
              runItems.length
                ? runItems
                    .map(
                      (r) =>
                        `<span class="action-item"><strong>${esc(r.label)}</strong> <span class="mono">(${esc(r.detail)})</span></span>`,
                    )
                    .join("")
                : `<span class="badge">${ext.plugin ? "Provides fm CLI commands" : "Workspace configuration"}</span>`
            }
          </div>
        </div>
      `);

      if (ext.package_types.length > 0) {
        cards.push(`
          <div class="cap-card full">
            <div class="cap-head">
              <span class="cap-lbl">Package types</span>
              <span class="mono muted" style="font-size:0.68rem;">fm new.package</span>
            </div>
            <div class="cap-hint">Create a ready-to-build package of this type inside your repository.</div>
            <div class="pkg-type-list">
              ${ext.package_types
                .map(
                  (s) => `
                <div class="pkg-type-item">
                  <div>
                    <div class="mono" style="font-size:0.75rem; font-weight:600;">fm new.package.${esc(s.id)} &lt;name&gt;</div>
                    <div class="muted" style="font-size:0.73rem;">${esc(s.desc)}</div>
                  </div>
                  <button type="button" class="btn-ghost mono" style="padding:0.16rem 0.48rem; font-size:0.68rem;" data-copy-cmd="fm new.package.${esc(s.id)} my-pkg">Copy</button>
                </div>
              `,
                )
                .join("")}
            </div>
          </div>
        `);
      }

      if (ext.requires.length > 0) {
        cards.push(`
          <div class="cap-card">
            <div class="cap-head"><span class="cap-lbl">Requires</span></div>
            <div class="cap-hint">Enabled automatically alongside this extension.</div>
            <div class="pill-wrap">
              ${ext.requires
                .map((r) => `<button type="button" class="link-pill" data-jump-ext="${esc(r)}">${esc(r)}</button>`)
                .join("")}
            </div>
          </div>
        `);
      }

      if (ext.combines_with.length > 0) {
        cards.push(`
          <div class="cap-card">
            <div class="cap-head"><span class="cap-lbl">Combines with</span></div>
            <div class="cap-hint">Automatically adds extra integration when paired with these extensions.</div>
            <div class="pill-wrap">
              ${ext.combines_with
                .map((f) => `<button type="button" class="link-pill" data-jump-ext="${esc(f)}">${esc(f)}</button>`)
                .join("")}
            </div>
          </div>
        `);
      }

      if (ext.tools.length > 0) {
        cards.push(`
          <div class="cap-card">
            <div class="cap-head"><span class="cap-lbl">Tools managed</span></div>
            <div class="cap-hint">Downloaded and verified automatically via toolroom.</div>
            <div class="pill-wrap">
              ${ext.tools
                .map(
                  (t) =>
                    `<a class="link-pill" href="https://tools.livery.sh/#${esc(t)}" target="_blank" rel="noopener">${esc(t)} &#8599;</a>`,
                )
                .join("")}
            </div>
          </div>
        `);
      }

      if (ext.example || ext.config_tables.length > 0) {
        cards.push(`
          <div class="cap-card">
            <div class="cap-head"><span class="cap-lbl">Config &amp; live example</span></div>
            <div class="cap-hint">Settings in <span class="mono">workshop.toml</span> and where to see it running live.</div>
            <div class="pill-wrap">
              ${
                ext.example
                  ? `<a class="link-pill" href="https://examples.livery.sh/" target="_blank" rel="noopener">${esc(ext.example)} &#8599;</a>`
                  : ""
              }
              ${ext.config_tables.map((k) => `<span class="badge">${esc(k)}</span>`).join("")}
            </div>
          </div>
        `);
      }

      bodyHtml = `<div class="cap-grid">${cards.join("")}</div>`;
    } else if (state.detailTab === "toml") {
      bodyHtml = `<pre class="raw-pre">${esc(tomlPreviewFor(ext))}</pre>`;
    } else {
      const isOff = ext.origin === "official";
      bodyHtml = `
        <div class="trust-box">
          <div class="trust-row">
            <span class="muted">Origin</span>
            <span class="mono"><strong>${isOff ? "Official (liveryhq/livery)" : "Third-party (community)"}</strong></span>
          </div>
          <div class="trust-row">
            <span class="muted">PyPI distribution</span>
            <span class="mono">${esc(ext.dist)} (v${esc(ext.version)})</span>
          </div>
          <div class="trust-row">
            <span class="muted">Source repository</span>
            <a class="accent mono" href="${esc(ext.repo)}" target="_blank" rel="noopener">${esc(ext.repo.replace(/^https?:\/\//, ""))} &#8599;</a>
          </div>
          <div class="trust-row">
            <span class="muted">Maintenance</span>
            <span style="text-align:right; max-width:24rem;">
              ${
                isOff
                  ? "Maintained by the livery team in liveryhq/livery and tested together on every release."
                  : "Maintained independently by its author and reviewed before listing in this directory."
              }
            </span>
          </div>
        </div>
      `;
    }

    box.innerHTML = `
      <div class="inspector-head">
        <div class="inspector-title-row">
          <div class="inspector-title">
            <h2>${esc(ext.name)}</h2>
            ${originBadge}
            ${ext.api_version !== 1 ? `<span class="badge">api v${ext.api_version}</span>` : ""}
            ${ext.plugin ? `<span class="badge">fm commands</span>` : ""}
            ${ext.dormant_until ? `<span class="badge warn-b">waits for: ${esc(ext.dormant_until)}</span>` : ""}
          </div>
          <div class="inspector-links">
            ${ext.docs ? `<a class="btn-ghost mono" href="${esc(ext.docs)}" target="_blank" rel="noopener">Docs &#8599;</a>` : ""}
            <a class="btn-ghost mono" href="${esc(ext.repo)}" target="_blank" rel="noopener">Source &#8599;</a>
          </div>
        </div>
        <div class="inspector-meta mono">
          <span>${esc(ext.dist)}</span>
          <span>&middot;</span>
          <span>v${esc(ext.version)}</span>
        </div>
        <p class="inspector-desc">${esc(ext.description)}</p>
        <div class="inspector-tags">
          ${ext.tags
            .map((t) => {
              const isCustom = !CORE_TAGS.includes(t);
              return `<button type="button" class="tag-btn${isCustom ? " custom" : ""}" data-filter-tag="${esc(t)}" title="Filter by ${esc(t)} (Shift+click to combine)">#${esc(t)}</button>`;
            })
            .join("")}
        </div>
      </div>

      <div class="snippet-box">
        <div class="snippet-bar">
          <div class="snippet-tabs">
            <button type="button" class="snippet-tab" data-stab="toml" aria-selected="${state.snippetTab === "toml"}">workshop.toml</button>
            <button type="button" class="snippet-tab" data-stab="uv" aria-selected="${state.snippetTab === "uv"}">Install</button>
            <button type="button" class="snippet-tab" data-stab="cli" aria-selected="${state.snippetTab === "cli"}">CLI query</button>
          </div>
          <button type="button" class="btn-copy-dark" id="copy-snippet">Copy</button>
        </div>
        <pre class="snippet-pre">${esc(snippet)}</pre>
      </div>

      <div class="detail-tabs">
        <button type="button" class="detail-tab" data-dtab="overview" aria-selected="${state.detailTab === "overview"}">Overview</button>
        <button type="button" class="detail-tab" data-dtab="toml" aria-selected="${state.detailTab === "toml"}">extension.toml</button>
        <button type="button" class="detail-tab" data-dtab="trust" aria-selected="${state.detailTab === "trust"}">Source &amp; trust</button>
      </div>

      <div class="inspector-body">${bodyHtml}</div>
    `;

    const copyBtn = box.querySelector<HTMLButtonElement>("#copy-snippet");
    copyBtn?.addEventListener("click", () => copyText(snippet, copyBtn));

    box.querySelectorAll<HTMLButtonElement>("[data-copy-cmd]").forEach((b) => {
      b.addEventListener("click", () => {
        if (b.dataset.copyCmd) copyText(b.dataset.copyCmd, b);
      });
    });

    box.querySelectorAll<HTMLButtonElement>(".snippet-tab").forEach((b) => {
      b.addEventListener("click", () => {
        const tab = b.dataset.stab;
        if (tab === "toml" || tab === "uv" || tab === "cli") {
          state.snippetTab = tab;
          renderInspector();
        }
      });
    });

    box.querySelectorAll<HTMLButtonElement>(".detail-tab").forEach((b) => {
      b.addEventListener("click", () => {
        const tab = b.dataset.dtab;
        if (tab === "overview" || tab === "toml" || tab === "trust") {
          state.detailTab = tab;
          renderInspector();
        }
      });
    });

    box.querySelectorAll<HTMLButtonElement>("[data-filter-tag]").forEach((b) => {
      b.addEventListener("click", (e) => {
        if (b.dataset.filterTag) toggleTag(b.dataset.filterTag, e.shiftKey);
      });
    });

    box.querySelectorAll<HTMLButtonElement>("[data-jump-ext]").forEach((b) => {
      b.addEventListener("click", () => {
        if (b.dataset.jumpExt) selectExtension(b.dataset.jumpExt, true);
      });
    });
  }

  function renderAll(): void {
    renderTagBar();
    renderList();
    renderInspector();
  }

  function analyzeTag(raw: string): TagAnalysis | null {
    const trimmed = raw.trim();
    if (!trimmed) return null;
    const validRe = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
    const normalized = trimmed
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "");
    if (CORE_TAGS.includes(trimmed)) {
      return { raw: trimmed, kind: "ok", message: "Documented core tag", suggestion: null };
    }
    const lower = trimmed.toLowerCase();
    if (TAG_SYNONYMS[lower]) {
      const s = TAG_SYNONYMS[lower];
      return { raw: trimmed, kind: "warn", message: `Close match to core tag "${s}"`, suggestion: s };
    }
    if (!validRe.test(trimmed)) {
      const syn = TAG_SYNONYMS[normalized];
      const suggestion = syn ?? normalized;
      return {
        raw: trimmed,
        kind: "err",
        message: "Must be lowercase kebab-case",
        suggestion: suggestion || null,
      };
    }
    let best: string | null = null;
    let bestDist = 99;
    for (const ct of CORE_TAGS) {
      const d = levenshtein(trimmed, ct);
      const prefixMatch =
        (ct.startsWith(trimmed) && trimmed.length >= 3) ||
        (trimmed.startsWith(ct) && ct.length >= 3);
      if (prefixMatch && d <= 4 && d < bestDist) {
        best = ct;
        bestDist = d;
      } else if (d <= 2 && d < bestDist) {
        best = ct;
        bestDist = d;
      }
    }
    if (best) {
      return {
        raw: trimmed,
        kind: "warn",
        message: `Close match to core tag "${best}"`,
        suggestion: best,
      };
    }
    return {
      raw: trimmed,
      kind: "new",
      message: "Valid new community tag (reviewed on submission)",
      suggestion: null,
    };
  }

  function renderFuzzy(): void {
    const input = document.getElementById("sub-tags") as HTMLInputElement | null;
    const out = document.getElementById("fuzzy-results");
    if (!input || !out) return;
    const rawTags = input.value
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    if (!rawTags.length) {
      out.innerHTML = `<div class="muted" style="font-size:0.76rem;">Enter comma-separated tags from your extension.toml to check them against the core set.</div>`;
      return;
    }
    const analyzed = rawTags.map(analyzeTag).filter((x): x is TagAnalysis => x !== null);
    out.innerHTML = analyzed
      .map((item, idx) => {
        const cls =
          item.kind === "ok"
            ? "is-ok"
            : item.kind === "warn"
              ? "is-warn"
              : item.kind === "err"
                ? "is-err"
                : "is-new";
        const icon = item.kind === "ok" ? "✓" : item.kind === "warn" ? "≈" : item.kind === "err" ? "✕" : "+";
        const fixBtn = item.suggestion
          ? `<button type="button" class="btn-ghost mono" style="padding:0.15rem 0.5rem; font-size:0.7rem;" data-fix-idx="${idx}" data-fix-val="${esc(item.suggestion)}">Use ${esc(item.suggestion)}</button>`
          : "";
        return `
          <div class="fuzzy-item ${cls}">
            <span><strong class="mono">${icon} ${esc(item.raw)}</strong> <span class="muted">&middot; ${esc(item.message)}</span></span>
            ${fixBtn}
          </div>
        `;
      })
      .join("");

    out.querySelectorAll<HTMLButtonElement>("[data-fix-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const parts = input.value
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        const idx = Number(btn.dataset.fixIdx);
        if (btn.dataset.fixVal) {
          parts[idx] = btn.dataset.fixVal;
          input.value = [...new Set(parts)].join(", ");
          renderFuzzy();
        }
      });
    });
  }

  function buildSubmissionSummary(): { title: string; body: string } {
    const repoInput = document.getElementById("sub-repo") as HTMLInputElement | null;
    const tagsInput = document.getElementById("sub-tags") as HTMLInputElement | null;
    const repoUrl = repoInput?.value.trim() || "https://github.com/<owner>/<repo>";
    const tags = (tagsInput?.value ?? "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const analyzed = tags.map(analyzeTag).filter((x): x is TagAnalysis => x !== null);
    const suggestions = analyzed.filter((a) => a.suggestion);
    const customTags = analyzed.filter((a) => a.kind === "new").map((a) => a.raw);

    const repoSlug = repoUrl.replace(/^https?:\/\/[^/]+\//, "").replace(/\/+$/, "");
    const title = `extension submission: ${repoSlug || "third-party extension"}`;
    const lines = [
      "## Third-party extension submission",
      "",
      `- **Repository:** ${repoUrl}`,
      `- **Tags:** ${tags.length ? tags.map((t) => `\`${t}\``).join(", ") : "(none entered)"}`,
    ];
    if (suggestions.length) {
      lines.push(
        `- **Core tag suggestions noted:** ${suggestions.map((s) => `\`${s.raw}\` -> \`${s.suggestion}\``).join(", ")}`,
      );
    }
    if (customTags.length) {
      lines.push(`- **New community tags:** ${customTags.map((t) => `\`${t}\``).join(", ")}`);
    }
    lines.push(
      "",
      "### Checklist",
      "- [ ] Public repository with `extension.toml` and `pyproject.toml`",
      "- [ ] Declares a `workshop.extensions` entry point and license",
      "- [ ] Tested with `fm check`",
    );
    return { title, body: lines.join("\n") };
  }

  const searchEl = document.getElementById("search-input") as HTMLInputElement | null;
  searchEl?.addEventListener("input", () => {
    state.query = searchEl.value;
    renderList();
  });

  const sortEl = document.getElementById("sort-select") as HTMLSelectElement | null;
  sortEl?.addEventListener("change", () => {
    const val = sortEl.value;
    if (val === "official" || val === "name" || val === "package-types") {
      state.sort = val;
      renderList();
    }
  });

  document.querySelectorAll<HTMLButtonElement>("[data-origin]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const val = btn.dataset.origin;
      if (val === "all" || val === "official" || val === "third-party") {
        state.origin = val;
        document
          .querySelectorAll<HTMLButtonElement>("[data-origin]")
          .forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
        renderAll();
      }
    });
  });

  const pkgTypesBtn = document.getElementById("toggle-pkg-types");
  pkgTypesBtn?.addEventListener("click", () => {
    state.onlyPackageTypes = !state.onlyPackageTypes;
    pkgTypesBtn.setAttribute("aria-pressed", String(state.onlyPackageTypes));
    renderList();
  });

  document.getElementById("clear-filters")?.addEventListener("click", () => {
    state.query = "";
    state.origin = "all";
    state.selectedTags.clear();
    state.onlyPackageTypes = false;
    if (searchEl) searchEl.value = "";
    pkgTypesBtn?.setAttribute("aria-pressed", "false");
    document
      .querySelectorAll<HTMLButtonElement>("[data-origin]")
      .forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.origin === "all")));
    renderAll();
  });

  const modal = document.getElementById("submit-modal") as HTMLDialogElement | null;
  document.getElementById("open-submit")?.addEventListener("click", () => {
    renderFuzzy();
    modal?.showModal();
  });
  document.getElementById("close-submit")?.addEventListener("click", () => modal?.close());
  modal?.addEventListener("click", (e) => {
    if (e.target === modal) modal.close();
  });
  document.getElementById("sub-tags")?.addEventListener("input", renderFuzzy);

  document.getElementById("btn-apply-suggestions")?.addEventListener("click", () => {
    const input = document.getElementById("sub-tags") as HTMLInputElement | null;
    if (!input) return;
    const parts = input.value
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const next = [
      ...new Set(
        parts.map((p) => {
          const r = analyzeTag(p);
          return r?.suggestion ? r.suggestion : p;
        }),
      ),
    ];
    input.value = next.join(", ");
    renderFuzzy();
  });

  document.getElementById("btn-copy-submission")?.addEventListener("click", (e) => {
    const { body } = buildSubmissionSummary();
    copyText(body, e.currentTarget as HTMLElement);
  });

  document.getElementById("btn-open-issue")?.addEventListener("click", () => {
    const { title, body } = buildSubmissionSummary();
    const url =
      "https://github.com/liveryhq/livery/issues/new?" +
      new URLSearchParams({ title, body }).toString();
    window.open(url, "_blank", "noopener");
  });

  window.addEventListener("keydown", (e) => {
    const activeTag = document.activeElement?.tagName;
    if (modal?.open) return;
    if (e.key === "/" && document.activeElement !== searchEl && activeTag !== "INPUT" && activeTag !== "TEXTAREA") {
      e.preventDefault();
      searchEl?.focus();
    } else if (e.key === "Escape" && document.activeElement === searchEl && searchEl) {
      searchEl.value = "";
      state.query = "";
      renderList();
      searchEl.blur();
    } else if ((e.key === "ArrowDown" || e.key === "ArrowUp") && activeTag !== "SELECT" && activeTag !== "TEXTAREA") {
      const list = filteredExtensions();
      if (!list.length) return;
      e.preventDefault();
      const curIdx = list.findIndex((x) => x.name === state.selectedName);
      const delta = e.key === "ArrowDown" ? 1 : -1;
      const nextIdx = curIdx < 0 ? 0 : Math.max(0, Math.min(list.length - 1, curIdx + delta));
      selectExtension(list[nextIdx].name, true);
    }
  });

  renderAll();
}
