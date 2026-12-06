# livery-extensions-astro

Astro static sites as an extension of the livery workshop.

List `astro` in a package's `workshop.toml` (and `[workspace] extensions`
at the root) to:

- sync locked npm dependencies via `npm ci` on the workspace's pinned
  Node (`toolroom.lock`);
- typecheck templates and TypeScript with `astro check` during
  `fm check`;
- build static output into `dist/` under the named `astro-site` phase
  output;
- verify internal links, asset paths, and `#anchor` references in the
  built HTML;
- start `astro dev` and `astro preview` through `fm run`.

This extension owns building and verification alone. Deployment targets
and hosting credentials stay outside it.
