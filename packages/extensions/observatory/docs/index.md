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

## Browser sign-in

Maintainers can sign in from the dashboard to dispatch workflows and manage
degraded CI runners (`LIVERY_SKIP_RUNNERS`). Configure
`[observatory] oauth-client-id` in `workshop.toml`:

- **GitLab & Gitea (static PKCE, no backend):** register a public
  (non-confidential) OAuth application on your forge with your Observatory URL
  as the redirect URI. Observatory runs the standard OAuth 2.0 Authorization
  Code + PKCE (`S256`) flow directly from the browser against `/oauth/token`
  (GitLab) or `/login/oauth/access_token` (Gitea) with no client secret and no
  Worker. On self-hosted Gitea, enable `[cors]` in `app.ini` when Observatory
  is hosted on a different origin.
- **GitHub & GitHub Enterprise Server (Cloudflare Worker):** GitHub does not
  allow browser CORS or secretless PKCE on `/login/oauth/access_token`, so
  `fm observatory.build` emits `_worker.js` to exchange the callback `code` at
  `/api/oauth/token` using `GITHUB_OAUTH_CLIENT_SECRET`.
- **Fallback without OAuth:** leaving `oauth-client-id` unset opens a manual
  access token drawer in the browser.
