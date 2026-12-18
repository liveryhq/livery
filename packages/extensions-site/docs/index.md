# extensions-site

The static web directory for [extensions.livery.sh](https://extensions.livery.sh/),
built as an Astro static site through the workspace's `astro` extension
(`livery-extensions-astro`) and hosted on Cloudflare R2.

## How it works

At build time, the site reads every official extension's `extension.toml` and
`pyproject.toml` under `packages/extensions/` and combines them with reviewed
third-party listings in `src/data/community.json`. It also emits a static
`/catalog.json` index alongside the web interface.

## Local development

```sh
fm sync
fm run extensions-site
fm run extensions-site:preview
fm build packages/extensions-site
fm check
```
