"""Internal link and fragment validation over a built Astro site directory.

Parses every built HTML file with Python's standard library HTML parser
and verifies that every internal ``href`` and ``src`` target resolves to
a file or directory index inside the built output directory, and that
every ``#fragment`` names an ``id`` attribute in its target HTML file.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from livery.footman import fail

#: URL schemes treated as external or non-file targets and left unverified.
_SKIP_SCHEMES = (
    "http://",
    "https://",
    "mailto:",
    "tel:",
    "data:",
    "javascript:",
    "//",
)

#: Tag attributes carrying internal links or asset references.
_LINK_ATTRS: dict[str, str] = {
    "a": "href",
    "link": "href",
    "script": "src",
    "img": "src",
    "source": "src",
    "iframe": "src",
}


class _HtmlCollector(HTMLParser):
    """Collect element ``id`` values and link targets from one HTML document."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record any ``id`` attribute and any link target on *tag*."""
        link_attr = _LINK_ATTRS.get(tag)
        for key, value in attrs:
            if not value:
                continue
            if key == "id":
                self.ids.add(value)
            if link_attr is not None and key == link_attr:
                self.refs.append(value)


def _resolve_target(site_dir: Path, source_file: Path, raw_path: str) -> Path | None:
    """Resolve *raw_path* under *site_dir*, or ``None`` when absent or outside."""
    root = site_dir.resolve()
    clean = unquote(raw_path)
    if clean.startswith("/"):
        candidate = (root / clean.lstrip("/")).resolve()
    else:
        candidate = (source_file.parent / clean).resolve()
    if not candidate.is_relative_to(root):
        return None
    if candidate.is_file():
        return candidate
    if candidate.is_dir():
        index = candidate / "index.html"
        if index.is_file():
            return index
    html_file = candidate.with_suffix(".html") if not candidate.suffix else None
    if html_file is not None and html_file.is_file():
        return html_file
    return None


def check_html_links(site_dir: Path) -> list[str]:
    """Return every broken internal link, asset path, or anchor under *site_dir*.

    Raises:
        Failed: when *site_dir* does not exist or contains no HTML files,
            naming the directory and ``fm build``.
    """
    if not site_dir.is_dir():
        fail(
            f"{site_dir} does not exist: run `fm build` to build the Astro site"
            " before checking links"
        )
    html_files = sorted(site_dir.rglob("*.html"), key=lambda p: p.as_posix())
    if not html_files:
        fail(
            f"{site_dir} contains no HTML files: run `fm build` to build the"
            " Astro site before checking links"
        )

    ids_by_file: dict[Path, set[str]] = {}
    refs_by_file: dict[Path, list[str]] = {}
    for html_file in html_files:
        parser = _HtmlCollector()
        parser.feed(html_file.read_text(encoding="utf-8"))
        resolved = html_file.resolve()
        ids_by_file[resolved] = parser.ids
        refs_by_file[resolved] = parser.refs

    problems: list[str] = []
    root = site_dir.resolve()
    for html_file in html_files:
        resolved = html_file.resolve()
        rel = resolved.relative_to(root).as_posix()
        for raw in refs_by_file[resolved]:
            target = raw.strip()
            if not target or target.startswith(_SKIP_SCHEMES):
                continue
            path_part, _, fragment = target.partition("#")
            path_part = path_part.split("?", 1)[0]
            if not path_part:
                if fragment and fragment not in ids_by_file[resolved]:
                    problems.append(f"{rel}: #{fragment}: anchor does not exist")
                continue
            dest = _resolve_target(root, resolved, path_part)
            if dest is None:
                problems.append(f"{rel}: {raw}: target does not exist")
                continue
            if fragment and dest in ids_by_file and fragment not in ids_by_file[dest]:
                dest_rel = dest.relative_to(root).as_posix()
                problems.append(
                    f"{rel}: {raw}: anchor #{fragment} does not exist in {dest_rel}"
                )
    return sorted(problems)
