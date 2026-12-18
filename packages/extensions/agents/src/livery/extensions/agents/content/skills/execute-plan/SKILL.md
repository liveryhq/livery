---
name: execute-plan
description: Execute one phase of a plan note - worktree, gate-green, plan updated in the same change, acceptance proven by command.
---
<!-- Shipped as livery.extensions.agents extension content, delivered to the workspace
     by the sync verb. Edit this copy in the extension and release it;
     an edited delivered copy is a local override, kept and named.
-->

1. Read the plan's ground-truth contracts and the target phase fully.
   Read the development workflows note for any forge-touching work.
2. Work in a worktree under `.claude/worktrees/`. Agent sessions
   always do. Phases whose `Depends on:` prerequisites are already on
   `main` branch directly off `main` and may execute and enter the
   batched merge queue in parallel.
3. One phase per worktree and PR (or combined when the user asks). If
   a contract and the phase conflict, stop and surface it. Never
   resolve the conflict silently.
4. `fm check` green before calling anything done. Run each
   acceptance item's command and keep the output as evidence.
5. Update only the target phase's own section in the same change: flip
   its phase `Status:` line, tick its acceptance checkboxes, and add
   its audit block in place. Leave the plan's top `Status:` line
   untouched until closeout (or when every other phase is already
   landed) so concurrent phase PRs do not conflict. Append a dated
   line to the decision record only for deviations from the plan. An
   acceptance item shipped deferred stays an open line in the note
   until its evidence lands; never record it as met.
6. Report what landed, the acceptance evidence, and what is next.
   Never commit or push unless asked. Never add attribution trailers.
