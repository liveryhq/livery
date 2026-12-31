# livery-workshop-sdk

Zero-dependency WASM-ready guest SDK for Livery workshop extensions.

Extensions exchange pure CBOR/WIT-serializable value records with the host
through `contextvars`-bound capabilities (`read_file`, `read_text`,
`list_dir`, `answer`, `exec`, `log`, and opt-in `read_series` /
`write_series`) without importing or coupling to the workshop engine.

- Value boundary: frozen records (`PackageInfo`, `StepInput`, `UnitResult`,
  `ExecRequest`, `ExecResult`, `DirEntry`, `ActionRequest`, `ActionResult`,
  `DeployTarget`, and `DeployOutcome`) carry only CBOR/WIT-compatible data.
- In-memory testing: `livery.workshop_sdk.testing.MemoryHost` lets extension
  suites exercise guest functions in microseconds without mounting a live
  workspace.
- Runtime dependencies: the Python standard library, nothing else.

Part of the [livery monorepo](https://github.com/liveryhq/livery).
