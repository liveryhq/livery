# livery-extensions-cloudflare

Cloudflare publishing destination extension for the workshop. Enable it by
listing `"cloudflare"` in `[workspace] extensions` and declaring one or more
targets in `workshop.toml`:

```toml
[workspace]
extensions = ["cloudflare"]

[cloudflare]
account-id = "0123456789abcdef0123456789abcdef"

[[cloudflare.r2]]
name = "tools-index"
bucket = "tools-livery-sh"
path = "dist/tools-index"
immutable = ["objects/*"]
last = ["keys.json", "pointer.json"]

[[cloudflare.workers]]
name = "website"
script = "livery-sh"
path = "packages/website/dist"
compatibility-date = "2025-01-01"
not-found-handling = "404-page"

[[cloudflare.pages]]
name = "docs-preview"
project = "livery-docs"
path = "site"
branch = "main"
```

The extension declares scoped credentials managed through
`fm credential.status` and `fm credential.setup` and publishes in a dedicated
Tier-1 isolated merge job (`python3 -I -m livery.extensions.cloudflare._entry`)
using only Python's standard library.

## Credentials and token fallback

Each destination resolves its bearer token through a least-privilege fallback
ladder:

- **`[[cloudflare.r2]]`**: `target.token-env` (if set) → `CLOUDFLARE_R2_TOKEN` →
  `CLOUDFLARE_API_TOKEN`
- **`[[cloudflare.workers]]`**: `target.token-env` (if set) →
  `CLOUDFLARE_WORKERS_TOKEN` → `CLOUDFLARE_API_TOKEN`
- **`[[cloudflare.pages]]`**: `target.token-env` (if set) →
  `CLOUDFLARE_PAGES_TOKEN` → `CLOUDFLARE_API_TOKEN`

Set narrowly scoped per-service tokens when isolating permissions across R2,
Workers, and Pages, or set `CLOUDFLARE_API_TOKEN` alone as a shared fallback.

## Targets

- **`[[cloudflare.r2]]`** — incremental R2 object sync. Existing remote keys
  matching `immutable` are skipped; new immutable and regular objects upload
  concurrently over pooled per-thread HTTP/1.1 keep-alive connections (bounded
  by `workers`, default `16`, with automatic retry/backoff on transient `429`,
  `502`/`503`/`504`, and socket reset errors); new immutable objects receive
  `Cache-Control: public, max-age=31536000, immutable`; files listed in `last`
  upload strictly sequentially last in declared order
  (`Cache-Control: public, max-age=60`) and are never overwritten if any prior
  upload fails.
- **`[[cloudflare.workers]]`** — Cloudflare Workers Static Assets via the
  Assets Upload Session API. Files are hashed locally, already-uploaded hashes
  are skipped, only missing batches upload, and the script activates atomically
  using the completion JWT.
- **`[[cloudflare.pages]]`** — Cloudflare Pages Direct Upload. Checks missing
  asset hashes via the project upload token, uploads only missing files,
  upserts hashes, and creates the deployment with the manifest plus any
  `_headers`, `_redirects`, or `_routes.json`.
