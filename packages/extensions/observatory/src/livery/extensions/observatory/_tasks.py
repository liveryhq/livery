"""Footman plugin verbs for the Observatory extension (``fm observatory.*``)."""

from __future__ import annotations

import functools
import http.server
import socketserver
import webbrowser
from pathlib import Path
from typing import Annotated

import livery.footman as footman
from livery.extensions.observatory._contract import read_observatory_config
from livery.extensions.observatory._render import build_observatory_site
from livery.extensions.observatory._snapshot import update_observatory_index
from livery.footman import doc, fail, group
from livery.workshop_sdk import find_workspace_root


def workspace_root(start: Path | None = None) -> Path | None:
    """Locate the enclosing workspace directory containing ``workshop.toml``."""
    found = find_workspace_root(str(start) if start is not None else ".")
    return Path(found) if found is not None else None


observatory = group(
    "observatory",
    help="Build, preview, and index the project CI, merge queue, and cost observatory",
)


def _require_root() -> Path:
    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    return root


@observatory.task(name="status", effect="query")
def observatory_status() -> None:
    """Report the workspace's ``[observatory]`` configuration and billing rate card."""
    root = _require_root()
    cfg = read_observatory_config(root)
    state = "enabled" if cfg.enabled else "disabled"
    print(f"Observatory: {state}")
    print(f"  output: {cfg.output}")
    print(f"  window: {cfg.window} runs")
    print(
        f"  rates:  linux=${cfg.rates.linux:.3f}/m,"
        f" windows=${cfg.rates.windows:.3f}/m,"
        f" macos=${cfg.rates.macos:.3f}/m"
    )


@observatory.task(name="build")
def observatory_build(
    *,
    output: Annotated[
        str,
        doc("override output directory (defaults to [observatory] output)"),
    ] = "",
    offline: Annotated[
        bool,
        doc("read only locally cached state-store refs without fetching origin"),
    ] = False,
) -> None:
    """Compile the stateless Observatory static web application."""
    root = _require_root()
    cfg = read_observatory_config(root)
    if not cfg.enabled:
        print("  observatory: disabled in [observatory]; skipping build")
        return
    out_path = (
        (Path(output) if Path(output).is_absolute() else root / output)
        if output.strip()
        else None
    )
    dest = build_observatory_site(root, output=out_path, offline=offline)
    rel = dest.relative_to(root) if dest.is_relative_to(root) else dest
    print(f"Built Observatory static site in {rel}")


@observatory.task(name="index", hidden=True)
def observatory_index(
    *,
    offline: Annotated[
        bool,
        doc("index locally cached state-store refs without fetching or pushing origin"),
    ] = False,
) -> None:
    """Update the rolling ``refs/workshop/observatory/index`` summary (fail-open)."""
    root = workspace_root()
    if root is None:
        return
    update_observatory_index(root, offline=offline)


class _LoopbackServer(http.server.ThreadingHTTPServer):
    """Serve the dashboard without a reverse DNS lookup at the bind.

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


def _serve_directory(directory: Path, *, port: int, open_browser: bool) -> None:
    handler = functools.partial(
        http.server.SimpleHTTPRequestHandler, directory=str(directory)
    )
    with _LoopbackServer(("127.0.0.1", port), handler) as httpd:
        actual_port = httpd.server_address[1]
        url = f"http://127.0.0.1:{actual_port}/"
        print(f"Observatory listening on {url} (Ctrl-C to stop)")
        if open_browser:
            webbrowser.open(url)
        httpd.serve_forever()


@observatory.task(name="serve")
def observatory_serve(
    *,
    port: Annotated[int, doc("local TCP port to bind on 127.0.0.1")] = 8787,
    offline: Annotated[
        bool,
        doc("build from locally cached state-store refs without fetching origin"),
    ] = False,
    no_open: Annotated[
        bool,
        doc("do not automatically open the URL in the default browser"),
    ] = False,
) -> None:
    """Build and serve the Observatory dashboard locally on ``127.0.0.1``."""
    if not footman.attended():
        fail("observatory.serve requires an interactive terminal")
    root = _require_root()
    dest = build_observatory_site(root, offline=offline, embed_snapshot=True)
    _serve_directory(dest, port=port, open_browser=not no_open)
