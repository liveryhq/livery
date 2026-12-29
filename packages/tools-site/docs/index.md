# tools-site

The static web UI for [tools.livery.sh](https://tools.livery.sh/), built as an
Astro static site through the workspace's `astro` extension
(`livery-extensions-astro`) and hosted on Cloudflare R2 beside the signed
strongroom index.

## How it works

The site ships zero embedded tool data. At runtime in the browser, it reads
directly from the same origin:

- `pointer.cbor`: tool list, raw 32-byte content-addressed digests, and
  domain-separated Ed25519 signature metadata inside a CBOR envelope.
- `catalog.json` (optional): fast single-request summary when published beside
  `pointer.cbor`; when absent, the UI falls back to `pointer.cbor` and
  progressively hydrates core blobs on demand.
- `objects/<algorithm>/<prefix>/<rest>`: immutable per-tool core blobs and
  optional CLI definition trees fetched only when inspected.
- `THIRD-PARTY-LICENSES`: upstream registry attributions.

## Local development

During `astro dev` and `astro preview`, Vite serves `docs/tools/` from this
workspace so you can browse the local index live over HTTP:

```sh
fm sync
fm run tools-site
fm run tools-site:preview
fm build packages/tools-site
fm check
```
