# The `[toolroom]` configuration table

Project configuration lives in a `[toolroom]` table inside either
`toolroom.toml` or `workshop.toml`.

## Discovery

Given a project directory without an explicit `--config` path:

1. Check for `workshop.toml` and `toolroom.toml` directly inside the
   directory.
2. If **both** files exist, refuse naming both files so two
   configurations cannot silently shadow each other.
3. If neither exists, treat the `[toolroom]` table as empty `{}`.
4. If `--config <path>` is supplied, read that file directly; refuse if
   the path does not exist.

If the file is not valid TOML, or if `toolroom` is present and not a
TOML table, refuse naming the file.

## Keys

Every key in the root `[toolroom]` table is validated against a closed
schema. Any unknown key or wrong value type is refused naming the file
and key.

| Key | Type | Semantics |
| --- | --- | --- |
| `requires` | `list[str]` | Tool requirement specs (`name[opts]?<constraints>@scope`). |
| `hosts` | `list[str]` | Target hosts or platforms locked in `toolroom.lock`; default is all supported hosts (`macos-arm64`, `macos-x64`, `linux-x64`, `linux-arm64`, `windows-x64`, `windows-arm64`). |
| `index` | `str` | Primary catalogue source: HTTP(S) base URL or local directory (index or records). Defaults to `https://tools.livery.sh` when omitted. |
| `index-key` | `str` | Pinned Ed25519 root public key (`ed25519:<base64>`) verifying the index's `pointer.json` or `keys.json`. Defaults to the official registry key for remote HTTP(S) indexes; bypassed for unsigned local directories when omitted. |
| `records` | `str` | Optional local directory of `.jsonl` tool records layered over `index`, resolved relative to the project root. |
| `overrides` | `list[str]` | Tool names permitted to exist in both `index` and `records`, with `records` winning. Empty by default. |
| `sources` | `list[str]` | Strongroom mirror tiers (local folder paths relative to project root, or HTTP(S) URLs) consulted in order before origin URLs. |
| `host-allowed` | `list[str]` | Tool names allowed to be satisfied by a qualifying binary already on `PATH`. |
| `exclude-newer` | `str` | Supply-chain cooldown or UTC cutoff ignoring releases published newer than this threshold when locking (`30d`, `4w`, `72h`, `YYYY-MM-DD`, or RFC 3339 timestamp with timezone). |
| `modes` | `table[str, str]` | Per-tool provisioning mode override. Every value must be one of `"link"`, `"path"`, or `"none"`. |
| `stubs` | `table[str, str]` | Per-target CLI stub output directory relative to the project root (for example `python = "typings"`), or `""` to disable a target. See [stubs.md](stubs.md). |

## Version constraints

Each requirement may carry one or more comma-separated version
constraints between the optional `?` marker and the optional `@scope`:

```text
name[options]?<constraints>@scope
```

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
5. `Spec.floor` and `Requirement.floor` retain the highest `>=` target
   (by right-zero-padded `(nums, patchlevel)`), or `""` when no `>=`
   clause is present.

## Host scope resolution (`hosts`)

`hosts` accepts comma-joined scope tokens from:

- Host keys: `linux-x64`, `linux-arm64`, `macos-x64`, `macos-arm64`,
  `windows-x64`, `windows-arm64`.
- Platforms: `linux` (`linux-x64`, `linux-arm64`), `macos` (`macos-x64`,
  `macos-arm64`), `windows` (`windows-x64`, `windows-arm64`).
- Exclusions prefixed with `!`: `!windows-arm64`, `!windows`.

Rules:

1. An empty list `hosts = []` is refused.
2. If no inclusion token appears, start from the full host universe;
   otherwise start from the union of inclusions.
3. Subtract every exclusion token.
4. Preserve canonical host-key order. If the resulting set is empty,
   refuse.

## Refusals

- Both `workshop.toml` and `toolroom.toml` present without explicit path.
- Unknown key in `[toolroom]`.
- Wrong type (for example `requires = "ruff"`, `modes = "link"`).
- Invalid mode value outside `link`, `path`, `none`.
- Unknown target in `[toolroom.stubs]`, non-string stub directory, whitespace-only path, absolute path (POSIX, Windows drive, or backslash-rooted), `..` traversal, or path collapsing to the project root (`.` or `./`).
- Invalid host token, empty `hosts`, or exclusions leaving no host.
- Unsupported constraint operators (`~=`, `^`, `~`, single `=`), empty
  constraint clauses (such as `ruff>=0.5,`), non-numeric targets (such
  as `ruff>=nightly`), wildcard `.*` with operators other than `==` or
  `!=`, non-digit wildcard prefixes (such as `==.*`, `==10.4p1.*`,
  `==22..1.*`), or `*` outside trailing `.*`.
