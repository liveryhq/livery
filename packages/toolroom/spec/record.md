# Tool records (`.jsonl`) and deployment resolution

A tool record is a UTF-8 JSON Lines file named `<tool>.jsonl`, using
`snake_case` keys throughout. It holds the tool's metadata, version
history, per-host artifact deployments, and optional CLI surface deltas.

## Line kinds

1. **Line 1: Tool axis**: one JSON object with `name`, `description`,
   `kind`, `min_version`, `hosts`, and optional `extends`, `argv`, `package`,
   `runtime`, `mode`, `version_args`, `prime`, `verify`,
   `allowed_origins`, `layout`, and `host_layouts`.
2. **Version lines**: one JSON object per version in ascending
   `version_key` order, carrying `version`, `date`, `artifacts`, and
   optional `published_at` (strict 20-byte ASCII RFC 3339 UTC `Z`
   timestamp), `yanked` (non-empty reason string), `provenance`
   (ingestion verification record), `layout`, `host_layouts`, and `read`
   (`platforms`, `extractor`, optional `help`). Each `artifacts` entry
   maps a host key to either `{url, sha256, libc?, min_glibc?}` for a
   single archive/file or
   `{components: [{url, sha256, root?}, ...], libc?, min_glibc?}` for an
   ordered multi-archive overlay.
3. **Statement lines** (optional, under a version line with `read`):
   incremental CLI surface changes (option additions/updates, verb
   updates, `gone` withdrawals, and platform `absent` records).

## Closed sets: kinds, runtimes, installers, modes, hosts, and verification

- `KINDS` (5): `download`, `pypi`, `npm`, `dotnet`, `system`.
- `DOWNLOAD_KINDS`: `download`.
- `RUNTIMES` (4, language VMs only): `python`, `node`, `bun`, `dotnet`.
  - `runtime_of("pypi") == "python"`
  - `runtime_of("npm") == record.runtime or "node"` (only `node` or
    `bun` allowed on `npm` records)
  - `runtime_of("dotnet") == "dotnet"`
  - `runtime_of("download") == ""`, `runtime_of("system") == ""`
- `installer_of(listed)`: `"uv"` for `kind == "pypi"`, `""` for all
  other kinds.
- `MODES`: `link`, `path`, `none`.
- `FORMATS`: `zip`, `tar`, `file`.
- `TAR_SUFFIXES`: `.tar.gz`, `.tgz`, `.tar.xz`, `.tar.bz2`, `.tar.zst`,
  `.tzst`. `ARCHIVE_SUFFIXES`: `(*TAR_SUFFIXES, ".zip")`.
- `ARCHES`: `x64`, `arm64`.
- `PLATFORMS`: `windows`, `macos`, `linux`.
- `HOSTS` (8 closed keys, ASCII-sorted):
  `linux-arm64`, `linux-arm64-musl`, `linux-x64`, `linux-x64-musl`,
  `macos-arm64`, `macos-x64`, `windows-arm64`, `windows-x64`.
- `DEFAULT_HOSTS` (6 standard keys):
  `linux-arm64`, `linux-x64`, `macos-arm64`, `macos-x64`,
  `windows-arm64`, `windows-x64`.
- `LIBCS`: `static`, `glibc`, `musl`.
- `VERIFY_METHODS`: `attestation`, `cosign`, `minisign`, `checksum`,
  `pin-on-first-sight`.

Runtime `host_key()` checks explicit `--host`, then `TOOLROOM_HOST`,
then OS/architecture detection. On Linux it probes architectural glibc
dynamic loaders (`GLIBC_LOADERS`):

- `x64`: `/lib64/ld-linux-x86-64.so.2`,
  `/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2`
- `arm64`: `/lib/ld-linux-aarch64.so.1`,
  `/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1`

If any loader exists, the host is `linux-<arch>`; otherwise
`linux-<arch>-musl`. Probing the dynamic loader ensures a static-musl
executable detects glibc hosts accurately.

## Trust anchors and release metadata

- `argv`: optional non-empty list of non-empty strings declaring the
  base command prefix for the tool (omitted when equal to the default
  `(name.replace("_", "-"),)`). Malformed values refuse with
  `RecordError(code="invalid_argv")`.
- `extends`: optional tool identifier (`^[a-z][a-z0-9_]*$`, distinct from
  `name`) allowed only on `kind == "download"` records with `mode` omitted
  or `"none"` and no `paths`, `entry_points`, or `$package` `env` values.
  Names a standalone (`extends == ""`) `kind == "download"` base tool whose
  content-addressed Strongroom tree this component overlays at the exact
  same locked version. Violations refuse with
  `RecordError(code="invalid_extends")`.
- `verify`: optional tool-level object declaring the upstream
  verification rule enforced by the registry at ingestion time. Must
  carry `method` in `VERIFY_METHODS`.
