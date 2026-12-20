"""YAML formatting utilities and path-glob compaction shared by backends.

Backends emit workflow YAML directly with the standard library so output
stays deterministic and dependency-free. [livery.ci.compact_path_globs][]
keeps compiled path filter lists within host schema ceilings without
dropping any watched path.
"""

from __future__ import annotations

import json
import textwrap
from collections.abc import Sequence

from livery.ci._errors import CIError

#: Default maximum number of path patterns allowed by strict CI schemas.
DEFAULT_PATH_GLOB_LIMIT: int = 50
"""Maximum path patterns retained before common directory prefixes compact."""

_YAML_SPECIAL_CHARS: frozenset[str] = frozenset(
    {
        ":",
        "#",
        ",",
        "[",
        "]",
        "{",
        "}",
        '"',
        "'",
        " ",
        "\t",
        "\n",
        "\r",
        "*",
        "&",
        "!",
        "|",
        ">",
        "%",
        "@",
        "`",
        "$",
        "?",
    }
)

_YAML_KEYWORDS: frozenset[str] = frozenset(
    {
        "true",
        "false",
        "null",
        "yes",
        "no",
        "on",
        "off",
        "~",
    }
)


def yaml_scalar(value: str) -> str:
    """Format *value* as a safe YAML scalar, JSON-quoting when required.

    Args:
        value: Raw string scalar to emit.

    Returns:
        A plain YAML scalar when unambiguous, or a double-quoted string.
    """
    if (
        not value
        or value.lower() in _YAML_KEYWORDS
        or value[0] in ("-", " ")
        or value[-1] == " "
        or any(ch in _YAML_SPECIAL_CHARS for ch in value)
    ):
        return json.dumps(value)
    return value


def yaml_string(value: str) -> str:
    """Format *value* as an always-double-quoted YAML string."""
    return json.dumps(value)


def yaml_comment(text: str, *, indent: str = "") -> str:
    """Wrap *text* as YAML comment lines under *indent*, or empty when blank."""
    if not text:
        return ""
    width = max(40, 72 - len(indent))
    return "".join(f"{indent}# {line}\n" for line in textwrap.wrap(text, width=width))


def yaml_block_or_inline(value: str, *, key: str, indent: str) -> str:
    """Format a mapping entry whose string value may span multiple lines.

    Args:
        value: Scalar text, single-line or multi-line.
        key: Mapping key name.
        indent: Leading indentation for *key*.

    Returns:
        Rendered YAML mapping entry ending with a newline.
    """
    if "\n" not in value:
        return f"{indent}{key}: {yaml_scalar(value)}\n"
    body_indent = indent + "  "
    lines = value.splitlines()
    rendered = "".join(f"{body_indent}{line}\n" if line else "\n" for line in lines)
    return f"{indent}{key}: |\n{rendered}"


def _normalize_glob(pattern: str) -> str:
    cleaned = pattern.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _parent_dir(pattern: str) -> str:
    """Return the parent directory prefix of *pattern*, or empty at root."""
    trimmed = pattern.rstrip("/")
    if trimmed.endswith("/**"):
        trimmed = trimmed[:-3]
    slash = trimmed.rfind("/")
    if slash <= 0:
        return ""
    return trimmed[:slash]


def _covered_by_prefix(pattern: str, prefix: str) -> bool:
    """Return whether *pattern* is matched by ``<prefix>/**``."""
    return pattern == prefix or pattern.startswith(prefix + "/")


def compact_path_globs(
    patterns: Sequence[str], *, limit: int = DEFAULT_PATH_GLOB_LIMIT
) -> tuple[str, ...]:
    """Compact path globs to at most *limit* entries by collapsing prefixes.

    Deduplicates *patterns* in order and leaves lists already at or below
    *limit* unchanged. When *patterns* exceeds *limit*, iteratively replaces
    the deepest shared directory prefix covering two or more entries with
    ``<prefix>/**`` until the list fits. Falls back to ``("**",)`` only when
    more than *limit* unrelated root entries exist, so no watched path is
    silently dropped.

    Args:
        patterns: Path glob patterns to compact.
        limit: Maximum number of patterns permitted in the result.

    Returns:
        Compacted tuple of path glob patterns with length at most *limit*.

    Raises:
        CIError: When *limit* is less than 1 or a pattern is blank.
    """
    if limit < 1:
        raise CIError(f"path glob limit must be at least 1, got {limit}")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in patterns:
        item = _normalize_glob(raw)
        if not item:
            raise CIError("path glob pattern must be non-empty")
        if item not in seen:
            seen.add(item)
            normalized.append(item)

    if len(normalized) <= limit:
        return tuple(normalized)

    current = list(normalized)
    while len(current) > limit:
        groups: dict[str, list[str]] = {}
        for item in current:
            parent = _parent_dir(item)
            if parent:
                groups.setdefault(parent, []).append(item)
        collapsible = {
            prefix: members for prefix, members in groups.items() if len(members) >= 2
        }
        if not collapsible:
            # Try collapsing any remaining single nested entry up one level
            # before falling back to a catch-all wildcard.
            nested_prefixes = {
                parent: [item] for item in current if (parent := _parent_dir(item))
            }
            if not nested_prefixes:
                return ("**",)
            # Promote deepest nested prefix to its own parent if possible.
            deepest = max(
                nested_prefixes,
                key=lambda p: (p.count("/"), p),
            )
            grand = _parent_dir(deepest)
            target = grand or deepest
            collapsed_glob = f"{target}/**"
            next_items: list[str] = []
            inserted = False
            for item in current:
                if _covered_by_prefix(item, target):
                    if not inserted:
                        next_items.append(collapsed_glob)
                        inserted = True
                else:
                    next_items.append(item)
            current = next_items
            continue

        # Collapse the deepest directory prefix first; break ties by most
        # patterns saved, then lexicographically for determinism.
        chosen = max(
            collapsible,
            key=lambda p: (p.count("/"), len(collapsible[p]), p),
        )
        collapsed_glob = f"{chosen}/**"
        next_items = []
        inserted = False
        for item in current:
            if _covered_by_prefix(item, chosen):
                if not inserted:
                    next_items.append(collapsed_glob)
                    inserted = True
            else:
                next_items.append(item)
        current = next_items

    return tuple(current)
