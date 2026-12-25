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
`refs/workshop/observatory/index` (failing open cleanly on read-only runs).
`fm observatory.build` compiles a stateless static viewer with zero baked
repository telemetry — any public or private repository can be inspected live
via `?repo=owner/name` (and optional `?forge=` / `?url=` for GitLab or Gitea):

- **Public repositories** load anonymously from `raw.githubusercontent.com`
  (zero API rate-limit cost) or the forge's raw file endpoint.
- **Private repositories** prompt the viewer to sign in, then read
  `refs/workshop/observatory/index` directly from the forge API using the
  signed-in user's permissions (clearing in-memory data immediately on sign
  out).
- **Local preview** via `fm observatory.serve` embeds a local snapshot on
  `127.0.0.1` for offline inspection.

## Perfetto CI traces

When `[ci] profile = true` is set in `workshop.toml`, each CI job pushes its
Chrome Trace Event JSON (`trace.json`) to
`refs/workshop-trace/run/<run_id>/<leg>`. `fm observatory.index` records the
available trace ref names in `index.json`, and Observatory's **Traces** tab
lists recent runs and opens either an individual leg or a full-run assembled
timeline inside the embedded **Perfetto UI**
(`https://ui.perfetto.dev/#!/?mode=embedded`) over `postMessage` — working for
public, private, and self-hosted repositories alike without sending credentials
to Perfetto.

## Browser sign-in

Maintainers and private-repository viewers can sign in from the dashboard to
load private indexes, dispatch workflows, and manage degraded CI runners
(`LIVERY_SKIP_RUNNERS`). Configure `[observatory] oauth-client-id` in
`workshop.toml`:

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
  `/api/oauth/token` using `GITHUB_OAUTH_CLIENT_SECRET`. Grant **Contents:
  Read-only** on the GitHub App to view private repositories, plus **Variables:
  Read and write** to manage degraded CI runners.
- **Fallback without OAuth:** leaving `oauth-client-id` unset opens a manual
  access token drawer in the browser.
