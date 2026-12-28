# Environment layout, receipts, and shell emission

An `Env` is a self-contained directory (`.toolroom/` in a project root
or `<home>/envs/<name>` for named environments) referencing immutable
tool views under `<home>/tools/<name>@<version>-<short-deployment>/`.

## Directory layout

```text
<env>/
  toolroom.json         # schema=1 metadata: host, lock path, config path
  stubs.json            # optional stub freshness receipt
  bin/                  # present when any tool uses mode="link"
    .links.json         # manifest of managed links/trampolines
    <entry>             # symlink/hardlink (POSIX) or .exe trampoline (Windows)
  receipts/
    <tool>.json         # one ToolReceipt per provisioned tool
```

## Provisioning modes (`mode_of`)

Precedence (highest first):

1. Project `[toolroom.modes]` override
2. Record `mode`
3. Kind default (`default_mode`):
   - `download` / `archive` / `binary`: `"path"` when deployment has
     `paths`, `"none"` otherwise
   - `pypi` / `npm` / `dotnet`: `"path"`
   - `system-check`: `"none"`

Any mode outside `link`, `path`, `none` is refused.

## Links manifest and Windows trampolines

- `<env>/bin/.links.json` tracks every file owned by the linker so
  re-linking removes stale entries without deleting user files.
- On POSIX, `link` mode links entry points into `bin/`.
- On Windows, `link` mode writes a small PE `.exe` trampoline for
  script entry points so processes can execute them without `.cmd`
  argument mangling.

## Receipts (`receipts/<tool>.json`)

Each receipt is UTF-8 JSON with `schema = 1` and fields:

- `tool`, `version`, `host`, `kind`, `mode`
- `deployment`: canonical deployment digest for download kinds, or
  embedded graph digest for delegated kinds with a locked graph (`""`
  for unpinned delegated/system kinds)
- `tool_dir`: absolute path to the materialised tool directory
- `paths`: list of directories added to `PATH` (for `path` mode)
- `env`: map of environment variables exported on activation (`$package`
  expanded)
- `entry_points`: executable basenames expected to run
- `source`: `"store"` (default), `"host"` (when served via
  `allow-host`), or `"env"` (when probed from the workspace's language
  environment)
- `answered`: version string reported by a host, `env`, or
  `system-check` probe
- `stamp`: `{path, size, mtime}` file-stat identity for `host` and
  `env` receipts

## `host-allowed` stat caching

When `locked.allow_host` is true:

1. If an existing `receipts/<tool>.json` has `source == "host"` and its
   recorded `stamp` (`path`, `size`, `mtime_ns`) still matches the file
   on disk, reuse the receipt without spawning `--version`.
2. Otherwise probe `PATH` against the highest required floor (or record
   `min_version`). If it qualifies, write a `source = "host"` receipt
   with its stat stamp.
3. If the host binary is absent or below the floor, record a note and
   fall back to supplying the locked version from the store.

## Health check (`Env.check`)

For each required tool (or `lock.on_host(host)`):

1. Tool absent from lock -> error.
2. Receipt absent -> error.
3. `receipt.version != locked.version` -> error.
4. For `source != "host"`, if `locked.hosts[host]` exists and differs
   from `receipt.deployment` -> `DRIFT` error.
5. On-disk `receipt_gap`: every `receipt.paths` directory exists, every
   `receipt.entry_points` runs from `bin_dir` / `receipt.paths`, every
   absolute path value in `receipt.env` exists, and a `claims_nothing`
   receipt's binary still resolves on `PATH`.

## Removal (`Env.remove`)

Deletes `bin/`, `receipts/`, `stubs.json`, `toolroom.json` (and legacy
`toolenv.json`), and removes the environment directory itself if empty.
**Never** deletes cached versions under `<home>/tools/` or objects in
`<home>/store/`.

## Shell emission (`Env.emit`)

Collect `paths` (`bin_dir` first if any receipt uses `mode == "link"`,
then each receipt's `paths` deduplicated in sorted tool order) and `env`
(merged in sorted tool order, later tools overriding earlier ones):

- **POSIX** (`shell = "posix"`):
  - If `paths` is non-empty:
    `export PATH=<shlex.quote(":".join(paths))>:"$PATH"`
  - For each `(key, value)` in sorted key order:
    `export <key>=<shlex.quote(value)>`
- **Windows / PowerShell** (`shell = "windows"`):
  - If `paths` is non-empty:
    `$env:PATH = '<joined with ; and single quotes doubled>' + ";" + $env:PATH`
  - For each `(key, value)` in sorted key order:
    `$env:<key> = '<value with single quotes doubled>'`

## Vectors and conformance

Golden emission/mode vectors live in
[vectors/env.json](vectors/env.json); end-to-end lifecycle
scenarios live in [conformance/lifecycle.json](conformance/lifecycle.json).
