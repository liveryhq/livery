# Tool index, signing, and local-record layering

Clients resolve tools through a `Catalogue`, opened from an index
(local directory or HTTP(S) base URL, defaulting to
`https://tools.livery.sh`), a directory of `.jsonl` records, or a
layered combination of an index and local records. All index CBOR
documents use `schema = 1`, `snake_case` keys, and raw 32-byte CBOR
byte strings (`bstr(32)`) for SHA-256 digests.

## Index layout (`schema = 1`)

An index is a strongroom store (`strongroom.cbor`, `layout = 1`, opened
with `min_savings_pct = 100` so packed CBOR objects remain plain for
zero-dependency HTTP `Range` reads) containing:

- `pointer.cbor`: signed CBOR pointer envelope (`POINTER_SCHEMA = 1`).
- `keys.cbor` (optional): signed CBOR key-delegation envelope
  (`KEYS_SCHEMA = 1`).
- `listing.cbor`: deterministic CBOR `TierListing` of sealed packs and
  loose objects.
- `THIRD-PARTY-LICENSES`: third-party registry attributions.
- `build.json`: build cache metadata (`{"schema": 1, "records": {"fingerprint": ..., "path"?: ...}}`).

### Signed envelope format (`pointer.cbor` and `keys.cbor`)

Both `pointer.cbor` and `keys.cbor` share one deterministic CBOR
2-element array envelope:

```text
[
  payload_bytes: bstr,
  signatures: [
    {"alg": tstr, "keyid": tstr, "sig": bstr},
    ...
  ]
]
```

`payload_bytes` is the deterministic CBOR encoding of the inner payload
map. Verifiers validate signatures directly over `payload_bytes` **before**
decoding the inner CBOR payload.

### Inner payload schemas (`schema = 1`)

1. **`pointer.cbor` inner payload (`role = "pointer"`, `schema = 1`):**

   ```text
   {
     "algorithm": "sha256",
     "expires":   tstr,     # exact 20-byte ASCII YYYY-MM-DDTHH:MM:SSZ
     "role":      "pointer",
     "schema":    1,
     "tools": {
       "<name>": {
         "core":    bstr(32),          # required
         "record":  bstr(32),          # required
         "surface": bstr(32),          # optional; omitted if unread
       }
     },
     "version":   uint,     # positive monotonic integer >= 1
   }
   ```

   `decode_pointer_payload` requires `bstr(32)` digests on the wire and
   formats them as `"sha256:<hex>"` strings in memory for callers.

2. **`keys.cbor` inner payload (`role = "keys"`, `schema = 1`):**

   ```text
   {
     "keys": [
       {
         "expires": tstr,        # exact 20-byte ASCII YYYY-MM-DDTHH:MM:SSZ
         "key":     tstr,        # ed25519:<b64> or sk-ssh-ed25519:<b64>:<app>
         "keyid":   tstr,        # sha256:<hex(sha256(ascii(key)))>
         "role":    "pointer",
       }
     ],
     "role":    "keys",
     "schema":  1,
     "version": uint,            # positive monotonic integer >= 1
   }
   ```

### Content-addressed object schemas

Core tool data and CLI surface/stub data are strictly separated:

1. **Core blob (`tools[name]["core"]`, required):** one strongroom blob
   per tool containing deterministic CBOR matching:

   ```text
   {
     "tool": { ... },            # Record.to_json() tool axis (includes optional non-default "argv")
     "versions": [
       {
         "version":      tstr,
         "date":         tstr,
         "published_at": tstr,   # optional; omitted when empty
         "yanked":       tstr,   # optional; omitted when empty
         "provenance":   map,    # optional; omitted when empty
         "hosts": {              # optional; omitted when empty
           "<host>": { ... }     # Deployment.to_json()
         }
       }
     ]
   }
   ```

   One HTTP GET (or HTTP `Range` request against a `.pack`) per tool
   supplies `Listed` and every host `Deployment`.

