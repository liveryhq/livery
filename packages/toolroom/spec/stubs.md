# CLI stubs: Surface IR, configuration, receipt, and targets

This document defines the two-layer standard for generating typed CLI
stubs from locked tool records:

- **Layer 1 (language-neutral)**: the closed Surface IR,
  `[toolroom.stubs]` configuration and validation, surgical TOML
  patching rules, shared surface resolution (commandless-tool filtering
  and `env = true` nearest observation fallback), and the target-keyed
  `stubs` section inside `.toolroom/state.cbor`.
- **Layer 2 (per-language target)**: rendering rules that map Layer 1
  data to target-language stub files. This specification defines the
  `python` (`.pyi`) target.

## Layer 1: Closed Surface IR

### Canonical option types (`OPTION_TYPES`)

Every option carries a canonical `type_name` from the closed 5-variant
set:

```text
("bool", "str", "int", "float", "list[str]")
```

Any other type string is refused directly; there are no type aliases.
Options accepting either a bare flag or an explicit value set
`optional_value = true` (`bool`). Empty defaults (`negation: ""`,
`help: ""`, `default: null`, `choices: []`, `optional_value: false`)
are omitted when written to records and CBOR surface blobs.

### Option identifier pattern (`OPTION_NAME_RE`)

Canonical option names must match:

```text
^[A-Za-z_][A-Za-z0-9_]*$
```

Any option name failing this pattern is refused on load with
`RecordError(code="invalid_surface")`.

### IR nodes

- `Option`: `name`, `flags`, `negation`, `help`, `type_name` (from
  `OPTION_TYPES`), `default`, `choices`, `since`, `until`, `not_on`, and
  `optional_value` (`bool`).
- `Verb`: `name` (dotted path of literal CLI hyphenated tokens such as
  `"compose.up"`, `"rev-parse"`, `"mcp.add-json"`, or `"setup-token"`,
  or `""` for the root command), `help`, `options`, `not_on`, `wraps`,
  `positional` (`"any"`, `"none"`, or `"required"`), and `lead` (name of
  the required leading positional when `positional == "required"`).
  Language renderers map `-` to `_` (Python/Rust) or `camelCase`
  (TypeScript).
- `ToolSpec`: `name`, `help`, `version`, `verbs`, `in_process`, and
  `argv: tuple[str, ...]` (non-default base command prefix carried from
  the record / core CBOR header).

`spec_from(surface, name=..., version=..., in_process=..., argv=...)`
constructs a `ToolSpec` from the record/index surface mapping
(`{"help": ..., "verbs": ...}`).

### Flag-value attachment rule

Tool wrappers emit option flag/value pairs using three cases:

1. **Long flag (`--long`)**: emit `--long=<val>` when `attach_long` is
   set or `<val>` starts with `-`; otherwise emit `--long <val>`.
2. **One-character short flag (`-X`)**: emit `-X<val>` when `<val>`
   starts with `-`; otherwise emit `-X <val>`.
3. **Single-dash multi-character flag (`-word`)**: emit `-word=<val>`
   when `<val>` starts with `-`; otherwise emit `-word <val>`.

## Configuration (`[toolroom.stubs]`)

`[toolroom.stubs]` is a TOML table mapping target names to output
directories relative to the project root:

```toml
[toolroom.stubs]
python = "typings"
```

### Supported targets (`KNOWN_STUB_TARGETS`)

```text
("python",)
```

Default directories (`STUB_TARGETS`):

| Target | Default directory |
| --- | --- |
| `python` | `typings` |

### Relative path normalization (`normalize_stub_relpath`)

1. Empty string `""` returns `""` and explicitly disables the target
   (including any extension default for that target).
