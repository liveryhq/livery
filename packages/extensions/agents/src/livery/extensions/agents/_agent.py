"""What coding agents read in a workspace, answered for the workshop's engine.

The extension's ``extension.toml`` names these functions as its
``[fragments]`` renders: the workshop calls each with the workspace
root while a workspace lists the extension, and writes what it answers.
``AGENTS.md`` is seeded at birth and committed for the repository's own
facts; ``.claude/`` and ``.agents/`` belong to the checkout alone,
controlled by ``[agents] enabled`` in ``workshop.toml``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import livery.footman as footman
from livery.footman import fail
from livery.workshop_sdk import (
    SdkError,
    answer,
    is_host_bound,
    load_standalone_contract,
)

AGENT = "agent"
HUMAN = "human"

#: The coding agents this extension writes local directories for.
SUPPORTED_AGENTS = ("claude", "antigravity")

#: Stable numeric prefix per section so rule files sort in section order
#: without renumbering existing files when a fragment arrives or leaves.
_SECTION_INDEX: dict[str, int] = {
    "identity": 1,
    "voice": 2,
    "standards": 3,
    "rules": 4,
    "workflow": 5,
    "gate": 6,
    "verbs": 7,
    "compositions": 8,
    "tools": 9,
}

#: Prefix for the repository's own fragments so they sort after every
#: extension-delivered section.
_OWN_INDEX = 90


@dataclass(frozen=True)
class _GuidanceItem:
    """Guidance fragment summary returned by the bound SDK host."""

    section: str
    name: str
    extension: str = ""
    source: Path | None = None
    render: object | None = None
    _text: str = ""

    def text(self, root: Path, audience: str) -> str:
        """Return the pre-resolved fragment text for *audience*."""
        del root, audience
        return self._text


def _read_contract_table(root: Path) -> Mapping[str, Any]:
    if (
        is_host_bound()
        and Path(str(answer("workshop.workspace-dir"))).resolve() == root.resolve()
    ):
        raw = answer("workshop.contract")
        return raw if isinstance(raw, Mapping) else {}
    try:
        return load_standalone_contract(str(root))
    except SdkError as err:
        fail(str(err))


def _validated_agents_table(root: Path) -> Mapping[str, Any]:
    contract = _read_contract_table(root)
    table = contract.get("agents")
    if table is None:
        return {}
    if not isinstance(table, Mapping):
        fail("agents: expected a table")
    for key in table:
        if key not in ("enabled", "require-global-fm"):
            fail(f"[agents] has no key {key!r}")
    if "enabled" in table:
        raw = table["enabled"]
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            fail("agents.enabled: expected a list of strings")
        seen: set[str] = set()
        for item in raw:
            if item not in SUPPORTED_AGENTS:
                fail(
                    f"agents.enabled: unknown agent {item!r}"
                    f" (expected {', '.join(SUPPORTED_AGENTS)})"
                )
            if item in seen:
                fail(f"agents.enabled lists {item!r} twice")
            seen.add(item)
    if "require-global-fm" in table and not isinstance(
        table["require-global-fm"], bool
    ):
        fail("agents.require-global-fm: expected a boolean")
    return table


def guidance(root: Path, audience: str) -> list[Any]:
    """Return guidance fragments for *audience* via the bound SDK host."""
    del root
    raw_items: list[Mapping[str, Any]] = answer(f"workshop.guidance:{audience}")
    out: list[Any] = []
    for item in raw_items:
        src_str = str(item.get("source") or "")
        out.append(
            _GuidanceItem(
                section=str(item.get("section") or ""),
                name=str(item.get("name") or ""),
                extension=str(item.get("extension") or ""),
                source=Path(src_str) if src_str else None,
                render=True if item.get("rendered") else None,
                _text=str(item.get("text") or ""),
            )
        )
    return out


def shipped_content(root: Path) -> tuple[tuple[str, Path], ...]:
    """Return ``(extension, content_dir)`` pairs via the bound SDK host."""
    del root
    raw: list[Mapping[str, Any]] = answer("workshop.shipped-content")
    return tuple(
        (str(item["extension"]), Path(str(item["content_dir"])))
        for item in raw
        if item.get("extension") and item.get("content_dir")
    )


def enabled_agents(root: Path) -> tuple[str, ...]:
    """The agents enabled in *root*'s ``workshop.toml`` under ``[agents] enabled``.

    Returns every supported agent when ``[agents]`` or ``enabled`` is
    absent.
    """
    table = _validated_agents_table(root)
    raw = table.get("enabled")
    if not isinstance(raw, list):
        return SUPPORTED_AGENTS
    return tuple(str(name) for name in raw)


def require_global_fm(root: Path) -> bool:
    """Whether *root*'s ``workshop.toml`` enforces global runner invocation.

    Returns ``True`` when ``[agents]`` or ``require-global-fm`` is absent.
    """
    table = _validated_agents_table(root)
    raw = table.get("require-global-fm")
    if not isinstance(raw, bool):
        return True
    return raw


def _rendered_header(prose: Any) -> str:
    """The header a rendered fragment's copy opens with."""
    return (
        f"<!-- Rendered by `{footman.prog()} sync` from the registries"
        f" {prose.extension} fills;\n"
        "     the source is the code. An edited copy is a local override,\n"
        "     kept and named until it is deleted. -->\n"
    )


