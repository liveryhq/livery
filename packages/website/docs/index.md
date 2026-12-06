# website

The bespoke front door at [livery.sh](https://livery.sh/), built as an
Astro static site through the workspace's `astro` extension
(`livery-extensions-astro`).

## Single source of truth

The site reads live facts from this repository at build time instead of
duplicating them:

- Package versions and development-status classifiers from each
  package's `pyproject.toml`.
- The hero `tasks.py` example from
  `packages/footman/docs/examples/index.py` (tested by pytest on every
  commit).
- Live-recorded terminal shell casts published by `fm footman.pages` at
  `https://docs.livery.sh/packages/footman/shots/`.

## Local development

```sh
fm sync
fm run website
fm run website:preview
fm build packages/website
fm check
```