2. Whitespace-only strings are refused (`invalid_stub_path`).
3. POSIX absolute paths (leading `/`), backslash-rooted paths (leading
   `\`), and Windows drive paths (`<letter>:`) are refused
   (`invalid_stub_path`).
4. Backslashes are replaced with `/`, and the path is split on `/`.
5. If any segment is `".."`, refuse (`invalid_stub_path`, no traversal
   outside project root).
6. Drop empty and `"."` segments. If no segments remain (for example
   `"."` or `"./"`), refuse (`invalid_stub_path`, must name a
   subdirectory under the root).
7. Return `"/".join(parts)`.

### Table validation (`parse_stub_targets`)

- Absent `"stubs"` returns `{}`.
- Non-table `"stubs"` is refused (`invalid_type`).
- Unknown target names are refused (`unknown_stub_target`), naming the
  unknown target and supported targets.
- Non-string values are refused (`invalid_type`).
- `validate_table()` invokes `parse_stub_targets()` whenever `"stubs"`
  is present, so `read_table()` eagerly rejects invalid targets and
  paths.

## Surgical TOML patching (`patch_stub_targets_toml`)

Implementations update `[toolroom.stubs]` without rewriting unrelated
tables, comments, or formatting:

1. Validate input TOML (refuse invalid TOML with `invalid_toml`).
2. Validate `add` and `remove` targets against `KNOWN_STUB_TARGETS`,
   normalize `add` values with `normalize_stub_relpath`, and refuse any
   overlap between `add` and `remove` (`conflicting_stub_patch`).
3. Update rules:
   - If `[toolroom.stubs]` exists: update matching keys in place
     (preserving inline comments), append new keys before the next table
     header, and remove deleted keys. If no keys remain, drop the empty
     `[toolroom.stubs]` header without leaving triple blank lines.
   - Else if `[toolroom]` contains an inline `stubs = { ... }` table:
     patch entries inside it, or remove the line if emptied.
   - Else if `[toolroom]` exists and `add` is non-empty: insert
     `[toolroom.stubs]` right after `[toolroom]`'s keys.
   - Else if `add` is non-empty: append `[toolroom.stubs]` (or write it
     directly for empty input).
4. Re-parse the output with a strict TOML parser and validate `[toolroom]`
   against `validate_table()` before returning.

## Shared surface resolution

When reconciling one or more active targets against `toolroom.lock`:

1. Resolve the catalogue and observations once per pass across all
   active targets.
2. **Commandless-tool filtering**: skip any `DOWNLOAD_KINDS` tool whose
   first host deployment for the locked version has empty `entry_points`.
3. **`env = true` nearest-observation fallback**: when `entry.env` is
   true and `catalogue.observation(name, version)` raises a
   `CatalogueError` with no underlying `__cause__`, try candidates sorted
   by `version_key`: first nearest `<= version` (descending), then
   nearest `> version` (ascending). If the initial error has
   `__cause__ is not None`, fail closed by re-raising without writing
   partial stubs or receipts.
4. Tools without an observation (and `__cause__ is None`) are recorded
   in `skipped[name] = reason` instead of aborting.

## Target-keyed stub state (`state.cbor` `"stubs"`)

Each project stores stub freshness state under the optional `"stubs"`
map inside `.toolroom/state.cbor` (omitted when empty):

```json
{
  "digest": "sha256:<64hex>",
  "targets": {
    "python": {
      "dir": "typings",
      "files": [
        "typings/livery/tools_stubs/handles.pyi",
        "typings/livery/tools_stubs/stubs/__init__.pyi",
        "typings/livery/tools_stubs/stubs/ruff.pyi"
      ],
      "source": "<source_mark>",
      "tools": ["ruff"]
    }
  }
}
```

In CBOR, `"digest"` is stored as a raw 32-byte `bstr(32)` SHA-256 of
`toolroom.lock` bytes.

Rules:

- Updating or removing one target MUST preserve all sibling entries
  under `"targets"`.
- Removing a target, disabling it via `""`, or changing its `dir`
  directory deletes every project-relative file listed in previous
  `targets.<target>.files` (after verifying the resolved path stays
  strictly inside `root`) and prunes now-empty parent directories up to
  `<root>/<old_dir>`.
- If removing a target leaves `"targets"` empty, `"stubs"` is omitted
  from `state.cbor` (and `state.cbor` is removed when no receipts exist).
- **Standing cache fast-path**: when `locked` is non-empty, skip opening
  the catalogue for a target if `stubs["digest"] == lock_digest`,
  `entry["dir"] == out_rel`, `entry["source"] == mark`,
  `entry["tools"] == locked_names` (so skipped tools force re-read and
  re-report), every file listed in `entry["files"]` exists on disk, and
  target-specific presence checks pass (for `python`, `stubs/*.pyi`
  stems minus `"__init__"` equals `set(tools)`).

## Target: python (`.pyi`)

Output layout under `<out>/livery/tools_stubs/`:

- `handles.pyi`: typed handle bindings for each rendered tool
- `stubs/__init__.pyi`: empty marker file
- `stubs/<name>.pyi`: one stub module per rendered tool

### Class and parameter naming

- `python_class_name(name)`: splits on `_` and `-`, title-cases each
  segment, and joins (`ruff_format` -> `RuffFormat`, `git-lfs` -> `GitLfs`).
- Nested subcommands become nested generic classes (`compose.up` ->
  `Docker.Compose.Up`), each parameterised by its depth's TypeVar
  (`_R`, `_R2`, `_R3`, ...).
- Every class derives from `ToolBase[<tv>]` (`from livery.tools import Tool as ToolBase`).
- Reserved module import names (`Argv`, `ToolBase`, `Flag`, `Value`,
  `ValuedFlag`, `PathLike`, `Sequence`, `Any`, `Literal`, `Self`,
  `TypeAlias`, `TypeVar`): if the root or any verb class name lands in
  this set, `render_python_stub` raises `NameCollision`
  (`reserved_import_collision`), and orchestrators record it in
  `skipped[name]`.
- `_safe(name)` replaces `-` with `_`, prefixes `_` if the result starts
  with a digit (`3way` -> `_3way`), and appends `_` if it is a Python
  keyword (`import` -> `import_`). It is used for both option parameter
  names and subcommand attribute names in Python `.pyi` stubs.
- Structural method parameters (`self`, `args`, `flags`) are dropped
  from typed option lists (they still flow through `**flags: Any`).
- Duplicate safe parameter names keep only the first occurrence.

### Positional shapes and methods

- `positional == "none"`: keyword-only separator `*,` (dropped when no
  typed options follow, leaving `(self, **flags: Any)`).
- `positional == "required"`: positional-only leading parameter
  `<lead>: str | PathLike[str], /, *args: str | PathLike[str]`, unless
  `<lead>` collides with `_RESERVED = {"self", "args", "flags"}` or any
  option's `_safe(name)`, in which case fall back to
  `*args: str | PathLike[str]`.
- `positional == "any"` (default): `*args: str | PathLike[str]`.
- Every `__call__` ends with `**flags: Any` and returns the depth TypeVar.
- Every class exposes `@property def argv(self) -> <QualifiedName>[Argv]: ...`
  (wrapped across lines if indented length exceeds 88 characters).
- Any class with subcommands also exposes `def flags(self, ..., **flags: Any) -> Self:`.
- Bare groups without a root verb emit `def __call__(self, *args: Any, **flags: Any) -> <tv>: ...`.

### Option annotations and hoisted aliases

| Option shape | Annotation |
| --- | --- |
| `type_name == "bool"` | `Flag` |
| `optional_value == True` | `ValuedFlag` |
| non-empty `choices` | `<Alias> | Sequence[<Alias>] | None` (hoisted) |
| otherwise | `Value` |

Choice sets for non-bool, non-`optional_value` options are hoisted to sorted
module-level `TypeAlias` definitions keyed by `(option.name, tuple(option.choices))`.
Alias names start from `python_class_name(_safe(option.name))`. If that
name collides with a generated class name, reserved import, or earlier
alias, append `2`, `3`, ... until free. Choice values are double-quoted
with `\` and `"` escaped.

### Imports

Only imports referenced by code (excluding docstrings) are emitted:

- `from collections.abc import Sequence` when `Sequence[` appears
- `from os import PathLike` when `PathLike` appears
- `from typing import ...` containing `Any`, optional `Literal`,
  optional `Self`, optional `TypeAlias`, and `TypeVar`
- `from livery.tools import ...` containing sorted used names from
  `Argv`, `Flag`, `Value`, `ValuedFlag`
- `from livery.tools import Tool as ToolBase`

### Docstrings and escaping

- Backslashes in help prose are doubled.
- Tokens containing `][` are wrapped in backticks (unless already
  backtick-prefixed).
- When `] [` appears anywhere in the text, every token containing `[` or
  `]` is wrapped in backticks (unless already backtick-prefixed).
- Summary lines wrap at `84 - 4 * depth` (and `82 - 4 * depth` when a
  standalone summary initially fits on one line).
- Leading `#` or `>` at the start of any wrapped summary line is escaped
  as `\\#` or `\\>`.
- `Args:` entries stay on one line each, with trailing periods trimmed
  before appending metadata sentences:
  - `list[str]`: `May be repeated: a list emits the flag once per item`
  - `optional_value`: ``Value optional: `True` for the bare flag, or pass one``
  - `negation`: ``Defaults on. `<name>=off` emits `<negation>` `` (when `default is True`) or `` `<name>=off` emits `<negation>` ``
  - otherwise, non-empty/non-False `default`: ``Defaults to `<default>` ``
  - `until`: `Gone since <until>`; else `since`: `Added in <since>`
  - `not_on`: `Not available on <listed>` (`A`, `A and B`, `A, B and C`)

### Platform phrase (`platforms_phrase`) and index (`handles.pyi`)

- `platforms_phrase([])` -> `"this machine"`
- `platforms_phrase(["Linux"])` -> `"Linux"`
- `platforms_phrase(["Linux", "macOS"])` -> `"Linux and macOS"`
- `platforms_phrase(["Linux", "macOS", "Windows"])` -> `"Linux, macOS and Windows"`
- `render_python_observation(name, observation, *, in_process=False)`
  renders the stub for a single observed version with its `in_process`
  header status.
- `render_python_handles(names, banner=...)` writes optional `# ` banner
  lines, `from livery.tools import Result`, re-exported stub classes
  (`from livery.tools_stubs.stubs.<name> import <Class> as <Class>`),
  a blank line, and `<name>: <Class>[Result]` bindings.

## Vectors

Golden vectors live in [vectors/stubs.json](vectors/stubs.json).