def _rule_name(prose: Any) -> str:
    """The ordered filename a guidance fragment lands under in ``rules/``."""
    if not prose.extension:
        return f"{_OWN_INDEX:02d}-{prose.name}"
    index = _SECTION_INDEX.get(prose.section, _OWN_INDEX - 1)
    return f"{index:02d}-{prose.name}"


def _rule_files(root: Path) -> dict[str, str | Path]:
    """The guidance rules under ``rules/``: shipped copies and own links.

    Both readers' sets are composed, so a name two fragments would
    deliver as refuses here as it does for the site. A render that
    answers nothing for the agent is left out. The repository's own
    fragments are linked where they live in ``fragments/``, never copied.
    """
    chosen = guidance(root, AGENT)
    guidance(root, HUMAN)
    files: dict[str, str | Path] = {}
    for prose in chosen:
        target = f"rules/{_rule_name(prose)}"
        if not prose.extension:
            if prose.source is not None:
                files[target] = prose.source
            continue
        text = prose.text(root, AGENT)
        if prose.render is not None:
            if not text:
                continue
            text = _rendered_header(prose) + text
        files[target] = text.replace("\r\n", "\n")
    return files


def _agent_directory(
    root: Path,
    *,
    config_file: str,
    target_dir: str,
) -> dict[str, str | Path]:
    """Rules, skills, hooks and one config file for an agent directory.

    Skills and hooks link into the shipping extension's content, with a
    later extension's entry of one name taking an earlier one's place.
    The config file (``settings.json`` or ``hooks.json``) is a copy so
    an agent's tooling can edit it, and at most one extension ships it.
    """
    found: dict[str, str | Path] = _rule_files(root)
    owner = ""
    for extension, content in shipped_content(root):
        for kind in ("skills", "hooks"):
            shipped = content / kind
            if not shipped.is_dir():
                continue
            for entry in sorted(shipped.iterdir()):
                if entry.name.startswith(".") or entry.name == "__pycache__":
                    continue
                found[f"{kind}/{entry.name}"] = entry
        source = content / config_file
        if source.is_file():
            if owner:
                fail(
                    f"{target_dir}/{config_file} has one owner, and {owner}"
                    f" and {extension} both ship it"
                )
            owner = extension
            text = source.read_text(encoding="utf-8")
            found[config_file] = text.replace("\r\n", "\n")
    return found


def claude_files(root: Path) -> dict[str, str | Path]:
    """``.claude/``: rules, skills, hooks and ``settings.json`` when enabled."""
    if "claude" not in enabled_agents(root):
        return {}
    return _agent_directory(root, config_file="settings.json", target_dir=".claude")


def antigravity_files(root: Path) -> dict[str, str | Path]:
    """``.agents/``: rules, skills, hooks and ``hooks.json`` when enabled."""
    if "antigravity" not in enabled_agents(root):
        return {}
    return _agent_directory(root, config_file="hooks.json", target_dir=".agents")
