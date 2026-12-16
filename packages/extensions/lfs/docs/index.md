# livery-extensions-lfs

Git LFS for the workshop. A workspace turns it on by listing the
extension:

```toml
[workspace]
extensions = ["lfs"]
```

Listed, it does two things:

- The lock pins `git_lfs`, the git-lfs tool, so every machine and every
  CI job runs the same release of it without requiring a host `git-lfs`
  binary before `fm sync`.
- Every `fm sync` runs `git lfs install --local` once over the
  workspace, after it installs the tools, and then checks `git lfs
  ls-files` for any unsmudged pointers. When every tracked file is
  already materialised (for example, a local clone on a machine with
  `git-lfs` already installed), nothing else runs. When pointers remain
  (a CI checkout or a fresh clone without host `git-lfs`), an online
  sync announces the count and streams `git lfs pull` live through the
  pinned tool; an `--offline` sync skips the download with a notice. A
  failure stops the sync with git-lfs's own words. A workspace that is
  not a git checkout gets nothing.

A workspace that does not list the extension gets neither.

## Attribute lines

The extension ships no attribute line of its own: the extension that
ships a kind of file says which of them go through LFS. It ships the
lines in `content/for/lfs/root/.gitattributes`, beside its
`extension.toml`, and declares a `[for.lfs]` table there:

```toml
[for.lfs]
```

```text
*.png filter=lfs diff=lfs merge=lfs -text
```

`fm sync` composes those lines into the root `.gitattributes` while the
workspace lists `lfs`, and removes them when it stops listing it. A root
entry's `without` keeps one extension's lines out while `lfs` stays
listed:

```toml
[workspace]
extensions = [{ name = "assets", without = ["lfs"] }, "lfs"]
```
