# The toolroom-env standard

`toolroom-env` is a language-neutral standard for pinned tool
environments backed by a shared strongroom store. The Python package
beside this directory is its reference implementation, not its
definition. The line: this standard defines what must be byte-identical
across implementations, the conformance suite defines what must be
behaviour-identical, and everything else is an implementation's
business.

## Specification documents

| File | Specifies |
| --- | --- |
| [table.md](table.md) | `[toolroom]` TOML configuration, discovery, `records`, `overrides`, and refusals |
| [record.md](record.md) | `.jsonl` tool records, 4-layer layout inheritance, deployment resolution, `version_key`, and refusals |
| [index.md](index.md) | `pointer.json`, per-tool strongroom trees, HTTP layout, and local-record layering |
| [lock.md](lock.md) | TOML `toolroom.lock` (`schema = 1`), embedded delegated graphs, canonical bytes, and resolution |
| [env.md](env.md) | `.toolroom/` layout (`bin/`, `.links.json`, Windows trampolines, `receipts/`, `toolroom.json`, `stubs.json`), `host-allowed` stat stamps, and shell emission |

## Golden vectors and conformance

- `vectors/` holds JSON golden vectors with `cases` (exact canonical
  bytes, digests, ordering, or resolved values) and `refusals` (inputs
  every implementation must reject, with a required diagnostic phrase):
  - [vectors/version.json](vectors/version.json)
  - [vectors/scope.json](vectors/scope.json)
  - [vectors/record.json](vectors/record.json)
  - [vectors/lock.json](vectors/lock.json)
  - [vectors/env.json](vectors/env.json)
- [conformance/README.md](conformance/README.md) and
  [conformance/lifecycle.json](conformance/lifecycle.json) pin end-to-end
  environment lifecycle behaviour (`create`, `refresh`, `check`, `remove`,
  `host-allowed`, and offline mirror rebuild).

## Running conformance

In this repository, `pytest packages/toolroom/tests/test_spec_vectors.py
packages/toolroom/tests/test_spec_conformance.py` (or `fm check`)
executes every vector and conformance scenario against the reference
implementation. Any second implementation (for example in Rust) runs the
exact same JSON files against its own engine.

## Out of the standard

CLI flag formatting, terminal progress output, Python `.pyi` stub
generation (rendered by `livery-toolroom` for `livery-tools`), workshop policy rules (such as
verdict-phase host-allowance restrictions), and registry authoring
machinery (owned by `livery-toolroom-registry`).
