# livery-strongroom

An embeddable, content-addressed store for files, directory trees and versioned data, as
a Rust library.

## How it works

You give the store bytes and it gives back a digest. The same bytes always get the same
digest and are stored once. Everything else is built from that:

- A **tree** lists the files of a directory with their digests. Two snapshots that share
  files share their storage.
- A **ref** is a name that points at a digest. Refs live in namespaces, and a namespace
  keeps a history of its changes.
- A **view** is a directory written from a tree. The store knows what it wrote there, so
  it can show what changed and move the view to another tree.
- A **pack** holds many objects in one file. Small objects are packed when a batch is
  committed, and a pack is also how one store sends objects to another.

Deleting is separate from removing a name. A sweep finds every object that refs, views
and unfinished batches still need, and deletes the rest.

The [crate documentation](https://docs.rs/livery-strongroom) has the installation steps,
a guide with examples and the full reference. The
[specification](https://github.com/liveryhq/livery/tree/main/packages/rust/strongroom/spec)
describes the format on disk. [Benchmarks](benchmarks.md) and
[Verification](verification.md) are for people changing the crate.
