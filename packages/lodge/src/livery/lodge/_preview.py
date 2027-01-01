"""Lightweight stdlib static HTTP preview server for lodge local deploys.

Serves ``<lodge>/deploys/`` read-only on ``http://localhost:<preview_port>/``.
At ``/``, renders an HTML index listing every deployed target recorded under
``<lodge>/deploys/.manifests/<repo>/<name>.json``; beneath ``/<repo>/<name>/``,
serves the deployed files statically (including ``index.html`` for directories).
"""

from __future__ import annotations

import argparse
import functools
import html
import http.server
import json
import socketserver
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from livery.footman import fail
from livery.lodge._paths import Lodge
from livery.lodge._proc import (
    ALIVE as _DEFAULT_ALIVE,
)
from livery.lodge._proc import (
    SPAWN as _DEFAULT_SPAWN,
)
from livery.lodge._proc import (
    STOP as _DEFAULT_STOP,
)
from livery.lodge._proc import (
    free_port,
    port_in_use,
    read_pid,
)

#: Maximum seconds ``start_preview`` waits for the preview HTTP server to answer.
PREVIEW_HEALTH_TIMEOUT = 15.0


@dataclass(frozen=True)
class DeployedPreview:
    """One deployed target discovered under ``<lodge>/deploys/.manifests/``."""

    repo: str
    name: str
    kind: str
    url: str
    files_written: int = 0
    timestamp: str = ""


def _default_healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/", timeout=2) as resp:
            return 200 <= int(resp.status) < 400
    except (urllib.error.URLError, OSError):
        return False


#: Testable seams for preview daemon spawning, health, and lifecycle.
SPAWN: Callable[..., int] = _DEFAULT_SPAWN
ALIVE: Callable[[int], bool] = _DEFAULT_ALIVE
STOP: Callable[..., bool] = _DEFAULT_STOP
HEALTHY: Callable[[str], bool] = _default_healthy


def list_deployed_targets(target: Lodge) -> tuple[DeployedPreview, ...]:
    """Read receipt manifests under ``<lodge>/deploys/.manifests/``."""
    manifests_root = target.deploys_dir / ".manifests"
    if not manifests_root.is_dir():
        return ()
    base_url = target.preview_url.rstrip("/")
    found: list[DeployedPreview] = []
    for path in sorted(manifests_root.rglob("*.json"), key=lambda p: p.as_posix()):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        repo = path.parent.name
        name = str(data.get("name") or path.stem)
        kind = str(data.get("kind") or "")
        url = str(data.get("preview_url") or "")
        if not url and base_url:
            url = f"{base_url}/{repo}/{name}/"
        files_written = int(data.get("files_written") or 0)
        timestamp = str(data.get("timestamp") or "")
        found.append(
            DeployedPreview(
                repo=repo,
                name=name,
                kind=kind,
                url=url,
                files_written=files_written,
                timestamp=timestamp,
            )
        )
    return tuple(found)


def _render_root_index(root: Path) -> bytes:
    """Render a minimal HTML index of all deployed targets under *root*."""
    rows: list[str] = []
    manifests_root = root / ".manifests"
    if manifests_root.is_dir():
        for path in sorted(manifests_root.rglob("*.json"), key=lambda p: p.as_posix()):
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            repo = html.escape(path.parent.name)
            name = html.escape(str(data.get("name") or path.stem))
            kind = html.escape(str(data.get("kind") or ""))
            ts = html.escape(str(data.get("timestamp") or ""))
            href = f"/{path.parent.name}/{data.get('name') or path.stem}/"
            rows.append(
                f'<li><a href="{html.escape(href)}">{repo}/{name}</a>'
                f" ({kind}, updated {ts})</li>"
            )
    body = (
        f"<ul>{''.join(rows)}</ul>"
        if rows
        else (
            "<p>No targets deployed yet."
            " Run <code>fm deploy</code> inside a lodge checkout.</p>"
        )
    )
    page = (
        "<!doctype html>\n"
        '<html><head><meta charset="utf-8">'
        "<title>livery lodge deploys</title></head>\n"
        f"<body><h1>livery lodge deploys</h1>{body}</body></html>\n"
    )
    return page.encode("utf-8")


