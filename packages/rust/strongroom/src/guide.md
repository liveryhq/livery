# Guide

## Store and read bytes

All writes go through a batch. Nothing is visible to other readers until the
batch is committed, and dropping it discards the work.

```rust
use livery_strongroom::{Algorithm, Store, StoreOptions};

# fn main() -> livery_strongroom::Result<()> {
# let dir = std::env::temp_dir().join(format!("strongroom-guide-a-{}", std::process::id()));
# let _ = std::fs::remove_dir_all(&dir);
# std::fs::create_dir_all(&dir).unwrap();
let store = Store::create(dir.join("store"), Algorithm::Sha256, &StoreOptions::default())?;

let mut batch = store.batch()?;
let first = batch.put(b"hello")?;
let again = batch.put(b"hello")?;
batch.commit()?;

assert_eq!(first, again); // stored once
assert_eq!(store.get(first)?, b"hello");
# Ok(())
# }
```

Use `Store::open` for a store that already exists.

## Snapshot a directory and check it out

`collect` stores a whole directory and returns one digest for all of it. `view`
writes that snapshot to a new place. Large files are cloned or hard-linked from
the store where the filesystem allows it, so a checkout can take little extra
disk space.

```rust
use livery_strongroom::{
    Algorithm, CollectOptions, StatusOptions, Store, StoreOptions, ViewOptions,
};

# fn main() -> livery_strongroom::Result<()> {
# let dir = std::env::temp_dir().join(format!("strongroom-guide-b-{}", std::process::id()));
# let _ = std::fs::remove_dir_all(&dir);
# std::fs::create_dir_all(dir.join("project")).unwrap();
# std::fs::write(dir.join("project/config.txt"), "debug = false").unwrap();
# let store = Store::create(dir.join("store"), Algorithm::Sha256, &StoreOptions::default())?;
let mut batch = store.batch()?;
let snapshot = batch.collect(dir.join("project"), &mut CollectOptions::default())?;
batch.commit()?;

let (view, _stats) = store.view(
    snapshot.digest,
    dir.join("checkout"),
    &ViewOptions::default(),
)?;

std::fs::write(view.path().join("config.txt"), "debug = true").unwrap();
let status = view.status(&mut StatusOptions::default())?;
assert_eq!(status.modified, ["config.txt"]);
# Ok(())
# }
```

A snapshot has every file of the directory, or `collect` fails. The default profile,
`Profile::Portable`, only stores names that work on every platform. So a directory with
a file called `aux.c` or `what?.md` is refused, and the error lists the paths. You can
rename the files, ignore them with a filter, or set `CollectOptions::skip_unstorable`.
That option leaves them out and lists them in `CollectedTree::quarantined`, so look there
before you delete the directory. `View::status` lists the same paths in
`ViewStatus::quarantined`.

To store such names, create the store with `Profile::Permissive` in `StoreOptions`. Its
snapshots may not check out on Windows.

Pass `ViewOptions::read_only()` for a checkout that nobody should edit. Its large files
can be hard links to the store's own files, so don't make them writable and change them:
that changes the store too.

`View::update` moves an existing checkout to another snapshot and only touches
the files that differ.

A view keeps the options it was made with, so `Store::open_view` needs only its path. You
can move the directory: open the view at its new path, and the store records where it is.

## Name things

Digests are exact but hard to remember. A ref is a name that points at a digest.
Refs live in namespaces, which you declare when you create or open the store.
Updates can state what they expect to replace, so two processes can't silently
overwrite each other.

