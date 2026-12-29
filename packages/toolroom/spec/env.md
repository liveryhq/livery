# Environment layout, state.cbor, and shell emission

An `Env` is a self-contained directory (`.toolroom/` in a project root
or `<home>/envs/<name>` for named environments) referencing immutable
tool views under `<home>/tools/<name>@<version>-<short-deployment>/`.

## Directory layout

```text
<env>/
  state.cbor            # single deterministic-CBOR state file (schema = 1)
  bin/                  # present when any tool uses mode="link"
    <entry>             # symlink/launcher (POSIX) or PE32+ .exe trampoline (Windows)
```

Readers read `state.cbor` fully into memory and close the file handle
immediately (zero `mmap`). Writers write to a sibling temporary file in
`.toolroom/` and atomically replace `state.cbor` (`os.replace` /
`MoveFileExW(..., MOVEFILE_REPLACE_EXISTING)`).

## Provisioning modes (`mode_of`)

Precedence (highest first):

1. Project `[toolroom.modes]` override
2. Record `mode`
3. Kind default (`default_mode`):
   - `download`: `"path"` when deployment has `paths`, `"none"` otherwise
   - `pypi` / `npm` / `dotnet`: `"path"`
   - `system`: `"link"`

Any mode outside `link`, `path`, `none` is refused with
`EnvError(code="invalid_mode")`.

## Windows trampolines and POSIX links

- Managed filenames in `bin/` are recorded under the sorted `"links"`
  array in `state.cbor`; re-linking removes stale entries listed there
  without touching unrelated files in `bin/`.
- On POSIX, `link` mode symlinks entry points into `bin/` (falling back
  to a `#!/bin/sh` wrapper when symlinking fails).
- On Windows, `link` mode always writes a deterministic `LSHM` PE32+
  `.exe` trampoline for native executables (dispatched by host
  architecture: `windows-arm64` vs `windows-x64`) and a `.cmd` wrapper
  for `.cmd`/`.bat` scripts, never calling `os.symlink`.

## Single-file state (`state.cbor`, `STATE_SCHEMA = 1`)

Encoded with RFC 8949 Section 4.2.1 length-first deterministic CBOR so
the hot header strictly precedes `"receipts"`:

- `"fp"`: `bstr(32)` path-independent environment fingerprint computed as
  `sha256(cbor.encode({"host": host, "tools": {name: tool_fp_map}}))`
  over sorted `name`, where `tool_fp_map` carries `"kind"`, `"mode"`,
  `"version"`, plus non-default `"answered"`, `"digest"` (`bstr(32)`),
  `"entry_points"`, and `"source"` (omitted when `"store"`). Contains
  zero filesystem paths or `mtime_ns`.
- `"env"`: `{tstr: tstr}` pre-merged strictly in sorted `tool_name`
  ASCII order (later tool winning).
- `"host"`: `tstr` runtime host key.
- `"links"`: `[tstr]` sorted unique managed filenames in `bin/`.
- `"paths"`: `[tstr]` pre-merged `PATH` entries (`bin_dir` first when
  any receipt uses `mode == "link"`, followed by `mode == "path"`
  receipt `paths` deduplicated strictly in sorted `tool_name` ASCII
  order).
- `"stubs"`: optional map
  `{"digest": bstr(32), "targets": {target: {"dir": tstr, "files": [tstr], "source": tstr, "tools": [tstr]}}}`
  omitted when empty. `"digest"` is the raw 32-byte SHA-256 of
  `toolroom.lock` bytes.
- `"schema"`: `1` (`uint`).
- `"lock_sha"`: optional `bstr(32)` raw SHA-256 of `toolroom.lock` bytes.
- `"receipts"`: `{tool_name: receipt_map}`.
- `"lock_path"`: optional `tstr` resolved lock file path.
- `"config_path"`: optional `tstr` resolved config file path.

### Receipt entries (`receipts.<tool>`)

Each receipt omits empty defaults (`digest`, `tree`, `tool_dir`,
`paths`, `env`, `entry_points`, `answered`, `stamp`,
`source == "store"`):

- `tool`, `version`, `host`, `kind` (always in `KINDS`), `mode`
- `digest`: raw 32-byte CBOR `bstr` for deployment or embedded graph
  digest (displayed as `"sha256:<hex>"` in JSON output)
