# livery-strongroom-rust

A store for files, directories and their history, in one folder on disk. It is the
Python package for the Rust crate `livery-strongroom`.

The store names everything by the hash of its bytes. That has three effects:

- **Equal data is kept once.** Ten versions of a large directory take the space of what
  changed between them.
- **Damage is found.** Bytes are checked against their name when they are read.
- **A name never changes its meaning.** A digest is a safe key for a cache, and two
  computers that have the same digest have the same data.

Git works like this for source code. This package is for programs that need the same for
their own data: build outputs, downloaded tools, datasets, or snapshots of a workspace.

```python
import tempfile
from pathlib import Path

import livery.strongroom_rust as sr

work = Path(tempfile.mkdtemp())
(work / "site").mkdir()
(work / "site" / "index.html").write_text("<h1>Hello</h1>")

rules = sr.NamespaceConfig(mutation="volatile")
store = sr.Store.create(work / "store", namespaces=[sr.Namespace("sites", rules)])

# Put a directory into the store, and give it a name.
with store.batch() as batch:
    tree = batch.collect(work / "site").digest
    batch.set_ref("latest", tree)
    batch.commit_refs("sites")

# Write it to disk again, somewhere else.
latest = store.refs("sites")["latest"].target
view, stats = store.view(latest, work / "copy")
assert (view.path / "index.html").read_text() == "<h1>Hello</h1>"
```

On a file system that can share blocks between files, such as APFS, Btrfs or ReFS, the
copy takes no extra space until a file in it changes.

Calls release the GIL while they read and write, so threads work at the same time. The
package also runs on free-threaded Python.
