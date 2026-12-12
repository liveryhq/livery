# livery-extensions-cloudflare

Cloudflare publishing destination extension for the workshop. Enable it by
listing `"cloudflare"` in `[workspace] extensions` and declaring one or more
targets under `[[destinations.bucket]]` and `[[destinations.site]]` in
`workshop.toml`:

```toml
[workspace]
extensions = ["cloudflare"]

[cloudflare]
account-id = "0123456789abcdef0123456789abcdef"

[[destinations.bucket]]
name = "tools-index"
path = "dist/tools-index"
provider = "cloudflare-r2"
immutable = ["objects/*"]
last = ["keys.json", "pointer.json"]
[destinations.bucket.options]
bucket = "tools-livery-sh"

[[destinations.site]]
name = "website"
path = "packages/website/dist"
provider = "cloudflare-workers"
[destinations.site.options]
script = "livery-sh"
compatibility-date = "2025-01-01"
not-found-handling = "404-page"

[[destinations.site]]
name = "docs-preview"
path = "site"
provider = "cloudflare-pages"
[destinations.site.options]
project = "livery-docs"
branch = "main"
```

The extension declares scoped credentials managed through
`fm credential.status` and `fm credential.setup` and publishes in dedicated
Tier-1 isolated merge jobs (`python3 -I -m livery.extensions.cloudflare._entry`)
using only Python's standard library.

## Credentials and token fallback

Each destination resolves its bearer token through a least-privilege fallback
ladder:

- **`cloudflare-r2`**: `options.token-env` (if set) → `CLOUDFLARE_R2_TOKEN` →
  `CLOUDFLARE_API_TOKEN`
- **`cloudflare-workers`**: `options.token-env` (if set) →
  `CLOUDFLARE_WORKERS_TOKEN` → `CLOUDFLARE_API_TOKEN`
- **`cloudflare-pages`**: `options.token-env` (if set) →
  `CLOUDFLARE_PAGES_TOKEN` → `CLOUDFLARE_API_TOKEN`

Set narrowly scoped per-service tokens when isolating permissions across R2,
Workers, and Pages, or set `CLOUDFLARE_API_TOKEN` alone as a shared fallback.

## Providers

- **`cloudflare-r2`** (`bucket`) — incremental R2 object sync. Existing remote
  keys matching `immutable` are skipped; new immutable and regular objects
  upload concurrently over pooled per-thread HTTP/1.1 keep-alive connections
  (bounded by `options.workers`, default `16`, with automatic retry/backoff on
  transient `429`, `502`/`503`/`504`, and socket reset errors); new immutable
  objects receive `Cache-Control: public, max-age=31536000, immutable`; files
  listed in `last` upload strictly sequentially last in declared order
  (`Cache-Control: public, max-age=60`) and are never overwritten if any prior
  upload fails.
- **`cloudflare-workers`** (`site`) — Cloudflare Workers Static Assets via the
  Assets Upload Session API. Files are hashed locally, already-uploaded hashes
  are skipped, only missing batches upload, and the script activates atomically
  using the completion JWT.
- **`cloudflare-pages`** (`site`) — Cloudflare Pages Direct Upload. Checks
  missing asset hashes via the project upload token, uploads only missing files,
  upserts hashes, and creates the deployment with the manifest plus any
  `_headers`, `_redirects`, or `_routes.json`.