- `allowed_origins`: optional list of `https://` URL prefixes (no
  credentials, query, or fragment). When present, every artifact URL on
  every version must use `https://` and match one of these prefixes on
  an exact host and path-segment boundary.
- `published_at`: optional exact 20-byte ASCII RFC 3339 UTC `Z`
  timestamp (`YYYY-MM-DDTHH:MM:SSZ`) recording when the version was
  published or admitted. Offsets, fractional seconds, and lowercase
  `t`/`z` are refused (`invalid_timestamp`).
- `version_args`: optional list of non-empty strings allowed only on
  `kind == "system"` records, overriding the default `("--version",)`
  probe arguments. Refused with `invalid_version_args` on any other
  kind or when any entry is empty.
- `yanked`: optional non-empty reason string. Lock resolution skips
  yanked versions and upgrades off kept yanked versions automatically;
  if every matching version is yanked, resolution refuses naming the
  yank reason.
- `OPTION_NAME_RE`: every option name in CLI surface statement lines
  MUST match `^[A-Za-z_][A-Za-z0-9_]*$`; invalid option names are
  refused on load with `RecordError(code="invalid_surface")`.
- `provenance`: optional object recording the ingestion verification
  evidence for the version (if `method` is present, it must be in
  `VERIFY_METHODS`).

## Four-layer layout inheritance and `{version}` templates

A deployment for `(tool, version, host)` resolves each layout field
through four layers, most specific winning:

1. Tool `layout`
2. Tool `host_layouts[host]`
3. Version `layout`
4. Version `host_layouts[host]`

Layout keys (`LAYOUT_KEYS`): `root`, `file`, `format` (`zip`, `tar`,
`file`), `entry_points`, `executables`, `paths`, `env`, `shims`,
`rename`, `exclude`.

- `{version}` (`VERSION_VAR`) in layout `root` and `Component.root` is
  substituted with the concrete version string during `resolve()`.
- `$package` (`PACKAGE_VAR`) in `env` values is preserved verbatim in
  `Deployment` and expanded to the install root during installation and
  materialisation.
- `executables` lists install-relative paths of internal helper
  binaries (for example `<sysroot>/lib/rustlib/<target>/bin/rust-lld`)
  that retain the executable mode bit (`0o555`) inside the materialised
  tool view without being linked into `.toolroom/bin/`. Empty
  `executables` is omitted from canonical `Deployment` JSON/CBOR.
- `rename` maps install-relative source paths to install-relative
  destination paths (neither empty, absolute, nor containing `..`),
  applied after unpacking and before shims, entry-point checks, and mode
  annotation. Empty `rename` is omitted from canonical `Deployment`
  JSON/CBOR.
- Multi-archive overlays (`components`) unpack each `{url, sha256, root?}`
  archive in declared order, hoisting its optional `root` (`{version}`
  substituted) and deterministically directory-merging the trees into a
  single content-addressed strongroom tree before `exclude`, `rename`,
  `shims`, and mode annotation run. Empty `components` is omitted from
  canonical `Deployment` JSON/CBOR.

Rules:

- A more specific layer MUST NOT restate a field with the exact value it
  already inherits from a less specific layer (refused as redundant).
