# Tool records (`.jsonl`) and deployment resolution

A tool record is a UTF-8 JSON Lines file named `<tool>.jsonl`, holding
the tool's metadata, version history, per-host artifact deployments, and
optional CLI surface deltas.

## Line kinds

1. **Line 1 — Tool axis**: one JSON object with `name`, `kind`, and
   optional `description`, `package`, `mode`, `min_version`, `prime`,
   `runtime`, `hosts`, `layout`, and `host_layouts`.
2. **Version lines**: one JSON object per version in ascending
   `version_key` order, carrying `version`, `date`, optional `artifacts`
   (mapping host key to `{url, sha256}`), optional `layout`, optional
   `host_layouts`, and optional `read` (`platforms`, `extractor`,
   `help`).
3. **Statement lines** (optional, under a version line with `read`):
   incremental CLI surface changes (option additions/updates, verb
   updates, `gone` withdrawals, and platform `absent` records).

## Supported kinds, modes, runtimes, and hosts

- `KINDS`: `download`, `archive`, `binary`, `pypi`, `npm`, `dotnet`,
  `system-check`.
- `DOWNLOAD_KINDS`: `download`, `archive`, `binary`.
- `MODES`: `link`, `path`, `none`.
- `RUNTIMES`: `node`, `bun`, `dotnet`.
- `HOSTS`: `macos-arm`, `macos-x64`, `linux-x64`, `linux-arm`,
  `windows-x64`, `windows-arm`.

## Four-layer layout inheritance

A deployment for `(tool, version, host)` resolves each layout field
through four layers, most specific winning:

1. Tool `layout`
2. Tool `host_layouts[host]`
3. Version `layout`
4. Version `host_layouts[host]`

Layout keys (`LAYOUT_KEYS`): `root`, `file`, `format` (`zip`, `tar`,
`file`), `entry_points`, `paths`, `env`, `shims`, `exclude`.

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

A resolved `Deployment` serialises to canonical JSON (sorted keys,
compact separators, UTF-8, matching strongroom's `canonical()`), and its
identity is `sha256:<hex>` of those exact canonical bytes.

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
