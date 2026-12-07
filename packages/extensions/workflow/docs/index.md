# livery-extensions-workflow

Trunk-based + pull-request + release-train workflow extension for the workshop.
Included in the default preset (transitively via `issues`, or directly via
`"workflow"` in `[workspace] extensions`):

```toml
[workspace]
extensions = ["workflow"]
```

When listed, it provides:

- **Development verbs:** `fm start`, `fm commit`, `fm submit` (`submit.arm`,
  `submit.disarm`, `submit.merge`), `fm integrate`, `fm abandon`, `fm finish`,
  and `fm status`.
- **Reserved-branch & release-train verbs:** `fm workflow.abort`,
  `fm workflow.configure`, `fm workflow.secret.set`, `fm workflow.release`
  (`check-title`, `check-fresh`, `dispatch`, `build`, `publish`),
  `fm workflow.update`, `fm release.prepare`, `fm release.verify`, and
  `fm release.dev`.
- **Static repository governance:** squash-only merges, auto-delete branch on
  merge, auto-merge enabled, protected receipt tag globs (`packages/*/v*`,
  `packages/*/*/v*`), the `ci:every-runner` label, and `gate` branch
  protection.
- **Workshop seams:** answers `change.send` (branch + commit + pull request)
  and `sync.branch` (step off merged PR branches and respect reserved
  `workflow/` branches), plus joins the `pull-request`, `merge`, and `release`
  CI triggers.

Workspaces that prefer another way of working (such as direct pushes to trunk
with tag-triggered releases) simply omit `workflow` and `issues` from
`[workspace] extensions` and compose their own workflow from the neutral core
blocks.
