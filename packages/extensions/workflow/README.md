# livery-extensions-workflow

Default trunk-based + pull-request + release-train workflow extension for the
livery workshop. Listed as `workflow` in `[workspace] extensions` (or brought
in transitively through `issues`), it mounts the development verbs (`fm start`,
`fm submit`, `fm submit.arm`, `fm submit.disarm`, `fm submit.merge`,
`fm integrate`, `fm abandon`, `fm finish`, `fm status`, `fm commit`), the
reserved-branch workflow and release-train verbs (`fm workflow.*`,
`fm release.*`), static repository governance (squash-only merges, auto-merge,
protected receipt tags, `ci:every-runner` label, `gate` branch protection),
and the `change.send` and `sync.branch` workshop seams.
