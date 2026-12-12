# livery-extensions-pages

Pages site-hosting destination extension for the workshop. A workspace enables
it by listing `"pages"` in `[workspace] extensions` and declaring a `site`
destination with `provider = "pages"`:

```toml
[workspace]
extensions = ["docs", "pages"]

[[destinations.site]]
name = "docs"
path = "site"
provider = "pages"
environment = "github-pages"
```

On GitHub Actions, it uploads the built `site/` directory from the merge gate
job via pinned `actions/upload-pages-artifact` and deploys it in a dedicated
`pages` job via `actions/deploy-pages`. On GitLab CI, it keeps `site/` from
the merge gate job and deploys it in the `pages` job into `public/`. On Gitea,
which ships no Pages service, it refuses explicitly when a `[[destinations.site]]`
target selects `provider = "pages"` and stays inactive otherwise.
