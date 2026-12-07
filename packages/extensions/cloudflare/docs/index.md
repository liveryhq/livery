# livery-extensions-cloudflare

Cloudflare publishing destination extension for the workshop. Enable it by
listing `"cloudflare"` in `[workspace] extensions` and declaring targets in
`workshop.toml`:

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
```

The extension declares one scoped credential (`CLOUDFLARE_API_TOKEN`, managed
through `fm credential.status` and `fm credential.setup cloudflare`) and
publishes in a dedicated Tier-1 isolated merge job (`python3 -I -m
livery.extensions.cloudflare._entry`) using only Python's standard library.

For `[[cloudflare.r2]]` targets:

- Existing remote keys matching `immutable` are skipped on subsequent publishes.
- New immutable objects upload with `Cache-Control: public, max-age=31536000,
  immutable`.
- Files listed in `last` upload strictly last in declared order (with
  `Cache-Control: public, max-age=60`), and are never overwritten if any prior
  upload fails.
