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
- An interactive `<Tab>` completion preview matching that `tasks.py`
  example across all five shells footman supports.

## Local development

```sh
fm sync
fm run website
fm run website:preview
fm build packages/website
fm check
```
