# livery-extensions-issues

Optional work-tracking extension for the livery workshop. Listed as `issues` in
a workspace's `[workspace] extensions`, it mounts the `fm issue.*` verbs
(`issue.list`, `issue.show`, `issue.search`, `issue.create`, `issue.update`,
`issue.comment`, `issue.stop`, `issue.close`, `issue.reopen`), overrides
`fm start` and `fm submit` so branches and pull requests link and close issues,
owns the `[issues]` root contract table (`assignees`), and declares static
repository governance enabling issues.
