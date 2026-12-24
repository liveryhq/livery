"""Self-contained static HTML/JSON/Worker site compiler for Observatory."""

from __future__ import annotations

import html
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from livery.extensions.observatory._contract import read_observatory_config
from livery.extensions.observatory._snapshot import (
    build_observatory_shell,
    collect_observatory_snapshot,
)

_TEMPLATE_PATH = Path(__file__).with_name("_template.html")
_WORKER_TEMPLATE_PATH = Path(__file__).with_name("_worker_template.js")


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


def render_observatory_worker_js(oauth_client_id: str = "") -> str:
    """Render the stateless Cloudflare Worker ES module for ``/api/oauth/token``.

    Exchanges a short-lived GitHub App user-to-server authorization ``code`` for
    an intersection-scoped user token using ``env.GITHUB_OAUTH_CLIENT_SECRET``,
    without logging or persisting tokens, codes, or secrets. All non-``/api/*``
    requests delegate to ``env.ASSETS.fetch(request)``.
    """
    baked_id = json.dumps(oauth_client_id.strip())
    template = _WORKER_TEMPLATE_PATH.read_text(encoding="utf-8")
    return template.replace("__OBS_OAUTH_CLIENT_ID__", baked_id)


def build_observatory_site(
    root: Path,
    *,
    output: Path | None = None,
    offline: bool = False,
    snapshot: Mapping[str, Any] | None = None,
    embed_snapshot: bool = False,
) -> Path:
    """Build stateless ``index.html`` and ``_worker.js`` with no baked telemetry.

    By default emits a zero-telemetry bootstrap shell so any public or private
    repository loads live from ``refs/workshop/observatory/index`` without
    leaking build-time data into static assets. Pass *snapshot* or
    ``embed_snapshot=True`` (used by local ``fm observatory.serve`` previews)
    to embed a snapshot and emit ``observatory-data.json``.
    """
    cfg = read_observatory_config(root)
    dest = (
        output
        if output is not None
        else (Path(cfg.output) if Path(cfg.output).is_absolute() else root / cfg.output)
    )
    if snapshot is not None:
        payload: dict[str, Any] = dict(snapshot)
    elif embed_snapshot:
        payload = collect_observatory_snapshot(root, config=cfg, offline=offline)
    else:
        payload = build_observatory_shell(root, config=cfg)
    oauth_id = str(payload.get("oauth_client_id") or cfg.oauth_client_id or "").strip()
    dest.mkdir(parents=True, exist_ok=True)
    data_file = dest / "observatory-data.json"
    if snapshot is not None or embed_snapshot:
        data_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    elif data_file.exists():
        data_file.unlink()
    (dest / "index.html").write_text(render_observatory_html(payload), encoding="utf-8")
    (dest / "_worker.js").write_text(
        render_observatory_worker_js(oauth_id), encoding="utf-8"
    )
    return dest
