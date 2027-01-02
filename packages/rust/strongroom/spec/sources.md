# Tier Backends and Sources

`Tier` mirrors a synchronous object store (`get`, `get_at_most`, `get_range`,
`get_ranges`, `head`, `list`, `put` with `if_none_match`, `cas`, `remove`, `capabilities`,
plus `fs`-gated `local_path`) with opaque `grant` / header threading on every
call. `MemoryTier` adds Sans-IO async-host bridging (`seed`, sparse
non-overlapping byte-extent `seed_range`, demand-paging miss capture
`take_missing_reads`, and dirty-write journal `take_writes`) so `wasm32` /
Worker hosts drive synchronous `Store` operations without `async` in Rust.

- HTTP backends pool keep-alive connections per thread and origin.
- Redirects strip authorization and grant headers whenever `(scheme, hostname,
  port)` changes, including `https -> http` downgrades.
- Transport exception handling wraps only network I/O and never converts
  caller exceptions (such as local disk-full `OSError`) into `Unreachable`.
- HTTP `401`, `403`, and `451` raise `PolicyDenied`. HTTP `404` raises
  `MissingObject`. Every other status, and a source that does not answer, raises
  `Unreachable`.

## A store is not its own source

A store that read from itself would take its own copy of an object for a second
one, and `evict` would delete the only one. So a source whose `strongroom.cbor`
has the `store_id` of the store is refused with `Manifest`.

- A source on a local medium is asked when the store opens.
- A source with `capabilities().network_fs` is asked before the first read from it.
  Opening a store therefore sends no request, and reads of local objects do not
  depend on any source.
- A missing or unreadable `strongroom.cbor` shows no other store and is not an
  error. Objects are read from such a source as from any other.
- The answer is kept. A source that could not be reached is asked again.

## HTTP requests

- The connect timeout covers opening a connection. The transfer timeout is the
  longest wait for a response, and then for the next bytes of its body. A slow
  body that keeps arriving never times out.
- A connection error, a body that breaks off, and the statuses `429` and `503`
  are tried three times in all. The waits are 100 ms and 400 ms, or what
  `Retry-After` asks for in seconds, and at most 5 s. A timeout is not retried.
- Requests carry `Accept-Encoding: identity`, because sizes and ranges count
  stored bytes.
- A range read keeps no more than the requested bytes in memory. A `200` reply
  to a range request is read up to the end of the range. A `206` reply of another
  length raises `Integrity`.

## Limits on what a source sends

A source decides how much it sends, so every read has a limit. An HTTP tier
compares the announced length with it before it reads the body, and stops reading
at the limit. A reply that is too long raises `out_of_range` and is not retried.

| Read | Limit | Default |
| --- | --- | --- |
| Loose object | `SourceLimits::object_bytes` | 4 GiB (512 MiB on 32-bit targets) |
| `listing.cbor`, `.idx` | `SourceLimits::index_bytes` | 1 GiB (256 MiB on 32-bit targets) |
| `strongroom.cbor` | fixed | 64 KiB |
| Pack entry | `plain_size` of its index row, plus 1/128 of that and 1 KiB | |
| Object from an origin URL | `SourceLimits::origin_bytes` | 64 GiB |

- `plain_size` itself is at most `StoreOptions::max_pack_entry_bytes`. This is
  checked before the entry is requested.
- A loose object from a source is read into memory as a whole before it is
  verified and stored. So are pack entries, listings and pack indexes. An object
  from an origin URL is written to a staging file as it arrives.
- `HttpTierOptions::max_body_bytes` limits `HttpTier::get`, and how far a server
  that ignores `Range` is read.

## Reading an object through sources

Sources are asked in order, and the first verified copy is stored and returned. A
source that fails does not keep the next one from being asked. Without a copy,
the read reports the first of these that applies:

1. `Integrity`, or a format error, if a source answered with wrong or too many
   bytes.
2. `Unreachable`, if a source did not answer.
3. `MissingObject`, if every source answered without the object.

`PolicyDenied` from a source ends the search at once.

A `.idx` that is not a valid pack index hides only its own pack. It counts as
wrong bytes, so a read reports it only if no source has the object.

An engine keeps the pack list of each source. A pack list or a pack index that
the source did not send is not kept, so the next read asks again. A damaged
`.idx` is read again with the next read of the pack list. When an object is in none of
the known packs, a source that can list its keys is listed again. `listing.cbor`
is read again only if the last read is at least 5 s old, or if a pack that it
names is gone.

## Fetching for a checkout

`Store::view`, and an update of a view, know which objects they will read. They fetch
the missing ones that are in packs of a source as a group, before they read them:

1. the directories, one level of the tree after another
2. the recipes of files that are stored in chunks
3. the other files, and the chunks that the recipes name

- Objects of one pack that lie at most 64 KiB apart come in one request. A request
  asks for at most 8 MiB, unless one object is longer, and an object has at most
  `max_pack_entry_bytes`. Up to `ViewOptions::max_workers` requests run at the same
  time. Each keeps its reply in memory, and up to 8 MiB of bases that lie elsewhere.
- At most about 100,000 objects are looked for at a time, so memory does not grow with
  the size of a file.
- Every object is verified as if it was read alone. Each group is saved in packs, once.
- A sweep may run in between. A directory or a recipe is therefore saved before what it
  names.
- A reply that is wrong or cut off costs only its own request. A source that cannot be
  reached gets no more requests from the group, and the next source is asked. A denied
  request ends the group. When a pack is gone, the list of the source is read again.
- A group asks each source for packs only. An object that is a loose file in one source
  and in a pack of a later one therefore comes from the later one.
- A group reports no failure. What it could not fetch or save is read alone
  afterwards, by the rules above. After a failed save, no group is fetched for 60 s.
- A file above `pack_threshold` is always read alone, because it becomes a loose file
  that views can share.

## Explicit fetch

`Store::fetch` asks the sources first. Unless they denied the request, it then
tries the given origin URL and each configured one for the digest. A mirror that
denies the request, does not answer, breaks off, or sends other bytes does not
keep the next one from being tried. Without a copy, the fetch reports wrong bytes
before a denied request, a denied request before a mirror that did not answer,
and `MissingObject` if every mirror answered `404` or `410`.
