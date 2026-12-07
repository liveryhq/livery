<!-- Shipped as livery.extensions.workflow extension content, delivered to the workspace
     by the sync verb. Edit this copy in the extension and release it;
     an edited delivered copy is a local override, kept and named.
-->
# Trunk-based workflow and release train

- Everything through `fm`: a job with a verb goes through the verb,
  never the tool it wraps, because the verb carries the guards the
  raw call skips. Branch switching shows why: a workflow verb pairs
  every switch with an alignment against origin and names the
  commits it supersedes, where a raw `git switch` in a shared
  checkout strands unpushed work silently. A job no verb covers
  marks a missing verb: file the issue rather than script around
  it.
- Worktrees (`fm start`) live under the runner's data directory
  (`worktrees/<repo>/`), outside every repository, and a merge takes
  its worktree with it. Ad-hoc agent sessions may still use
  `.claude/worktrees/`. For humans wanting an interactive shell
  directly inside a worktree, `fm start <ref>` (default `--open=shell`)
  enters the worktree directly (switching the current shell when the
  shell hook is installed, or opening an entered child shell in that
  worktree).
- Every workflow verb is idempotent: re-running it is the recovery
  procedure.
- The release train owns versions, tags, and receipts. No hand
  stamps, no hand tags; an out-of-band claim (name-squatting on an
  index included) is recorded as debt in the plan the day it is
  made, and the gate refuses a release tag that is not an annotated
  train receipt.

## Commits and tags

The commit convention, machine-read by the release train: subjects
are `type(scope): subject` with types feat, fix, docs, chore,
refactor, test; a `!` before the colon or a `BREAKING CHANGE:`
footer marks a break. Versions follow footman's practice: after 1.0
a break bumps major, a feature minor, everything else patch; before
1.0 a feature bumps minor (breaks ride along) and everything else is
a patch. `fm release.prepare <path>` derives the bump and the entry
through git-cliff, per the package's rendered `cliff.toml`, from the
commits since the last release tag.

Conventional prefixes (`feat:`, `fix:`, `docs:`, `chore:`,
`refactor:`, `test:`), imperative subject, body only when the subject
cannot carry it. No attribution trailers. `fm commit <type> "<subject>"` writes one,
deriving the scope from the change and gating first. Commit and push only when
asked. Tags are release tags, `<path>/v<semver>`, immutable and
pushed alone.
