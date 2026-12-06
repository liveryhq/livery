# Tool index and local-record layering

Clients resolve tools through a `Catalogue`, opened from an index
(local directory or HTTP(S) base URL), a directory of `.jsonl` records,
or a layered combination of an index and local records.

## Index layout

An index is a strongroom store with a root `pointer.json` document:

```json
{
  "schema": 1,
  "tools": {
    "<name>": {
      "tree": "sha256:<digest>",
      "record": "<fingerprint>"
    }
  }
}
```

Each tool's `tree` is a strongroom tree containing:

- `tool` (blob): canonical JSON of the tool axis.
- `versions` (blob): canonical JSON array of version strings in record
  order.
- `<version>` (tree, one per version):
  - `hosts` (tree, optional): one blob per host key holding canonical
    JSON of the resolved `Deployment`.
  - `observation` (blob, optional): metadata of the CLI surface reading
    (`date`, `help`, `platforms`, `extractor`, `absent`).
  - `surface` (blob, optional): resolved verb/option tree for the
    version.

## HTTP layout and on-demand fetching

Over HTTP(S), objects sit at:

```text
<base>/pointer.json
<base>/objects/<algorithm>/<hex[0:2]>/<hex[2:]>
```

Opening a catalogue fetches `pointer.json` alone. Each tool tree, host
tree, deployment blob, and observation/surface blob is fetched on demand
into the machine's strongroom store and verified against its digest
before use. Transient HTTP errors (`429`, `5xx`, timeouts, connection
resets) retry with linear backoff; a missing object on an HTTP index
re-reads `pointer.json` once to recover when the published index moved.

## Records-directory detection

A local directory containing `.jsonl` record files and **no**
`pointer.json` is opened directly as a records catalogue, producing
identical `Deployment` digests to an index built from those records.

## Local-record layering (`records` and `overrides`)

When `[toolroom] records` is configured alongside `[toolroom] index`:

1. Both catalogues are opened with explicit source labels (`index` and
   `records`).
2. Any tool present in **both** catalogues is **refused** naming both
   sources unless the tool name is listed in `[toolroom] overrides`.
3. Every name listed in `overrides` must exist in the local `records`
   catalogue; an unused or unknown override is refused so stale overrides
   cannot linger.
4. For every merged tool, `Catalogue.source_of(name)` records which
   catalogue supplied it, and `toolroom.lock` records that `source`
   string on the locked entry.
