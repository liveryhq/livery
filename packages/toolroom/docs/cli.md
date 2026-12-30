# The `toolroom` CLI

`livery-toolroom` ships a standalone `toolroom` command that manages
pinned tool environments without `livery-footman` or `livery-workshop`.
Every environment shares one machine-wide cache under the toolroom home
directory, so bringing up or tearing down an environment links cached views
instead of re-downloading archives.

## Configuration (`toolroom.toml`)

A standalone project declares its tool requirements in `toolroom.toml` at
the project root (or in `workshop.toml` when managed by the workshop; when
both exist in the same directory, `toolroom` refuses rather than choosing
silently). Pass `--config <path>` to read an explicit file.

```toml
[toolroom]
requires = ["ruff>=0.14", "ty>=0.0.1"]
hosts = ["linux-x64", "macos-arm64", "windows-x64"]
index = "https://tools.livery.sh"
records = "records"
overrides = ["custom-tool"]
sources = ["/mirrors/tools/store"]
host-allowed = ["git"]

[toolroom.modes]
ruff = "path"
```

Every key under `[toolroom]`:

| Key | Purpose |
| --- | --- |
| `requires` | Tool requirements (`name`, `name>=floor`, `name@scope`, `name?`) |
| `hosts` | Target hosts or platforms locked in `toolroom.lock` |
| `index` | Catalogue URL or local directory (defaults to the published index) |
| `index-key` | Pinned Ed25519 root public key (`ed25519:<base64>`) verifying `pointer.cbor` / `keys.cbor` (defaults to the published index's key) |
| `records` | Local directory of `.jsonl` tool records layered over `index` |
| `overrides` | Tools allowed to replace matching names from `index` |
| `sources` | Local or HTTP strongroom mirrors consulted before origin URLs |
| `host-allowed` | Tools permitted to use a qualifying copy already on `PATH` |
| `exclude-newer` | Supply-chain cooldown or UTC cutoff ignoring newer releases when locking (`30d`, `4w`, `72h`, `2026-11-01`, or RFC 3339 timestamp) |
| `modes` | Per-tool provisioning mode (`link`, `path`, or `none`) |

## Global options

- `--home <dir>`: override the machine-wide toolroom home directory (resolved
  via `.resolve()`, falling back to `TOOLROOM_HOME`, then
  `$XDG_DATA_HOME/toolroom` / `~/.local/share/toolroom` on Linux and macOS,
  or `%LOCALAPPDATA%\toolroom` on Windows). For `fm`, `FOOTMAN_DATA_DIR`
  redirects to `<FOOTMAN_DATA_DIR>/toolroom` only when explicitly set and
  `TOOLROOM_HOME` is unset.
- `--version`: print the installed `toolroom` version.

## Commands

### `toolroom lock [dir]`

Resolve `[toolroom] requires` against the catalogue and write
`toolroom.lock` in `dir` (default: current directory).

```bash
toolroom lock
toolroom lock --platform linux-x64 --platform macos-arm64 --relock
```

Options:

- `--config <path>`: read `[toolroom]` from an explicit file.
- `--index <source>`: override `[toolroom] index`.
- `--records <path>`: override `[toolroom] records`.
- `--exclude-newer <value>`: override `[toolroom] exclude-newer` (e.g.
  `30d`, `4w`, `72h`, `2026-11-01`, or an RFC 3339 timestamp).
- `--platform <token>`: restrict target hosts (repeatable or
  comma-separated).
- `--relock`: ignore existing pins in `toolroom.lock` and resolve newest
  eligible versions.
- `--relock-graph <tool>`: re-resolve the delegated dependency graph for
  `tool` while preserving standing kept graphs for other tools (standing
  kept graphs are also preserved under `--no-graphs` and `--offline`).
  Graph resolution provisions `uv`/`python`/`node`/`bun` through
  `with_graphs` and surfaces trimmed resolver `stderr` on failure.
- `--offline`: read only cached store objects without touching the network.
- `--no-graphs`: skip resolving delegated `pypi` and `npm` dependency
  graphs while preserving standing kept graphs.

### `toolroom create [path]`

Materialise every tool locked for this host into `path` (default:
`.toolroom`), or into `<home>/envs/<name>` with `--name <name>`.

```bash
toolroom create
toolroom create --name alt --lock other/toolroom.lock
```

Options:

- `--name <name>`: create or refresh a named environment under `<home>/envs/`.
- `--lock <path>`: read an explicit `toolroom.lock`.
- `--config <path>`: read `[toolroom]` from an explicit file.
- `--offline`: install only from cached store objects and local sources.

### `toolroom env [target]`

Print shell statements that prepend the environment's directories to `PATH`
and export tool environment variables. `target` is a directory path or a
named environment (default: `.toolroom`). Fails closed with
`EnvError(code="env_not_found")` when `state.cbor` is missing. Pass
`--isolated` to replace ambient `PATH` with toolroom paths plus minimal
system base paths.

```bash
eval "$(toolroom env --shell posix)"
eval "$(toolroom env --shell posix --isolated)"
```

```powershell
toolroom env --shell windows | Invoke-Expression
```

### `toolroom status [target] [--json]`

Display an environment's `.toolroom/state.cbor` as a human summary, or
deterministic JSON (rendering raw 32-byte CBOR digests as `sha256:<hex>`).

```bash
toolroom status
toolroom status --json
```

### `toolroom list`

List every named environment under `<home>/envs/` with its path and locked
tools.

```bash
toolroom list
```

### `toolroom check [target]`

Verify every receipt in `target` (default: `.toolroom`) against its lock
file and on-disk files. Exits `0` when every tool matches, `1` on drift
or missing artifacts. Pass `--lock <path>` to check against a specific
lock file.

### `toolroom audit [dir]`

Report lag against the catalogue's latest non-yanked version, yank
status, and recorded verification method (`attestation`, `cosign`,
`minisign`, `checksum`, or `pin-on-first-sight`) for each tool in
`toolroom.lock`.

```bash
toolroom audit
toolroom audit --strict
```

Options:

- `--lock <path>`: read an explicit `toolroom.lock`.
- `--config <path>`: read `[toolroom]` from an explicit file.
- `--index <source>`: override `[toolroom] index`.
- `--records <path>`: override `[toolroom] records`.
- `--offline`: read only cached store objects without touching the network.
- `--strict`: exit `1` when any locked tool is behind, yanked, or unlisted.

### `toolroom remove [target]`

Delete an environment's managed `bin/` links, `state.cbor`, and any
leftover legacy files. Cached tool versions under `<home>/tools/` stay
intact so recreating the environment is instant.

### `toolroom run [--isolated] [target] -- <cmd...>`

Run `<cmd...>` with `target` (default: `.toolroom`) activated on `PATH`
and its environment variables applied, exiting with the command's status
code. Fails closed with `EnvError(code="env_not_found")` when
`state.cbor` is missing. Pass `--isolated` to replace ambient `PATH`
with toolroom paths plus minimal system base paths.

The CLI catches `StrongroomError` alongside `ToolroomError` and prints
concise error messages without Python tracebacks.

```bash
toolroom run -- ruff --version
toolroom run --isolated -- ruff --version
toolroom run alt -- ruff --version
```
