---
name: create-plan
description: Write an implementation plan as a dated note in notes/, in the house format with ground-truth contracts and per-phase acceptance.
---
<!-- Shipped as livery.extensions.agents extension content, delivered to the workspace
     by the sync verb. Edit this copy in the extension and release it;
     an edited delivered copy is a local override, kept and named.
-->

Plans live at `notes/YYYYMMDD-<slug>.md`. Workflows come from
`notes/20260830-development-workflows.md`.

The format:

1. `# Title`, then a coarse `Status:` line (`active` while phases
   remain, `complete` at closeout). Never list per-phase progress on
   this shared line: concurrent phase PRs would conflict on it.
2. **Ground-truth contracts (do not violate)**: the invariants no
   phase may break. A phase that would break one stops for the human.
3. **Phases**, each small enough to land in a day or two, gate-green
   and mergeable alone. Each phase section owns its own metadata and
   progress in place so independent phases branch off `main` and batch
   in the merge queue without merge conflicts:
   - `Status: pending` (flipped to `landed` in that phase's own PR).
   - `Depends on: none` (or the prerequisite phase names).
   - Concrete deliverables (files and behaviours).
   - **Acceptance** list verifiable by command.
   - **Audit** block added inside the phase section when it finishes.
4. **Temporary, replaced by**: a table for anything scaffolded.
5. **Decision record**: dated lines for planning rulings and
   mid-execution deviations, appended, never rewritten. Keep routine
   per-phase audits inside their phase sections, not here.
6. **Open**: numbered questions with owners.

Rules: current state only, churned history is consolidated away.
Quote the user's rulings by intent. Convert relative dates to
absolute. Every acceptance item names the command that proves it.
Write in the voice of `.claude/rules/`.
