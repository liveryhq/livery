"""Self-contained static HTML/JSON site compiler for Observatory."""

from __future__ import annotations

import html
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from livery.extensions.observatory._contract import read_observatory_config
from livery.extensions.observatory._snapshot import collect_observatory_snapshot

_TEMPLATE_PATH = Path(__file__).with_name("_template.html")


def _safe_json_script(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")


def render_observatory_html(snapshot: Mapping[str, Any]) -> str:
    """Render the self-contained Observatory single-page web application HTML."""
    title_text = html.escape(
        str(snapshot.get("title") or snapshot.get("repo") or "observatory")
    )
    repo_text = html.escape(str(snapshot.get("repo") or "liveryhq/livery"))
    seed_json = _safe_json_script(snapshot)
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    return (
        template.replace("__OBS_TITLE__", title_text)
        .replace("__OBS_REPO__", repo_text)
        .replace("__OBS_SEED_JSON__", seed_json)
    )


def build_observatory_site(
    root: Path,
    *,
    output: Path | None = None,
    offline: bool = False,
    snapshot: Mapping[str, Any] | None = None,
) -> Path:
    """Build ``index.html`` and ``observatory-data.json`` for *root*."""
    cfg = read_observatory_config(root)
    dest = (
        output
        if output is not None
        else (Path(cfg.output) if Path(cfg.output).is_absolute() else root / cfg.output)
    )
    snap = (
        dict(snapshot)
        if snapshot is not None
        else collect_observatory_snapshot(root, config=cfg, offline=offline)
    )
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "observatory-data.json").write_text(
        json.dumps(snap, indent=2) + "\n", encoding="utf-8"
    )
    (dest / "index.html").write_text(render_observatory_html(snap), encoding="utf-8")
    return dest
