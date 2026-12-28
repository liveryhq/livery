# CLI stubs: Surface IR, configuration, receipt, and targets

This document defines the two-layer standard for generating typed CLI
stubs from locked tool records:

- **Layer 1 (language-neutral)**: the closed Surface IR, `[toolroom.stubs]`
  configuration and validation, surgical TOML patching rules, shared
  surface resolution (commandless-tool filtering and `env = true` nearest
  observation fallback), and the target-keyed `.toolroom/stubs.json`
  receipt (`schema = 1`).
- **Layer 2 (per-language target)**: rendering rules that map Layer 1
  data to target-language stub files. This version specifies the
  `python` (`.pyi`) target.

## Layer 1: Closed Surface IR

### Canonical option types (`OPTION_TYPES`)

Every option carries a canonical `type_name` from the closed set:

```text
("bool", "str", "int", "float", "list[str]")
```

`normalize_option_type(raw, optional_value=False)` maps record and legacy
spellings into `(canonical_type, optional_value)`:

| Input `raw` | Output `(type_name, optional_value)` |
| --- | --- |
| `"choice"` | `("str", optional_value)` |
| `"choice[]"`, `"str[]"`, `"list[str]"`, or any `"list[..."` | `("list[str]", optional_value)` |
| `"optvalue"` | `("str", True)` |
| `"bool"`, `"str"`, `"int"`, `"float"` | `(raw, optional_value)` |
| anything else | refused (`ValueError` naming unsupported option type) |

### Option identifier pattern (`OPTION_NAME_RE`)

Canonical option names must match:

```text
^[A-Za-z_][A-Za-z0-9_]*$
```

Any option name failing this pattern is refused.

### IR nodes

- `Option`: `name`, `flags`, `negation`, `help`, `type_name` (normalized
  via `normalize_option_type`), `default`, `choices`, `since`, `until`,
  `not_on`, and `optional_value` (`bool`).
- `Verb`: `name` (dotted path such as `"compose.up"`, or `""` for the
  root command), `help`, `options`, `not_on`, `wraps`, `positional`
  (`"any"`, `"none"`, or `"required"`), and `lead` (name of the required
  leading positional when `positional == "required"`).
- `ToolSpec`: `name`, `help`, `version`, `verbs`, `in_process`.

`spec_from(surface, name=..., version=..., in_process=...)` constructs a
`ToolSpec` from the record/index surface mapping (`{"help": ..., "verbs": ...}`).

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
2. Whitespace-only strings are refused.
3. POSIX absolute paths (leading `/`), backslash-rooted paths (leading
   `\`), and Windows drive paths (`<letter>:`) are refused.
4. Backslashes are replaced with `/`, and the path is split on `/`.
5. If any segment is `".."`, refuse (no traversal outside project root).
6. Drop empty and `"."` segments. If no segments remain (for example
   `"."` or `"./"`), refuse (must name a subdirectory under the root).
7. Return `"/".join(parts)`.

### Table validation (`parse_stub_targets`)

- Absent `"stubs"` returns `{}`.
- Non-table `"stubs"` is refused.
- Unknown target names are refused, naming the unknown target and
  supported targets.
- Non-string values are refused.
- `validate_table()` invokes `parse_stub_targets()` whenever `"stubs"`
  is present, so `read_table()` eagerly rejects invalid targets and
  paths.

## Surgical TOML patching (`patch_stub_targets_toml`)

Implementations update `[toolroom.stubs]` without rewriting unrelated
tables, comments, or formatting:

1. Validate input TOML (refuse invalid TOML).
2. Validate `add` and `remove` targets against `KNOWN_STUB_TARGETS`,
   normalize `add` values with `normalize_stub_relpath`, and refuse any
   overlap between `add` and `remove`.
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

## Target-keyed receipt (`.toolroom/stubs.json`)

Each project stores stub freshness metadata at `.toolroom/stubs.json`
with `schema = 1`:

```json
{
  "schema": 1,
  "targets": {
    "python": {
      "out": "typings",
      "source": "<source_mark>",
      "lock": "sha256:<hex>",
      "locked": ["ruff"],
      "tools": ["ruff"],
      "written": [
        "typings/livery/tools_stubs/handles.pyi",
        "typings/livery/tools_stubs/stubs/__init__.pyi",
        "typings/livery/tools_stubs/stubs/ruff.pyi"
      ]
    }
  }
}
```

Rules:

- Updating or removing one target MUST preserve all sibling entries
  under `"targets"`.
- Writing or removing stubs unlinks any legacy
  `<root>/.workshop/state/stubs.json` file (leaving `.workshop/state`
  intact).
- Removing a target, disabling it via `""`, or changing its `out`
  directory deletes every project-relative file listed in previous
  `targets.<target>.written` (after verifying the resolved path stays
  strictly inside `root`) and prunes now-empty parent directories up to
  `<root>/<old_out>`.
- If removing a target leaves `"targets"` empty, `.toolroom/stubs.json`
  is removed.
- **Standing cache fast-path**: when `locked` is non-empty, skip opening
  the catalogue for a target if `entry["out"] == out_rel`,
  `entry["source"] == mark`, `entry["lock"] == lock_digest`,
  `entry["locked"] == locked_names`, `entry["tools"] == locked_names`
  (so skipped tools force re-read and re-report), every file listed in
  `entry["written"]` exists on disk, and target-specific presence checks
  pass (for `python`, `stubs/*.pyi` stems minus `"__init__"` equals
  `set(tools)`).

## Target: python (`.pyi`)

Output layout under `<out>/livery/tools_stubs/`:

- `handles.pyi`: typed handle bindings for each rendered tool
- `stubs/__init__.pyi`: empty marker file
- `stubs/<name>.pyi`: one stub module per rendered tool

Legacy directories `<out>/livery/toolroom` and
`<out>/livery/tools_stubs/tools` are removed during reconciliation and
cleanup.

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
  this set, `render_python_stub` raises `NameCollision`, and
  orchestrators record it in `skipped[name]`.
- Python keyword parameter names get a trailing underscore (`_safe`).
- Structural method parameters (`self`, `args`, `flags`) are dropped
  from typed option lists (they still flow through `**flags: Any`).
- Duplicate safe parameter names keep only the first occurrence.

### Positional shapes and methods

- `positional == "none"`: keyword-only separator `*,` (dropped when no
  typed options follow, leaving `(self, **flags: Any)`).
- `positional == "required"`: positional-only leading parameter
  `<lead>: str | PathLike[str], /, *args: str | PathLike[str]`, unless
  `<lead>` collides with an option name, in which case fall back to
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

Choice sets for non-bool, non-optvalue options are hoisted to sorted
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
- `render_python_handles(names, banner=...)` writes optional `# ` banner
  lines, `from livery.tools import Result`, re-exported stub classes
  (`from livery.tools_stubs.stubs.<name> import <Class> as <Class>`),
  a blank line, and `<name>: <Class>[Result]` bindings.

## Vectors

Golden vectors live in [vectors/stubs.json](vectors/stubs.json).
