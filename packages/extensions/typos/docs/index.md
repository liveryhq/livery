<!-- Seeded from the package-base seeds at
     birth; this file is the workspace's own. Edit it directly:
     nothing rewrites it.
-->
# livery-extensions-typos

typos as a step of the workshop: `lint.typos` spell-checks source files,
tests, documentation, and configuration using the fast Rust binary. A
workspace turns it on by listing the extension:

```toml
[workspace]
extensions = ["typos"]
```

`fm lint` then runs it, and `fm check` runs it with the rest of the gate.
`fm lint.typos -- --format brief` hands `typos` the words after `--`, and
`fm check --fix` rewrites unambiguous corrections in place.

## The configuration

`fm sync` writes the root `typos.toml`, and a bare `typos` in the
repository reads the same file the step does. It excludes generated
directories, notes, and lockfiles.

The file is the extension's: an edit outside its region is drift, which
`fm check --fix` puts back. The repository's own tables go inside the
region at the end:

```toml
# -- workshop: region tables, yours to edit; the render keeps it --
[default.extend-words]
nd = "nd"
# -- workshop: end tables --
```

A workspace that lists the extension recommends typos's editor extension,
`tekumara.typos-vscode`, in `.vscode/extensions.json`.
