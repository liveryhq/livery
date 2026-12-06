# Astro

Astro static sites as an extension of the livery workshop.

## What it provides

Listing `astro` in a package's `workshop.toml` wires the package into
the workshop lifecycle on the workspace's pinned Node (`[toolroom]
requires = ["node"]`):

- **`sync.astro`**: installs locked dependencies with `npm ci` when
  `package-lock.json` changes, reaching npm through
  `livery.toolroom.store.npm_cli`. Refuses when `package-lock.json` is
  missing; skips when the recorded lockfile digest already matches.
- **`typecheck.astro`**: runs `astro check` over the package.
- **`build.astro`**: runs `astro build` on the tree side and provides
  the built `dist/` path under the named output `astro-site`.
- **`lint.astro-links`**: parses every built HTML file and refuses
  broken internal links, missing local assets, and unresolved `#anchor`
  fragments.
- **`clean.astro`**: removes generated `dist/` and `.astro/`
  directories.
- **`run.astro`**: exposes `dev` and `preview` executables to `fm run`.
- **`fm new.package.astro-site <name>`**: creates a minimal static Astro
  package.

## Separation of concerns

This extension builds and checks static sites alone. It declares no
hosting destination, no deployment credentials, and no CI overrides.
