"""The package's docs generators: the tool pages and the colour table.

`fm toolroom.docs`, on the bench's one group, mounted when a workspace
names the bench as an extension; the pages are `livery-tools`', written into
its docs tree from the records and the colour data, so a docs build
needs nothing on PATH and says exactly what the records hold. `livery-tools`
declares the verb as its docs generator.
"""

from __future__ import annotations

from livery.toolroom_registry._tasks import tasks


@tasks.task(name="docs")
def docs_pages() -> None:
    """Write the per-tool reference pages, the index, and the colour page.

    Into this package's generated docs home, from the records and the
    colour data; the stubs the pages point at are rendered beside them.
    Idempotent: the same inputs rewrite the same bytes.
    """
    from pathlib import Path

    from livery.toolroom_registry._tasks import STUBS_MODULE, colour_page, pages

    out = Path("packages/tools/docs/_generated")
    pages(out / "tools", nav=out, stubs=out / "stubs" / STUBS_MODULE)
    (out / "colour.md").write_text(colour_page(), encoding="utf-8")
    print(f"  tool pages and the colour table into {out}")
