<!-- Seeded from the package-base seeds at
     birth; this file is the workspace's own. Edit it directly:
     nothing rewrites it.
-->
# livery-extensions-rumdl

rumdl as a step of the workshop: `format.rumdl` formats Markdown files and
`lint.rumdl` checks them against Markdown lint rules using the fast Rust
binary. A workspace turns it on by listing the extension:

```toml
[workspace]
extensions = ["rumdl"]
```

`fm format` and `fm lint` then run it, and `fm check` runs both with the
rest of the gate. `fm format.rumdl -- --diff` and
`fm lint.rumdl -- --statistics` hand `rumdl` the words after `--`, and
`fm check --fix` rewrites fixable violations in place.

## The configuration

`fm sync` writes the root `.rumdl.toml`, and a bare `rumdl` in the
repository reads the same file the steps do. It keeps rumdl's cache under
`.workshop/.cache/rumdl` and excludes generated directories and notes.

The file is the extension's: an edit outside its region is drift, which
`fm check --fix` puts back. The repository's own tables go inside the
region at the end:

```toml
# -- workshop: region tables, yours to edit; the render keeps it --
[MD013]
line-length = 100
# -- workshop: end tables --
```

A workspace that lists the extension sets `rvben.rumdl` as the Markdown
formatter in `.vscode/settings.json` and recommends it in
`.vscode/extensions.json`.
