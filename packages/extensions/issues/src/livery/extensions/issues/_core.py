"""Pure helpers for the issues extension: parsing, naming, policy, and closes links.

Kept separate from ``_tasks`` so importing the public API from
``livery.extensions.issues`` never registers footman tasks or groups into
the caller's ambient registry, and all imports of task-registering
``livery.workshop`` modules stay inside function bodies.
"""

from __future__ import annotations

import re
from pathlib import Path

from livery.footman import fail
from livery.forge import Repository

_KINDS = ("feat", "fix", "chore", "docs", "refactor")
_SLUG_CAP = 40
_BRANCH_ISSUE_RE = re.compile(r"^[a-z]+/(\d+)-")


def assignee_limit(root: Path) -> int:
    """The workspace's assignee limit; policy, not a forge fact.

    ``[issues] assignees`` in the root ``workshop.toml``, default 1 so
    a free GitLab needs nothing. Enforced by the workshop on every
    forge, including ones whose native limit is higher; whether the
    forge itself can honour it is ``configure``'s check.
    """
    from livery.workshop import read_contract

    contract = root / "workshop.toml"
    if not contract.is_file():
        return 1
    data = read_contract(root)
    return int(data.get("issues", {}).get("assignees", 1))


def parse_ref(token: str) -> tuple[int, str]:
    """Parse *token* as ``(number, "")`` or ``(0, title)``.

    A token [livery.extensions.workflow.parse_number][] reads as a number, ``#`` or not,
    is one; anything else is a title to file first. The ``#`` matters here:
    read as a title, ``#123`` would file a junk issue named with the hash.
    """
    from livery.extensions.workflow import parse_number

    number = parse_number(token)
    if number is None:
        return 0, token
    return number, ""


def _slug(title: str) -> str:
    kebab = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return kebab[:_SLUG_CAP].rstrip("-") or "work"


def branch_name(kind: str, number: int, title: str) -> str:
    """Return ``<kind>/<number>-<slug>``: the number carries identity."""
    return f"{kind}/{number}-{_slug(title)}"


def worktree_path(root: Path, number: int, title: str) -> Path:
    """Return where the issue's linked worktree lives under the runner's home.

    Outside every repository, so repo tooling never walks into a
    worktree, and under a per-user home so a worktree's venv
    hardlinks from the same filesystem's cache.
    """
    from livery.extensions.workflow import worktree_home

    return worktree_home(root) / f"{number}-{_slug(title)}"


def branch_issue(branch: str) -> int | None:
    """Return the issue number a ``<type>/<number>-slug`` branch carries, or None."""
    match = _BRANCH_ISSUE_RE.match(branch)
    return int(match.group(1)) if match else None


def with_closes(body: str, number: int) -> str:
    """Return *body* with its ``Closes #<number>`` trailer, present exactly once."""
    trailer = f"Closes #{number}"
    if trailer in body:
        return body
    return f"{body}\n\n{trailer}" if body else trailer


def resolve_closes(repo: Repository, branch: str, closes_flag: int) -> int | None:
    """Resolve the issue ``submit`` will link, enforcing the three guards.

    The flag beats the branch-name parse; a disagreement is printed,
    never silently resolved; and the issue must exist before
    ``Closes #N`` is written. A branch-parsed number that does not
    exist drops the link with a note (plain branches always work); an
    explicit ``--closes`` that does not exist refuses.
    """
    parsed = branch_issue(branch)
    if closes_flag:
        if parsed is not None and parsed != closes_flag:
            print(f"  note: --closes {closes_flag} beats the branch's #{parsed}")
        if repo.issue.get(closes_flag) is None:
            fail(f"--closes {closes_flag} refused: the issue does not exist")
        return closes_flag
    if parsed is None:
        return None
    if repo.issue.get(parsed) is None:
        print(
            f"  note: branch names issue #{parsed}, which does not exist;"
            " submitting without a Closes link"
        )
        return None
    return parsed


def _issue_kind(labels: tuple[str, ...], override: str) -> str:
    if override:
        return override
    for label in labels:
        _, _, kind = label.partition("kind/")
        if kind in _KINDS:
            return kind
    return "feat"
