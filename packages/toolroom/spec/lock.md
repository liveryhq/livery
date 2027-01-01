# Lockfile format (`toolroom.lock`) and resolution

`toolroom.lock` is a canonical UTF-8 TOML file (`LOCK_SCHEMA = 1`)
pinning every tool version, host deployment digest, host allowance,
source, `env` flag, and optional delegated dependency graph for a
project.

## Top-level structure

```toml
schema = 1
hosts = [
  "linux-x64",
  "macos-arm64",
  "windows-x64",
]

[tools.ruff]
version = "0.16.0"
source = "https://tools.livery.sh"

[tools.ruff.graph]
format = "pylock"
digest = "sha256:..."
by = "uv 0.13.0"
content = '''
...
'''

[tools.tea]
version = "1.0.0"
on = ["linux-x64", "macos-arm64"]
allow-host = true
optional = true
source = "records"

[tools.tea.hosts]
linux-x64 = "sha256:..."
macos-arm64 = "sha256:..."
```

## Canonical serialisation rules

1. Line endings are LF (`\n`), with exactly one trailing newline.
2. `schema = 1` first, followed by `hosts`:
   - Non-empty: multiline array with two-space indentation, trailing
     comma on every item, sorted in ASCII order (`hosts = [\n  "...",\n]`).
   - Empty: `hosts = []`.
3. When `tools` is empty, emit a blank line and `[tools]`.
4. `[tools.<name>]` sections appear in ASCII lexicographical tool-name
   order, separated by one blank line.
5. TOML key quoting (`_toml_key`): emit bare when matching
   `^[A-Za-z0-9_-]+$`; otherwise emit `_toml_string(key)`.
6. TOML basic string quoting (`_toml_string`): JSON double-quoted string
   (`ensure_ascii=False`) with `\x7f` escaped as `\u007f`.
7. Fields inside `[tools.<name>]` appear in fixed order, omitting
   defaults:
   - `version` (required string)
   - `on = [...]` in ASCII-sorted order (omitted when empty / equal to
     top-level `hosts`)
   - `allow-host = true` (omitted when false)
   - `env = true` (omitted when false; forbids `[tools.<name>.graph]`)
   - `optional = true` (omitted when false)
   - `source` (omitted when empty)
8. `[tools.<name>.hosts]` appears when the tool has host deployment
   digests, with host keys in ASCII-sorted order and values formatted as
   `"sha256:<64hex>"`.
9. `[tools.<name>.graph]` appears when a delegated tool carries an
   embedded dependency graph:
   - `format`: one of `GRAPH_FORMATS`: `"pylock"` (PEP 751),
     `"npm-lock"` (`package-lock.json`), or `"bun-lock"` (`bun.lock`).
   - `digest`: `"sha256:<64hex>"` of the exact UTF-8 bytes of `content`
     (normalised to LF).
   - `by`: optional tool version string that generated the graph.
   - `content`: multiline TOML literal string (`'''\n<value>'''`) when
     `value` is non-empty, does not contain `'''`, does not end with
     `'`, does not contain `\r`, and every character is `\n`, `\t`, or
     printable Unicode (`ord(ch) >= 0x20` and `ord(ch) != 0x7f`).
     Otherwise falls back to `_toml_string(value)`.
10. Parsing (`Lock.loads`) refuses unknown root, tool, or graph keys,
    wrong `schema`, hosts outside `HOSTS`, `on` entries outside
    top-level `hosts`, unknown graph `format`, `env = true` combined with
    `graph`, and any graph content whose UTF-8 SHA-256 disagrees with
    `digest`.

## Transitive runtimes and installers (`with_runtimes`)

Before locking, `with_runtimes(requirements, catalogue, env_tools=...)`
augments the requirement list so lockfiles remain self-contained for
hermetic offline and `strict-sources = true` installs:

- For each requirement whose tool is not in `env_tools`, append
  `runtime_of(listed)` (`python`, `node`/`bun`, or `dotnet`),
  `installer_of(listed)` (`uv` for `pypi`), and `listed.extends` (the base
  `download` tool an overlay merges into), propagating the requiring
  tool's `scope` and `optional` flag.
