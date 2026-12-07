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

The extension declares one scoped credential (`CLOUDFLARE_API_TOKEN`, managed
through `fm credential.status` and `fm credential.setup cloudflare`) and
publishes in a dedicated Tier-1 isolated merge job (`python3 -I -m
livery.extensions.cloudflare._entry`) using only Python's standard library.

## Targets

- **`[[cloudflare.r2]]`** — incremental R2 object sync. Existing remote keys
  matching `immutable` are skipped; new immutable objects receive
  `Cache-Control: public, max-age=31536000, immutable`; files listed in `last`
  upload strictly last in declared order (`Cache-Control: public, max-age=60`)
  and are never overwritten if any prior upload fails.
- **`[[cloudflare.workers]]`** — Cloudflare Workers Static Assets via the
  Assets Upload Session API. Files are hashed locally, already-uploaded hashes
  are skipped, only missing batches upload, and the script activates atomically
  using the completion JWT.
- **`[[cloudflare.pages]]`** — Cloudflare Pages Direct Upload. Checks missing
  asset hashes via the project upload token, uploads only missing files,
  upserts hashes, and creates the deployment with the manifest plus any
  `_headers`, `_redirects`, or `_routes.json`.
