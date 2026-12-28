# toolroom

The pinned tool store over strongroom: specs, a machine-wide home, verified
installs, and CLI stubs.

```python
from pathlib import Path

from livery.strongroom import FolderSource
from livery.toolroom import Home, Record, Store, records_in

store = Store(
    Home(Path.home() / ".local/share/toolroom"),
    sources=[FolderSource(Path("/mirrors/tools/store"))],
)
records = [Record.load(path) for path in records_in(Path("records"))]
ensured = [store.ensure(record, record.versions[-1]) for record in records]
store.link(ensured, Path(".toolroom/bin"))
delta = store.delta(ensured, Path(".toolroom/bin"))
```

A record names a tool, every version tracked, and per version and host the
artifact's URL and sha256 with the deployment resolved through the record's
layers. The store lands the artifact by that digest, extracts it, collects it
as a tree, and names the tree under `tools/<name>@<version>` in a
machine-wide strongroom store.

The typed Python handles live in `livery-tools` (`livery.tools`). This package
owns the store, the standalone `toolroom` CLI, the closed Layer 1 surface IR
(`livery.toolroom._surface`), and the Python `.pyi` stub renderer
(`livery.toolroom._stubs_python`).

## Standalone `toolroom` CLI

`livery-toolroom` ships a standalone `toolroom` command that manages pinned
tool environments without `livery-tools`, `livery-footman`, or
`livery-workshop`.

```sh
toolroom lock
toolroom create
toolroom run -- ruff --version
```

## Install

```sh
uv add --dev livery-toolroom        # or: pip install livery-toolroom
```

`livery-toolroom` depends at runtime only on `livery-strongroom` and `pynacl`,
and requires Python 3.11+. The docs live at
[docs.livery.sh/packages/toolroom](https://docs.livery.sh/packages/toolroom/).
MIT licensed.
