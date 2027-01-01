# Environment layout, `state.cbor`, and shell emission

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

### Wait-free reads and atomic writes

- Readers read `state.cbor` completely into memory and close the file
  handle immediately (zero persistent `mmap` / `CreateFileMapping`). On
  Windows, native implementations open with
  `FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE`.
- Writers write to a sibling temporary file in `<env>/` and atomically
  replace `state.cbor` (`os.replace` /
  `MoveFileExW(..., MOVEFILE_REPLACE_EXISTING)`), skipping the write
  when serialized bytes already match.

## Provisioning modes (`mode_of`)

Precedence (highest first):

1. Project `[toolroom.modes]` override
2. Record `mode`
3. Kind default (`default_mode`):
   - `download`: `"path"` when deployment has `paths`, `"none"` otherwise
   - `pypi` / `npm` / `dotnet`: `"path"`
   - `system` (and `source == "host"` via `allow-host`): `"link"`

Any mode outside `link`, `path`, `none` (or any mode other than `none`
on an `extends` overlay) is refused with `EnvError(code="invalid_mode")`.

## Composite `extends` sysroot views

When one or more active tools declare `extends = "<base>"`:

- Each `extends` component unpacks and caches its verified content tree
  in `<home>/store` without materialising a standalone directory under
  `<home>/tools/`.
- `Store.overlay_ensured(base, overlays)` merges the overlays' Strongroom
  `SRT1`/`SRP1` trees onto `<base>`'s tree in sorted overlay-name order
  (recursively merging directories and overwriting colliding leaf files)
  and materialises a single read-only composite view at
  `<home>/tools/<base>@<version>-<short-composite>/`.
- `<base>`'s receipt records its own locked deployment `digest`, the
  merged Strongroom `tree`, and the composite `tool_dir`; each overlay's
  receipt records `mode == "none"`, its own locked deployment `digest`,
  its standalone `tree`, and the shared composite `tool_dir`. Root leases
  record the active `view` directory basename so `Home.gc()` retains active
  composite views and reaps superseded ones.

## Windows `LSHM` trampolines and POSIX links

- Managed filenames in `bin/` are recorded under the sorted `"links"`
  array in `state.cbor`; re-linking removes stale entries listed there
  without touching unrelated files in `bin/`.
- On POSIX, `link` mode symlinks entry points into `bin/` (falling back
  to a `#!/bin/sh` wrapper when symlinking fails).
- On Windows, `link` mode unconditionally writes a deterministic `LSHM`
  PE32+ `.exe` trampoline for native executables (never calling
  `os.symlink`, even under Developer Mode) and a `.cmd` wrapper for
  `.cmd`/`.bat` scripts.
  - Architecture dispatch selects the embedded stub binary:
    `_trampoline_arm64.exe` for `windows-arm64` (`arm64` / `aarch64`)
    and `_trampoline_x64.exe` for `windows-x64` (`x64` / `amd64` /
    `x86_64`).
  - Binary trailer layout appended after the PE32+ image:

    ```text
    [PE32+ image]
    [UTF-8 target path][NUL][UTF-8 quoted command-line prefix]
    [uint32_le payload_byte_length]
    [4-byte magic: b"LSHM"]
    ```

  - Executing via `CreateProcessW` preserves `GetModuleFileNameW(NULL)`
    pointing at the real tool directory and passes the caller's raw
    command-line tail byte-for-byte unchanged without `cmd.exe`
    escaping `^`, `%VAR%`, `&`, or quotes.

## Single-file state (`state.cbor`, `STATE_SCHEMA = 1`)

Encoded with RFC 8949 Section 4.2.1 length-first deterministic CBOR so
the entire hot header strictly precedes `"receipts"`:

