# Lockfile format (`toolroom.lock`) and resolution

`toolroom.lock` is a canonical UTF-8 TOML file (`schema = 1`) pinning
every tool version, host deployment digest, host allowance, source, and
optional delegated dependency graph for a project.

## Top-level structure

```toml
schema = 1
hosts = ["linux-x64", "macos-arm64", "windows-x64"]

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
source = "records"
allow-host = true
optional = true
on = ["linux-x64", "macos-arm64"]

[tools.tea.hosts]
linux-x64 = "sha256:..."
macos-arm64 = "sha256:..."
```

## Canonical serialisation rules

1. Line endings are LF (`\n`), with one trailing newline.
2. `schema = 1` first, then `hosts = [...]` in ASCII-sorted order.
3. `[tools.<name>]` sections appear in lexicographical tool-name order,
   separated by one blank line. Keys requiring TOML quoting are double
   quoted.
4. Fields inside `[tools.<name>]` appear in fixed order, omitting
   defaults:
   - `version` (required string)
   - `on = [...]` (omitted when equal to top-level `hosts`)
   - `allow-host = true` (omitted when false)
   - `env = true` (omitted when false; forbids `[tools.<name>.graph]`)
   - `optional = true` (omitted when false)
   - `source` (omitted when empty)
5. `[tools.<name>.hosts]` appears when the tool has host deployment
   digests, with host keys in ASCII-sorted order.
6. `[tools.<name>.graph]` appears when a delegated tool carries an
   embedded dependency graph:
   - `format`: `"pylock"` (PEP 751), `"npm-lock"` (`package-lock.json`),
     or `"bun-lock"` (`bun.lock`).
   - `digest`: `sha256:<hex>` of the exact UTF-8 bytes of `content`
     (normalised to LF).
   - `by`: optional tool version string that generated the graph.
   - `content`: multiline TOML literal string (`'''...'''`), falling
     back to a quoted basic string if `content` contains `'''` or
     control characters.
7. Parsing verifies `sha256(content.encode("utf-8")) == digest` and
   refuses any mismatch or unknown `schema` / `format`.

## Resolution algorithm (`resolve_lock`)

Given `catalogue`, `requirements`, `hosts`, optional `keep` (existing
lock), `upgrade` (tool names forced to re-resolve), `host_allowed`, and
optional `exclude_newer` (UTC cooldown cutoff or duration string):

1. Validate every host in `hosts` is in `HOSTS`.
2. When `exclude_newer` is supplied, resolve it to a UTC cutoff timestamp:
   - Relative duration `<N>h`, `<N>d`, or `<N>w` (`N > 0`): `now - delta`.
   - ISO date `YYYY-MM-DD`: midnight UTC (`00:00:00Z`).
   - RFC 3339 timestamp with timezone: converted to UTC.
   A candidate version passes the cutoff when its timestamp (preferring
   `published_at`, falling back to `date` conservatively at `23:59:59Z`)
   is present and `<= cutoff`. Undated versions are excluded conservatively.
3. Group requirements by tool name in sorted order.
4. Partition a tool's requirements into required (`optional == False`)
   and optional (`optional == True`):
   - `must`: hosts covered by any required requirement's scope
     intersected with `hosts`.
   - `may`: hosts covered by optional requirements and not in `must`.
   - If both `must` and `may` are empty, omit the tool.
5. For required tools:
   - If the tool is absent from `catalogue`, refuse naming the
     requiring sites.
   - If `keep` locks a version (and tool is not in `upgrade`) that still
     is not yanked, satisfies every constraint across all requirements
     for the tool, and resolves on every host in `must`, keep that
     version. Otherwise evict the kept pin and re-resolve (for example
     when a tightened upper bound or `!=` excludes the kept version).
   - Otherwise pick the newest non-yanked version (highest `version_key`)
     that passes `exclude_newer`, satisfies every constraint across all
     requirements, and resolves on every host in `must`. Refuse if none
     exists, naming each constrained requirement and its site, or naming
     the cutoff and newest excluded version when `exclude_newer`
     eliminated every match.
6. For optional-only tools:
   - Never refuse. Pick the kept version if still eligible (not yanked,
     satisfies every constraint, resolves on at least one host in `may`),
     else the newest non-yanked version passing `exclude_newer` and all
     constraints on at least one host in `may`. Record a note for any
     omitted tool or host.
7. Record `on` only when the resolved host subset differs from `hosts`.
8. Set `allow_host = name in host_allowed`, `optional = not required`,
   and `source = catalogue.source_of(name)`.

## Vectors

Golden lock resolution, canonical TOML bytes, graph digest checks,
constraint evaluation, kept-pin eviction, and refusals live in
[vectors/lock.json](vectors/lock.json).