- In particular, locking any non-`env` `pypi` tool automatically locks
  both `"python"` and `"uv"`.
- Deduplicates identical `(name, scope, optional)` triples and skips
  dependencies already satisfied by an unscoped required requirement.

## Resolution algorithm (`resolve_lock`)

Given `catalogue`, `requirements`, `hosts`, optional `keep` (existing
lock), `upgrade` (tool names forced to re-resolve), `host_allowed`,
`env_tools` (mapping or iterable of names supplied by the workspace
language environment), `exclude_newer`, `now`, and `glibc`:

1. Validate every host in `hosts` is in `HOSTS` (`invalid_config`).
2. When `glibc` is non-empty, validate it with `parse_glibc`
   (`invalid_config`). On `linux-x64` and `linux-arm64`, a download
   deployment with `libc == "glibc"` and non-empty `min_glibc` resolves
   only when right-zero-padded `min_glibc <= glibc`.
3. When `exclude_newer` is supplied, resolve it to a UTC cutoff
   timestamp (`<N>h`, `<N>d`, `<N>w` with `N > 0`, `YYYY-MM-DD` at
   `00:00:00Z`, or RFC 3339 with timezone converted to UTC). A candidate
   version passes when its timestamp (preferring `published_at`, falling
   back conservatively to `date` at `23:59:59Z`) is present and
   `<= cutoff`. Undated versions are excluded conservatively.
4. Propagate base requirements for any `extends` overlay onto its
   `listed.extends` base tool (refusing `env_tools` on either tool or a
   non-standalone/non-`download` base with `invalid_config`, or an
   uncatalogued required base with `unknown_tool`), and resolve base
   tools ahead of `extends` overlays (emitting final `[tools.<name>]`
   entries in ASCII-sorted order).
5. Group requirements by tool name. When a base tool has required
   `extends` overlays, filter candidate versions (both kept and fresh) to
   versions eligible on both the base tool and every required overlay,
   refusing with `constraint_unsatisfied` when no common version exists;
   each `extends` overlay then locks to its base tool's chosen version
   (intersected with the base tool's locked hosts).
6. Partition a tool's requirements into required (`optional == False`)
   and optional (`optional == True`):
   - `must`: hosts covered by any required requirement's scope
     intersected with `hosts`.
   - `may`: hosts covered by optional requirements and not in `must`.
   - If both `must` and `may` are empty, omit the tool.
7. If the tool is in `env_tools` with a non-empty mapped version:
   - Verify the mapped version satisfies every constraint across all
     requirements (refusing with `constraint_unsatisfied` for required
     tools or noting and omitting for optional-only tools).
   - Emit `Locked(version, on=scope, optional=not required, source=..., env=True)`
     with no host digests and no graph.
8. Otherwise, for required tools:
   - If the tool is absent from `catalogue`, refuse (`unknown_tool`)
     naming the requiring sites.
   - If `keep` locks a version (and tool is not in `upgrade`) that is
     present, not yanked, satisfies every constraint, and resolves on
     every host in `must` (respecting `glibc` and allowing `static`
     Linux peers), keep that version.
   - Otherwise pick the newest non-yanked version (highest
     `version_key`) that passes `exclude_newer`, satisfies every
     constraint, and resolves on every host in `must`. Refuse with
     `constraint_unsatisfied` (naming the cutoff and newest excluded
     version, the yank reason, or each constrained requirement and its
     site) or `missing_host` (naming the missing host or lowest
     required `min_glibc`).
9. For optional-only tools:
   - Never refuse. Pick the kept version if still eligible (not yanked,
     satisfies every constraint, resolves on at least one host in `may`),
     else the newest non-yanked version passing `exclude_newer` and all
     constraints on at least one host in `may`. Record a note for any
     omitted tool or host.
10. Record `on` only when the resolved host subset differs from `hosts`.
11. For non-`env` tools, set `allow_host = name in host_allowed`,
    `optional = not required`, and `source = catalogue.source_of(name)`.
    Note if a kept download tool's catalogue deployment digest moved on
    any host.

## Vectors

Golden lock resolution, canonical TOML bytes, graph digest checks,
constraint evaluation, kept-pin eviction, and refusals live in
[vectors/lock.json](vectors/lock.json).
