# livery-extensions-pages

Pages site-hosting destination extension for the workshop. A workspace enables
it by listing `"pages"` in `[workspace] extensions` and optionally configuring
`[pages]`:

```toml
[workspace]
extensions = ["docs", "pages"]

[pages]
path = "site"
environment = "github-pages"
```

On GitHub Actions, it uploads the built `site/` directory from the merge gate
job via pinned `actions/upload-pages-artifact` and deploys it in a dedicated
`pages` job via `actions/deploy-pages`. On GitLab CI, it keeps `site/` from
the merge gate job and deploys it in the `pages` job into `public/`. On Gitea,
which ships no Pages service, it refuses explicitly when Pages publishing is
requested and stays inactive when `[docs] publish` selects another destination.
