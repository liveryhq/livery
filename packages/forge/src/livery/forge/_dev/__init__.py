"""Conformance and cassette-recording tasks for ``livery.forge``, as a footman plugin.

This module is the entry point named ``livery.forge`` in
``footman.tasks`` and ``footman.builtin``: a project that depends on
``livery-forge`` directly gets these tasks through footman's project
rung, and one that does not is never offered them. Unlike the rest of
``livery.forge`` it imports footman and toolroom, which are present by
construction: the only loader is footman's own ``plugin()``, so
``livery-forge`` still declares no dependency (and never depends on
``livery-lodge``).

Live runs (``fm forge.conformance --live`` and ``fm forge.fixtures.record``)
locate local Gitea or GitLab lodges by reading lodge records directly
under ``livery.forge.testing.lodge_envs_dir()``; start a lodge first
with ``fm lodge.up``.
"""

from __future__ import annotations

import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Annotated

import livery.footman as footman
import livery.tools as tools
from livery.footman import doc, fail, group
from livery.forge._http import set_request_observer
from livery.forge.testing import lodge_credentials, lodge_envs_dir

forge = group("forge", help="livery.forge development")


def _record_footman_span(
    method: str, url: str, status: int, duration_ms: float
) -> None:
    """Bridge ``livery.forge`` HTTP request timings into active Footman tasks."""
    try:
        stream = footman.stream("forge")
    except RuntimeError:
        return
    end = time.time()
    start = end - max(0.0, duration_ms) / 1000.0
    path = urllib.parse.urlsplit(url).path or "/"
    tag = str(status) if status else "ERR"
    stream.section(f"{method} {path} [{tag}]", start=start, end=end)


set_request_observer(_record_footman_span)

#: Forge's own test suite, present only in a source checkout: this
#: file is src/livery/forge/_dev/__init__.py, so the package directory
#: holding tests/ is four parents up.
_FORGE_TESTS = Path(__file__).resolve().parents[4] / "tests"

#: Backends served by local lodges rather than a remote SaaS forge.
_LOCAL_BACKENDS: tuple[str, ...] = ("gitea", "gitlab")

#: The conformance suite of each backend, and the concurrency its
#: server absorbs: one single-node GitLab takes about four concurrent
#: writers before its own internals time out (Gitaly deadlines), and
#: GitHub's scratch organisation the same.
_SUITES: dict[str, tuple[str, tuple[str, ...]]] = {
    "gitea": ("test_gitea_conformance.py", ("-n", "4")),
    "gitlab": ("test_gitlab_conformance.py", ("-n", "4")),
    "github": ("test_github_conformance.py", ("-n", "4")),
}


def _lodge_up_command(kind: str, lodge_name: str = "") -> str:
    """Exact ``fm lodge.up`` invocation teaching how to start a conformance lodge."""
    name = lodge_name or ("conformance" if kind == "gitea" else f"conformance-{kind}")
    parts = [f"{footman.prog()} lodge.up", f"--name={name}", f"--forge={kind}"]
    if kind == "gitlab":
        parts.append("--mode=docker")
    return " ".join(parts)


def _require_forge_up(kind: str, *, lodge_name: str = "") -> None:
    """Refuse until a matching local lodge for *kind* answers its version endpoint."""
    creds = lodge_credentials(kind, name=lodge_name, envs_dir=lodge_envs_dir())
    url_key = "GITEA_URL" if kind == "gitea" else "GITLAB_URL"
    url = creds.get(url_key, "").rstrip("/")
    if not url:
        hint = _lodge_up_command(kind, lodge_name)
        if lodge_name:
            fail(f"lodge {lodge_name!r} has no {kind} record: `{hint}`")
        fail(f"no local {kind} lodge found: `{hint}`")
    path = "/api/v1/version" if kind == "gitea" else "/api/v4/version"
    try:
        with urllib.request.urlopen(f"{url}{path}", timeout=5) as answer:
            answer.read()
    except urllib.error.HTTPError:
        return  # answered: GitLab's version endpoint refuses an anonymous read
    except (urllib.error.URLError, OSError):
        hint = _lodge_up_command(kind, lodge_name)
        fail(f"the local {kind} lodge is not answering at {url}: `{hint}`")


def _run_suites(
    scenario: str,
    backend: str,
    switch: dict[str, str],
    *,
    live: bool,
    lodge: str = "",
) -> None:
    """Run the conformance suites, *switch* in their environment.

    *live* probes each local backend's lodge first and refuses naming
    ``fm lodge.up``, so a missing or stopped lodge fails before the
    suite spends its start-up on it. GitHub scratch goes to the e2e
    organisation, never the signed-in user's profile.
    """
    backends = (backend,) if backend else tuple(_SUITES)
    for name in backends:
        if name not in _SUITES:
            fail(f"unknown backend {name!r}: gitea, gitlab, or github")
    if live:
        for name in backends:
            if name in _LOCAL_BACKENDS:
                _require_forge_up(name, lodge_name=lodge)
    only = ("-k", scenario) if scenario else ()
    for name in backends:
        suite, workers = _SUITES[name]
        env = {**os.environ, "LIVERY_PYTEST": "1", **switch}
        if lodge:
            env["FORGE_CONFORMANCE_LODGE"] = lodge
        if name == "github":
            env["FORGE_E2E_OWNER"] = "livery-forge-e2e"
        # A child, never in this process: pytest-xdist hands its
        # workers the session's option dict, which in the runner's
        # own process carries footman's argv proxy and cannot be
        # serialised.
        tools.pytest.opts(env=env, capture=False, in_process=False)(
            str(_FORGE_TESTS / suite), *workers, *only
        )


if _FORGE_TESTS.is_dir():
    fixtures = forge.group("fixtures", help="Recorded HTTP fixtures (cassettes)")

    @fixtures.task(name="record")
    def fixtures_record(
        scenario: Annotated[str, doc("record only this scenario, by its name")] = "",
        backend: Annotated[str, doc("record only gitea, gitlab, or github")] = "",
        lodge: Annotated[str, doc("name of the local lodge to record against")] = "",
    ) -> None:
        """Re-record the conformance cassettes from a live lodge or GitHub.

        Runs the backend conformance suites against a live lodge
        (``fm lodge.up --name=conformance`` first) and rewrites the
        cassettes under forge's ``tests/cassettes/``. Review the diff
        like code: a changed exchange is a changed contract with the
        server.

        A new scenario needs only its own recording: name it with
        ``--scenario`` (and a backend with ``--backend``) rather than
        re-recording every exchange, which spends live quota and
        rewrites cassettes nothing asked to change.
        """
        _run_suites(scenario, backend, {"FORGE_RECORD": "1"}, live=True, lodge=lodge)

    @forge.task(name="conformance")
    def conformance(
        scenario: Annotated[str, doc("run only this scenario, by its name")] = "",
        backend: Annotated[str, doc("run only gitea, gitlab, or github")] = "",
        live: Annotated[
            bool, doc("against a live lodge (or GitHub), the cassettes untouched")
        ] = False,
        lodge: Annotated[str, doc("name of the local lodge to test against")] = "",
    ) -> None:
        """Run the conformance suites: the cassettes' replay, or live.

        Replay is the gate's own run, with no network and no
        credential. ``--live`` runs against a live lodge
        (``fm lodge.up --name=conformance`` first) and rewrites nothing;
        a local backend without a running lodge is refused by name
        before its suite starts, and GitHub's live arm reads the e2e
        organisation's credential the way the recorder does.
        """
        switch = {"FORGE_LIVE": "1"} if live else {}
        _run_suites(scenario, backend, switch, live=live, lodge=lodge)
