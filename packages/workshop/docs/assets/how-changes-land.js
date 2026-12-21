// Interactive plain-language 'How a Change Reaches main' flowchart for docs.livery.sh
const rootEl = document.getElementById("livery-hcl-app");
if (rootEl) {
  const PRESETS = [
    { id: "notes", label: "Notes-only edit (~2m, 0 test runners)", state: { forge: "github", topology: "monorepo", scope: "notes", origin: "same", queue: "batched", outcome: "fast" } },
    { id: "neutral", label: "Platform-independent package (~5m, Linux only)", state: { forge: "github", topology: "monorepo", scope: "neutral", origin: "same", queue: "batched", outcome: "fast" } },
    { id: "purepy", label: "Cross-platform Python package (~11m)", state: { forge: "github", topology: "monorepo", scope: "purepy", origin: "same", queue: "batched", outcome: "fast" } },
    { id: "batch", label: "3 PRs arrive together (Batched merge)", state: { forge: "github", topology: "monorepo", scope: "docs", origin: "same", queue: "batched", outcome: "burst" } },
    { id: "spec", label: "Speculative Queue (2 parallel batches)", state: { forge: "github", topology: "monorepo", scope: "purepy", origin: "same", queue: "speculative", outcome: "burst" } },
    { id: "bisect", label: "Batch fails -> find & remove broken PR", state: { forge: "github", topology: "monorepo", scope: "purepy", origin: "same", queue: "batched", outcome: "batch_bisect" } },
    { id: "sec", label: "CI or security config change", state: { forge: "github", topology: "monorepo", scope: "govern", origin: "same", queue: "batched", outcome: "fast" } },
    { id: "fork", label: "External contributor fork PR", state: { forge: "github", topology: "monorepo", scope: "purepy", origin: "fork", queue: "batched", outcome: "fast" } },
    { id: "release", label: "Publish a package release", state: { forge: "github", topology: "monorepo", scope: "release", origin: "same", queue: "batched", outcome: "fast" } },
    { id: "native", label: "Native C++ package (3 OSes)", state: { forge: "github", topology: "monorepo", scope: "native", origin: "same", queue: "batched", outcome: "fast" } },
    { id: "noqueue", label: "No queue (Only unproven tests on main)", state: { forge: "github", topology: "monorepo", scope: "purepy", origin: "same", queue: "none_unproven", outcome: "fast" } },
    { id: "direct", label: "Direct push to main", state: { forge: "github", topology: "monorepo", scope: "purepy", origin: "direct", queue: "none_unproven", outcome: "fast" } },
    { id: "small", label: "Single-OS small project (2 runners)", state: { forge: "github", topology: "collapsed", scope: "purepy", origin: "same", queue: "batched", outcome: "fast" } }
  ];

  const SWIMLANES = [
    { x: 14,   y: 6, w: 382, h: 888, title: "1. PULL REQUEST & AUTO-MERGE", sub: "Open PR, security check, and queue entry" },
    { x: 410,  y: 6, w: 468, h: 888, title: "2. AUTOMATED PR CHECKS", sub: "Run only the linters and tests affected by the change" },
    { x: 892,  y: 6, w: 466, h: 888, title: "3. MERGE QUEUE", sub: "Merge cleanly in order, batching busy traffic together" },
    { x: 1372, y: 6, w: 374, h: 888, title: "4. MAIN BRANCH & DEPLOYMENTS", sub: "Land on main and deploy only what changed" }
  ];

  let showGhost = true;
  let selectedNodeId = "n_plan";
  const VB_DEFAULT = { x: 0, y: 0, w: 1760, h: 980 };
  let vb = { ...VB_DEFAULT };

  const esc = (s) => String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const strokeVar = (tone) => tone === "active" ? "var(--hcl-ok)" : tone === "primary" ? "var(--hcl-pri)" : tone === "warning" ? "var(--hcl-warn)" : tone === "error" ? "var(--hcl-err)" : "var(--hcl-muted)";
  const markerUrl = (tone, active) => !active ? "url(#hcl-arr-ghost)" : tone === "primary" ? "url(#hcl-arr-primary)" : tone === "warning" ? "url(#hcl-arr-warning)" : tone === "error" ? "url(#hcl-arr-error)" : "url(#hcl-arr-active)";

  function evaluateGraph(st) {
    const hasQueue = st.queue === "batched" || st.queue === "speculative" || st.queue === "serial";
    const mainPolicyLabel = hasQueue ? "Skip (already verified)" : (st.queue === "none_all" ? "All tests" : "Only unproven tests");
    const isDirect = st.origin === "direct", isFork = st.origin === "fork", isCollapsed = st.topology === "collapsed";
    const isGitlab = st.forge === "gitlab", isActions = !isGitlab;
    const isNotes = st.scope === "notes", isNeutral = st.scope === "neutral", isNative = st.scope === "native";
    const isDocs = st.scope === "docs", isGovern = st.scope === "govern", isRelease = st.scope === "release";
    const isSec = isGovern || isRelease;
    const isPrRed = !isDirect && st.outcome === "pr_red", isConflict = !isDirect && st.outcome === "conflict";
    const isBurst = !isDirect && !isFork && hasQueue && st.queue !== "serial" && st.outcome === "burst";
    const isBisect = !isDirect && !isFork && hasQueue && st.queue !== "serial" && st.outcome === "batch_bisect";

    const runPrCi = !isDirect;
    const runStatic = runPrCi && !isCollapsed && !isNotes;
    const runUbuntu = runPrCi && !isCollapsed && !isNotes && !isRelease;
    const runMacWin = runPrCi && !isCollapsed && !isNotes && !isRelease && !isNeutral;
    const anyPrLegs = runStatic || runUbuntu || runMacWin;

    const prVms = !runPrCi ? 0 : (isCollapsed ? 2 : (1 + (runStatic ? 1 : 0) + (runUbuntu ? 1 : 0) + (runMacWin ? 6 : 0) + 1));
    const pokesOnArm = !isDirect && !isFork && hasQueue && (!isActions || isConflict);
    const batchLegVms = isCollapsed ? 2 : (isNotes || isRelease ? 2 : (isNeutral ? 4 : 10));

    let queueVms = 0;
    if (!isDirect && hasQueue) {
      if (pokesOnArm) queueVms += 1;
      if (isPrRed) queueVms += isActions ? 1 : 0;
      else if (isConflict) queueVms += pokesOnArm ? 0 : 1;
      else if (isBisect) queueVms += 1 + batchLegVms + 1 + batchLegVms + 1;
      else if (isBurst) queueVms += st.queue === "speculative" ? (1 + batchLegVms * 2 + 1) : (1 + batchLegVms + 1);
      else queueVms += 1;
    }

    const landsOnMain = isDirect || (!isPrRed && !isConflict) || isBisect;
    const mainRunsFast2 = landsOnMain && !hasQueue && st.queue === "none_unproven" && !isDirect;
    const mainRunsFull = landsOnMain && !hasQueue && (st.queue === "none_all" || isDirect);
    let postVms = (mainRunsFast2 ? 2 : 0) + (mainRunsFull ? (isCollapsed || isNotes ? 2 : 10) : 0)
      + (landsOnMain && isDocs ? (isGitlab ? 1 : 2) : 0) + (landsOnMain && isGovern ? 1 : 0) + (landsOnMain && isRelease ? 2 : 0);

    const nodes = [
      { id: "n_start", shape: "oval", cx: 205, cy: 84, w: 224, h: 44, line1: isFork ? "Fork PR Opened" : "Open Pull Request", line2: isFork ? "external contributor" : "rebased onto main", tone: !isDirect ? "active" : "ghost", why: isFork ? "External contributor PR checks run safely with read-only permissions and zero repository secrets." : "Developer opens or updates a pull request and queues it to merge automatically once checks pass." },
      { id: "d_priv", shape: "diamond", cx: 205, cy: 176, w: 214, h: 66, line1: "Changes CI or", line2: "security config?", tone: !isDirect ? "warning" : "ghost", why: "Checks whether the PR modifies workflow files, workspace configuration, lockfiles, or release/governance settings." },
      { id: "n_sec", shape: "rect", cx: 294, cy: 274, w: 184, h: 50, line1: "Security Warning", line2: "Flag PR for review", tone: (!isDirect && isSec) ? "warning" : "ghost", why: "Adds a clear security notice to the PR description naming the sensitive file changed, plus a security:sensitive label." },
      { id: "d_has_q", shape: "diamond", cx: 205, cy: 374, w: 208, h: 66, line1: "Use merge", line2: "queue?", tone: !isDirect ? "warning" : "ghost", why: "Projects can merge through the ordered merge queue (recommended for teams) or rely on the platform's built-in auto-merge." },
      { id: "n_native_arm", shape: "rect", cx: 106, cy: 484, w: 164, h: 50, line1: "Enable Auto-Merge", line2: "Platform built-in", tone: (!isDirect && !hasQueue) ? "active" : "ghost", why: "Arms the forge's built-in auto-merge button so the PR merges as soon as checks finish." },
      { id: "n_q_label", shape: "rect", cx: 298, cy: 484, w: 176, h: 50, line1: isFork ? "Maintainer Approves" : "Add to Merge Queue", line2: "Ordered queue line", tone: (!isDirect && hasQueue) ? "primary" : "ghost", why: "Places the PR into the first-in, first-out merge queue (urgent hotfixes can jump to the front)." },
      { id: "d_ci_pend", shape: "diamond", cx: 298, cy: 592, w: 184, h: 68, line1: "PR checks", line2: "still running?", tone: (!isDirect && hasQueue && !isFork) ? "warning" : "ghost", why: "Avoids waking the merge queue early while PR checks are still in progress." },
      { id: "n_skip_poke", shape: "rect", cx: 214, cy: 700, w: 164, h: 48, line1: "Wait for PR Checks", line2: "0 extra runners", tone: (!isDirect && hasQueue && !isFork && !pokesOnArm) ? "active" : "ghost", why: "The merge queue wakes up automatically as soon as the PR check run completes." },
      { id: "n_poke_now", shape: "rect", cx: 304, cy: 786, w: 164, h: 48, line1: "Wake Queue Now", line2: "Start queue [1 runner]", tone: pokesOnArm ? "primary" : "ghost", why: "Starts the merge queue immediately when queueing a PR whose checks have already passed." },
      { id: "n_direct_push", shape: "oval", cx: 110, cy: 832, w: 172, h: 44, line1: "Direct Push", line2: "straight to main", tone: isDirect ? "warning" : "ghost", why: "A commit pushed directly to main without going through a pull request first." },

      { id: "d_collapsed", shape: "diamond", cx: 528, cy: 96, w: 196, h: 64, line1: "Single-OS", line2: "small project?", tone: runPrCi ? "warning" : "ghost", why: "Small single-platform projects skip the planning step and run linters + tests together on a single runner." },
      { id: "n_collapsed_chk", shape: "rect", cx: 492, cy: 310, w: 144, h: 56, line1: "Lint & Tests", line2: "1 runner total", tone: (runPrCi && isCollapsed) ? (isPrRed ? "error" : "active") : "ghost", why: "Runs formatting, typechecks, and unit tests in one runner before reporting the final verdict." },
      { id: "n_plan", shape: "rect", cx: 748, cy: 96, w: 206, h: 52, line1: "Plan Checks", line2: "Detect affected code [1]", tone: (runPrCi && !isCollapsed) ? "active" : "ghost", why: "Inspects which files changed (~25s) to decide which packages, operating systems, and tools actually need to run." },
      { id: "n_static", shape: "rect", cx: 726, cy: 214, w: 232, h: 46, line1: isDocs ? "Lint, Types & Docs Preview" : "Lint & Typechecks", line2: runStatic ? "Linux [1 runner]" : "Skipped (no code)", tone: !runStatic ? "ghost" : ((isPrRed && !isNative) ? "error" : "active"), why: "Runs formatters, linters, typecheckers across all target platforms, and documentation build verification once on Linux." },
      { id: "n_test_ubu", shape: "rect", cx: 726, cy: 278, w: 232, h: 46, line1: "Linux Tests", line2: runUbuntu ? "Affected tests [1 runner]" : "Skipped [0 runners]", tone: !runUbuntu ? "ghost" : ((isPrRed && (isNeutral || isNative)) ? "error" : "active"), why: "Runs unit tests affected by your change on Linux, skipping tests that already passed on identical inputs." },
      { id: "n_test_mac", shape: "rect", cx: 726, cy: 342, w: 232, h: 46, line1: "macOS Tests", line2: runMacWin ? "Parallel shards [2 runners]" : "Skipped [0 runners]", tone: !runMacWin ? "ghost" : (isPrRed && isNative ? "error" : "active"), why: isNeutral ? "Skipped automatically because the changed package is marked platform-independent." : "Splits platform-dependent tests across parallel macOS runners." },
      { id: "n_test_win", shape: "rect", cx: 726, cy: 406, w: 232, h: 46, line1: "Windows Tests", line2: runMacWin ? "Parallel shards [4 runners]" : "Skipped [0 runners]", tone: !runMacWin ? "ghost" : "active", why: isNeutral ? "Skipped automatically for platform-independent changes." : "Splits platform-dependent tests across parallel Windows runners." },
      { id: "n_gate", shape: "rect", cx: 654, cy: 504, w: 274, h: 52, line1: "Final Verdict & Coverage", line2: "Combine results & coverage [1]", tone: runPrCi ? (isPrRed ? "error" : "active") : "ghost", why: "Combines test shards across OSes, verifies coverage floors (e.g. 100%), saves timing traces, and posts the required check status." },
      { id: "d_gate_ok", shape: "diamond", cx: 654, cy: 616, w: 192, h: 64, line1: "All checks", line2: "passed?", tone: runPrCi ? (isPrRed ? "error" : "warning") : "ghost", why: "Branch protection requires this single check to pass before any PR can merge." },
      { id: "n_gate_red", shape: "oval", cx: 530, cy: 742, w: 192, h: 48, line1: "Block Merge", line2: "Failure logs & trace saved", tone: isPrRed ? "error" : "ghost", why: "Stops the PR from merging and saves diagnostic logs and timing traces." },
      { id: "n_stamp_tree", shape: "rect", cx: 762, cy: 742, w: 196, h: 48, line1: isFork ? "Checks Green" : "Record Verified Snapshot", line2: isFork ? "ready for maintainer" : "code tree marked proven", tone: (runPrCi && !isPrRed) ? "active" : "ghost", why: "Records that this exact code snapshot passed all required checks so identical tests never run twice." },

      { id: "n_native_merge", shape: "rect", cx: 1124, cy: 84, w: 244, h: 48, line1: "Built-in Auto-Merge", line2: isConflict ? "Blocked by conflict" : "Merges in < 2s [0 runners]", tone: (!isDirect && !hasQueue && !isPrRed) ? (isConflict ? "error" : "active") : "ghost", why: "Merges directly using the platform's built-in auto-merge when no merge queue is configured." },
      { id: "d_precheck", shape: "diamond", cx: 1068, cy: 186, w: 224, h: 66, line1: "Any PRs waiting", line2: "in queue?", tone: (!isDirect && hasQueue && (!isPrRed || isActions)) ? "warning" : "ghost", why: "Sub-second API check before downloading the repository: if nothing is waiting to merge, the job exits immediately." },
      { id: "n_q_idle", shape: "oval", cx: 1278, cy: 186, w: 140, h: 42, line1: "Exit in < 1s", line2: "No repo checkout", tone: "ghost", why: "Saves runner time whenever a background check completes for an unqueued draft PR or an idle hourly check fires." },
      { id: "n_q_t1", shape: "rect", cx: 1068, cy: 288, w: 248, h: 48, line1: "Merge Queue Coordinator", line2: "Isolated environment [1]", tone: (!isDirect && hasQueue && (!isPrRed || isActions)) ? "primary" : "ghost", why: "Runs in a locked-down environment that never executes untrusted PR scripts while advancing the merge queue." },
      { id: "d_q_route", shape: "diamond", cx: 1068, cy: 392, w: 228, h: 68, line1: "Conflict or", line2: "multiple PRs?", tone: (!isDirect && hasQueue && !isPrRed) ? "warning" : "ghost", why: "Checks if the PR conflicts with main, can merge right away on its own, or should be combined with other waiting PRs." },
      { id: "n_q_conflict", shape: "oval", cx: 966, cy: 496, w: 138, h: 46, line1: "Remove Conflict", line2: "Notify author", tone: (!isDirect && hasQueue && isConflict) ? "error" : "ghost", why: "Removes a conflicting PR from the queue right away so it never blocks teammates' changes behind it." },
      { id: "n_q_fast", shape: "rect", cx: 1030, cy: 582, w: 176, h: 50, line1: "Single-PR Fast Track", line2: "Merge right away", tone: (!isDirect && hasQueue && !isPrRed && !isConflict && !isBurst && !isBisect) ? "primary" : "ghost", why: "When 1 up-to-date PR is ready alone, it merges immediately without waiting for a batch window or re-running checks!" },
      { id: "n_batch_synth", shape: "rect", cx: 1248, cy: 496, w: 194, h: 48, line1: st.queue === "speculative" ? "Build 2 Parallel Batches" : "Combine Waiting PRs", line2: "Temporary batch branch", tone: (isBurst || isBisect) ? "primary" : "ghost", why: "Stacks 2 or more ready PRs together onto a temporary branch so they can be verified together in a single CI run." },
      { id: "n_batch_ci", shape: "rect", cx: 1248, cy: 582, w: 194, h: 50, line1: "Test Combined Batch", line2: `Reuses proven tests [${st.queue === "speculative" && isBurst ? batchLegVms * 2 : batchLegVms}]`, tone: (isBurst || isBisect) ? (isBisect ? "warning" : "active") : "ghost", why: "Verifies that all PRs in the batch work together cleanly, while skipping tests already proven on the individual PRs." },
      { id: "d_batch_ok", shape: "diamond", cx: 1248, cy: 676, w: 176, h: 62, line1: "Combined batch", line2: "passed?", tone: (isBurst || isBisect) ? (isBisect ? "error" : "warning") : "ghost", why: "If the combined batch passes, every PR in it lands; if it fails, the queue isolates whichever PR caused the breakage." },
      { id: "n_bisect", shape: "rect", cx: 1024, cy: 676, w: 190, h: 50, line1: "Retry Flake -> Split Batch", line2: "Remove broken PR", tone: isBisect ? "warning" : "ghost", why: "Automatically splits a failing batch in half to pinpoint and remove the one broken PR while landing the healthy ones." },
      { id: "n_batch_land", shape: "rect", cx: 1248, cy: 768, w: 196, h: 48, line1: "Merge Batch in Order", line2: "Deploy once at batch tip", tone: (isBurst || isBisect) ? "primary" : "ghost", why: "Merges each PR in order onto main and triggers downstream deployments once at the end of the batch." },
      { id: "n_q_promote", shape: "rect", cx: 1110, cy: 842, w: 312, h: 46, line1: "Carry Test Proofs onto main", line2: "No duplicate post-merge test run needed", tone: (!isDirect && hasQueue && !isPrRed && !isConflict) ? "primary" : "ghost", why: "Updates main's test baseline immediately during merge so main doesn't waste runners re-running the exact same tests." },

      { id: "n_main_land", shape: "oval", cx: 1559, cy: 84, w: 226, h: 46, line1: "Landed on main", line2: "Default branch updated", tone: landsOnMain ? "active" : "ghost", why: "Your change is now live on the main branch." },
      { id: "d_main_chk", shape: "diamond", cx: 1559, cy: 188, w: 224, h: 66, line1: "Re-run tests", line2: "on main?", tone: landsOnMain ? "warning" : "ghost", why: `Current setting: "${mainPolicyLabel}". With a merge queue, main never needs to re-run tests because every commit was verified right before landing.` },
      { id: "n_main_idle", shape: "rect", cx: 1464, cy: 302, w: 164, h: 50, line1: "Skip Tests on main", line2: "0 test runners used", tone: (landsOnMain && hasQueue) ? "active" : "ghost", why: "Zero test runners boot after merge because the merge queue already verified the exact merged code." },
      { id: "d_tree_proved", shape: "diamond", cx: 1656, cy: 302, w: 156, h: 62, line1: "Snapshot", line2: "already proven?", tone: (landsOnMain && !hasQueue) ? "warning" : "ghost", why: "When running 'Only unproven tests' without a queue, main checks if the exact merged code tree already passed on its PR." },
      { id: "n_main_fast2", shape: "rect", cx: 1464, cy: 408, w: 164, h: 48, line1: "Only Unproven Tests", line2: "Fast update [2 runners]", tone: mainRunsFast2 ? "active" : "ghost", why: "Skips re-running the test suite when the merged tree matches the verified PR snapshot." },
      { id: "n_main_full", shape: "rect", cx: 1656, cy: 408, w: 164, h: 48, line1: "Run All Tests", line2: "Full suite on main", tone: mainRunsFull ? "warning" : "ghost", why: "Runs the full test suite on main after an unverified direct push, or when configured to always re-test on main." },
      { id: "d_paths_router", shape: "diamond", cx: 1559, cy: 514, w: 226, h: 64, line1: "Did deployable", line2: "files change?", tone: landsOnMain ? "warning" : "ghost", why: "Each deployment workflow watches only its own source files, so code-only changes boot zero deployment runners." },
      { id: "n_dest_pages", shape: "rect", cx: 1574, cy: 606, w: 304, h: 46, line1: "Publish Docs & Websites", line2: (landsOnMain && isDocs) ? `Build -> Deploy [${isGitlab ? 1 : 2} runners]` : "Unchanged [0 runners]", tone: (landsOnMain && isDocs) ? "active" : "ghost", why: "Rebuilds and deploys documentation or static sites only when docs, site assets, or public API surfaces changed." },
      { id: "n_dest_govern", shape: "rect", cx: 1574, cy: 672, w: 304, h: 46, line1: "Apply Repository Settings", line2: (landsOnMain && isGovern) ? "Sync branch rules [1 runner]" : "Unchanged [0 runners]", tone: (landsOnMain && isGovern) ? "primary" : "ghost", why: "Updates branch protection, environments, schedules, or CODEOWNERS only when repository configuration files changed." },
      { id: "n_dest_release", shape: "rect", cx: 1574, cy: 738, w: 304, h: 46, line1: "Publish Package Release", line2: (landsOnMain && isRelease) ? "Build -> Publish -> Tag [2]" : "Unchanged [0 runners]", tone: (landsOnMain && isRelease) ? "primary" : "ghost", why: "Builds packages, verifies checksums in an isolated publish environment, uploads to registry, and cuts release tags." },
      { id: "n_dest_none", shape: "oval", cx: 1574, cy: 808, w: 284, h: 44, line1: "Done! (0 Post-Merge Runners)", line2: "Nothing extra to deploy", tone: (landsOnMain && !isDocs && !isGovern && !isRelease) ? "active" : "ghost", why: "Everyday code and test PRs finish completely with zero post-merge runners booted!" },

      { id: "n_bus_cache", shape: "bus", cx: 454, cy: 932, w: 840, h: 46, line1: "Test & Coverage Memory (Stored in Git Refs)", line2: "Remembers which tests & OS coverage already passed so unchanged work is skipped automatically", tone: "active", why: "Stores test fingerprints, per-OS coverage, and timing traces cleanly in background git refs." },
      { id: "n_bus_sched", shape: "bus", cx: 1326, cy: 932, w: 840, h: 46, line1: "Scheduled Background Safety Nets (Off the PR Critical Path)", line2: "Daily full-OS & oldest-Python audit • Automatic shard rebalancing • Dropped-schedule recovery", tone: "warning", why: "Periodic background runs verify every package across all OSes and Python versions so fast PR narrowing stays 100% trustworthy." }
    ];

    const bars = [
      { x: 586, y: 196, w: 6, h: 228, active: anyPrLegs },
      { x: 856, y: 196, w: 6, h: 228, active: anyPrLegs },
      { x: 1396, y: 588, w: 5, h: 236, active: landsOnMain }
    ];

    const edges = [
      { pts: [[205, 106], [205, 143]], active: !isDirect, tone: "active" },
      { pts: [[312, 176], [345, 176], [345, 249]], active: !isDirect && isSec, tone: "warning", label: { text: "yes", x: 332, y: 168 } },
      { pts: [[294, 299], [294, 326], [205, 326], [205, 341]], active: !isDirect && isSec, tone: "warning" },
      { pts: [[98, 176], [76, 176], [76, 326], [205, 326], [205, 341]], active: !isDirect && !isSec, tone: "active", label: { text: "no", x: 88, y: 168 } },
      { pts: [[101, 374], [106, 374], [106, 459]], active: !isDirect && !hasQueue, tone: "active", label: { text: "no", x: 88, y: 364 } },
      { pts: [[309, 374], [345, 374], [345, 459]], active: !isDirect && hasQueue, tone: "primary", label: { text: "yes", x: 330, y: 364 } },
      { pts: [[24, 484], [24, 54], [403, 54], [403, 96], [430, 96]], active: !isDirect && !hasQueue, tone: "active" },
      { pts: [[386, 484], [403, 484], [403, 96], [430, 96]], active: !isDirect && hasQueue && isFork, tone: "primary" },
      { pts: [[298, 509], [298, 558]], active: !isDirect && hasQueue && !isFork, tone: "primary" },
      { pts: [[206, 592], [185, 592], [185, 676]], active: !isDirect && hasQueue && !isFork && !pokesOnArm, tone: "active", label: { text: "yes", x: 185, y: 580 } },
      { pts: [[390, 592], [393, 592], [393, 786], [386, 786]], active: pokesOnArm, tone: "primary", label: { text: "no", x: 376, y: 638 } },
      { pts: [[214, 724], [214, 744], [403, 744], [403, 96], [430, 96]], active: !isDirect && hasQueue && !isFork && !pokesOnArm, tone: "active" },
      { pts: [[304, 810], [304, 824], [403, 824], [403, 96], [430, 96]], active: pokesOnArm, tone: "primary" },
      { pts: [[196, 832], [1362, 832], [1362, 84], [1446, 84]], active: isDirect, tone: "warning", label: { text: "direct push -> main", x: 810, y: 824 } },
      { pts: [[528, 128], [528, 158], [492, 158], [492, 282]], active: runPrCi && isCollapsed, tone: "active", label: { text: "yes", x: 506, y: 150 } },
      { pts: [[626, 96], [645, 96]], active: runPrCi && !isCollapsed, tone: "active", label: { text: "no", x: 633, y: 86 } },
      { pts: [[492, 338], [492, 504], [517, 504]], active: runPrCi && isCollapsed, tone: isPrRed ? "error" : "active" },
      { pts: [[748, 122], [748, 162], [589, 162], [589, 196]], active: runPrCi && !isCollapsed && anyPrLegs, tone: "active" },
      { pts: [[645, 112], [570, 112], [570, 478]], active: runPrCi && !isCollapsed && !anyPrLegs, tone: "active", label: { text: "no code changed", x: 522, y: 250 } },
      { pts: [[592, 214], [610, 214]], active: runStatic, tone: "active" },
      { pts: [[842, 214], [856, 214]], active: runStatic, tone: (isPrRed && !isNative) ? "error" : "active" },
      { pts: [[592, 278], [610, 278]], active: runUbuntu, tone: "active" },
      { pts: [[842, 278], [856, 278]], active: runUbuntu, tone: (isPrRed && (isNeutral || isNative)) ? "error" : "active" },
      { pts: [[592, 342], [610, 342]], active: runMacWin, tone: "active" },
      { pts: [[842, 342], [856, 342]], active: runMacWin, tone: (isPrRed && isNative) ? "error" : "active" },
      { pts: [[592, 406], [610, 406]], active: runMacWin, tone: "active" },
      { pts: [[842, 406], [856, 406]], active: runMacWin, tone: "active" },
      { pts: [[859, 424], [859, 456], [654, 456], [654, 478]], active: runPrCi && !isCollapsed && anyPrLegs, tone: isPrRed ? "error" : "active" },
      { pts: [[654, 530], [654, 584]], active: runPrCi, tone: isPrRed ? "error" : "active" },
      { pts: [[558, 616], [530, 616], [530, 718]], active: isPrRed, tone: "error", label: { text: "failed", x: 536, y: 606 } },
      { pts: [[750, 616], [762, 616], [762, 718]], active: runPrCi && !isPrRed, tone: "active", label: { text: "passed", x: 766, y: 606 } },
      { pts: [[860, 742], [872, 742], [872, 84], [1002, 84]], active: !isDirect && !hasQueue && !isPrRed, tone: "active", label: { text: "auto-merge", x: 924, y: 74 } },
      { pts: [[860, 754], [882, 754], [882, 186], [956, 186]], active: !isDirect && hasQueue && !isPrRed, tone: "primary", label: { text: "checks done", x: 916, y: 174 } },
      { pts: [[530, 766], [530, 804], [882, 804], [882, 186], [956, 186]], active: !isDirect && hasQueue && isPrRed && isActions, tone: "error" },
      { pts: [[1180, 186], [1208, 186]], active: false, tone: "ghost", label: { text: "none", x: 1192, y: 176 } },
      { pts: [[1068, 219], [1068, 264]], active: !isDirect && hasQueue && (!isPrRed || isActions), tone: "primary", label: { text: "yes", x: 1086, y: 244 } },
      { pts: [[1068, 312], [1068, 358]], active: !isDirect && hasQueue && !isPrRed, tone: "primary" },
      { pts: [[954, 392], [936, 392], [936, 473]], active: !isDirect && hasQueue && !isPrRed && isConflict, tone: "error", label: { text: "conflict", x: 938, y: 382 } },
      { pts: [[1068, 426], [1068, 557]], active: !isDirect && hasQueue && !isPrRed && !isConflict && !isBurst && !isBisect, tone: "primary", label: { text: "1 PR ready", x: 1076, y: 500 } },
      { pts: [[1182, 392], [1248, 392], [1248, 472]], active: isBurst || isBisect, tone: "primary", label: { text: "2+ PRs", x: 1218, y: 382 } },
      { pts: [[1248, 520], [1248, 557]], active: isBurst || isBisect, tone: "primary" },
      { pts: [[1248, 607], [1248, 645]], active: isBurst || isBisect, tone: isBisect ? "warning" : "active" },
      { pts: [[1160, 676], [1119, 676]], active: isBisect, tone: "error", label: { text: "failed", x: 1140, y: 666 } },
      { pts: [[1024, 651], [1024, 582], [1151, 582]], active: isBisect, tone: "warning", label: { text: "test half", x: 1078, y: 572 } },
      { pts: [[1248, 707], [1248, 744]], active: isBurst || isBisect, tone: "primary", label: { text: "passed", x: 1272, y: 728 } },
      { pts: [[942, 582], [910, 582], [910, 842], [954, 842]], active: !isDirect && hasQueue && !isPrRed && !isConflict && !isBurst && !isBisect, tone: "primary" },
      { pts: [[1248, 792], [1248, 819]], active: isBurst || isBisect, tone: "primary" },
      { pts: [[1246, 84], [1446, 84]], active: !isDirect && !hasQueue && !isPrRed && !isConflict, tone: "active" },
      { pts: [[1266, 842], [1352, 842], [1352, 84], [1446, 84]], active: !isDirect && hasQueue && !isPrRed && !isConflict, tone: "primary" },
      { pts: [[1559, 107], [1559, 155]], active: landsOnMain, tone: "active" },
      { pts: [[1447, 188], [1436, 188], [1436, 277]], active: landsOnMain && hasQueue, tone: "active", label: { text: "skip", x: 1432, y: 178 } },
      { pts: [[1671, 188], [1682, 188], [1682, 271]], active: landsOnMain && !hasQueue, tone: "warning", label: { text: "no queue", x: 1684, y: 178 } },
      { pts: [[1578, 302], [1558, 302], [1558, 362], [1464, 362], [1464, 384]], active: mainRunsFast2, tone: "active", label: { text: "yes", x: 1564, y: 294 } },
      { pts: [[1656, 333], [1656, 384]], active: mainRunsFull, tone: "warning", label: { text: "no / all", x: 1688, y: 360 } },
      { pts: [[1464, 327], [1464, 358], [1559, 358], [1559, 482]], active: landsOnMain && hasQueue, tone: "active" },
      { pts: [[1464, 432], [1464, 460], [1559, 460], [1559, 482]], active: mainRunsFast2, tone: "active" },
      { pts: [[1656, 432], [1656, 460], [1559, 460], [1559, 482]], active: mainRunsFull, tone: "warning" },
      { pts: [[1446, 514], [1398, 514], [1398, 588]], active: landsOnMain, tone: "active" },
      { pts: [[1401, 606], [1422, 606]], active: landsOnMain && isDocs, tone: "active" },
      { pts: [[1401, 672], [1422, 672]], active: landsOnMain && isGovern, tone: "primary" },
      { pts: [[1401, 738], [1422, 738]], active: landsOnMain && isRelease, tone: "primary" },
      { pts: [[1401, 808], [1432, 808]], active: landsOnMain && !isDocs && !isGovern && !isRelease, tone: "active" },
      { pts: [[762, 766], [762, 909]], active: runPrCi && !isPrRed && !isFork, tone: "active", dashedTap: true },
      { pts: [[1110, 865], [1110, 909]], active: !isDirect && hasQueue && !isPrRed && !isConflict, tone: "primary", dashedTap: true }
    ];

    let wall = "~11 min";
    if (isDirect) wall = isNotes ? "~1 min" : "~11 min";
    else if (isPrRed) wall = "~2.5 min (stopped)";
    else if (isConflict) wall = hasQueue ? "< 1 min (removed)" : "Blocked";
    else if (isBisect) wall = "~22 min (culprit isolated)";
    else if (isBurst) wall = st.queue === "speculative" ? "~11 min (2 batches)" : "~8 min (batched)";
    else if (isNotes) wall = "~2 min";
    else if (isCollapsed) wall = "~3 min";
    else if (isNeutral) wall = "~5 min";
    else if (isNative) wall = "~13 min";

    return { nodes, byId: Object.fromEntries(nodes.map((n) => [n.id, n])), bars, edges, prVms, queueVms, postVms, wall };
  }

  function orthoPath(pts, r = 8) {
    if (pts.length < 2) return "";
    let d = `M ${pts[0][0]} ${pts[0][1]}`;
    for (let i = 1; i < pts.length - 1; i++) {
      const p = pts[i - 1], c = pts[i], nx = pts[i + 1];
      const dx1 = c[0] - p[0], dy1 = c[1] - p[1], l1 = Math.hypot(dx1, dy1);
      const dx2 = nx[0] - c[0], dy2 = nx[1] - c[1], l2 = Math.hypot(dx2, dy2);
      const cr = Math.min(r, l1 / 2, l2 / 2);
      if (cr < 1 || !l1 || !l2) d += ` L ${c[0]} ${c[1]}`;
      else d += ` L ${(c[0] - (dx1 / l1) * cr).toFixed(1)} ${(c[1] - (dy1 / l1) * cr).toFixed(1)} Q ${c[0]} ${c[1]} ${(c[0] + (dx2 / l2) * cr).toFixed(1)} ${(c[1] + (dy2 / l2) * cr).toFixed(1)}`;
    }
    const last = pts[pts.length - 1];
    return d + ` L ${last[0]} ${last[1]}`;
  }

  function render() {
    const st = {
      forge: document.getElementById("hclForge").value,
      topology: document.getElementById("hclTopology").value,
      scope: document.getElementById("hclScope").value,
      origin: document.getElementById("hclOrigin").value,
      queue: document.getElementById("hclQueue").value,
      outcome: document.getElementById("hclOutcome").value
    };

    const strip = document.getElementById("hclPresetStrip");
    strip.innerHTML = "";
    for (const p of PRESETS) {
      const match = Object.keys(p.state).every((k) => p.state[k] === st[k]);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "hcl-btn" + (match ? " hcl-btn-active" : "");
      btn.textContent = p.label;
      btn.addEventListener("click", () => {
        for (const [k, v] of Object.entries(p.state)) {
          document.getElementById("hcl" + k[0].toUpperCase() + k.slice(1)).value = v;
        }
        render();
      });
      strip.appendChild(btn);
    }

    const g = evaluateGraph(st);
    if (!selectedNodeId || !g.byId[selectedNodeId] || (!showGhost && g.byId[selectedNodeId].tone === "ghost")) {
      const live = g.nodes.find((n) => n.tone !== "ghost" && n.shape !== "diamond");
      if (live) selectedNodeId = live.id;
    }

    document.getElementById("hclWallPill").textContent = `Typical Time: ${g.wall}`;
    document.getElementById("hclVmPill").textContent = `Runners: ${g.prVms} PR + ${g.queueVms} Queue + ${g.postVms} Post-Merge`;

    document.getElementById("hclSwimlanes").innerHTML = SWIMLANES.map((sl) => `
      <g>
        <rect x="${sl.x}" y="${sl.y}" width="${sl.w}" height="${sl.h}" rx="10" fill="var(--hcl-card)" stroke="var(--hcl-border)" stroke-width="1.2" />
        <text x="${sl.x + 14}" y="${sl.y + 23}" fill="var(--hcl-fg)" font-size="12.5" font-weight="700">${esc(sl.title)}</text>
        <text x="${sl.x + 14}" y="${sl.y + 40}" fill="var(--hcl-muted)" font-size="12">${esc(sl.sub)}</text>
        <line x1="${sl.x}" y1="${sl.y + 48}" x2="${sl.x + sl.w}" y2="${sl.y + 48}" stroke="var(--hcl-border)" stroke-width="1" />
      </g>
    `).join("");

    document.getElementById("hclBars").innerHTML = g.bars.map((b) => {
      if (!b.active && !showGhost) return "";
      return `<rect x="${b.x}" y="${b.y}" width="${b.w}" height="${b.h}" rx="3" fill="${b.active ? "var(--hcl-fg)" : "var(--hcl-muted)"}" opacity="${b.active ? "0.85" : "0.25"}" />`;
    }).join("");

    const ghostH = [], actH = [], lblH = [];
    for (const e of g.edges) {
      if (!e.active && !showGhost) continue;
      const d = orthoPath(e.pts, 8);
      if (e.active) {
        const col = strokeVar(e.tone);
        if (e.dashedTap) actH.push(`<path d="${d}" fill="none" stroke="${col}" stroke-width="1.8" stroke-dasharray="4 4" marker-end="${markerUrl(e.tone, true)}" />`);
        else {
          actH.push(`<path d="${d}" fill="none" stroke="${col}" stroke-width="2.4" opacity="0.32" />`);
          actH.push(`<path d="${d}" fill="none" stroke="${col}" stroke-width="2.4" class="hcl-edge-anim" marker-end="${markerUrl(e.tone, true)}" />`);
        }
      } else {
        ghostH.push(`<path d="${d}" fill="none" stroke="var(--hcl-muted)" stroke-width="1.25" stroke-dasharray="4 4" opacity="0.28" marker-end="url(#hcl-arr-ghost)" />`);
      }
      if (e.label) {
        const col = e.active ? strokeVar(e.tone) : "var(--hcl-muted)";
        const tw = e.label.text.length * 6.8 + 10;
        lblH.push(`<g opacity="${e.active ? "1" : "0.4"}"><rect x="${e.label.x - tw / 2}" y="${e.label.y - 11}" width="${tw}" height="15" rx="4" fill="var(--hcl-bg)" stroke="${col}" stroke-width="0.9" /><text x="${e.label.x}" y="${e.label.y}" text-anchor="middle" fill="${col}" font-size="12" font-weight="600">${esc(e.label.text)}</text></g>`);
      }
    }
    document.getElementById("hclEdgesGhost").innerHTML = ghostH.join("");
    document.getElementById("hclEdgesActive").innerHTML = actH.join("");
    document.getElementById("hclEdgeLabels").innerHTML = lblH.join("");

    document.getElementById("hclNodes").innerHTML = g.nodes.map((n) => {
      const isGhost = n.tone === "ghost";
      if (isGhost && !showGhost) return "";
      const isSel = n.id === selectedNodeId;
      const stroke = isGhost ? "var(--hcl-border)" : strokeVar(n.tone);
      const sw = isSel ? "3.2" : (isGhost ? "1.2" : "2");
      const dash = isGhost ? 'stroke-dasharray="4 3"' : "";
      const x0 = n.cx - n.w / 2, y0 = n.cy - n.h / 2;
      let shape = "";
      if (n.shape === "diamond") shape = `<polygon class="hcl-shape" points="${n.cx},${y0} ${x0 + n.w},${n.cy} ${n.cx},${y0 + n.h} ${x0},${n.cy}" fill="var(--hcl-card)" stroke="${stroke}" stroke-width="${sw}" ${dash} />`;
      else if (n.shape === "oval") shape = `<rect class="hcl-shape" x="${x0}" y="${y0}" width="${n.w}" height="${n.h}" rx="${n.h / 2}" fill="var(--hcl-card)" stroke="${stroke}" stroke-width="${sw}" ${dash} />`;
      else if (n.shape === "bus") shape = `<rect class="hcl-shape" x="${x0}" y="${y0}" width="${n.w}" height="${n.h}" rx="6" fill="var(--hcl-card)" stroke="${stroke}" stroke-width="${sw}" stroke-dasharray="6 3" />`;
      else shape = `<rect class="hcl-shape" x="${x0}" y="${y0}" width="${n.w}" height="${n.h}" rx="7" fill="var(--hcl-card)" stroke="${stroke}" stroke-width="${sw}" ${dash} />`;
      const halo = isSel ? `<rect x="${x0 - 4}" y="${y0 - 4}" width="${n.w + 8}" height="${n.h + 8}" rx="${n.shape === "oval" ? (n.h + 8) / 2 : 10}" fill="none" stroke="var(--hcl-pri)" stroke-width="1.6" stroke-dasharray="3 2" />` : "";
      const subCol = isGhost ? "var(--hcl-muted)" : (n.shape === "diamond" ? "var(--hcl-fg)" : stroke);
      return `<g class="hcl-node" data-hcl-node="${n.id}" opacity="${isGhost ? "0.36" : "1"}">${halo}${shape}<text x="${n.cx}" y="${n.cy - 4}" text-anchor="middle" fill="var(--hcl-fg)" font-size="12.5" font-weight="600">${esc(n.line1)}</text><text x="${n.cx}" y="${n.cy + 13}" text-anchor="middle" fill="${subCol}" font-size="12">${esc(n.line2)}</text></g>`;
    }).join("");

    rootEl.querySelectorAll("[data-hcl-node]").forEach((el) => {
      el.addEventListener("click", () => { selectedNodeId = el.getAttribute("data-hcl-node"); render(); });
    });

    const n = g.byId[selectedNodeId] || g.nodes[0];
    document.getElementById("hclInspector").innerHTML = `
      <div class="hcl-toolbar" style="padding-bottom:0.45rem; border-bottom:1px solid var(--hcl-border);">
        <strong>${esc(n.line1)} &mdash; <span class="hcl-muted" style="font-weight:400;">${esc(n.line2)}</span></strong>
        <span class="hcl-pill">${n.tone === "ghost" ? "Skipped in this scenario" : "Active in this scenario"}</span>
      </div>
      <p style="margin:0.55rem 0 0;">${esc(n.why)}</p>
    `;

    const activeSteps = g.nodes.filter((x) => x.tone !== "ghost" && x.shape !== "bus" && x.shape !== "diamond");
    document.getElementById("hclSummary").innerHTML = `
      <div class="hcl-toolbar" style="padding-bottom:0.45rem; border-bottom:1px solid var(--hcl-border);">
        <strong>Steps Executed (${activeSteps.length})</strong>
        <span class="hcl-pill hcl-pill-pri">${esc(g.wall)}</span>
      </div>
      <div style="display:flex; flex-wrap:wrap; gap:0.35rem; margin-top:0.55rem;">
        ${activeSteps.map((s) => `<button type="button" data-hcl-jump="${s.id}" class="hcl-btn${s.id === selectedNodeId ? " hcl-btn-active" : ""}">${esc(s.line1)}</button>`).join("")}
      </div>
    `;
    rootEl.querySelectorAll("[data-hcl-jump]").forEach((b) => {
      b.addEventListener("click", () => { selectedNodeId = b.getAttribute("data-hcl-jump"); render(); });
    });
  }

  ["hclForge", "hclTopology", "hclScope", "hclOrigin", "hclQueue", "hclOutcome"].forEach((id) => {
    document.getElementById(id).addEventListener("change", render);
  });
  document.getElementById("hclBtnGhost").addEventListener("click", (ev) => {
    showGhost = !showGhost;
    ev.currentTarget.textContent = `Dim Unused Paths: ${showGhost ? "ON" : "OFF"}`;
    render();
  });
  document.getElementById("hclBtnDials").addEventListener("click", () => {
    document.getElementById("hclDialsGrid").classList.toggle("hcl-hidden");
  });

  const svgEl = document.getElementById("hclSvg");
  const applyVb = () => svgEl.setAttribute("viewBox", `${vb.x.toFixed(1)} ${vb.y.toFixed(1)} ${vb.w.toFixed(1)} ${vb.h.toFixed(1)}`);
  const zoomBy = (f) => { const nw = Math.max(550, Math.min(2200, vb.w * f)), nh = nw * (VB_DEFAULT.h / VB_DEFAULT.w); vb.x += (vb.w - nw) / 2; vb.y += (vb.h - nh) / 2; vb.w = nw; vb.h = nh; applyVb(); };
  document.getElementById("hclZoomIn").addEventListener("click", () => zoomBy(0.82));
  document.getElementById("hclZoomOut").addEventListener("click", () => zoomBy(1.22));
  document.getElementById("hclZoomReset").addEventListener("click", () => { vb = { ...VB_DEFAULT }; applyVb(); });
  const vp = document.getElementById("hclViewport");
  let drag = false, sp = { x: 0, y: 0, vbx: 0, vby: 0 };
  vp.addEventListener("pointerdown", (e) => { if (e.target.closest(".hcl-node")) return; drag = true; vp.style.cursor = "grabbing"; sp = { x: e.clientX, y: e.clientY, vbx: vb.x, vby: vb.y }; });
  window.addEventListener("pointermove", (e) => { if (!drag) return; const r = svgEl.getBoundingClientRect(); if (!r.width) return; const sc = vb.w / r.width; vb.x = sp.vbx - (e.clientX - sp.x) * sc; vb.y = sp.vby - (e.clientY - sp.y) * sc; applyVb(); });
  window.addEventListener("pointerup", () => { drag = false; vp.style.cursor = "grab"; });

  render();
}
