# Tool records (`.jsonl`) and deployment resolution

A tool record is a UTF-8 JSON Lines file named `<tool>.jsonl`, holding
the tool's metadata, version history, per-host artifact deployments, and
optional CLI surface deltas.

## Line kinds

1. **Line 1: Tool axis**: one JSON object with `name`, `kind`, and
   optional `description`, `package`, `mode`, `min_version`, `version_args`,
   `prime`, `runtime`, `hosts`, `verify`, `allowed_origins`, `layout`, and
   `host_layouts`.
2. **Version lines**: one JSON object per version in ascending
   `version_key` order, carrying `version`, `date`, optional
   `published_at` (exact 20-byte ASCII RFC 3339 UTC `Z` timestamp), optional
   `yanked` (non-empty reason string), optional `provenance` (ingestion
   verification record), optional `artifacts` (mapping host key to either
   `{url, sha256}` for a single archive/file or
   `{components: [{url, sha256, root?}, ...]}` for an ordered multi-archive
   overlay), optional `layout`, optional `host_layouts`, and optional `read`
   (`platforms`, `extractor`, `help`).
3. **Statement lines** (optional, under a version line with `read`):
   incremental CLI surface changes (option additions/updates, verb
   updates, `gone` withdrawals, and platform `absent` records).

## Supported kinds, modes, runtimes, hosts, and verification methods

- `KINDS`: `download`, `pypi`, `npm`, `dotnet`, `system`.
- `DOWNLOAD_KINDS`: `download`.
- `MODES`: `link`, `path`, `none`.
- `RUNTIMES`: `python`, `node`, `bun`, `dotnet`.
- `HOSTS`: `macos-arm64`, `macos-x64`, `linux-x64`, `linux-arm64`,
  `windows-x64`, `windows-arm64`.
- `VERIFY_METHODS`: `attestation`, `cosign`, `minisign`, `checksum`,
  `pin-on-first-sight`.

## Trust anchors and release metadata

- `verify`: optional tool-level object declaring the upstream
  verification rule enforced by the registry at ingestion time. Must
  carry `method` in `VERIFY_METHODS`.
- `allowed_origins`: optional list of `https://` URL prefixes (no
  credentials, query, or fragment). When present, every artifact URL on
  every version must use `https://` and match one of these prefixes on
  an exact host and path-segment boundary.
- `published_at`: optional exact 20-byte ASCII RFC 3339 UTC timestamp
  (`YYYY-MM-DDTHH:MM:SSZ`) recording when the version was published or
  admitted.
- `version_args`: optional list of non-empty strings on `kind == "system"`
  tools overriding the default `("--version",)` probe arguments.
- `yanked`: optional non-empty reason string. Lock resolution skips
  yanked versions and upgrades off kept yanked versions automatically;
  if every matching version is yanked, resolution refuses naming the
  yank reason.
- `provenance`: optional object recording the ingestion verification
  evidence for the version (if `method` is present, it must be in
  `VERIFY_METHODS`).

## Four-layer layout inheritance

A deployment for `(tool, version, host)` resolves each layout field
through four layers, most specific winning:

1. Tool `layout`
2. Tool `host_layouts[host]`
3. Version `layout`
4. Version `host_layouts[host]`

Layout keys (`LAYOUT_KEYS`): `root`, `file`, `format` (`zip`, `tar`,
`file`), `entry_points`, `executables`, `paths`, `env`, `shims`, `rename`,
`exclude`.

`executables` lists install-relative paths of internal helper binaries
(for example `<sysroot>/lib/rustlib/<target>/bin/rust-lld`) that retain
the executable mode bit (`0o555`) inside the materialised tool view
without being symlinked into `.toolroom/bin/`. When `executables` is
empty, the key is omitted from canonical `Deployment` JSON.

Multi-archive overlays (`components`) unpack each `{url, sha256, root?}`
archive in declared order, hoisting its optional `root` (`{version}`
substituted) and deterministically directory-merging the trees into a
single content-addressed strongroom tree before `exclude`, `rename`,
`shims`, and mode annotation run. When `components` is empty, the key is
omitted from canonical `Deployment` JSON.

## Immutable tool views

Materialised `download` tool views are strictly read-only (`writable=False`
in `strongroom`): files carry `0o444`/`0o555` and directories are sealed
to `0o555` (`drop_view` restores `0o700` before `rmdir`). No tool may
modify existing files or create new files inside its own `tool_dir` view.

`rename` maps install-relative source paths to install-relative
destination paths (neither empty, absolute, nor containing `..`),
applied after unpacking and before shims, entry-point checks, and mode
annotation. When `rename` is empty, the key is omitted from canonical
`Deployment` JSON.

Rules:

- A more specific layer MUST NOT restate a field with the exact value it
  already inherits from a less specific layer (refused as redundant).
- Every host of every version MUST resolve to a complete deployment:
  - For `mode == "none"`, at least one of `paths`, `entry_points`, or an
    `env` value referencing `$package` must exist.
  - Otherwise, at least one `entry_point` must be declared, and if
    `entry_points` is non-empty, `paths` must also be declared.
- `$version` in layout fields and `$package` in `env` values are
  preserved verbatim in `Deployment` and expanded during installation
  and materialisation.

## Deployment digest

A resolved `Deployment` serialises to deterministic CBOR (`cbor.encode(dep.to_cbor())`),
with empty optional fields omitted, and its identity is `sha256:<hex>` of those
exact canonical bytes. For multi-component artifacts, the composite `sha256`
is likewise `sha256` of `cbor.encode([comp.to_json() for comp in components])`
over the resolved components returned by `resolve()`.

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
[vectors/scope.json](vectors/scope.json), and
[vectors/record.json](vectors/record.json).
