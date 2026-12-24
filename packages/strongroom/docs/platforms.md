# Platforms

Strongroom runs without SQLite or required C extensions across macOS, Linux,
and Windows (Python 3.11+):

- **Durability**: `F_FULLFSYNC` on macOS, `os.fsync` elsewhere under
  `durability = "full"`.
- **Random reads**: `os.pread` where available, locked `seek`/`read` fallback
  on Windows.
- **Process liveness**: POSIX `os.kill(pid, 0)` and Windows `OpenProcess` /
  `GetExitCodeProcess`, isolated inside `livery.strongroom._store`.
- **Filesystem safety**: `portable` profile (default) with deterministic
  uppercase `%XX` escaping for forbidden characters, Windows reserved names,
  and case-insensitive sibling collisions; `Path.resolve()` real-path symlink
  containment; `0o555` POSIX read-only view sealing; and hardlink mode
  isolation when a single digest appears as both blob and executable.