class _PreviewHandler(http.server.SimpleHTTPRequestHandler):
    """Static read-only handler serving ``<lodge>/deploys/`` and root index."""

    def log_message(self, format: str, *args: object) -> None:
        message = format % args
        sys.stderr.write(f"[preview] {self.address_string()} - {message}\n")
        sys.stderr.flush()

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            root = Path(self.directory)
            if not (root / "index.html").is_file():
                payload = _render_root_index(root)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
        super().do_GET()


class _LoopbackServer(http.server.ThreadingHTTPServer):
    """Serve the previews without a reverse DNS lookup at the bind.

    The base class fills `server_name` through `socket.getfqdn`, a
    reverse lookup that blocks for 35 seconds on a machine whose
    resolver has no answer for the address. Nothing here reads the
    name, so the address stands in for it.
    """

    def server_bind(self) -> None:
        """Bind the socket and record the address as the server's name."""
        socketserver.TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = self.server_address[1]


def make_preview_server(
    root: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> http.server.ThreadingHTTPServer:
    """Create a ``ThreadingHTTPServer`` serving *root* statically."""
    root.mkdir(parents=True, exist_ok=True)
    handler = functools.partial(_PreviewHandler, directory=str(root))
    return _LoopbackServer((host, port), handler)


def start_preview(
    target: Lodge,
    *,
    port: int = 0,
    bind_host: str = "127.0.0.1",
    public_host: str = "localhost",
) -> tuple[str, int, int]:
    """Start *target*'s static deploy preview server idempotently.

    Returns ``(preview_url, preview_port, pid)``.
    """
    target.deploys_dir.mkdir(parents=True, exist_ok=True)
    chosen_port = port or target.preview_port
    if chosen_port:
        pid = read_pid(target.preview_pid_file)
        existing_url = f"http://{public_host}:{chosen_port}"
        if pid and ALIVE(pid) and HEALTHY(existing_url):
            return existing_url, chosen_port, pid
        if port_in_use(chosen_port, host=bind_host):
            chosen_port = free_port()
    else:
        chosen_port = free_port()

    url = f"http://{public_host}:{chosen_port}"
    pid = SPAWN(
        [
            sys.executable,
            "-m",
            "livery.lodge._preview",
            "--root",
            str(target.deploys_dir),
            "--host",
            bind_host,
            "--port",
            str(chosen_port),
        ],
        cwd=target.deploys_dir,
        log=target.preview_log_file,
    )
    target.preview_pid_file.write_text(f"{pid}\n", encoding="utf-8")

    deadline = time.monotonic() + PREVIEW_HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        if HEALTHY(url):
            return url, chosen_port, pid
        if not ALIVE(pid):
            fail(
                f"preview server for lodge {target.name} exited before answering;"
                f" see {target.preview_log_file}"
            )
        time.sleep(0.1)
    fail(
        f"preview server for lodge {target.name} did not answer {url} within"
        f" {PREVIEW_HEALTH_TIMEOUT:.0f}s; see {target.preview_log_file}"
    )


def stop_preview(target: Lodge) -> list[str]:
    """Stop *target*'s preview server if running, unlinking ``preview.pid``."""
    pid_file = target.preview_pid_file
    pid = read_pid(pid_file)
    lines: list[str] = []
    if pid and ALIVE(pid):
        went = STOP(pid)
        lines.append(
            f"  {target.name}: preview {pid} {'stopped' if went else 'did not stop'}"
        )
    pid_file.unlink(missing_ok=True)
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for detached ``python -m livery.lodge._preview``."""
    parser = argparse.ArgumentParser(
        prog="livery.lodge._preview",
        description="Serve a lodge's local deploys directory over HTTP.",
    )
    parser.add_argument("--root", required=True, help="deploys directory to serve")
    parser.add_argument("--host", default="127.0.0.1", help="bind address")
    parser.add_argument("--port", type=int, required=True, help="TCP port")
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    server = make_preview_server(
        Path(parsed.root).resolve(), host=parsed.host, port=parsed.port
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
