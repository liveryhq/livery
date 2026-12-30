# The `[toolroom]` configuration table

Project configuration lives in a `kebab-case` `[toolroom]` table inside
either `toolroom.toml` or `workshop.toml`.

## Discovery

Given a project directory without an explicit `--config` path:

1. Check for `workshop.toml` and `toolroom.toml` directly inside the
   directory.
2. If **both** files exist, refuse (`conflicting_configs`) naming both
   files so two configurations cannot silently shadow each other.
3. If neither exists, treat the `[toolroom]` table as empty `{}`.
4. If `--config <path>` is supplied, read that file directly; refuse
   (`missing_config`) if the path does not exist.

If the file is not valid TOML (`invalid_toml`), or if `toolroom` is
present and not a TOML table (`invalid_type`), refuse naming the file.

## Keys

Every key in the root `[toolroom]` table is `kebab-case` and validated
against a closed schema defined in `contract.toml`. Any unknown key
(`unknown_key`) or wrong value type (`invalid_type`) is refused naming
the file and key.

| Key | Type | Semantics |
| --- | --- | --- |
| `requires` | `list[str]` | Tool requirement specs (`name?<constraints>@scope`). |
| `hosts` | `list[str]` | Target hosts, scope families, `"all"`, or `!` exclusions locked in `toolroom.lock`. Defaults to `DEFAULT_HOSTS` (6 standard keys); `"all"` expands to all 8 `HOSTS`. |
| `glibc` | `str` | Minimum target Linux glibc version floor (dot-separated ASCII digits with at least `MAJOR.MINOR`, for example `"2.28"` or `"2.34"`) enforced when locking `linux-x64` and `linux-arm64` glibc deployments. Empty string or absent means no floor. |
| `index` | `str` | Primary catalogue source: HTTP(S) base URL or local directory (index or records). Defaults to `https://tools.livery.sh` when omitted. |
| `index-key` | `str` | One or more comma-separated pinned root public keys (`ed25519:<base64>` or `sk-ssh-ed25519:<base64>:<application>`) verifying the index's `keys.cbor` or `pointer.cbor`. Defaults to the published index root keys for remote HTTP(S) indexes; unsigned local directories bypass verification when omitted. |
| `records` | `str` | Optional local directory of `.jsonl` tool records layered over `index`, resolved relative to the project root. |
| `overrides` | `list[str]` | Tool names permitted to exist in both `index` and `records`, with `records` winning. Empty by default. |
| `sources` | `list[str]` | Strongroom mirror tiers (local folder paths relative to project root, or HTTP(S) URLs) consulted in order before origin URLs. |
| `strict-sources` | `bool` | When `true`, disable upstream origin fallback and require `[toolroom] sources` to be non-empty and serve every artifact. |
| `host-allowed` | `list[str]` | Tool names allowed to be satisfied by a qualifying binary already on `PATH`. |
| `exclude-newer` | `str` | Supply-chain cooldown or UTC cutoff ignoring releases published newer than this threshold when locking (`<N>h`, `<N>d`, `<N>w` with `N > 0`, `YYYY-MM-DD`, or RFC 3339 timestamp with explicit timezone). |
| `modes` | `table[str, str]` | Per-tool provisioning mode override. Every value must be one of `"link"`, `"path"`, or `"none"`. |
| `stubs` | `table[str, str]` | Per-target CLI stub output directory relative to the project root (for example `python = "typings"`), or `""` to disable a target. See [stubs.md](stubs.md). |

In `workshop.toml`, `[contract.package.toolroom]` and
`[contract.extension.toolroom]` each accept `requires` (`list[str]`).

## Requirement grammar and version constraints

Every requirement uses one closed grammar:

```text
name?<constraints>@scope
```

The `?` marker (optional requirement), `<constraints>`, and `@scope`
are all optional. Bracketed options (`name[options]`) are not part of
the grammar; any `[` or `]` in a requirement is refused with
`invalid_requirement`.

Supported operators are `>=`, `>`, `<=`, `<`, `==`, and `!=`, plus the
numeric prefix wildcards `==X.*` and `!=X.*` (for example `node>=22,<23`,
`node==22.*`, `ruff!=0.15.0`, `git>=2.40.0`). Whitespace around
operators and commas is ignored; canonical rendering emits clauses
joined by `,` with no interior spaces.

Comparison rules:

1. Versions and targets are parsed with `version_key` into
   `(nums, patchlevel)`.
2. For non-wildcard comparators (`>=`, `>`, `<=`, `<`, `==`, `!=`),
   `nums` tuples are right-zero-padded to equal length before comparing
   `(padded_nums, patchlevel)`. Thus `"2.40"` equals `"2.40.0"`,
   `"10.4p1"` is less than `"10.4p2"`, and `"0.6.0-wk.5"` compares as
   `((0, 6, 0), 0)`.
3. For prefix wildcards (`==X.*`, `!=X.*`), the prefix before `.*` must
   be non-empty dot-separated ASCII digits. A version's `nums` tuple is
   right-zero-padded to at least `len(prefix_nums)` and compared on its
   leading `len(prefix_nums)` segments.
