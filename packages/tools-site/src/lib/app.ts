import {
  StrongroomClient,
  objectPath,
  stubFromPointer,
  summaryFromCore,
  type CatalogDocument,
  type CatalogTool,
  type CoreBlob,
  type ObservationBlob,
  type PointerDocument,
  type StrongroomTree,
  type VerbSpec,
  type VersionEntry,
} from "./strongroom";

interface SurfaceView {
  empty?: boolean;
  version?: string;
  observation?: ObservationBlob | null;
  verbs: Record<string, VerbSpec>;
}

const ALL_HOSTS = [
  "macos-arm",
  "macos-x64",
  "linux-x64",
  "linux-arm",
  "windows-x64",
  "windows-arm",
] as const;

function esc(value: unknown): string {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function hostShort(host: string): string {
  return host
    .replace("macos-", "mac/")
    .replace("linux-", "lin/")
    .replace("windows-", "win/");
}

function originHost(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return "";
  }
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

function byId<T extends HTMLElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) throw new Error(`Missing element #${id}`);
  return el as T;
}

export function mountToolsApp(): void {
  // Theme toggle (shares preference with livery.sh)
  const root = document.documentElement;
  byId<HTMLButtonElement>("theme-toggle").addEventListener("click", () => {
    const cur =
      root.getAttribute("data-theme") ||
      (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    const next = cur === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    try {
      localStorage.setItem("livery-theme", next);
    } catch {
      // ignore storage refusal
    }
  });

  const client = new StrongroomClient();
  const fetchCounter = byId<HTMLSpanElement>("fetch-counter");
  client.onLog = () => {
    const n = client.fetchLog.length;
    fetchCounter.textContent = `${n} fetch${n === 1 ? "" : "es"}`;
  };

  const state: {
    pointer: PointerDocument | null;
    tools: CatalogTool[];
    licenses: string | null;
    hasCatalog: boolean;
    query: string;
    kind: string;
    host: string;
    onlyTyped: boolean;
    sort: "name" | "date" | "versions";
    selectedName: string;
    selectedVersion: string;
    snippetTab: "toml" | "cli" | "python";
    detailTab: "versions" | "cli" | "raw";
    selectedVerb: string;
    flagQuery: string;
    coreData: CoreBlob | null;
    surfaceData: SurfaceView | null;
  } = {
    pointer: null,
    tools: [],
    licenses: null,
    hasCatalog: false,
    query: "",
    kind: "",
    host: "",
    onlyTyped: false,
    sort: "name",
    selectedName: "",
    selectedVersion: "",
    snippetTab: "toml",
    detailTab: "versions",
    selectedVerb: "",
    flagQuery: "",
    coreData: null,
    surfaceData: null,
  };

  const modal = byId<HTMLDialogElement>("info-modal");
  const modalTitle = byId<HTMLElement>("modal-title");
  const modalBody = byId<HTMLElement>("modal-body");

  function openModal(title: string, html: string): void {
    modalTitle.textContent = title;
    modalBody.innerHTML = html;
    modal.showModal();
  }

  byId<HTMLButtonElement>("modal-close").onclick = () => modal.close();
  modal.addEventListener("click", (e) => {
    if (e.target === modal) modal.close();
  });

  function updateStats(): void {
    const totalVersions = state.tools.reduce((acc, t) => acc + t.version_count, 0);
    byId("stat-tools").innerHTML = `<strong>${state.tools.length}</strong> tools`;
    byId("stat-versions").innerHTML = `<strong>${totalVersions}</strong> versions`;
  }

  function renderChips(): void {
    const counts: Record<string, number> = {};
    for (const t of state.tools) {
      if (t.kind === "loading") continue;
      counts[t.kind] = (counts[t.kind] ?? 0) + 1;
    }
    const kinds = Object.entries(counts).sort((a, b) => b[1] - a[1]);

    const row = byId("kind-chips");
    row.innerHTML = "";

    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = "chip mono";
    allBtn.setAttribute("aria-pressed", String(state.kind === ""));
    allBtn.textContent = `all (${state.tools.length})`;
    allBtn.onclick = () => {
      state.kind = "";
      renderAll();
    };
    row.appendChild(allBtn);

    for (const [k, n] of kinds) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip mono";
      btn.setAttribute("aria-pressed", String(state.kind === k));
      btn.textContent = `${k} (${n})`;
      btn.onclick = () => {
        state.kind = state.kind === k ? "" : k;
        renderAll();
      };
      row.appendChild(btn);
    }

    const typedCount = state.tools.filter((t) => t.has_surface).length;
    if (typedCount > 0) {
      const sep = document.createElement("span");
      sep.className = "chip-sep";
      row.appendChild(sep);

      const typedBtn = document.createElement("button");
      typedBtn.type = "button";
      typedBtn.className = "chip mono";
      typedBtn.setAttribute("aria-pressed", String(state.onlyTyped));
      typedBtn.textContent = `typed CLI (${typedCount})`;
      typedBtn.onclick = () => {
        state.onlyTyped = !state.onlyTyped;
        renderAll();
      };
      row.appendChild(typedBtn);
    }
  }

  function filteredTools(): CatalogTool[] {
    const q = state.query.trim().toLowerCase();
    let list = state.tools.filter((t) => {
      if (state.kind && t.kind !== state.kind) return false;
      if (state.host && !t.hosts.includes(state.host)) return false;
      if (state.onlyTyped && !t.has_surface) return false;
      if (!q) return true;
      const hay = [
        t.name,
        t.description,
        t.kind,
        ...t.entry_points,
        ...t.hosts,
      ]
        .join(" ")
        .toLowerCase();
      return q.split(/\s+/).every((tok) => hay.includes(tok));
    });

    if (state.sort === "date") {
      list = [...list].sort(
        (a, b) =>
          (b.latest_date || "").localeCompare(a.latest_date || "") ||
          a.name.localeCompare(b.name),
      );
    } else if (state.sort === "versions") {
      list = [...list].sort(
        (a, b) => b.version_count - a.version_count || a.name.localeCompare(b.name),
      );
    } else {
      list = [...list].sort((a, b) => a.name.localeCompare(b.name));
    }
    return list;
  }

  function renderList(): void {
    const list = filteredTools();
    const container = byId("tool-list");
    byId("results-count").textContent = `Showing ${list.length} of ${state.tools.length} tools`;

    const hasFilters = Boolean(state.query || state.kind || state.host || state.onlyTyped);
    byId("clear-filters").style.display = hasFilters ? "inline-flex" : "none";

    if (!list.length) {
      container.innerHTML = `<div class="empty-state">No tools match those filters.</div>`;
      return;
    }

    container.innerHTML = list
      .map((t) => {
        const active = t.name === state.selectedName ? " active" : "";
        const hostsPreview = t.hosts.length
          ? t.hosts
              .slice(0, 3)
              .map((h) => `<span class="host-tag">${esc(hostShort(h))}</span>`)
              .join("") +
            (t.hosts.length > 3 ? `<span class="host-tag">+${t.hosts.length - 3}</span>` : "")
          : `<span class="host-tag">${t.kind === "download" ? "no hosts" : esc(t.kind)}</span>`;

        const descText =
          t.description ||
          (t.hydrated === false ? "Loading record metadata..." : "No description recorded.");

        return `
          <button type="button" class="tool-card${active}" data-tool="${esc(t.name)}">
            <div class="tool-card-top">
              <span class="tool-name-wrap">
                <span class="tool-name">${esc(t.name)}</span>
                ${t.kind !== "loading" ? `<span class="badge ${esc(t.kind)}">${esc(t.kind)}</span>` : ""}
                ${t.has_surface ? `<span class="badge typed">typed</span>` : ""}
              </span>
              <span class="mono tabular muted" style="font-size:0.78rem;">${esc(t.latest || "-")}</span>
            </div>
            <div class="tool-desc">${esc(descText)}</div>
            <div class="tool-card-foot">
              <span class="host-dots">${hostsPreview}</span>
              <span class="mono tabular">${t.version_count ? `${t.version_count} ver` : "index"} ${t.latest_date ? `· ${esc(t.latest_date.slice(0, 10))}` : ""}</span>
            </div>
          </button>
        `;
      })
      .join("");

    container.querySelectorAll<HTMLButtonElement>(".tool-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        const name = btn.dataset.tool;
        if (name) void selectTool(name);
      });
    });
  }

  function snippetFor(meta: CatalogTool): string {
    const floor = state.selectedVersion ? `>=${state.selectedVersion}` : "";
    const req = `${meta.name}${floor}`;
    const ep = (meta.entry_points[0] || meta.name).replace(/\.exe$/i, "");
    if (state.snippetTab === "cli") {
      return `toolroom lock\ntoolroom create\ntoolroom run -- ${ep} --version`;
    }
    if (state.snippetTab === "python") {
      return `from livery.toolroom.tools import ${meta.name}\n\n${meta.name}("--version")`;
    }
    return `[toolroom]\nindex = "https://tools.livery.sh"\nrequires = ["${req}"]`;
  }

  async function selectTool(name: string, updateHash = true): Promise<void> {
    const idx = state.tools.findIndex((t) => t.name === name);
    if (idx < 0) return;
    const meta = state.tools[idx];
    state.selectedName = name;
    state.selectedVersion = meta.latest;
    state.surfaceData = null;
    state.selectedVerb = "";
    state.flagQuery = "";
    if (state.detailTab === "cli" && !meta.has_surface) state.detailTab = "versions";
    if (updateHash && location.hash !== `#${name}`) {
      history.replaceState(null, "", `#${name}`);
    }
    renderList();

    const inspector = byId("inspector");
    inspector.innerHTML = `<div class="empty-state" style="border:0;">Loading strongroom object for <span class="mono">${esc(name)}</span>...</div>`;

    try {
      const core = await client.fetchObject<CoreBlob>(meta.core);
      state.coreData = core;
      if (!meta.hydrated && state.pointer?.tools[name]) {
        state.tools[idx] = summaryFromCore(name, state.pointer.tools[name], core);
        updateStats();
        renderAll();
      }
      const versions = core.versions ?? [];
      state.selectedVersion = versions.length ? versions[versions.length - 1].version : "";
      renderInspector();
      if (state.detailTab === "cli" && meta.has_surface) {
        await loadSurface(state.tools[idx]);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      inspector.innerHTML = `<div class="empty-state" style="border:0; color: var(--err);">${esc(msg)}</div>`;
    }
  }

  async function loadSurface(meta: CatalogTool): Promise<void> {
    if (!meta.surface) return;
    const stree = await client.fetchObject<StrongroomTree>(meta.surface);
    const entries = stree.entries ?? [];
    if (!entries.length) {
      state.surfaceData = { empty: true, verbs: {} };
      renderInspector();
      return;
    }
    const match =
      entries.find((e) => e.name === state.selectedVersion) ?? entries[entries.length - 1];
    const vtree = await client.fetchObject<StrongroomTree>(match.digest);
    let observation: ObservationBlob | null = null;
    let verbs: Record<string, VerbSpec> = {};
    for (const entry of vtree.entries ?? []) {
      if (entry.name === "observation") {
        observation = await client.fetchObject<ObservationBlob>(entry.digest);
      } else if (entry.name === "surface") {
        verbs = await client.fetchObject<Record<string, VerbSpec>>(entry.digest);
      }
    }
    // Backfill description from observation help when core.tool.description was empty
    if (!meta.description && observation?.help) {
      meta.description = observation.help.split("\n")[0].trim();
      renderList();
    }
    state.surfaceData = { version: match.name, observation, verbs };
    const verbNames = Object.keys(verbs);
    if (!verbNames.includes(state.selectedVerb)) state.selectedVerb = verbNames[0] ?? "";
    renderInspector();
  }

  function renderVersionsTab(
    body: HTMLElement,
    meta: CatalogTool,
    core: CoreBlob,
    verObj: VersionEntry,
  ): void {
    const versions = [...(core.versions ?? [])].reverse();
    const hostsMap = verObj.hosts ?? {};
    const hasHostArtifacts = Object.keys(hostsMap).length > 0;

    let hostHtml = "";
    if (hasHostArtifacts) {
      hostHtml = `
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>Host</th><th>SHA-256</th><th>Entry points</th><th>Origin</th></tr>
            </thead>
            <tbody>
              ${ALL_HOSTS.map((h) => {
                const dep = hostsMap[h];
                if (!dep) {
                  return `<tr><td class="mono muted">${h}</td><td colspan="3" class="muted">Not published for this version</td></tr>`;
                }
                const sha = dep.sha256 ?? "";
                const eps = (dep.entry_points ?? []).join(", ") || "-";
                const dom = originHost(dep.url ?? "");
                return `
                  <tr>
                    <td class="mono"><strong>${h}</strong></td>
                    <td>${sha ? `<button type="button" class="sha-btn" data-copy="${esc(sha)}" title="Copy full SHA-256">${esc(sha.slice(0, 12))}…</button>` : "-"}</td>
                    <td class="mono">${esc(eps)}</td>
                    <td>${dep.url ? `<a href="${esc(dep.url)}" target="_blank" rel="noopener" class="accent mono">${esc(dom || "link")} &#8599;</a>` : "-"}</td>
                  </tr>
                `;
              }).join("")}
            </tbody>
          </table>
        </div>
      `;
    } else {
      hostHtml = `
        <div class="table-wrap" style="padding: 0.85rem 1rem; font-size:0.84rem; color: var(--muted);">
          <strong style="color:var(--fg);">Kind: <span class="mono">${esc(meta.kind)}</span></strong>
          <p style="margin:0.35rem 0 0;">
            ${
              meta.kind === "system-check"
                ? `Checked against the host system copy${core.tool?.min_version ? ` (minimum ${esc(core.tool.min_version)})` : ""}.`
                : `Installed via the delegated <span class="mono">${esc(meta.kind)}</span> runtime at the locked version.`
            }
          </p>
        </div>
      `;
    }

    const verDate = verObj["published-at"] ?? verObj.date ?? "";
    body.innerHTML = `
      <div class="version-bar">
        <div style="display:flex; align-items:center; gap:0.5rem; flex-wrap:wrap;">
          <label class="muted" style="font-size:0.78rem;">Version</label>
          <select id="ver-select" class="select-ctl mono" style="padding:0.32rem 0.6rem; font-size:0.8rem;">
            ${versions
              .map(
                (v) =>
                  `<option value="${esc(v.version)}" ${v.version === verObj.version ? "selected" : ""}>${esc(v.version)} (${esc((v["published-at"] ?? v.date ?? "").slice(0, 10))})</option>`,
              )
              .join("")}
          </select>
          ${verObj.yanked ? `<span class="badge yanked">yanked${typeof verObj.yanked === "string" ? `: ${esc(verObj.yanked)}` : ""}</span>` : ""}
          ${verObj.provenance ? `<span class="badge download">verified</span>` : ""}
        </div>
        <span class="mono muted" style="font-size:0.74rem;">${esc(verDate)}</span>
      </div>

      ${hostHtml}

      <div style="margin-top: 1rem;">
        <div class="muted" style="font-size:0.74rem; margin-bottom:0.4rem;">All recorded versions (click to switch)</div>
        <div class="ver-timeline">
          ${versions
            .map(
              (v) => `
                <button type="button" class="ver-chip ${v.version === verObj.version ? "active" : ""}" data-ver="${esc(v.version)}">
                  ${esc(v.version)}
                </button>
              `,
            )
            .join("")}
        </div>
      </div>
    `;

    const sel = body.querySelector<HTMLSelectElement>("#ver-select");
    if (sel) {
      sel.onchange = () => {
        state.selectedVersion = sel.value;
        renderInspector();
      };
    }
    body.querySelectorAll<HTMLButtonElement>(".ver-chip").forEach((b) => {
      b.onclick = () => {
        if (b.dataset.ver) {
          state.selectedVersion = b.dataset.ver;
          renderInspector();
        }
      };
    });
    body.querySelectorAll<HTMLElement>("[data-copy]").forEach((b) => {
      b.onclick = () => {
        if (b.dataset.copy) copyText(b.dataset.copy, b);
      };
    });
  }

  function renderCliTab(body: HTMLElement, meta: CatalogTool): void {
    if (!state.surfaceData) {
      body.innerHTML = `<div class="empty-state">Fetching strongroom CLI definitions for <span class="mono">${esc(meta.name)}</span>...</div>`;
      return;
    }
    if (state.surfaceData.empty) {
      body.innerHTML = `<div class="empty-state">No CLI observations in this tree.</div>`;
      return;
    }
    const { version, observation, verbs } = state.surfaceData;
    const verbNames = Object.keys(verbs);
    const curVerb = verbs[state.selectedVerb] ?? {};
    const options = Object.entries(curVerb.options ?? {});
    const fq = state.flagQuery.trim().toLowerCase();
    const visibleOpts = fq
      ? options.filter(([k, o]) =>
          [k, ...(o.flags ?? []), o.help ?? "", ...(o.choices ?? [])]
            .join(" ")
            .toLowerCase()
            .includes(fq),
        )
      : options;

    body.innerHTML = `
      <div style="display:flex; flex-wrap:wrap; justify-content:space-between; gap:0.5rem; margin-bottom:0.75rem; font-size:0.76rem;" class="mono muted">
        <span>Observed on ${esc(version)} · ${(observation?.platforms ?? []).join(", ") || "unknown"}</span>
        <span>extractor v${esc(observation?.extractor ?? "?")}</span>
      </div>

      <div class="verb-bar">
        ${verbNames
          .map(
            (vn) => `
              <button type="button" class="ver-chip ${vn === state.selectedVerb ? "active" : ""}" data-verb="${esc(vn)}">
                ${vn ? esc(vn) : "&lt;root&gt;"}
              </button>
            `,
          )
          .join("")}
      </div>

      <input id="flag-search" class="flag-search mono" type="search" placeholder="Filter options and flags..." value="${esc(state.flagQuery)}" />

      ${curVerb.help ? `<p class="muted" style="font-size:0.82rem; margin:0 0 0.7rem;">${esc(curVerb.help)}</p>` : ""}

      <div class="table-wrap">
        <table>
          <thead><tr><th>Flags</th><th>Type</th><th>Help</th></tr></thead>
          <tbody>
            ${
              visibleOpts.length
                ? visibleOpts
                    .map(
                      ([k, o]) => `
                        <tr>
                          <td class="mono" style="white-space:nowrap;">${esc((o.flags ?? [k]).join(", "))}</td>
                          <td class="mono muted">${esc(o.type || "flag")}${o.choices?.length ? `<div style="font-size:0.68rem;">${esc(o.choices.join(" | "))}</div>` : ""}</td>
                          <td>${esc(o.help ?? "")}</td>
                        </tr>
                      `,
                    )
                    .join("")
                : `<tr><td colspan="3" class="muted">No matching options.</td></tr>`
            }
          </tbody>
        </table>
      </div>
    `;

    body.querySelectorAll<HTMLButtonElement>("[data-verb]").forEach((b) => {
      b.onclick = () => {
        state.selectedVerb = b.dataset.verb ?? "";
        renderInspector();
      };
    });
    const fs = body.querySelector<HTMLInputElement>("#flag-search");
    if (fs) {
      fs.oninput = () => {
        state.flagQuery = fs.value;
        const pos = fs.selectionStart ?? fs.value.length;
        renderInspector();
        const next = document.getElementById("flag-search") as HTMLInputElement | null;
        if (next) {
          next.focus();
          next.setSelectionRange(pos, pos);
        }
      };
    }
  }

  function renderRawTab(body: HTMLElement, meta: CatalogTool, core: CoreBlob): void {
    const path = objectPath(meta.core);
    body.innerHTML = `
      <div style="font-size:0.78rem; margin-bottom:0.65rem;" class="mono muted">
        GET /${esc(path)} · Cache-Control: public, max-age=31536000, immutable
      </div>
      <pre class="raw-pre">${esc(JSON.stringify(core, null, 2))}</pre>
    `;
  }

  function renderInspector(): void {
    const meta = state.tools.find((t) => t.name === state.selectedName);
    const core = state.coreData;
    if (!meta || !core) return;

    const versions = core.versions ?? [];
    const verObj: VersionEntry =
      versions.find((v) => v.version === state.selectedVersion) ??
      versions[versions.length - 1] ?? { version: "" };
    const snippet = snippetFor(meta);

    const el = byId("inspector");
    el.innerHTML = `
      <div class="inspector-head">
        <div class="inspector-title-row">
          <div class="inspector-title">
            <h2>${esc(meta.name)}</h2>
            <span class="badge ${esc(meta.kind)}">${esc(meta.kind)}</span>
            ${meta.verify ? `<span class="badge">${esc(meta.verify)}</span>` : ""}
            ${meta.has_surface ? `<span class="badge typed">typed CLI</span>` : ""}
          </div>
          <div style="display:flex; gap:0.4rem;">
            ${meta.has_surface ? `<a class="btn-ghost mono" href="https://docs.livery.sh/packages/toolroom/tools/${esc(meta.name)}/" target="_blank" rel="noopener">Docs &#8599;</a>` : ""}
          </div>
        </div>
        <p class="inspector-desc">${esc(meta.description || "No description recorded.")}</p>
        <div class="digest-line">
          <button type="button" class="copy-pill" data-copy="${esc(meta.core)}">core ${esc(meta.core.slice(0, 19))}…</button>
          ${meta.surface ? `<button type="button" class="copy-pill" data-copy="${esc(meta.surface)}">cli ${esc(meta.surface.slice(0, 19))}…</button>` : ""}
          ${core.tool?.min_version ? `<span class="badge">min ${esc(core.tool.min_version)}</span>` : ""}
        </div>
      </div>

      <div class="snippet-box">
        <div class="snippet-bar">
          <div class="snippet-tabs">
            <button type="button" class="snippet-tab" data-stab="toml" aria-selected="${state.snippetTab === "toml"}">toolroom.toml</button>
            <button type="button" class="snippet-tab" data-stab="cli" aria-selected="${state.snippetTab === "cli"}">CLI</button>
            ${meta.has_surface ? `<button type="button" class="snippet-tab" data-stab="python" aria-selected="${state.snippetTab === "python"}">Python</button>` : ""}
          </div>
          <button type="button" class="btn-copy-dark" id="copy-snippet">Copy</button>
        </div>
        <pre class="snippet-pre">${esc(snippet)}</pre>
      </div>

      <div class="detail-tabs">
        <button type="button" class="detail-tab" data-dtab="versions" aria-selected="${state.detailTab === "versions"}">
          Versions &amp; hosts (${versions.length})
        </button>
        ${
          meta.has_surface
            ? `<button type="button" class="detail-tab" data-dtab="cli" aria-selected="${state.detailTab === "cli"}">CLI commands</button>`
            : ""
        }
        <button type="button" class="detail-tab" data-dtab="raw" aria-selected="${state.detailTab === "raw"}">
          Strongroom object
        </button>
      </div>

      <div class="inspector-body" id="inspector-body"></div>
    `;

    el.querySelectorAll<HTMLElement>("[data-copy]").forEach((b) => {
      b.onclick = () => {
        if (b.dataset.copy) copyText(b.dataset.copy, b);
      };
    });
    const copyBtn = el.querySelector<HTMLButtonElement>("#copy-snippet");
    if (copyBtn) copyBtn.onclick = () => copyText(snippet, copyBtn);

    el.querySelectorAll<HTMLButtonElement>(".snippet-tab").forEach((b) => {
      b.onclick = () => {
        const stab = b.dataset.stab;
        if (stab === "toml" || stab === "cli" || stab === "python") {
          state.snippetTab = stab;
          renderInspector();
        }
      };
    });
    el.querySelectorAll<HTMLButtonElement>(".detail-tab").forEach((b) => {
      b.onclick = async () => {
        const dtab = b.dataset.dtab;
        if (dtab === "versions" || dtab === "cli" || dtab === "raw") {
          state.detailTab = dtab;
          renderInspector();
          if (state.detailTab === "cli" && !state.surfaceData) {
            await loadSurface(meta);
          }
        }
      };
    });

    const body = byId("inspector-body");
    if (state.detailTab === "versions") {
      renderVersionsTab(body, meta, core, verObj);
    } else if (state.detailTab === "cli") {
      renderCliTab(body, meta);
    } else {
      renderRawTab(body, meta, core);
    }
  }

  function renderAll(): void {
    renderChips();
    renderList();
  }

  async function hydrateFromPointer(pointer: PointerDocument): Promise<void> {
    // Only batch-hydrate small/medium indexes automatically so 1,000-tool indexes
    // without catalog.json do not fire hundreds of requests on load.
    const names = state.tools.map((t) => t.name);
    if (names.length > 120) return;

    const concurrency = 6;
    let cursor = 0;
    const worker = async (): Promise<void> => {
      while (cursor < names.length) {
        const name = names[cursor++];
        const idx = state.tools.findIndex((t) => t.name === name);
        if (idx < 0 || state.tools[idx].hydrated) continue;
        const entry = pointer.tools[name];
        if (!entry) continue;
        try {
          const core = await client.fetchObject<CoreBlob>(entry.core);
          state.tools[idx] = summaryFromCore(name, entry, core);
        } catch {
          // leave stub intact on transient error
        }
      }
    };

    await Promise.all(Array.from({ length: concurrency }, worker));
    updateStats();
    renderAll();
    if (state.selectedName && state.coreData) renderInspector();
  }

  byId<HTMLButtonElement>("index-info-btn").onclick = () => {
    const rows = client.fetchLog
      .map(
        (f) =>
          `<tr><td class="mono">${esc(f.at)}</td><td class="mono">/${esc(f.path)}</td><td class="mono muted">${esc(f.source)}</td><td class="mono tabular">${f.ms} ms</td></tr>`,
      )
      .join("");
    const sigs = state.pointer?.signatures ?? [];
    const sigText = sigs.length
      ? sigs.map((s) => `${s.alg}:${s.keyid}`).join(", ")
      : "unsigned";
    openModal(
      "Strongroom fetch log & pointer",
      `
        <p class="muted" style="margin-top:0;">
          Schema ${esc(state.pointer?.schema ?? "-")} · Algorithm <span class="mono">${esc(state.pointer?.algorithm ?? "-")}</span> · Signatures: <span class="mono">${esc(sigText)}</span>
        </p>
        <div class="table-wrap" style="margin-bottom:1rem;">
          <table>
            <thead><tr><th>Time</th><th>Path</th><th>Source</th><th>Latency</th></tr></thead>
            <tbody>${rows || `<tr><td colspan="4" class="muted">No fetches recorded yet.</td></tr>`}</tbody>
          </table>
        </div>
        ${
          state.pointer
            ? `<details><summary class="mono" style="cursor:pointer;">pointer.json (${Object.keys(state.pointer.tools).length} tools)</summary><pre class="raw-pre" style="margin-top:0.5rem;">${esc(JSON.stringify(state.pointer, null, 2))}</pre></details>`
            : ""
        }
      `,
    );
  };

  byId<HTMLButtonElement>("stat-licenses").onclick = async () => {
    if (state.licenses === null) {
      state.licenses =
        (await client.fetchTextOptional("THIRD-PARTY-LICENSES")) ??
        "THIRD-PARTY-LICENSES has not been published to this index yet.";
    }
    openModal("THIRD-PARTY-LICENSES", `<pre class="raw-pre">${esc(state.licenses)}</pre>`);
  };

  function showAwaitingPublish(): void {
    byId("source-dot").className = "dot-warn";
    byId("source-mode-label").textContent = "Awaiting initial signed index publish";
    byId("search-controls").style.display = "none";
    byId("workspace-main").innerHTML = `
      <div class="status-card">
        <h2 class="mono">No published pointer.json yet</h2>
        <p>
          This host (<span class="mono">tools.livery.sh</span>) is ready and serving from Cloudflare R2.
          Once the signed strongroom index (<span class="mono">pointer.json</span>, <span class="mono">keys.json</span>, and <span class="mono">objects/sha256/*</span>) is published to the bucket, every tool, version, SHA-256 digest, and CLI definition will appear here automatically.
        </p>
        <div class="status-actions">
          <button type="button" class="btn-ghost mono" id="retry-boot">Check again</button>
          <a href="https://docs.livery.sh/packages/toolroom-env/" class="btn-ghost">toolroom-env docs &#8599;</a>
          <a href="https://livery.sh/" class="btn-ghost">livery.sh &#8599;</a>
        </div>
      </div>
    `;
    const retry = document.getElementById("retry-boot");
    if (retry) retry.onclick = () => location.reload();
  }

  async function boot(): Promise<void> {
    const [pointer, catalog] = await Promise.all([
      client.fetchJsonOptional<PointerDocument>("pointer.json"),
      client.fetchJsonOptional<CatalogDocument>("catalog.json"),
    ]);

    if (!pointer && !catalog) {
      showAwaitingPublish();
      return;
    }

    state.pointer = pointer;
    if (catalog && Array.isArray(catalog.tools)) {
      state.hasCatalog = true;
      state.tools = catalog.tools.map((t) => ({ ...t, hydrated: true }));
    } else if (pointer) {
      state.tools = Object.entries(pointer.tools)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([name, entry]) => stubFromPointer(name, entry));
    }

    const sigs = pointer?.signatures ?? [];
    const sigBadge = sigs.length
      ? `signed (${sigs[0].alg}:${sigs[0].keyid.slice(0, 10)})`
      : "unsigned";
    byId("source-mode-label").textContent = `schema ${pointer?.schema ?? catalog?.schema ?? 1} · ${pointer?.algorithm ?? catalog?.algorithm ?? "sha256"} · ${sigBadge}`;

    updateStats();

    const searchInput = byId<HTMLInputElement>("search-input");
    const hostFilter = byId<HTMLSelectElement>("host-filter");
    const sortSelect = byId<HTMLSelectElement>("sort-select");

    searchInput.addEventListener("input", () => {
      state.query = searchInput.value;
      renderList();
    });
    hostFilter.addEventListener("change", () => {
      state.host = hostFilter.value;
      renderList();
    });
    sortSelect.addEventListener("change", () => {
      const v = sortSelect.value;
      if (v === "name" || v === "date" || v === "versions") {
        state.sort = v;
        renderList();
      }
    });
    byId<HTMLButtonElement>("clear-filters").addEventListener("click", () => {
      state.query = "";
      state.kind = "";
      state.host = "";
      state.onlyTyped = false;
      searchInput.value = "";
      hostFilter.value = "";
      renderAll();
    });

    window.addEventListener("keydown", (e) => {
      const activeTag = document.activeElement?.tagName;
      if (e.key === "/" && document.activeElement !== searchInput && activeTag !== "INPUT") {
        e.preventDefault();
        searchInput.focus();
      } else if (e.key === "Escape" && document.activeElement === searchInput) {
        searchInput.value = "";
        state.query = "";
        renderList();
        searchInput.blur();
      }
    });

    renderAll();
    const initial = location.hash.replace(/^#/, "");
    const first = state.tools.some((t) => t.name === initial)
      ? initial
      : state.tools.some((t) => t.name === "ruff")
        ? "ruff"
        : state.tools[0]?.name;

    if (first) {
      await selectTool(first, false);
    }
    if (!state.hasCatalog && pointer) {
      void hydrateFromPointer(pointer);
    }
  }

  void boot();
}
