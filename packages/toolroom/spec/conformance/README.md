# Conformance scenarios

Behaviour that every `livery-toolroom` implementation must share,
expressed as language-neutral JSON scenarios under this directory.
Environment state is stored exclusively in `.toolroom/state.cbor`
(`schema = 1`).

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
| `create` | optional `env` (default `.toolroom`), optional `named`, optional `lock`, optional `offline`, optional `sources` (`mirror`, `none`, `empty_folder`, `policy_denied`), optional `strict_sources`, optional `forbid_origin`, optional `modes`, optional `expect_installed`, optional `expect_source`, optional `expect_error_code`, optional `expect_error_contains` | Materialise the environment via `Env.create`, writing `.toolroom/state.cbor` and root lease metadata. |
| `refresh` | same as `create` | Idempotently refresh an existing environment via `Env.refresh`. |
| `check` | optional `env`, optional `named`, optional `lock`, `expect` (tool -> substring, `""` for healthy) | Run `Env.check` against `.toolroom/state.cbor` and assert each tool's status. |
| `check_state` | optional `env`, optional `named`, `expect_schema`, `expect_bstr32_fields`, `expect_tree_for`, `expect_no_legacy` | Decode `.toolroom/state.cbor` and verify its schema, raw 32-byte digest/tree fields, and absence of legacy JSON files. |
| `gc` | optional `dry_run`, optional `max_age_days`, `expect_pruned_leases`, `expect_kept_leases`, `expect_removed_views` | Run `Home.gc` over `<home>/roots/*.cbor`, verifying lease pruning, retention, and view cleanup. |
| `remove` | optional `env`, optional `named`, `expect_removed` (bool), optional `expect_store_view` (`name@version`) | Run `Env.remove`, removing `.toolroom/state.cbor` and managed links while keeping `Home.tools/<name>@<version>` intact. |
| `set_host_binary` | `tool`, `version`, optional `present` (bool) | Configure a synthetic host binary on `PATH` for `host-allowed` scenarios. |
| `wipe_env` | optional `env`, optional `named` | Delete an environment directory without calling `Env.remove`, leaving an orphaned lease for `gc` to prune. |
| `wipe_home` | | Remove the entire `<home>` cache to test full offline rebuild from mirrors. |

## Files

| File | Pins |
| --- | --- |
| [lifecycle.json](lifecycle.json) | `create`, `refresh`, `check` (ok, version drift, missing receipt), `check_state` (`state.cbor` schema and `bstr(32)` fields), `gc` lease retention/pruning, `remove` preserving store views, `host-allowed` hit/cache/fallback, `strict-sources`, `PolicyDenied` fail-closed refusal, and offline rebuild |