| Order | Key | Len | CBOR Type | Semantics |
| --- | --- | --- | --- | --- |
| 1 | `"fp"` | 2 | `bstr(32)` | Path-independent environment fingerprint (see below). |
| 2 | `"env"` | 3 | `{tstr: tstr}` | Pre-merged env vars folded strictly in sorted `tool_name` ASCII order (later tool winning, keys sorted). |
| 3 | `"host"` | 4 | `tstr` | Runtime host key. |
| 4 | `"links"` | 5 | `[tstr]` | Sorted unique managed filenames in `bin/`. |
| 5 | `"paths"` | 5 | `[tstr]` | Pre-merged `PATH` entries (`bin_dir` first when any receipt uses `mode == "link"`, then `mode == "path"` receipt `paths` deduplicated strictly in sorted `tool_name` ASCII order). |
| 6 | `"stubs"` | 5 | `map` (optional) | Target-keyed stub freshness state (see [stubs.md](stubs.md)); omitted when empty. `stubs.digest` is raw `bstr(32)`. |
| 7 | `"schema"` | 6 | `uint` | Always `1`. |
| 8 | `"lock_sha"` | 8 | `bstr(32)` (optional) | Raw 32-byte SHA-256 of `toolroom.lock` bytes. |
| 9 | `"receipts"` | 8 | `{tstr: map}` | Per-tool receipts keyed by sorted `tool_name`. |
| 10 | `"lock_path"` | 9 | `tstr` (optional) | Resolved lock file path. |
| 11 | `"config_path"` | 11 | `tstr` (optional) | Resolved config file path. |

All SHA-256 digests stored in `state.cbor` (`fp`, `lock_sha`,
`stubs.digest`, `receipt.digest`, `receipt.tree`) are raw 32-byte CBOR
`bstr(32)` values on disk and render as `"sha256:<64hex>"` in JSON
output (`toolroom status --json`).

### Environment fingerprint (`Env.fingerprint()`)

`Env.fingerprint()` returns the raw 32-byte `"fp"` value from
`state.cbor` (or `None` when absent). It is computed as:

```text
sha256(cbor.encode({"host": host, "tools": {name: tool_fp_map}}))
```

where `name` is sorted in ASCII order and `tool_fp_map` contains:

- Always: `"kind"`, `"mode"`, `"version"`
- When non-default: `"answered"`, `"digest"` (`bstr(32)`),
  `"entry_points"` (sorted unique basenames), and `"source"` (omitted
  when `"store"`).

The fingerprint contains zero filesystem paths and zero `mtime_ns`
values, so two checkouts provisioning the same locked environment on the
same host produce identical `fp` bytes.

### Receipt entries (`receipts.<tool>`)

Each receipt omits empty defaults (`digest`, `tree`, `tool_dir`,
`paths`, `env`, `entry_points`, `answered`, `stamp`,
`source == "store"`):

- `tool`, `version`, `host`, `kind` (always in `KINDS`), `mode`
- `digest`: raw 32-byte CBOR `bstr(32)` for deployment or embedded graph
  digest
- `tree`: optional raw 32-byte CBOR `bstr(32)` unpacked strongroom
  content-tree digest from `Ensured.tree`
- `tool_dir`: absolute path to the materialised tool directory
- `paths`: directories added to `PATH` (populated when `mode == "path"`)
- `env`: environment variables exported on activation (`$package`
  expanded), sorted by key
- `entry_points`: sorted unique executable basenames, always populated
  regardless of `mode` (including `mode == "none"`)
- `source`: `"store"` (default, omitted in CBOR), `"host"` (when served
  via `allow-host`), or `"env"` (from the workspace language env)
- `answered`: version string reported by a host, `env`, or `system`
  probe
- `stamp`: `{"path": tstr, "size": uint, "mtime_ns": uint}` with native
  non-negative integers (booleans rejected) for `host`, `env`, and
  `system` receipts

## Probing and unified stat-stamp caching

When probing `PATH` for `kind == "system"` or `allow-host`:

- `env.bin_dir` is excluded (`exclude_path_dirs = (self.bin_dir,)`) so
  probing never self-matches links already placed in `.toolroom/bin/`.
- Candidate executable names are tried in precedence order: `name`,
  hyphenated `name` (when underscored), `package`, and declared
  `entry_points`.
- Unified `_fresh_cached_receipt` caching applies across
  `source == "host"`, `source == "env"`, and `kind == "system"`:
  1. If an existing receipt in `state.cbor` matches `expected_source`,
     `expected_mode`, and `stamp` (`path`, `size`, `mtime_ns` equal to
     `os.stat`), and for `source == "env"` `stamped.parent == env_bin`
     and `receipt.version == expected_version`, and `answered` still
     satisfies every active `min_version` floor and constraint, reuse
     the receipt without spawning `--version` or `version_args`.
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
   - `mode == "link"`: every `entry_points` basename must exist as a
     file in `bin_dir` (checking `name`, `name.exe`, `name.cmd` on
     Windows when `name` has no suffix).
   - `mode == "path"`: every `receipt.paths` directory must exist and
     every `entry_points` basename must exist in `receipt.paths`.
   - `mode == "none"` with `stamp is None`: validate `find_in_env_bin`
     for `source == "env"` or `receipt.tool_dir` directory existence.
   - Verify every absolute path value in `receipt.env` exists.

