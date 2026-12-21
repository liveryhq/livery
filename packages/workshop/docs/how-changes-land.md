---
hide:
  - navigation
  - toc
---

# How a Change Reaches `main`

Every pull request in a workshop repository moves through four plain-language
stages: **opening & queueing**, **automated PR checks** (narrowed to only the
packages, platforms, and tools your change can affect), **the ordered merge
queue** (which fast-tracks single PRs immediately and batches concurrent traffic
together), and **landing on `main`** (where test proofs carry straight onto
`main` with zero duplicate post-merge test runs, and only changed destinations
deploy).

Pick an example scenario or adjust the settings below to explore the exact path
taken, runner count, and decision points. To inspect live recorded runs,
individual parallel runner shards, and timings on `liveryhq/livery`, visit
[observatory.livery.sh](https://observatory.livery.sh/).

<div id="livery-hcl-app" class="hcl-root" markdown="0">
  <div class="hcl-card">
    <div class="hcl-toolbar">
      <div class="hcl-badges">
        <span id="hclWallPill" class="hcl-pill hcl-pill-pri"></span>
        <span id="hclVmPill" class="hcl-pill"></span>
      </div>
      <div class="hcl-actions">
        <button id="hclBtnGhost" type="button" class="hcl-btn">Dim Unused Paths: ON</button>
        <button id="hclBtnDials" type="button" class="hcl-btn">Settings &#9662;</button>
      </div>
    </div>

    <div id="hclPresetStrip" class="hcl-presets"></div>

    <div id="hclDialsGrid" class="hcl-dials">
      <label class="hcl-field">
        <span>CI Platform</span>
        <select id="hclForge">
          <option value="github">GitHub Actions</option>
          <option value="gitea">Gitea Actions</option>
          <option value="gitlab">GitLab CI</option>
        </select>
      </label>
      <label class="hcl-field">
        <span>Repository Layout</span>
        <select id="hclTopology">
          <option value="monorepo">Multi-OS Monorepo</option>
          <option value="collapsed">Single-OS Small Project</option>
        </select>
      </label>
      <label class="hcl-field">
        <span>What Changed</span>
        <select id="hclScope">
          <option value="notes">Notes / text only (no code)</option>
          <option value="neutral">Platform-independent package</option>
          <option value="purepy" selected>Cross-platform Python package</option>
          <option value="native">Native C++ package</option>
          <option value="docs">Code + documentation / site</option>
          <option value="govern">CI or security settings</option>
          <option value="release">New package release</option>
        </select>
      </label>
      <label class="hcl-field">
        <span>How It Arrived</span>
        <select id="hclOrigin">
          <option value="same">Team Pull Request</option>
          <option value="fork">External Contributor Fork</option>
          <option value="direct">Direct Push to main</option>
        </select>
      </label>
      <label class="hcl-field">
        <span>Merge Strategy &amp; main Tests</span>
        <select id="hclQueue">
          <option value="batched" selected>Batched Merge Queue (default)</option>
          <option value="speculative">Speculative Queue (2 parallel batches)</option>
          <option value="serial">Serial Merge Queue (1 at a time)</option>
          <option value="none_unproven">No Queue &bull; Only unproven tests on main</option>
          <option value="none_all">No Queue &bull; All tests on main</option>
        </select>
      </label>
      <label class="hcl-field">
        <span>Scenario Outcome</span>
        <select id="hclOutcome">
          <option value="fast" selected>1 PR passes &amp; merges</option>
          <option value="burst">Multiple PRs merge together</option>
          <option value="pr_red">PR checks fail</option>
          <option value="batch_bisect">Batch fails &rarr; isolate broken PR</option>
          <option value="conflict">Merge conflict with main</option>
        </select>
      </label>
    </div>
  </div>

  <div class="hcl-card hcl-card-flush">
    <div class="hcl-toolbar hcl-legend-bar">
      <div class="hcl-legend">
        <span><i class="hcl-sw hcl-sw-ok"></i> Runs on this path</span>
        <span><i class="hcl-sw hcl-sw-pri"></i> Isolated merge / deploy</span>
        <span><i class="hcl-sw hcl-sw-warn"></i> Decision point</span>
        <span><i class="hcl-sw hcl-sw-err"></i> Failed or blocked</span>
      </div>
      <div class="hcl-actions">
        <span class="hcl-muted">Drag to pan &bull; Click any step to learn more</span>
        <button id="hclZoomOut" type="button" class="hcl-btn">&minus;</button>
        <button id="hclZoomReset" type="button" class="hcl-btn">Fit</button>
        <button id="hclZoomIn" type="button" class="hcl-btn">+</button>
      </div>
    </div>

    <div class="hcl-diagram-split">
      <div id="hclViewport" class="hcl-viewport">
        <svg id="hclSvg" viewBox="0 0 1760 980">
          <defs>
            <marker id="hcl-arr-active" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="var(--hcl-ok)" /></marker>
            <marker id="hcl-arr-primary" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="var(--hcl-pri)" /></marker>
            <marker id="hcl-arr-warning" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="var(--hcl-warn)" /></marker>
            <marker id="hcl-arr-error" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="var(--hcl-err)" /></marker>
            <marker id="hcl-arr-ghost" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse"><path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="var(--hcl-muted)" opacity="0.45" /></marker>
          </defs>
          <g id="hclSwimlanes"></g>
          <g id="hclEdgesGhost"></g>
          <g id="hclBars"></g>
          <g id="hclEdgesActive"></g>
          <g id="hclNodes"></g>
          <g id="hclEdgeLabels"></g>
        </svg>
      </div>
      <aside id="hclInspector" class="hcl-inspector-pane"></aside>
    </div>
  </div>

  <div id="hclSummary" class="hcl-card"></div>
</div>