- `tree`: optional raw 32-byte CBOR `bstr` unpacked Strongroom
  content-tree digest from `Ensured.tree`
- `tool_dir`: absolute path to the materialised tool directory
- `paths`: directories added to `PATH` (for `path` mode)
- `env`: environment variables exported on activation (`$package`
  expanded)
- `entry_points`: sorted unique executable basenames regardless of
  `mode` (including `mode == "none"`)
- `source`: `"store"` (default, omitted in CBOR), `"host"` (when served
  via `allow-host`), or `"env"` (from the workspace language env)
- `answered`: version string reported by a host, `env`, or `system` probe
- `stamp`: `{"path": tstr, "size": uint, "mtime_ns": uint}` native
  64-bit integer file-stat identity for `host`, `env`, and `system`
  receipts

## Unified stat-stamp caching

For `source == "host"`, `source == "env"`, and `kind == "system"`:

1. If an existing receipt in `state.cbor` has matching `source`, `mode`,
   and `stamp` (`path`, `size`, `mtime_ns` matching `os.stat`), and its
   `answered` version still satisfies every active floor and constraint,
   reuse the receipt without spawning `--version` or `version_args`.
2. Otherwise probe the binary. When `allow-host` finds no qualifying
   host binary, record a note and fall back to supplying the locked
   version from the store.

## Health check (`Env.check`) and mode-exact `receipt_gap()`

For each required tool (or `lock.on_host(host)`):

1. Tool absent from lock -> error.
2. Receipt absent -> error.
3. `locked.env` vs `receipt.source == "env"` mismatch -> error.
4. `receipt.version != locked.version` -> error.
5. Stamped binary changed (`size` or `mtime_ns`) -> error.
6. For `source not in ("host", "env")`, deployment or graph digest
   mismatch against `toolroom.lock` -> `DRIFT` error.
7. Missing `receipt.tool_dir` -> error.
8. Mode-exact `receipt_gap()` (zero ambient `shutil.which()` fallback):
   - When `receipt.stamp` is set, verify the stamped file exists with
     matching `size` and `mtime_ns`.
   - `mode == "link"`: every `entry_points` basename must exist in
     `bin_dir` (accepting `.exe`/`.cmd` on Windows).
   - `mode == "path"`: every `receipt.paths` directory must exist and
     every `entry_points` basename must exist in `receipt.paths`.
   - `mode == "none"`: when unstamped, validate `find_in_env_bin` for
     `source == "env"` or `receipt.tool_dir` directory existence.
   - Verify every absolute path value in `receipt.env` exists.

## Self-cleanup and removal (`Env.remove`)

Writing `state.cbor` removes any leftover legacy `toolroom.json`,
`stubs.json`, `bin/.links.json`, and `receipts/` inside `.toolroom/`.
`Env.remove()` removes managed links listed in `state.cbor`'s `"links"`,
`state.cbor`, any leftover legacy files, and rmdirs `bin/` and
`.toolroom/` when empty. **Never** deletes cached versions under
`<home>/tools/` or objects in `<home>/store/`.

## Shell emission (`Env.emit`) and `--isolated`

Reads pre-merged `paths` and `env` from the `state.cbor` hot header:

- **Default (`isolated = False`)**:
  - POSIX: `export PATH=<shlex.quote(":".join(paths))>:"$PATH"`
  - Windows / PowerShell: `$env:PATH = '<joined with ;>' + ";" + $env:PATH`
- **Isolated (`isolated = True`)**:
  Replaces ambient `PATH` strictly with `[*paths, *system_base_paths(host, environ)]`:
  - POSIX (`linux-*`, `macos-*`): `("/usr/bin", "/bin", "/usr/sbin", "/sbin")`
  - Windows (`windows-*`): `("<SystemRoot>\\System32", "<SystemRoot>", "<SystemRoot>\\System32\\Wbem", "<SystemRoot>\\System32\\WindowsPowerShell\\v1.0")`
  - On `shell == "posix"`, Windows drive paths convert to MSYS `/c/...`.
- Environment variables emit in sorted key order in both modes.

## Vectors and conformance

Golden emission/mode vectors live in
[vectors/env.json](vectors/env.json); end-to-end lifecycle scenarios
live in [conformance/lifecycle.json](conformance/lifecycle.json).