2. **Surface tree (`tools[name]["surface"]`, optional):** one strongroom
   `SRT1` tree mapping `<version>` to a subtree containing two
   deterministic CBOR blobs:
   - `observation`:
     ```text
     {
       "date":      tstr,
       "help":      tstr,
       "platforms": [tstr],
       "extractor": uint,
       "absent":    { "<verb>": { "<option>": [tstr] } }
     }
     ```
   - `surface`:
     ```text
     {
       "<verb>": {
         "help":       tstr,
         "wraps":      bool,
         "positional": tstr,
         "lead":       tstr,
         "options": {
           "<option>": {
             "flags":          [tstr],
             "type":           tstr,
             "negation":       tstr,   # optional; omitted when empty
             "help":           tstr,   # optional; omitted when empty
             "default":        any,    # optional; omitted when null
             "choices":        [tstr], # optional; omitted when empty
             "optional_value": true    # optional; omitted when false
           }
         }
       }
     }
     ```

   Omitted for download-only records with no surface observations.
   Option identifiers in surface blobs must match
   `OPTION_NAME_RE` (`^[A-Za-z_][A-Za-z0-9_]*$`). Never
   fetched by `toolroom lock` or `toolroom create`; fetched only on
   `Catalogue.observation(name, version)` (one version's subtree at a
   time).

3. **`listing.cbor` (`TierListing`):**

   ```text
   {
     "store_id":   bstr(16),
     "packs":      [tstr],         # strictly sorted unique *.pack names
     "loose":      [bstr(32)],     # strictly sorted unique loose digests
     "pack_sizes": { tstr: uint }  # optional; keys must exist in packs
   }
   ```

## Signing and domain separation

Public keys use an algorithm-prefixed string format:

- `ed25519:<base64-32-bytes>` for raw Ed25519 keys (online rotating CI
  signing keys, YubiKey 5.7+ PIV Ed25519 keys, or software seeds).
- `sk-ssh-ed25519:<base64-32-bytes>:<application>` for OpenSSH FIDO2
  hardware-backed Ed25519 keys (default application `ssh:`).

A key's `keyid` is `sha256:<hex(sha256(ascii(public_key_string)))>`.

Every signature algorithm binds its document namespace so a signature
produced for `keys.cbor` can never verify as `pointer.cbor` or vice
versa:

- **`alg = "ed25519"`**: `sig` is a 64-byte raw RFC 8032 signature over
  the domain-separated byte string:
  - `b"livery-toolroom-keys\x00" + payload_bytes` for `keys.cbor`
  - `b"livery-toolroom-pointer\x00" + payload_bytes` for `pointer.cbor`
- **`alg = "ssh-ed25519"`**: `sig` is a raw binary OpenSSH `SSHSIG` v1
  blob signed with namespace `"livery-toolroom-keys"` or
  `"livery-toolroom-pointer"` and hash algorithm `sha512` or `sha256`,
  verified against an `ed25519:<base64>` public key.
- **`alg = "sk-ssh-ed25519"`**: `sig` is a raw binary OpenSSH `SSHSIG`
  v1 blob with the same namespace and hash algorithm rules. Verifiers
  check framing, namespace, embedded FIDO2 public key and application,
  User Presence flag (`0x01`), and the Ed25519 signature over
  `sha256(application) || flags || counter || sha256(signed_data)` via
  libsodium (`pynacl`), rejecting non-canonical and small-order public
  keys.
- Unknown `alg` entries are skipped during scanning so future algorithms
  can dual-sign alongside supported ones. If no signature uses a
  supported algorithm, verification refuses with `unsupported_algorithm`.

## Timestamps, expiry, and rollback protection

All `expires` fields in `keys.cbor` and `pointer.cbor` must be exact
20-byte ASCII RFC 3339 UTC `Z` timestamps (`YYYY-MM-DDTHH:MM:SSZ`).
Timezone offsets, fractional seconds, and lowercase `t`/`z` are refused
with `invalid_timestamp`.

1. **Two-level delegation (1-of-N roots):** one or more offline root
   keys (pinned in `DEFAULT_INDEX_KEYS` for `https://tools.livery.sh` or
   configured via comma-separated `[toolroom] index-key`) may sign
   `keys.cbor` to delegate rotating `pointer` keys. `pointer.cbor` may
   be signed by an active delegated key or directly by a root key.
