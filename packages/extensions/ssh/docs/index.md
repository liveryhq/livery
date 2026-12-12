# livery-extensions-ssh

SSH static-site destination extension for the workshop. Enable it by listing
`"ssh"` in `[workspace] extensions` and declaring one or more targets under
`[[destinations.site]]` with `provider = "ssh"` in `workshop.toml`:

```toml
[workspace]
extensions = ["docs", "ssh"]

[ssh]
host = "docs.example.com"
user = "deploy"
remote-root = "/srv/docs"
known-hosts = "docs.example.com ssh-ed25519 AAAA..."
post-command = "python3 /srv/docs/generate-index.py /srv/docs"
metadata = true

[[destinations.site]]
name = "docs"
path = "site"
provider = "ssh"
```

Shared defaults under `[ssh]` may also be inherited from an organisation's
`<org>/workshop-config/config.toml` via `[defaults.ssh]`, so individual
repositories only need to declare their `[[destinations.site]]` target.

## Transport and security

- **Cross-platform pure-stdlib streaming**: local directories are packaged
  in-memory with Python's standard library `tarfile` and streamed into `ssh`
  stdin (`tar -xf -`), requiring neither `rsync` nor platform-specific `tar`
  flags on Linux, macOS, or Windows.
- **Ephemeral `0o600` private keys**: private keys read from `key-env`
  (default `SSH_DEPLOY_KEY`) accept either raw OpenSSH/PEM material or a
  base64-encoded key. Keys are written `0o600` inside a per-run temporary
  directory, cleaned up on exit, never written to `~/.ssh`, and redacted from
  all errors and output.
- **Host key verification**: `host-key-checking` defaults to `"strict"`,
  requiring `known-hosts` or `known-hosts-env` whenever a key is materialised
  from the environment. Opt into `host-key-checking = "accept-new"` to pin the
  host key via `ssh-keyscan -H` into the temporary `known_hosts` file.
- **Atomic staging swaps**: with `atomic = true` (the default), the archive
  unpacks into a sibling staging directory and swaps into place only after the
  transfer exits zero.
- **Lodge isolation**: under `[enforced.deploy] mode = "local"`, `provider = "ssh"`
  targets route automatically to core's built-in `local-folder` sink without
  SSH credentials or network access.