4. An unreadable version (empty `nums`, such as `"nightly"` or `""`)
   satisfies only `!=` (including `!=X.*`) and fails `>=`, `>`, `<=`,
   `<`, `==`, and `==X.*`.
5. `Requirement.floor` retains the highest `>=` target (by
   right-zero-padded `(nums, patchlevel)`), or `""` when no `>=` clause
   is present.

## Host scope resolution (`hosts` and `@scope`)

The closed host universe (`HOSTS`, 8 keys in ASCII-sorted order) is:

```text
linux-arm64, linux-arm64-musl, linux-x64, linux-x64-musl,
macos-arm64, macos-x64, windows-arm64, windows-x64
```

When `[toolroom] hosts` is omitted, locking uses `DEFAULT_HOSTS` (6
keys):

```text
linux-arm64, linux-x64, macos-arm64, macos-x64,
windows-arm64, windows-x64
```

Named scope families accepted in both `@scope` and `[toolroom] hosts`:

- `linux`: `linux-arm64`, `linux-arm64-musl`, `linux-x64`, `linux-x64-musl`.
- `linux-glibc`: `linux-arm64`, `linux-x64`.
- `linux-musl`: `linux-arm64-musl`, `linux-x64-musl`.
- `macos`: `macos-arm64`, `macos-x64`.
- `windows`: `windows-arm64`, `windows-x64`.

Exclusions carry a leading `!` (for example `!windows-arm64`,
`!windows`, `!linux-musl`). `[toolroom] hosts` additionally accepts
`"all"` (and `"!all"`).

Rules for `[toolroom] hosts`:

1. Absent key returns `DEFAULT_HOSTS` (6 keys).
2. An empty list `hosts = []` or an empty/whitespace token is refused.
3. `"all"` alone expands to all 8 `HOSTS`; `"!all"` with no inclusions
   refuses with `empty_hosts`.
4. With `"all"` present alongside other tokens, start from all 8
   `HOSTS` and subtract every exclusion.
5. Without `"all"`: if any inclusion token appears, start from all 8
   `HOSTS` and intersect with the union of inclusions; if only
   exclusions appear, start from `DEFAULT_HOSTS`.
6. Subtract every exclusion token and preserve universe order. If the
   resulting set is empty, refuse with `empty_hosts`.

## `glibc` floor validation

When `[toolroom] glibc` is present and non-whitespace, `parse_glibc`
requires dot-separated ASCII digits with at least `MAJOR.MINOR` (for
example `"2.28"` or `"2.34"`). Invalid values refuse with
`invalid_glibc`.

## `exclude-newer` validation

`parse_exclude_newer` resolves to a UTC cutoff datetime:

- Relative duration `<N>h`, `<N>d`, or `<N>w` (`N > 0`): `now - delta`.
- ISO calendar date `YYYY-MM-DD`: midnight UTC (`00:00:00Z`).
- RFC 3339 timestamp with explicit timezone (`Z`, `z`, or numeric
  offset): converted to UTC.

Empty strings, zero/negative durations, unsupported units, invalid
calendar dates, and naive timestamps without a timezone refuse with
`invalid_exclude_newer`.

## Refusals

- Both `workshop.toml` and `toolroom.toml` present without explicit
  `--config` (`conflicting_configs`), or missing `--config` path
  (`missing_config`).
- Invalid TOML (`invalid_toml`), unknown key in `[toolroom]`
  (`unknown_key`), or wrong type (`invalid_type`, for example
  `requires = "ruff"`, `modes = "link"`, `strict-sources = "true"`).
- Invalid mode value outside `link`, `path`, `none` (`invalid_value`).
- Invalid `glibc` version floor (`invalid_glibc`).
- Invalid `exclude-newer` value (`invalid_exclude_newer`).
- Unknown target in `[toolroom.stubs]` (`unknown_stub_target`),
  non-string stub directory (`invalid_type`), whitespace-only path,
  absolute path (POSIX, Windows drive, or backslash-rooted), `..`
  traversal, or path collapsing to the project root (`.` or `./`)
  (`invalid_stub_path`).
- Invalid host token (`invalid_host_token`), empty `hosts`, or
  exclusions leaving no host (`empty_hosts`).
- Requirement brackets (`[` or `]`, `invalid_requirement`),
  unsupported constraint operators (`~=`, `^`, `~`, single `=`,
  `unsupported_operator`), missing operator (`missing_operator`),
  missing target (`missing_target`), empty constraint clauses
  (`empty_constraint`), non-numeric targets (`invalid_target`), wildcard
  `.*` with operators other than `==` or `!=`, non-digit wildcard
  prefixes, or `*` outside trailing `.*` (`invalid_wildcard`), empty
  `@` scope (`empty_scope`), unknown scope token
  (`unknown_scope_token`), or contradictory `@scope` expressions whose
  resolved `scope.hosts(HOSTS)` is empty (such as
  `tea@!windows,windows-x64` or `ruff@linux,!linux`,
  `contradictory_scope`).
