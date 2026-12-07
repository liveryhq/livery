# livery-extensions-issues

Optional work-tracking extension for the workshop. A workspace enables issue
tracking by listing `issues` in `[workspace] extensions` and optionally tuning
`[issues]`:

```toml
[workspace]
extensions = ["issues"]

[issues]
assignees = 1
```

When listed, it:

- Mounts the `fm issue.*` verbs (`issue.list`, `issue.show`, `issue.search`,
  `issue.create`, `issue.update`, `issue.comment`, `issue.stop`, `issue.close`,
  `issue.reopen`).
- Overrides `fm start` to accept an issue number or quoted title (filing and
  assigning the issue and creating `<kind>/<number>-<slug>`), while still
  passing plain `<kind>/<slug>` branches through to base `start`.
- Overrides `fm submit` to attach `Closes #<number>` on pull requests (with
  `--closes` and `--no-close` controls) while delegating submission to base
  `submit`.
- Declares `[governance.features] issues = true` as static governance data.

When `issues` is not listed, no `issue.*` verbs mount, governance leaves the
repository's issues setting untouched, and `fm start` / `fm submit` run in
branch-only mode.