2. **Expiry:**
   - A delegated key in `keys.cbor` is active only when
     `expires > now`. If the pointer matches only an expired delegated
     key, verification refuses with `expired_key`.
   - `pointer.cbor` requires a present `expires` field with
     `expires > now`; missing fails with `invalid_timestamp` and expired
     fails with `expired_pointer`.
3. **Rollback high-water marks:**
   - Both `keys.cbor` and `pointer.cbor` require a positive integer
     `version >= 1` even on first contact (`invalid_version` when absent
     or invalid).
   - Consumers persist verified `pointer.cbor`, optional `keys.cbor`,
     and `state.cbor` under `<home>/indexes/<tag>/` (where `<tag>` is
     the first 24 lowercase hex characters of
     `sha256(normalized_source)`), updated under exclusive lock
     `<home>/locks/index-<tag>.lock`:
     ```text
     {"source": tstr, "keys_version": uint, "pointer_version": uint}
     ```
   - Any `keys.cbor` or `pointer.cbor` with `version` lower than the
     persisted high-water mark is refused with `version_rollback`.
   - `--offline` reads on HTTP(S) indexes verify the cached
     `pointer.cbor` (and `keys.cbor` when delegated) against the
     persisted high-water marks without touching the network.
4. **Unsigned local directories:** local filesystem directories without
   `index-key` skip `verify_pointer` for authoring and testing. Passing
   `index-key` for an unsigned records directory refuses with
   `invalid_config`.

## Immutability

Published versions are immutable. Building an index against a previous
published index or append-only `immutability.jsonl` ledger refuses any
change to an existing `(tool, version, host)` artifact SHA-256 digest
or `published_at` timestamp. Compromised releases are marked `yanked`
with a reason rather than mutated.

## HTTP layout and on-demand fetching

Over HTTP(S), static files sit at:

```text
<base>/pointer.cbor
<base>/keys.cbor
<base>/strongroom.cbor
<base>/listing.cbor
<base>/THIRD-PARTY-LICENSES
<base>/objects/pack/<name>.pack
<base>/objects/pack/<name>.idx
<base>/objects/<algorithm>/<hex[0:2]>/<hex[2:]>
```

Opening a catalogue fetches and verifies `pointer.cbor` (and `keys.cbor`
when any signature references a non-root `keyid`) alone. Each tool's
core blob is fetched on demand into the machine's strongroom store and
verified against its digest before use; surface trees are fetched only
when stubs are generated.

Transient HTTP errors (`408`, `429`, `5xx`, timeouts, connection resets)
retry with linear backoff. On a missing object, the client re-reads and
re-verifies `pointer.cbor` once per tool to recover if the published
index moved; if the pointer is unchanged and the failure was HTTP `404`,
it retries with linear backoff for CDN propagation lag up to
`_fetch.TRIES - 1` attempts.

## Source marks and local-record layering (`records` and `overrides`)

- `source_mark(source)` returns `tree_fingerprint([source])` for a
  records directory (a directory containing `.jsonl` record files and no
  `pointer.cbor`) or `sha256` of the raw `pointer.cbor` bytes for an
  index.
- When `[toolroom] records` is configured alongside `[toolroom] index`:
  1. Both catalogues are opened with explicit source labels (`index` and
     `records`).
  2. Any tool present in **both** catalogues is **refused**
     (`invalid_config`) naming both sources unless the tool name is
     listed in `[toolroom] overrides`.
  3. Every name listed in `overrides` must exist in the local `records`
     catalogue; an unused override or `overrides` without `records` is
     refused (`invalid_config`).
  4. For every merged tool, `Catalogue.source_of(name)` records which
     catalogue supplied it, and `toolroom.lock` records that `source`
     string on the locked entry.

## Vectors

Golden Ed25519, SSHSIG, domain-separation, expiry, rollback, and
two-level pointer signing vectors live in
[vectors/signing.json](vectors/signing.json).
