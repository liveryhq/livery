# Tool index, signing, and local-record layering

Clients resolve tools through a `Catalogue`, opened from an index
(local directory or HTTP(S) base URL, defaulting to
`https://tools.livery.sh`), a directory of `.jsonl` records, or a
layered combination of an index and local records.

## Index layout (`schema = 2`)

An index is a strongroom v2 store (`strongroom.cbor`, `layout = 1`) with a root
`pointer.json` document, a `listing.cbor` pack directory listing, an optional
`keys.json` delegation document, and a `THIRD-PARTY-LICENSES` file:

```json
{
  "algorithm": "sha256",
  "expires": "2027-01-16T00:00:00Z",
  "schema": 2,
  "tools": {
    "<name>": {
      "core": "sha256:<core-blob-digest>",
      "record": "sha256:<record-digest>",
      "surface": "sha256:<surface-tree-digest>"
    }
  },
  "version": 1,
  "signatures": [
    {
      "alg": "ed25519",
      "keyid": "sha256:<key-id>",
      "sig": "<base64-ed25519-signature>"
    }
  ]
}
```

Signed `pointer.json` (`schema = 2`) documents require a positive monotonic
integer `version >= 1` and a valid future RFC 3339 UTC `expires` timestamp
inside the signed payload, and `keys.json` (`schema = 1`) documents require a
positive monotonic integer `version >= 1`, even on first contact with no prior
`state.json`. Consumers persist verified `pointer.json`, `keys.json`, and
per-index high-water marks `(keys_version, pointer_version)` under
`<home>/indexes/<index-hash>/`: any unversioned document, lower `keys.json` or
`pointer.json` version, or missing or expired `pointer.json` `expires`
timestamp is refused, and `--offline` reads verify from the local cached
documents without touching the network. Unsigned local directory indexes without `index-key` do
not call `verify_pointer`.

Core tool data and CLI surface/stub data are strictly separated:

1. **Core blob (`tools[name]["core"]`, required):** one strongroom blob
   per tool containing deterministic CBOR matching this shape:

   ```json
   {
     "tool": { "...": "Record.to_json() tool axis" },
     "versions": [
       {
         "version": "1.0.0",
         "date": "2026-01-01",
         "published_at": "2026-01-01T12:00:00Z",
         "yanked": "",
         "provenance": {},
         "hosts": {
           "linux-x64": { "...": "Deployment.to_json()" }
         }
       }
     ]
   }
   ```

   Optional per-version fields (`published_at`, `yanked`, `provenance`,
   `hosts`) are omitted when empty. One HTTP GET (or HTTP `Range` request
   against a `.pack`) per tool supplies `Listed` and every host `Deployment`.

2. **Surface tree (`tools[name]["surface"]`, optional):** one strongroom
   `SRT1` tree mapping `<version>` to a subtree containing:
   - `observation` (blob, deterministic CBOR): reading metadata (`date`,
     `help`, `platforms`, `extractor`, `absent`).
   - `surface` (blob, deterministic CBOR): resolved verb/option tree for that
     version.

   Omitted for download-only records with no surface observations. Never
   fetched by `toolroom lock` or `toolroom create`; fetched only on
   `Catalogue.observation(name, version)` (one version's subtree at a
   time).

## Immutability

Published versions are immutable. Building an index against a previous
published index refuses any change to an existing `(tool, version,
host)` artifact SHA-256 digest, naming the tool, version, host, and both
digests. Compromised releases are marked `yanked` with a reason rather
than mutated.

## Pointer signing and two-level key hierarchy

Public keys use an algorithm-prefixed string format:

- `ed25519:<base64-32-bytes>` for raw Ed25519 keys (online rotating CI signing
  keys, YubiKey 5.7+ PIV Ed25519 keys, or software seeds).
- `sk-ssh-ed25519:<base64-32-bytes>:<application>` for OpenSSH FIDO2
  hardware-backed Ed25519 keys (default application `ssh:`).

A key's `keyid` is `sha256:<hex(sha256(ascii(public_key_string)))>`.

Signatures live in an algorithm-tagged multi-signature envelope
`signatures: [{alg, keyid, sig}]` computed over the canonical JSON
(`canonical()`) of the document with the `signatures` key removed:

- `alg: "ed25519"` carries a base64-encoded 64-byte raw RFC 8032 signature.
- `alg: "ssh-ed25519"` carries a base64-encoded OpenSSH `SSHSIG` v1 binary
  blob signed by a standard Ed25519 SSH key or SSH agent (such as 1Password's
  SSH agent / `op-ssh-sign` via `-Y sign -n livery-toolroom-keys` for
  `keys.json` or `-n livery-toolroom-pointer` for `pointer.json`), verified
  against an `ed25519:<base64>` public key.
- `alg: "sk-ssh-ed25519"` carries a base64-encoded OpenSSH `SSHSIG` v1 binary
  blob (from `ssh-keygen -Y sign -n livery-toolroom-keys` for `keys.json` or
  `-n livery-toolroom-pointer` for `pointer.json`). Clients verify the `SSHSIG`
  framing, namespace, embedded FIDO2 public key and application, FIDO2 User
  Presence flag (`0x01`), and Ed25519 signature over
  `sha256(application) || flags || counter || sha256(signed_data)` via
  libsodium (`pynacl`), rejecting non-canonical and small-order public keys.
- Unknown `alg` entries are ignored so future post-quantum algorithms can
  dual-sign without breaking existing clients.

Two-level key delegation with multi-root trust anchors:

1. One or more offline root keys (pinned in `DEFAULT_INDEX_KEYS` for
   `https://tools.livery.sh` or configured via comma-separated `[toolroom]
   index-key`) form a 1-of-N root anchor set (supporting primary + backup
   hardware security keys). Any pinned root key may sign `keys.json` to
   delegate one or more rotating online `pointer` keys with RFC 3339 UTC
   `expires` timestamps.
2. Each publish signs `pointer.json` with an active delegated key (or
   directly with a root key).
3. On HTTP(S) indexes, or whenever `[toolroom] index-key` is configured,
   clients verify `pointer.json` (fetching `keys.json` when a signature
   references a delegated `keyid`) and refuse unsigned, tampered,
   expired, or wrong-key pointers. Local filesystem directories without
   `index-key` remain unsigned for authoring and testing.

## HTTP layout and on-demand fetching

Over HTTP(S), static files sit at:

```text
<base>/pointer.json
<base>/keys.json
<base>/strongroom.cbor
<base>/listing.cbor
<base>/THIRD-PARTY-LICENSES
<base>/objects/pack/<name>.pack
<base>/objects/pack/<name>.idx
<base>/objects/<algorithm>/<hex[0:2]>/<hex[2:]>
```

Opening a catalogue fetches and verifies `pointer.json` (and `keys.json`
when delegated) alone. Each tool's core blob is fetched on demand into
the machine's strongroom store and verified against its digest before
use; surface trees are fetched only when stubs are generated. Transient
HTTP errors (`429`, `5xx`, timeouts, connection resets) retry with
linear backoff; a missing object on an HTTP index re-reads and
re-verifies `pointer.json` once to recover when the published index
moved.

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

## Vectors

Golden Ed25519 and two-level pointer signing vectors live in
[vectors/signing.json](vectors/signing.json).
