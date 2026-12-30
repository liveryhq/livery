# tools

Typed surfaces for command-line tools, generated from the tools themselves.

```python
from livery.tools import cmake, git

git.switch("-c", "release/v1.4")
cmake("--build", "build", parallel=8)
```

`livery-tools` (`livery.tools`) translates keyword arguments into command-line
flags mechanically, chains subcommands through attribute access, builds raw
command lines via `.argv`, and provides `livery.tools.testing.answers()` for
deterministic tests without spawning subprocesses.

When `livery-footman` is orchestrating in the same process, calls route through
footman's `run()` automatically; standalone, calls spawn plain subprocesses and
return `Result` (raising `ToolError` on non-zero exit unless `nofail`).

The pinned binary tool store, standalone `toolroom` CLI, closed surface IR, and
`.pyi` stub renderer live in [`packages/toolroom/`](../toolroom/README.md)
(`livery-toolroom`).

## Install

```sh
uv add --dev livery-tools        # or: pip install livery-tools
```

`livery-tools` has zero runtime dependencies and requires Python 3.11+.
The docs live at [docs.livery.sh/packages/tools](https://docs.livery.sh/packages/tools/).
MIT licensed.
