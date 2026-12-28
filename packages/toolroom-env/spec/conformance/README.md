# Conformance scenarios

Behaviour that every `toolroom-env` implementation must share, expressed
as language-neutral JSON scenarios under this directory.

## Scenario shape

Each file holds `scenarios`, a list of independent scenarios run against
a fresh temporary directory (`home`, `records`, `mirror`, `project`).
Each scenario declares:

- `id`: unique scenario identifier.
- `records`: synthetic download/system tool records with zip payloads
  staged into `mirror` (or omitted for online-only tests).
- `steps`: ordered list of operations with `op`, operation arguments,
  and `expect`.

## Operations

| Operation | Arguments | Effect |
| --- | --- | --- |
| `lock` | `requires`, optional `hosts`, optional `host_allowed`, optional `as` | Resolve a lock against `records` and save it under `as` (default `toolroom.lock`). |
| `create` | optional `env` (default `.toolroom`), optional `named`, optional `lock`, optional `offline`, optional `modes`, optional `expect_installed`, optional `expect_source` | Materialise the environment via `Env.create`. |
| `refresh` | same as `create` | Idempotently refresh an existing environment via `Env.refresh`. |
| `check` | optional `env`, optional `named`, optional `lock`, `expect` (tool -> substring, `""` for healthy) | Run `Env.check` and assert each tool's status. |
| `remove` | optional `env`, optional `named`, `expect_removed` (bool), optional `expect_store_view` (`name@version`) | Run `Env.remove` and verify `Home.tools/<name>@<version>` remains intact. |
| `set_host_binary` | `tool`, `version`, optional `present` (bool) | Configure a synthetic host binary on `PATH` for `host-allowed` scenarios. |
| `wipe_home` | | Remove the entire `<home>` cache to test full offline rebuild from mirrors. |

## Files

| File | Pins |
| --- | --- |
| [lifecycle.json](lifecycle.json) | `create`, `refresh`, `check` (ok, version drift, missing receipt), `remove` preserving store views, `host-allowed` hit/cache/fallback, and offline rebuild |
