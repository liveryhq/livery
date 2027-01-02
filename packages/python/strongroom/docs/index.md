# livery-strongroom-rust

This package keeps files, directories and their history in a store, and names everything
by the hash of its bytes. Equal data is kept once, damage is found when data is read, and
a name always means the same bytes.

Use it when a program needs to keep many versions of directories, to share them between
computers, or to write them to disk quickly. It is the Python package for the Rust crate
`livery-strongroom`, and both read and write the same stores.

## The parts of a store

| Part | What it is |
| --- | --- |
| object | Some bytes. Its digest, the hash of the bytes, is its name. |
| tree | A directory: names, and the digest of what each name stands for. |
| version | A tree with its history: the versions before it. |
| ref | A name that you choose, which points to a digest and can change. |
| namespace | A group of refs with the same rules, and one shared history. |
| view | A tree that is written to a directory on disk. |

Objects, trees and versions never change. A ref is the only part that does.

## Write and read objects

All writes go through a batch. Nothing in a batch is visible to others until it is
committed, which the `with` statement does at the end of the block. When the block raises,
the batch is dropped.

```python
import tempfile
from pathlib import Path

import livery.strongroom_rust as sr

store = sr.Store.create(Path(tempfile.mkdtemp()) / "store")
with store.batch() as batch:
    digest = batch.put(b"some bytes")

assert store.get(digest) == b"some bytes"
assert store.open_object(digest).read_at(5, 5) == b"bytes"
```

[livery.strongroom_rust.WriteBatch.put_file][] and
[livery.strongroom_rust.WriteBatch.put_reader][] add data that is too large for memory.

## Keep a directory and change it

[livery.strongroom_rust.WriteBatch.collect][] adds a directory and returns its tree.
[livery.strongroom_rust.Store.view][] writes a tree to a directory. The store remembers
each view, so it can tell what you changed and can move the view to another tree without
writing all files again.

```python
import tempfile
from pathlib import Path

import livery.strongroom_rust as sr

work = Path(tempfile.mkdtemp())
source = work / "source"
source.mkdir()
(source / "notes.txt").write_text("first")
(source / "debug.log").write_text("noise")

store = sr.Store.create(work / "store")
with store.batch() as batch:
    first = batch.collect(source, filter=sr.GlobWalkFilter(["*.log"])).digest

view, _ = store.view(first, work / "view")
(view.path / "notes.txt").write_text("second")
assert view.status().modified == ["notes.txt"]

with store.batch() as batch:
    second = batch.collect(view.path).digest
assert [entry.path for entry in store.diff_trees(first, second)] == ["notes.txt"]
```

To decide on each path in Python, derive from [livery.strongroom_rust.WalkFilter][].

## Change refs without losing a write

[livery.strongroom_rust.WriteBatch.commit_refs][] changes the refs of a namespace in one
step. Say with `expect` what a ref must be before the change. When another program was
faster, the store raises [livery.strongroom_rust.RefConflict][] and changes nothing.

```python
import tempfile
from pathlib import Path

import livery.strongroom_rust as sr

rules = sr.NamespaceConfig(mutation="volatile")
store = sr.Store.create(
    Path(tempfile.mkdtemp()) / "store", namespaces=[sr.Namespace("builds", rules)]
)

with store.batch() as batch:
    one = batch.put(b"build 1")
    batch.set_ref("main", one, expect="absent", meta={"by": "ci"})
    batch.commit_refs("builds")

try:
    with store.batch() as batch:
        batch.set_ref("main", batch.put(b"build 2"), expect="absent")
        batch.commit_refs("builds")
except sr.RefConflict:
    pass

assert store.refs("builds")["main"].target == one
```

The rules of a namespace say how its refs may change:

| `mutation` | What is allowed |
| --- | --- |
| `"write-once"` | A ref is set once and keeps its target. |
| `"monotone"` | A ref moves only to a version that descends from its current one. |
| `"volatile"` | A ref can move anywhere and can be removed. |

## Merge

[livery.strongroom_rust.Store.merge_trees][] merges two trees that started from the same
tree. A merge always gives a tree. Where both sides changed the same file, the tree has a
conflict with both of them, and you can store it, write it to a view, and resolve it
there later with [livery.strongroom_rust.View.resolve_conflict][].

```python
import tempfile
from pathlib import Path

import livery.strongroom_rust as sr

store = sr.Store.create(Path(tempfile.mkdtemp()) / "store")
with store.batch() as batch:

    def tree(**files: bytes) -> sr.Digest:
        return batch.put_tree(
            sr.Tree.from_unsorted(
                [
                    sr.TreeEntry.blob(name, len(data), batch.put(data))
                    for name, data in files.items()
                ]
            )
        )

    base = tree(a=b"1", b=b"1")
    ours = tree(a=b"2", b=b"1")
    theirs = tree(a=b"3", b=b"3")

assert store.merge_trees(base, ours, theirs).conflicts == ["a"]
```

## Share a store

- [livery.strongroom_rust.HttpSource][] and [livery.strongroom_rust.FolderSource][] are
  mirrors: a store gets from them what it does not have. Any web server that serves the
  files of a store is a mirror.
- [livery.strongroom_rust.Store.export_pack][] and
  [livery.strongroom_rust.Store.import_pack][] move objects between two stores as bytes,
  and leave out what the other store already has.
- [livery.strongroom_rust.Store.create_in][] keeps a store in a
  [livery.strongroom_rust.Tier][], such as memory or a bucket. Derive from that class to
  add a new place.

## Free space

The store keeps an object until you remove it. [livery.strongroom_rust.Store.sweep][]
removes what no ref, view or open batch needs, and
[livery.strongroom_rust.Store.compact][] packs the rest more tightly. Call both from time
to time. `sweep(dry_run=True)` only says what it would remove.

[livery.strongroom_rust.Store.scrub][] reads and checks every object.

## Errors

Every refusal is a [livery.strongroom_rust.StoreError][], with a subclass for each thing
that a program decides on and a `code` that does not change. An error from the operating
system is a [livery.strongroom_rust.StoreIOError][], which is also an `OSError`. An
exception that your own code raises inside a filter, a reader or a tier reaches you
unchanged.

A wrong argument, such as an unknown name, raises `ValueError` or `TypeError`.

## Threads

Calls release the GIL while they read and write, and one store can be used from any
number of threads. Each thread makes its own batch: a batch that is in use by one thread
raises `RuntimeError` in another.
