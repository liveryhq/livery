# livery.workshop_sdk

Zero-dependency WASM-ready guest SDK for Livery workshop extensions.

## Design rules

- Value-in, value-out ABI: every record crossing the guest boundary
  ([livery.workshop_sdk.PackageInfo][], [livery.workshop_sdk.DirEntry][],
  [livery.workshop_sdk.StepInput][], [livery.workshop_sdk.UnitResult][],
  [livery.workshop_sdk.ExecRequest][], [livery.workshop_sdk.ExecResult][],
  [livery.workshop_sdk.ActionRequest][], [livery.workshop_sdk.ActionResult][],
  [livery.workshop_sdk.DeployTarget][], and
  [livery.workshop_sdk.DeployOutcome][]) is a frozen dataclass composed
  strictly of CBOR/WIT-serializable primitives. No `pathlib.Path` handles,
  sockets, repository objects, or Python callables cross the boundary.
- Scoped host capabilities: the runtime binds a
  [livery.workshop_sdk.HostBindings][] implementation for the duration of a
  guest invocation via [livery.workshop_sdk.bind_host][] (queryable via
  [livery.workshop_sdk.is_host_bound][]). Hermetic extensions use the five
  base host calls ([livery.workshop_sdk.read_file][] and its UTF-8 wrapper
  [livery.workshop_sdk.read_text][], [livery.workshop_sdk.list_dir][],
  [livery.workshop_sdk.answer][], [livery.workshop_sdk.exec][] /
  [livery.workshop_sdk.exec_tool][], and [livery.workshop_sdk.log][]), plus
  in-memory/VFS TOML helpers ([livery.workshop_sdk.parse_toml_text][],
  [livery.workshop_sdk.read_toml_section][], and
  [livery.workshop_sdk.TOMLDecodeError][]) and Tier-1 standalone helpers
  ([livery.workshop_sdk.find_workspace_root][] and
  [livery.workshop_sdk.load_standalone_contract][]).
- Explicit telemetry capability gates: [livery.workshop_sdk.read_series][] and
  [livery.workshop_sdk.write_series][] validate series names with
  [livery.workshop_sdk.validate_series_name][], enforce the `store_read` and
  `store_write` series sets granted to [livery.workshop_sdk.bind_host][], and
  raise [livery.workshop_sdk.SdkError][] with `code="capability_denied"` when
  undeclared.
- Stdlib-only runtime: `livery.workshop_sdk` imports only the Python standard
  library and loads its submodules lazily on first access.

## Testing guest extensions

Use [livery.workshop_sdk.testing.MemoryHost][] to bind in-memory workspace
files, directory trees, query answers, programmable tool execution handlers,
captured logs, and telemetry series in unit tests without mounting the
workshop engine.