## Self-cleanup and removal (`Env.remove`)

Writing `state.cbor` removes any leftover legacy `toolroom.json`,
`stubs.json`, `bin/.links.json`, and `receipts/` inside `<env>/`.
`Env.remove()` removes managed links listed in `state.cbor`'s `"links"`,
`state.cbor`, any leftover legacy files, and rmdirs `bin/` and `<env>/`
when empty. **Never** deletes cached versions under `<home>/tools/` or
objects in `<home>/store/`.

## Shell emission (`Env.emit`), `--isolated`, and helper binaries

Reads pre-merged `paths` and `env` from the `state.cbor` hot header:

- **Default (`isolated = False`)**:
  - `shell == "posix"`: `export PATH=<shlex.quote(":".join(paths))>:"$PATH"`
  - `shell == "windows"`: `$env:PATH = '<joined with ;>' + ";" + $env:PATH`
- **Isolated (`isolated = True`)**:
  Replaces ambient `PATH` strictly with
  `[*paths, *system_base_paths(host, environ)]`:
  - POSIX (`linux-*`, `macos-*`): `("/usr/bin", "/bin", "/usr/sbin", "/sbin")`
  - Windows (`windows-*`):
    `("<SystemRoot>\\System32", "<SystemRoot>", "<SystemRoot>\\System32\\Wbem", "<SystemRoot>\\System32\\WindowsPowerShell\\v1.0")`
    (defaulting `SystemRoot` to `C:\Windows`).
  - `shell == "posix"`: `export PATH=<shlex.quote(":".join(full_paths))>`
  - `shell == "windows"`: `$env:PATH = '<joined with ;>'`
- **MSYS path conversion**: when `shell == "posix"`, Windows drive paths
  (`C:\foo` or `C:/foo` or `C:`) convert via `_posix_path_entry` to
  MSYS form (`/c/foo` or `/c`).
- Environment variables emit in sorted key order in both modes.
- **`modes.<tool> = "link"` vs `"path"` for external helpers**: in
  `link` mode (the default for `system` and `allow-host`), only
  declared `entry_points` are linked into `.toolroom/bin/`. Tools that
  shell out to sibling external helpers discovered via `PATH` (for
  example `docker-credential-*` credential helpers living beside
  `docker`) will not find those helpers under `--isolated` unless the
  helpers are declared or the tool is configured with
  `modes.<tool> = "path"` to put its directory on `PATH`.
- **Planned project env (`[toolroom.env]` and `TOOLROOM_ENV`)**:
  static project-level `[toolroom.env]` (including `PATH` overrides)
  and runtime-only `.env` loading via `TOOLROOM_ENV` are planned
  additions layered with precedence:
  tool record `env` -> `[toolroom.env]` -> `.env` -> `workshop`
  overlays. They are not persisted into `state.cbor` receipts or
  `toolroom.lock`.

## Status inspection (`toolroom status`)

```text
toolroom status [target] [--json]
```

Inspects `<target>` (default `.toolroom`, or a named environment under
`<home>/envs/<name>`):

- Default text output prints `env`, `schema`, `host`, `fp`
  (`sha256:<hex>`), `lock_sha` (`sha256:<hex>`), `lock_path`,
  `config_path`, `paths`, `links`, `stubs` target names, and each tool
  as `<name>@<version> (<kind>, <mode>, <source>)`.
- `--json` prints deterministic sorted JSON with every raw 32-byte CBOR
  digest (`fp`, `lock_sha`, `stubs.digest`, `receipt.digest`,
  `receipt.tree`) rendered as `"sha256:<64hex>"`.

## Vectors and conformance

Golden emission/mode vectors live in
[vectors/env.json](vectors/env.json); end-to-end lifecycle scenarios
live in [conformance/lifecycle.json](conformance/lifecycle.json).
