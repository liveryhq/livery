# livery-extensions-observatory

Live project observatory for a workshop repository: builds a self-contained
static web dashboard inspecting recent pull-request runs, individual parallel
runner shards and timings, merge queue state, paid-tier runner cost savings,
coverage health, and periodic safety-net schedules.

Enable `"observatory"` in `[workspace] extensions` and optionally publish the
generated static bundle through any `[[destinations.site]]` provider:

```toml
[workspace]
extensions = ["python", "queue", "cloudflare", "observatory"]

[[destinations.site]]
name = "observatory"
provider = "cloudflare-workers"
path = ".workshop/observatory/dist"
build-task = "observatory.build"

[destinations.site.options]
script = "observatory-livery-sh"
```

When mounted, the `gate` job also updates a rolling `index.json` on
`refs/workshop/observatory/index` (failing open cleanly on read-only runs) so
deployed static dashboards can refresh directly from `raw.githubusercontent.com`
without consuming anonymous REST API rate limits.
