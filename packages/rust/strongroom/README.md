# livery-strongroom

An embeddable, content-addressed store for files, directory trees and versioned
data. Think of it as the storage half of Git, as a Rust library, without Git's
assumptions about source code.

You give it bytes and it gives you back a digest. The same bytes always get the
same digest and are stored once. On top of that it can snapshot a directory,
write it back to disk, name snapshots, compare and merge them, and copy only the
missing pieces to another store.

## When to use it

It fits when you need to:

- **keep many similar copies of things**, such as build outputs, tool installs,
  datasets or backups, without paying for the duplicates
- **know that what you read is what was written**, because content is checked
  against its digest
- **switch a directory between versions** without copying every file again
- **share one store between several processes**
- **send only what the other side doesn't have**

It is the wrong tool for data that changes constantly in place, for queries over
many fields, or for a handful of files that a plain directory handles well. Use a
database or the filesystem for those.

## Install

```toml
[dependencies]
livery-strongroom = "0.1"
```

## Example

Snapshot a directory, give the snapshot a name, and check it out somewhere else:

```rust,no_run
use std::collections::BTreeMap;
use livery_strongroom::{
    Algorithm, CollectOptions, Namespace, NamespaceConfig, RefCommitOptions, RefExpect,
    Store, StoreOptions, ViewOptions,
};

fn main() -> livery_strongroom::Result<()> {
    // Names live in namespaces, declared when the store is created or opened.
    let mut options = StoreOptions::default();
    options.namespaces = vec![Namespace::new("releases", NamespaceConfig::default())?];
    let store = Store::create("my-store", Algorithm::Sha256, &options)?;

    // All writes go through a batch, and become visible when it is committed.
    let mut batch = store.batch()?;
    let snapshot = batch.collect("build/output", &mut CollectOptions::default())?;
    batch.set_ref("latest", snapshot.digest, BTreeMap::new(), RefExpect::Any)?;
    batch.commit_refs("releases", &RefCommitOptions::default())?;

    // Later, or in another process: find it by name and write it to disk.
    let latest = store.ref_entry("releases", "latest")?.expect("set above");
    store.view(latest.target()?, "checkout", &ViewOptions::default())?;
    Ok(())
}
```

The [guide](https://docs.rs/livery-strongroom/latest/livery_strongroom/guide/) covers storing single objects,
spotting local changes, safe concurrent updates, and copying between stores.

## Features

All four are on by default.

| Feature | What it adds | Turn it off when |
| --- | --- | --- |
| `fs` | Stores and checkouts on disk | You target WebAssembly or keep data elsewhere |
| `http` | Reading from HTTP servers | You don't need the network, or want fewer dependencies |
| `zstd` | Compressing with the C zstd library | You can't build C code. Compressed data can still be read |
| `blake3` | BLAKE3 digests as well as SHA-256 | You only allow SHA-256 |

For WebAssembly, use `default-features = false`. The store then runs in memory
or on any storage you connect by implementing the `Tier` trait. Only one `Store`
may write to such storage at a time, because the lock files that let processes share
a store need a filesystem.

## Good to know

- By default a store only takes file names that work on every platform. A snapshot of a
  directory with a name like `aux.c` or `what?.md` fails and lists the paths. Set
  `CollectOptions::skip_unstorable` to leave those files out, or create the store with
  `Profile::Permissive` to keep them.
- The API is synchronous. In async code, call it from a blocking task.
- The crate itself contains no `unsafe` code.
- The on-disk format is documented in the
  [specification](https://github.com/liveryhq/livery/tree/main/packages/rust/strongroom/spec),
  with test vectors for other implementations.

## License

MIT or Apache-2.0, at your option.