- Every host of every version MUST resolve to a complete deployment:
  - For an `extends` overlay, `paths`, `entry_points`, and `$package`
    `env` values must all be empty (the overlay merges into its base
    tool's view).
  - For standalone `mode == "none"`, at least one of `paths`,
    `entry_points`, or an `env` value referencing `$package` must exist.
  - Otherwise, at least one `entry_point` must be declared, and if
    `entry_points` is non-empty, `paths` must also be declared.

## Immutable tool views and symlinked entry-point targets

Materialised `download` tool views are strictly read-only
(`writable=False` in `strongroom`): files carry `0o444`/`0o555` and
directories are sealed to `0o555` (`drop_view` restores `0o700` before
`rmdir`). No tool may modify existing files or create new files inside
its own `tool_dir` view.

On POSIX, mode annotation preserves executable bits on in-tree symlink
targets:

1. `_resolved_executables(deployment, into)` starts from declared
   `(*deployment.entry_points, *deployment.executables)`. For each
   entry that is a symlink, it resolves the target and appends the
   relative POSIX path when the target is a regular file strictly inside
   `into`.
2. `_annotate_modes(executables, into)` skips symlinks and preserves
   the executable bit only for regular files in that resolved set,
   stripping `0o111` from every other regular file so archive extraction
   produces one deterministic tree digest across platforms. On Windows
   both steps are no-ops for mode bits.

## Config-isolated delegated resolution and installs

Delegated tools isolate resolution and installation from user and
system dotfiles so lock graphs and store installs are reproducible:

- **`pypi` (`uv`)**: every `uv` invocation (`uv pip compile`, `uv venv`,
  `uv pip install`, `uv tool install`) passes `--no-config` and
  `--no-python-downloads`.
- **`npm` / `bun`**: `npm_isolation_env(where)` creates empty
  `.npmrc.user` and `.npmrc.global` files under `where` and sets
  `NPM_CONFIG_USERCONFIG`, `NPM_CONFIG_GLOBALCONFIG`, and
  `NPM_CONFIG_UPDATE_NOTIFIER=false`. For `bun-lock` graphs,
  `exclude_newer` is passed as `--minimum-release-age=<seconds>` during
  resolution, and locked installs run with `--frozen-lockfile
  --ignore-scripts`.
- **`dotnet`**: `dotnet tool install` runs with `cwd=tool_dir`,
  `--configfile <tool_dir>/NuGet.Config` containing a minimal
  `nuget.org`-only source (`<clear />` plus
  `https://api.nuget.org/v3/index.json`), `DOTNET_ROOT`,
  `DOTNET_CLI_HOME=<tool_dir>`, `DOTNET_NOLOGO=1`,
  `DOTNET_CLI_TELEMETRY_OPTOUT=1`, and
  `DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1`.

## Linux ELF ABI inspection (`libc` and `min_glibc`)

`inspect_elf(source)` is a pure-stdlib 64-bit little-endian ELF parser
returning `ElfAbi(libc, interpreter, min_glibc)` or `None`:

1. Returns `None` for any non-ELF input, including `#!` wrapper scripts,
   Mach-O, PE, relocatable object files, 32-bit or big-endian ELFs, or
   inputs shorter than 64 bytes.
2. Requires magic `\x7fELF`, `ELFCLASS64` (`2`), `ELFDATA2LSB` (`1`),
   and `e_type` in `ET_EXEC` (`2`) or `ET_DYN` (`3`).
3. Parses program headers (`PT_INTERP`, `PT_LOAD`, `PT_DYNAMIC` for
   `DT_NEEDED`, `DT_STRTAB`, `DT_STRSZ`, `DT_VERNEED`, `DT_VERNEEDNUM`)
   and section headers (`SHT_DYNAMIC`, `SHT_STRTAB`, `SHT_GNU_VERNEED`).
4. **Static and static-PIE rule:** any 64-bit ELF with no `PT_INTERP`
   and zero `DT_NEEDED` entries (including `ET_DYN` static-PIE binaries
   that carry `PT_DYNAMIC` for relocations) classifies as
   `libc = "static"` with `interpreter = ""` and `min_glibc = ""`.
5. **musl rule:** if `"musl"` appears (case-insensitive) in
   `interpreter` or any `DT_NEEDED` entry, classifies as `libc = "musl"`
   with `min_glibc = ""`.
6. **glibc rule:** otherwise classifies as `libc = "glibc"` with
   `min_glibc` set to the highest numeric `GLIBC_X.Y[.Z]` symbol version
   in `SHT_GNU_VERNEED` (falling back to `DT_VERNEED`), compared by
   right-zero-padded integer tuple.

Record validation enforces:

- `libc` (when set) must be in `LIBCS`.
- `min_glibc` (when set) requires `libc == "glibc"` and dot-separated
  ASCII digits (`invalid_abi`).
- A Linux deployment with `libc == "static"` satisfies both
  `linux-<arch>` and its `linux-<arch>-musl` peer via
  `linux_peer_host`.

## Deployment digest

A resolved `Deployment` serialises to deterministic CBOR
(`cbor.encode(dep.to_cbor())`), matching `to_json()` with empty optional
fields (`rename`, `executables`, `components`, `libc`, `min_glibc`)
omitted. Its identity is `sha256:<hex>` of those exact canonical CBOR
bytes. For multi-component artifacts, `components_digest(components)` is
the lowercase hex SHA-256 of `cbor.encode([comp.to_json() for comp in
components])` over the resolved components returned by `resolve()`.

## Version ordering (`version_key`)

Versions order lexicographically by the triple:

```text
(numeric_tuple, patchlevel, date)
```

- `numeric_tuple`: leading dot-separated integer segments of a clean
  version string before the first segment carrying a non-numeric
  build/prerelease tail (for example `0.6.0-wk.5` -> `(0, 6, 0)`,
  `10.4p2` -> `(10, 4)`, unreadable -> `()`).
- `patchlevel`: integer after a glued `p<N>` suffix (for example
  `9.9p2` -> `2`; `0` when absent).
- `date`: ISO date string breaking ties between builds of one base.

## Vectors

Golden cases and refusals live in
[vectors/version.json](vectors/version.json),
[vectors/scope.json](vectors/scope.json),
[vectors/record.json](vectors/record.json), and
[vectors/elf.json](vectors/elf.json).
