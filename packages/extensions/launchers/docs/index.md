<!-- Seeded from the package-base seeds at
     birth; this file is the workspace's own. Edit it directly:
     nothing rewrites it.
-->
# livery-extensions-launchers

Cross-platform double-clickable launchers at the repository root for
entering an interactive workspace shell or opening VS Code with the full
workspace environment. A workspace turns it on by listing the extension:

```toml
[workspace]
extensions = ["launchers"]
```

`fm sync` renders the launchers directly at the repository root so every
checkout and worktree can be opened from its own directory:

| Platform | Files | Behaviour |
| --- | --- | --- |
| **Windows** | `setup.ps1`, `shell-pwsh.bat`, `shell-bash.bat`, `vscode.bat` | `setup.ps1` mirrors `setup.sh` in PowerShell; `shell-pwsh.bat` prefers `pwsh.exe` with `powershell.exe` fallback (inside Windows Terminal when available); `shell-bash.bat` locates Git Bash without touching WSL; `vscode.bat` syncs via `setup.ps1` and launches VS Code inheriting the entered environment. |
| **macOS** | `shell.command`, `vscode.command` | Marked executable (`+x`) for Finder double-click. Runs `setup.sh` to keep `.venv` and locked tools current, then starts an entered shell (`fm shell`) or VS Code inheriting the workspace environment. |
| **Linux** | `shell.sh`, `vscode.sh` | Marked executable (`+x`). Runs `setup.sh` and starts an entered shell (`fm shell`, handing off to `$TERMINAL` or `x-terminal-emulator` when launched without a TTY) or VS Code inheriting the workspace environment. |

## Configuration

Every option is optional under `[launchers]` in the root `workshop.toml`:

```toml
[launchers]
platforms = ["windows", "macos", "linux"]
targets = ["shell", "vscode"]
setup-ps1 = true
```

Removing a platform or target (or removing `"launchers"` from
`[workspace] extensions`) causes `fm sync` to withdraw unedited files it
no longer renders.