```rust
use std::collections::BTreeMap;
use livery_strongroom::{
    Algorithm, Namespace, NamespaceConfig, RefCommitOptions, RefExpect, Store, StoreOptions,
};

# fn main() -> livery_strongroom::Result<()> {
# let dir = std::env::temp_dir().join(format!("strongroom-guide-c-{}", std::process::id()));
# let _ = std::fs::remove_dir_all(&dir);
# std::fs::create_dir_all(&dir).unwrap();
let mut options = StoreOptions::default();
options.namespaces = vec![Namespace::new("releases", NamespaceConfig::default())?];
let store = Store::create(dir.join("store"), Algorithm::Sha256, &options)?;

let mut batch = store.batch()?;
let build = batch.put(b"build output")?;
batch.set_ref("latest", build, BTreeMap::new(), RefExpect::Absent)?;
batch.commit_refs("releases", &RefCommitOptions::default())?;

let latest = store.ref_entry("releases", "latest")?.expect("just set");
assert_eq!(latest.target()?, build);

// A second writer that also expects the name to be free is refused.
let mut late = store.batch()?;
let other = late.put(b"another build")?;
late.set_ref("latest", other, BTreeMap::new(), RefExpect::Absent)?;
assert!(late.commit_refs("releases", &RefCommitOptions::default()).is_err());
# Ok(())
# }
```

Refs also decide what is kept. `Store::sweep` deletes objects that no ref, view
or unfinished batch needs.

A sweep also keeps the objects of a view that it can't find, because its directory may
have been moved or be on a disk that is not mounted. It lists those views in
`SweepReport::missing_views`. When you deleted the directory yourself, pass the id to
`Store::forget_view`, or set `SweepOptions::forget_missing_views` for all of them.
`View::remove` deletes a view with its directory and needs neither.

The store records its views in its `index` directory. If you delete that directory, open
every view by its path before the next sweep.

## Copy between stores

Ask one store for a pack of what the other lacks, and send the bytes however you
like.

```rust
use livery_strongroom::{Algorithm, CollectOptions, ExportOptions, Store, StoreOptions};

# fn main() -> livery_strongroom::Result<()> {
# let dir = std::env::temp_dir().join(format!("strongroom-guide-d-{}", std::process::id()));
# let _ = std::fs::remove_dir_all(&dir);
# std::fs::create_dir_all(dir.join("data")).unwrap();
# std::fs::write(dir.join("data/a.txt"), "a").unwrap();
# let here = Store::create(dir.join("here"), Algorithm::Sha256, &StoreOptions::default())?;
# let there = Store::create(dir.join("there"), Algorithm::Sha256, &StoreOptions::default())?;
let mut batch = here.batch()?;
let old = batch.collect(dir.join("data"), &mut CollectOptions::default())?.digest;
batch.commit()?;
there.import_pack(&here.export_pack(&[old], &[], &ExportOptions::default())?)?;

std::fs::write(dir.join("data/b.txt"), "b").unwrap();
let mut batch = here.batch()?;
let new = batch.collect(dir.join("data"), &mut CollectOptions::default())?.digest;
batch.commit()?;

// `there` already has `old`, so only the new file and directory are sent.
assert_eq!(here.missing_objects(&[new], &[old])?.len(), 2);
there.import_pack(&here.export_pack(&[new], &[old], &ExportOptions::default())?)?;
assert!(there.get(new).is_ok());
# Ok(())
# }
```

A store can also read from others as it needs objects: a local folder or a static
HTTP server. See `StoreOptions::sources`. An object from such a source is read into
memory as a whole, so it has to fit there. `StoreOptions::source_limits` sets how
much a source may send.

Each object that a read does not find here is fetched and saved by itself. When you know
which objects you will read, name them all to `Store::fetch_many` first. It fetches
objects that lie close together in one request and saves them together. `Store::view`
does this for the files it places.

## The main types

| Type | What you do with it |
| --- | --- |
| `Store` | Open a store, read objects and refs, compare and merge trees, clean up |
| `WriteBatch` | Make every change: add bytes, files, directories, maps and refs |
| `View` | Work with a directory checked out from the store |
| `ObjectReader` | Read part of a large object without loading all of it |
| `Map` | Look up and scan a large sorted map kept in the store |

Every error has a stable `code()` to match on and a message written for people.
