"""Direct git credential helper entry point for a local lodge.

Invoked by ``git`` via ``<python> -m livery.lodge._credential <name> <action>``
so cloned project checkouts and linked worktrees whose own ``.venv`` does not
depend on ``livery-lodge`` still authenticate cleanly without triggering a
``footman`` project handoff.
"""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    """Serve git's credential protocol for the named lodge."""
    args = sys.argv[1:] if argv is None else argv
    if not args:
        return 1
    name = args[0]
    action = args[1] if len(args) > 1 else "get"
    from livery.lodge._lifecycle import credential_helper

    credential_helper(name, action=action)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
