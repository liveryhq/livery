"""``fm ci.e2e``: the CI and release story against a local forge.

The workshop's own development substrate: provision a scratch
repository on the seeded local forge, and drive the emitted
workflows through a real runner against the forge's own package
registry, so the whole second world runs consequence-free before
anything reaches a public forge. The loop's workspace splits its one
runner's test leg into two shards (``plan -> [static, test (1of2, 2of2)] -> gate``),
so every pass proves the slice, the gate job's fold and the durations
row beside the gate itself.

The verb registers only where the workshop develops itself, the way
``fm forge.fixtures.record`` does: a consumer checkout does not
carry it at all.
"""

from __future__ import annotations

import contextlib
import functools
import os
import re
import shutil
from collections.abc import (
    Callable,
    Collection,
    Generator,
    Iterable,
    Mapping,
    MutableMapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

import livery.footman as footman
from livery import git
from livery.footman import fail
from livery.forge import ForgeError
from livery.workshop import (
    PROVED_FAMILY,
    FollowTimedOut,
    ForgeUnreachable,
    Pending,
    follow,
    state_store,
)
from livery.workshop.testing.harness import LOOP
from livery.workshop_e2e._e2e_rows import (
    COVERAGE_RECORD,
    RunFacts,
    durations_row,
    marks,
    promoted_main_legs,
    proved_branch,
    proved_by,
    record_units,
    run_facts,
)

if TYPE_CHECKING:
    from livery.forge import Forge, Job, Registry, Repository, Run
    from livery.lodge import Lodge
    from livery.workshop import Package

#: What a runs reader answers.
_A = TypeVar("_A")

#: The seeded organisation and the loop's one scratch repository.
E2E_OWNER = "livery"
E2E_REPO = "ci-e2e-loop"

#: The workshop's own test suite, present only in a source checkout:
#: this file is src/livery/workshop/_e2e.py, so the package directory
#: holding tests/ is three parents up.
_WORKSHOP_TESTS = Path(__file__).resolve().parents[3] / "tests"

#: The member the loop eats the dev wheels of; its dependency closure
#: rides along, read from the contracts by `dev_members`.
DEV_MEMBER = "packages/workshop"

#: What a reset of the loop's tree keeps: the directories `fm sync`
#: materialises, gitignored and read by the gate on the desk.
KEPT_BY_SYNC = (".venv", ".toolroom", "typings", ".workshop")

#: How many shards the loop's workspace splits its one runner's test
#: leg into: every test leg of a pass runs as this many jobs, which
#: the gate job folds into one leg before anything reads the run.
SHARDS = 2

#: The merge queue extension and the labels its governance declares.
QUEUE_EXTENSION = "queue"
QUEUE_BATCHED_SCENARIO = "queue-batched"
QUEUE_SPECULATIVE_SCENARIO = "queue-speculative"
QUEUE_LABEL = "ci:queued"
QUEUE_URGENT_LABEL = "ci:urgent"

#: Pass-owned branch names for the merge queue e2e scenarios.
QUEUE_FIRST_BRANCH = "chore/queue-first"
QUEUE_RED_BRANCH = "chore/queue-red"
QUEUE_SECOND_BRANCH = "chore/queue-second"
QUEUE_BEHIND_RELEASE_BRANCH = "chore/queue-behind-release"
QUEUE_BATCHED_FIRST_BRANCH = "chore/queue-batched-first"
QUEUE_BATCHED_SECOND_BRANCH = "chore/queue-batched-second"
QUEUE_BATCHED_CULPRIT_BRANCH = "chore/queue-batched-culprit"
QUEUE_BATCHED_URGENT_BRANCH = "chore/queue-batched-urgent"
QUEUE_SPECULATIVE_A1_BRANCH = "chore/queue-spec-a1"
QUEUE_SPECULATIVE_A2_BRANCH = "chore/queue-spec-a2"
QUEUE_SPECULATIVE_A3_BRANCH = "chore/queue-spec-a3"
QUEUE_SPECULATIVE_A4_BRANCH = "chore/queue-spec-a4"
QUEUE_SPECULATIVE_B1_BRANCH = "chore/queue-spec-b1"
QUEUE_SPECULATIVE_B2_BRANCH = "chore/queue-spec-b2-culprit"
QUEUE_SPECULATIVE_B3_BRANCH = "chore/queue-spec-b3-downstream"


@dataclass
class RunCount:
    """How many runner runs the pass has followed so far; the timing table reads it."""

    count: int = 0


#: The pass-wide count every wait on a run adds to, so a scenario's
#: row says how many runs it cost, not only how long it took.
RUNS = RunCount()


@dataclass
class Current:
    """The environment a pass runs on, as the loop reads its forge from it.

    Attributes:
        name: The environment's name; empty outside a pass.
        mode: `host` or `docker`.
        url: The forge's URL in host mode; empty in docker mode, where
            the cascade's shared file names it.
        token: The seeded API token in host mode.
        label: The runner label the loop's workspace names as its
            runner and its wheel platform; the hosted name in docker
            mode, the environment's own label in host mode.
    """

    name: str = ""
    mode: str = ""
    url: str = ""
    token: str = ""
    label: str = "ubuntu-latest"


#: The environment of the running pass. `ci.e2e` sets it from
#: `--env` before anything reads the forge; the tests set it by hand.
CURRENT = Current()


#: The variables that make the workshop read a process as a CI run: a
#: fix is refused inside CI, a tool the store cannot supply refuses, and
#: a run is stamped as the runner's. The pass drives its project as a
#: desk does, so its children run without them, on a hosted runner too.
CI_MARKERS: tuple[str, ...] = ("CI", "GITHUB_ACTIONS", "GITEA_ACTIONS", "GITLAB_CI")


def scrub_ci_markers(environ: MutableMapping[str, str]) -> tuple[str, ...]:
    """Remove CI's markers from *environ*; the names removed, in declared order."""
    removed = tuple(name for name in CI_MARKERS if name in environ)
    for name in removed:
        del environ[name]
    return removed


def child_environment(**extra: str) -> dict[str, str]:
    """The environment a child the pass starts by hand begins with, *extra* over it.

    The process environment over the task's. The pass is a serial task,
    so the process environment is the real one, where the pass writes
    its forge's own token after the task started; the task's carries
    what the git plugin wrote at the task's start, the tools' identity
    and the unsigned setting, which the process environment lacks. A
    spawn given an explicit environment takes neither by itself.
    """
    return {**footman.current().env, **os.environ, **extra}


def edit_environments(
    values: Mapping[str, str], *, remove: Sequence[str] = ()
) -> tuple[str, ...]:
    """Write *values* and drop *remove* where this task and every child read them.

    The pass is a serial task, so ``os.environ`` in it is the real
    environment, which a child given an explicit environment built from
    it inherits; footman's own ``run`` and the store's tool handles
    spawn from the task's ``ctx.env``, the environment the task started
    with, so the same edit lands there too. Without the second write a
    git the pass runs through the store commits without the identity
    and the unsigned setting, which a hosted runner showed. Returns the
    names removed from the process environment, in *remove*'s order.
    """
    from livery.footman import current

    environments: list[MutableMapping[str, str]] = [os.environ, current().env]
    removed = tuple(name for name in remove if name in os.environ)
    for environ in environments:
        environ.update(values)
        for name in remove:
            environ.pop(name, None)
    return removed


def dev_members(root: Path, extensions: Sequence[str] | None = None) -> tuple[str, ...]:
    """The members whose dev wheels the loop eats: the workshop and what a birth lists.

    Directory names, the workshop first, then each member that ships
    an extension a birth lists, and each dependency after the first
    member that names it, once. An edge of every kind counts: the
    wheel the runner installs resolves all of them from the loop's
    registry, and a member the closure does not reach publishes
    nothing there. An extension depends on the workshop, never the
    other way round, so the workshop's closure alone leaves the
    newborn's listed extensions nothing to install. *extensions* is
    the stack a birth lists, the stock list when None.

    Raises:
        Failed: when *root* has no workshop member to eat.
    """
    from livery.workshop import (
        discover_packages,
        listing,
    )
    from livery.workshop.testing.harness import (
        SELF,
        birth_extensions,
        distribution_of,
    )

    by_path = {package.path: package for package in discover_packages(root)}
    workshop = by_path.get(DEV_MEMBER)
    if workshop is None:
        fail(f"{root}: no {DEV_MEMBER} member; the loop eats the workshop's dev wheels")
    listed = birth_extensions([SELF]) if extensions is None else extensions
    stock = {distribution_of(listing(entry).name) for entry in listed}
    shipping = sorted(
        (p for p in by_path.values() if p.name in stock and p is not workshop),
        key=lambda package: package.path,
    )
    ordered: list[str] = []
    pending = [workshop, *shipping]
    while pending:
        package = pending.pop(0)
        if package.member in ordered:
            continue
        ordered.append(package.member)
        pending.extend(
            by_path[edge.path] for edge in package.depends if edge.path in by_path
        )
    return tuple(ordered)


@dataclass(frozen=True)
class Lane:
    """One local forge the loop runs against, as the host and the runner reach it.

    Attributes:
        kind: The forge kind, ``gitea`` or ``gitlab``.
        alias: The forge as CI sees it, the compose service name and
            port, true on the host too through its hosts entry.
        url_var: The shared env key the seed writes the host-side URL
            to.
        token_var: The shared env key the seed writes the lane token to.
        version_path: The API path the hosts-entry probe reads.
        runner: The compose service of the lane's runner.
    """

    kind: str
    alias: str
    url_var: str
    token_var: str
    version_path: str
    runner: str

    @property
    def host(self) -> str:
        """The compose hostname alone, for the hosts entry."""
        return self.alias.removeprefix("http://").rsplit(":", 1)[0]

    def publish(self, base: str = "") -> str:
        """The PyPI upload base for the loop's packages at *base*, the alias by default.

        Gitea keeps an owner's registry; GitLab a project's, addressed
        by its URL-encoded path.
        """
        base = base or self.alias
        if self.kind == "gitlab":
            from urllib.parse import quote

            project = quote(f"{E2E_OWNER}/{E2E_REPO}", safe="")
            return f"{base}/api/v4/projects/{project}/packages/pypi"
        return f"{base}/api/packages/{E2E_OWNER}/pypi"

    def index(self, base: str = "") -> str:
        """The simple index the loop's packages are read from."""
        return f"{self.publish(base)}/simple"


#: The lanes, by forge kind.
LANES: dict[str, Lane] = {
    "gitea": Lane(
        "gitea",
        "http://gitea:3000",
        "GITEA_URL",
        "GITEA_TOKEN",
        "/api/v1/version",
        "act_runner",
    ),
    "gitlab": Lane(
        "gitlab",
        "http://gitlab:8929",
        "GITLAB_URL",
        "GITLAB_TOKEN",
        "/api/v4/version",
        "gitlab-runner",
    ),
}


def _lodge_up_hint(kind: str, *, with_docker: bool = False) -> str:
    """Exact ``fm lodge.up`` command teaching how to start a local *kind* lodge."""
    name = CURRENT.name or "e2e"
    parts = [f"{footman.prog()} lodge.up", f"--name={name}", f"--forge={kind}"]
    if kind == "gitlab" or CURRENT.mode == "docker":
        parts.append("--mode=docker")
    if with_docker:
        parts.append("--with-docker")
    return " ".join(parts)


def _require_runner_docker(kind: str) -> None:
    """Refuse until the lane's runner has the host's docker socket.

    The loop's native member builds its wheel through cibuildwheel on
    the runner, which needs a daemon, and container runners get the
    socket only from ``fm lodge.up --with-docker``. A runner that is
    not up at all is named the same way, so the refusal comes before
    the minutes a pass spends reaching the release act.
    """
    import json

    import livery.tools as tools
    from livery.lodge import compose_project

    if CURRENT.mode == "host" or CURRENT.label != "ubuntu-latest":
        # The runner is a process of this machine, and cibuildwheel
        # reaches the machine's own daemon: the one question is
        # whether it answers.
        info = tools.docker.opts(nofail=True, recorded=False)("info")
        if info.code != 0:
            fail(
                "the machine's docker daemon does not answer, and the loop's"
                " native member builds its wheel through cibuildwheel on it:"
                " start Docker Desktop, or the daemon"
            )
        return
    lane = _lane(kind)
    project = compose_project(CURRENT.name or "dev")
    container = f"{project}-{lane.runner}-1"
    result = tools.docker.opts(nofail=True, recorded=False)(
        "inspect", "--format", "{{json .Mounts}}", container
    )
    if result.code != 0:
        fail(
            f"the {kind} runner ({container}) is not up:"
            f" `{_lodge_up_hint(kind, with_docker=True)}`"
        )
    try:
        mounts = json.loads(result.stdout or "[]")
    except ValueError:
        mounts = []
    destinations = {
        str(mount.get("Destination", "")) for mount in mounts if isinstance(mount, dict)
    }
    if "/var/run/docker.sock" not in destinations:
        fail(
            f"the {kind} runner has no docker socket, and the loop's native"
            " member builds its wheel through cibuildwheel on it:"
            f" `{_lodge_up_hint(kind, with_docker=True)}`"
        )


def _lane(kind: str) -> Lane:
    """The lane for *kind*; refuses a kind with no local containers.

    On a host-mode environment the lane's alias is the environment's
    own URL: the forge and the runner are processes of this machine,
    so one localhost URL is true on both sides of the loop.
    """
    from dataclasses import replace

    lane = LANES.get(kind)
    if lane is None:
        fail(
            f"--forge={kind} is not a local lane: the loop runs against"
            f" {', '.join(LANES)}"
        )
    if CURRENT.mode == "host" and CURRENT.url:
        return replace(lane, alias=CURRENT.url)
    if CURRENT.mode == "docker" and CURRENT.url:
        from urllib.parse import urlparse

        parsed = urlparse(CURRENT.url)
        hostname = (parsed.hostname or "").lower()
        if hostname == "host.docker.internal" or (
            hostname in ("localhost", "127.0.0.1")
            and parsed.port not in (None, 3000, 8929)
        ):
            return replace(lane, alias=CURRENT.url)
    return lane


def place_variables(
    directory: Path,
    extensions: Sequence[str],
    environ: Mapping[str, str],
) -> dict[str, str]:
    """Resolve extension-declared ``{place}`` variables under *directory*."""
    if not extensions:
        return {}
    from livery.workshop.testing.harness import (
        declared_variables,
        placed,
    )

    return placed(declared_variables(extensions), str(directory), environ, forming=True)


def _enter_host(target: Lodge) -> None:
    """Run the pass on host-mode lodge *target*.

    The forge's URL and token go into the pass's own environment as
    well as `CURRENT`. Every child the pass starts (the birth, the
    loop's own fm) copies that environment, so each reaches the lodge's
    forge with its freshly seeded token. The generic forge variables go
    too: the workshop reads ``FORGE_TOKEN`` and ``FORGE_ADMIN_TOKEN``
    before a forge's own, and a hosted job carries the real forge's in
    them, so the newborn would otherwise hand GitHub's token to the
    local Gitea and meet a 401.
    """
    CURRENT.name, CURRENT.mode = target.name, "host"
    CURRENT.url, CURRENT.token = target.url, target.token
    CURRENT.label = target.runner_labels[0] if target.runner_labels else "ubuntu-latest"
    lane = LANES["gitea"]
    os.environ[lane.url_var], os.environ[lane.token_var] = CURRENT.url, CURRENT.token
    os.environ["FORGE_TOKEN"] = os.environ["FORGE_ADMIN_TOKEN"] = CURRENT.token


def enter_environment(
    name: str,
    extensions: Sequence[str],
    *,
    fresh: bool = False,
    forge: str = "gitea",
) -> Lodge:
    """Run the pass on lodge *name*, brought up first; return the `Lodge`.

    A host-mode lodge is brought up via ``livery.lodge.up``; with
    *fresh* it is removed first via ``livery.lodge.remove``, so the
    pass gets a new forge, and so is a directory that a refused removal
    left. A removal that cannot take the whole directory refuses, and
    the pass stops there. The forge's URL and token then go into the
    pass's environment (`_enter_host`). A docker-mode lodge, or a
    GitLab lane (which requires docker mode), is used as it is, fresh
    or not.

    In both modes the pass and every process it starts then run with
    the variables the set of *extensions*, the list the loop's
    workspace is born with, declares, each one naming ``{place}``
    placed in the lodge's directory. A tool's home placed there goes
    with the lodge: a release writes a remote into it that names the
    lodge's forge, and a home shared with an earlier pass would keep
    that remote after the forge is gone, so a later install that asks
    the remotes tries it and fails. A fresh pass starts with nothing
    an earlier one wrote there.
    """
    import livery.lodge as lodge_mod

    lane = _lane(forge)
    place = lodge_mod.lodge(name)
    docker_mode = forge != "gitea" or place.mode == "docker"
    if fresh and not docker_mode and place.directory.is_dir():
        for line in lodge_mod.remove(name, force=True):
            print(line)
        place = lodge_mod.lodge(name)
    if docker_mode:
        CURRENT.name, CURRENT.mode = name, "docker"
        CURRENT.url = place.url if place.exists else ""
        CURRENT.token = place.token if place.exists else ""
        CURRENT.label = (
            place.runner_labels[0]
            if place.exists and place.runner_labels
            else "ubuntu-latest"
        )
        if CURRENT.url and CURRENT.token:
            os.environ[lane.url_var] = CURRENT.url
            os.environ[lane.token_var] = CURRENT.token
            os.environ["FORGE_TOKEN"] = os.environ["FORGE_ADMIN_TOKEN"] = CURRENT.token
    else:
        # The loop proves public package publishing, zero-secret PR CI legs,
        # and anonymous consumer release verification on its loopback Gitea
        # lodge, matching _make_project_public on GitLab.
        place = lodge_mod.up(
            name,
            forge="gitea",
            mode="host",
            runners="host",
            seed_config=False,
            require_signin_view=False,
        )
        _enter_host(place)
    from livery.workshop import installed_declaration
    from livery.workshop.testing.harness import closure

    held = closure(extensions, installed_declaration)
    variables = place_variables(place.directory, held, os.environ)
    edit_environments(variables)
    for variable, value in variables.items():
        print(f"  {variable}: {value}")
    return place


def _dev_forge(kind: str) -> tuple[Forge, str]:
    """The seeded local forge and its token; refusal teaches.

    The credentials come from the active lodge (`CURRENT`) or the
    environment.
    """
    lane = _lane(kind)
    url = CURRENT.url or os.environ.get(lane.url_var, "")
    token = CURRENT.token or os.environ.get(lane.token_var, "")
    if not url or not token:
        fail(
            f"the local {kind}'s credentials are not in the environment."
            f" Run `{_lodge_up_hint(kind)}` to start and seed a lodge"
        )
    from livery.workshop.testing.harness import connect_forge as _connect

    return _connect(kind, url, token), token


def provision(kind: str = "gitea") -> None:
    """Ensure the loop's repository, idempotently, with its secrets.

    The repository is created on the seeded organisation when absent
    and reused when present. ``UV_PUBLISH_TOKEN`` is written as an
    Actions secret with the forge token's value, because the forge's
    own package registry authenticates with the same credential as
    its API. Re-running is the recovery procedure.
    """
    from livery.forge import ForgeError, RepoConfig

    forge, token = _dev_forge(kind)
    try:
        existing = forge.get_repo(E2E_OWNER, E2E_REPO)
    except ForgeError as error:
        fail(
            f"the local forge did not answer: {error}. Is the lodge"
            f" up? `{_lodge_up_hint(kind)}`"
        )
    if existing is None:
        forge.create_repo(
            E2E_OWNER,
            E2E_REPO,
            private=False,
            description="The workshop's local CI loop. Scratch; recreated freely.",
        )
        print(f"  created {E2E_OWNER}/{E2E_REPO}")
    else:
        print(f"  reusing {E2E_OWNER}/{E2E_REPO}")
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    if kind == "gitlab":
        _make_project_public(os.environ.get(_lane(kind).url_var, ""), token)
        print("  project: public, so its registry reads without a credential")
    # Three secrets, all the lane token: the registry credential the
    # publish reads, the forge lane's everyday token, and the admin
    # ladder's, because the emitted governance job asks for it and
    # the seeded admin account holds every grant anyway. GitLab's jobs
    # push through a fourth, a project access token, since the job
    # token cannot push.
    secrets = {
        "UV_PUBLISH_TOKEN": token,
        "FORGE_TOKEN": token,
        "FORGE_ADMIN_TOKEN": token,
    }
    if kind == "gitlab":
        secrets["GITLAB_PUSH_TOKEN"] = _mint_push_token(
            os.environ.get(_lane(kind).url_var, ""), token
        )
    repo.configure(RepoConfig(secrets=secrets))
    print(f"  secrets set: {', '.join(secrets)}")


#: One GitLab API call for the loop's provisioning: (method, path,
#: token, body) to (status, parsed body or text).
GitlabCall = Callable[[str, str, str, "dict[str, object] | None"], "tuple[int, object]"]


def _gitea_call(
    method: str, url: str, token: str, body: dict[str, object] | None = None
) -> tuple[int, object]:
    """One Gitea API call for the loop's read-only probes; (status, parsed body)."""
    import json
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"Authorization": f"token {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode()
            return int(response.status), (json.loads(text) if text else None)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def _forge_endpoint(kind: str) -> tuple[str, str]:
    """The seeded local forge's base URL and token; refuses when unconfigured."""
    lane = _lane(kind)
    url = (CURRENT.url or os.environ.get(lane.url_var, "")).rstrip("/")
    token = CURRENT.token or os.environ.get(lane.token_var, "")
    if not url or not token:
        fail(
            f"the local {kind}'s credentials are not in the environment."
            f" Run `{_lodge_up_hint(kind)}` to start and seed a lodge"
        )
    return url, token


def _repo_labels(kind: str, api: GitlabCall | None = None) -> frozenset[str]:
    """The label names defined on the loop's repository on *kind*."""
    from urllib.parse import quote

    url, token = _forge_endpoint(kind)
    if kind == "gitlab":
        call = api or _gitlab_call
        project = quote(f"{E2E_OWNER}/{E2E_REPO}", safe="")
        path = f"{url}/api/v4/projects/{project}/labels?per_page=100"
    else:
        call = api or _gitea_call
        path = f"{url}/api/v1/repos/{E2E_OWNER}/{E2E_REPO}/labels?limit=100"
    status, body = call("GET", path, token, None)
    if status != 200 or not isinstance(body, list):
        fail(
            f"listing labels on {E2E_OWNER}/{E2E_REPO} ({kind}) answered"
            f" HTTP {status}: {body}"
        )
    return frozenset(
        str(entry["name"])
        for entry in body
        if isinstance(entry, dict) and entry.get("name")
    )


def _pr_comments(
    kind: str, number: int, api: GitlabCall | None = None
) -> tuple[str, ...]:
    """The human/bot comment bodies on PR/MR *number* on *kind*, oldest first."""
    from urllib.parse import quote

    url, token = _forge_endpoint(kind)
    if kind == "gitlab":
        call = api or _gitlab_call
        project = quote(f"{E2E_OWNER}/{E2E_REPO}", safe="")
        path = (
            f"{url}/api/v4/projects/{project}/merge_requests/{number}/notes"
            "?per_page=100"
        )
    else:
        call = api or _gitea_call
        path = f"{url}/api/v1/repos/{E2E_OWNER}/{E2E_REPO}/issues/{number}/comments"
    status, body = call("GET", path, token, None)
    if status != 200 or not isinstance(body, list):
        fail(
            f"listing comments on PR #{number} ({kind}) answered HTTP {status}: {body}"
        )
    comments: list[str] = []
    for entry in body:
        if not isinstance(entry, dict):
            continue
        if kind == "gitlab" and entry.get("system"):
            continue
        text = entry.get("body")
        if isinstance(text, str):
            comments.append(text)
    return tuple(comments)


def _gitlab_call(
    method: str, url: str, token: str, body: dict[str, object] | None = None
) -> tuple[int, object]:
    """One GitLab API call for the loop's provisioning; (status, parsed body)."""
    import json
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"PRIVATE-TOKEN": token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode()
            return int(response.status), (json.loads(text) if text else None)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def _make_project_public(url: str, token: str, api: GitlabCall | None = None) -> None:
    """Make the loop's GitLab project public, so its registry reads anonymously.

    The runner installs the dev wheels from the project's PyPI index
    and the loop locks against it here, both without a credential, as
    both read Gitea's owner registry. A private project's index
    answers 401 to both, whatever the group's visibility. *api* is the
    call, the live one by default.
    """
    from urllib.parse import quote

    api = api or _gitlab_call
    path = f"{url}/api/v4/projects/{quote(f'{E2E_OWNER}/{E2E_REPO}', safe='')}"
    status, body = api("PUT", path, token, {"visibility": "public"})
    if status != 200:
        fail(f"making {E2E_OWNER}/{E2E_REPO} public answered HTTP {status}: {body}")


def _mint_push_token(url: str, token: str, api: GitlabCall | None = None) -> str:
    """A project access token that may push to the loop's project; its value.

    GitLab's job token cannot push, so the state store, the receipt
    tags and the template artifact ride a project access token with
    ``write_repository``. A token's value is readable at minting
    alone, so every provisioning mints one and revokes the ones it
    minted before, by name. *api* is the call, the live one by
    default.
    """
    from datetime import UTC, datetime, timedelta
    from urllib.parse import quote

    api = api or _gitlab_call
    base = f"{url}/api/v4/projects/{quote(f'{E2E_OWNER}/{E2E_REPO}', safe='')}"
    name = "livery-loop-push"

    def call(
        path: str, *, method: str = "GET", body: dict[str, object] | None = None
    ) -> tuple[int, object]:
        return api(method, base + path, token, body)

    status, listed = call("/access_tokens")
    if status == 200 and isinstance(listed, list):
        for item in listed:
            if (
                isinstance(item, dict)
                and item.get("name") == name
                and item.get("active")
            ):
                call(f"/access_tokens/{item['id']}", method="DELETE")
    expires = (datetime.now(UTC) + timedelta(days=30)).date().isoformat()
    status, made = call(
        "/access_tokens",
        method="POST",
        body={
            "name": name,
            "scopes": ["api", "write_repository"],
            "access_level": 40,
            "expires_at": expires,
        },
    )
    if status != 201 or not isinstance(made, dict) or not made.get("token"):
        fail(f"the loop's push token was not minted: HTTP {status}: {made}")
    return str(made["token"])


@dataclass(frozen=True)
class LoopMember:
    """One member of the loop: its directory and the template it is born from.

    Attributes:
        name: The member's directory under ``packages/``.
        template: The template whose verb, ``fm new.package.<template>``,
            births it, and whose ``extensions`` the member's contract
            lists.
    """

    name: str
    template: str

    def listed(self) -> tuple[str, ...]:
        """The extensions the member's contract lists, from its template.

        The template's ``extensions`` in their canonical form, which a
        birth writes into the contract, so the loop and the birth name
        one list. The template is read from every available one,
        whatever the driving checkout's lists hold: the loop's
        workspace, not the driver's, creates the member.
        """
        from livery.workshop import installed_declaration
        from livery.workshop.testing.harness import available_templates, canonical

        declared = available_templates()[self.template]
        return canonical(declared.extensions, installed_declaration)

    def needs(self) -> tuple[str, ...]:
        """The extensions the loop's root lists before the member is created.

        Those its template's chain needs: each template's
        ``extensions`` and the extension declaring it, since a creation
        installs nothing.
        """
        from livery.workshop.testing.harness import (
            chain_needs,
            template_chain,
        )

        return chain_needs(template_chain(self.template))

    def holds(self) -> tuple[str, ...]:
        """The extensions the member's set holds: its list and what it requires."""
        from livery.workshop import installed_declaration
        from livery.workshop.testing.harness import closure

        return closure(self.listed(), installed_declaration)


#: The loop's members. The nanobind member forces the wheels path on
#: every pass: its wheel is built on the runner through cibuildwheel,
#: published, and installed in the isolated leg. The cpp-conan member
#: forces the native measurement and the conan path: its gate build
#: is measured by gcov beside the runner image's gcc and its lines
#: join the union, the release leg creates it into conan's cache, and
#: the wave publishes it through the forge's conan registry.
LOOP_MEMBERS: tuple[LoopMember, ...] = (
    LoopMember("loop-echo", "python-library"),
    LoopMember("loop-native", "nanobind-module"),
    LoopMember("loop-cpp", "cpp-package"),
)


#: The member that contributes a trigger, and the trigger's name.
CONTRIBUTING_MEMBER = "loop-echo"
CONTRIBUTED_TRIGGER = "echo-audit"

#: The verb the loop's contract attaches to the audit trigger: it
#: verifies the member's released wheel against its own tests.
VERIFY_TASK = "release.verify"

#: The state-store ref stamped by ``audit.yml``'s ``audit-verdict`` job.
AUDIT_VERDICT_REF = "refs/workshop/audit-verdict"


def _contract_name(root: Path, member: str) -> str:
    """The name the loop member *member* declares, as the verbs print it."""
    import tomllib

    contract = root / "packages" / member / "workshop.toml"
    if contract.is_file():
        loaded = tomllib.loads(contract.read_text("utf-8"))
        name = loaded.get("name")
        if isinstance(name, str) and name:
            return name
    from livery.workshop import discover_packages

    for pkg in discover_packages(root):
        if pkg.member == member:
            return pkg.name
    raise KeyError(member)


def _serving_probe(root: Path) -> Callable[[str], tuple[str, ...]]:
    """What the loop's registries serve of a member, by name: its versions.

    Each member is probed where its extensions release it, through the
    probe they answer for that registry, under the name its contract
    declares, which the wave publishes it under: the python index
    normalises a name, and a conan registry matches it exactly. Each
    probe is built once and polled through the wave's wait.
    """
    from livery.workshop import (
        discover_packages,
        package_registry,
    )

    members = {package.member: package for package in discover_packages(root)}
    probes: dict[str, Registry] = {}

    def versions(name: str) -> tuple[str, ...]:
        package = members[name]
        probe = probes.get(name)
        if probe is None:
            probe = probes[name] = package_registry(package)
        return probe.versions(package.name)

    return versions


def _require_host_alias(kind: str = "gitea") -> None:
    """Refuse until the host resolves the lane's compose hostname.

    One registry URL must be true on both sides of the loop: the
    runner resolves the compose service name, the host does not, and
    a split URL forces an unlocked workspace and a hostname fork
    through every file. The one-line alias makes the compose name
    true on the host too, and the lock then carries a URL both sides
    can read.
    """
    import urllib.error
    import urllib.request

    if CURRENT.mode == "host" or CURRENT.label != "ubuntu-latest":
        # A localhost URL needs no alias: the same address is true for
        # the driver, the forge and the runner, all on this machine.
        return
    lane = _lane(kind)
    try:
        with urllib.request.urlopen(lane.alias + lane.version_path, timeout=2):
            return
    except urllib.error.HTTPError:
        # The host answered: GitLab's version endpoint refuses an
        # anonymous read with 401, and the alias resolved all the same.
        return
    except (urllib.error.URLError, TimeoutError, OSError):
        fail(
            f"the host cannot reach {lane.alias}, the compose"
            " hostname CI uses for the registry (a network resolving"
            f" '{lane.host}' elsewhere fails the same way; /etc/hosts wins"
            " over DNS). Add the alias once:"
            f" sudo sh -c 'echo \"127.0.0.1 {lane.host}\" >> /etc/hosts'"
        )


def _loop_home(kind: str) -> Path:
    """Where the lane's workspace lives: durable, per machine and per forge.

    One directory per lane: the workspaces have different remotes,
    different registries and different histories, and one pass must
    never adopt the other lane's checkout.
    """
    from livery.footman import data_dir

    home = data_dir() / "workshop-e2e"
    if CURRENT.name:
        home = home / CURRENT.name
    return home / kind


def _dev_pins(root: Path, head: str, members: tuple[str, ...]) -> dict[str, str]:
    """The dev versions this pass built for *members*, by distribution name.

    Read from the wheels [livery.workshop._e2e._dev_wheels][] finds.
    """
    return {
        name: wheel.name.split("-", 2)[1]
        for name, wheel in _dev_wheels(root, head, members).items()
    }


def _dev_wheels(root: Path, head: str, members: tuple[str, ...]) -> dict[str, Path]:
    """The wheel this pass built for each of *members*, by distribution name.

    The newest wheel in each member's ``dist``, which the dev act just
    filled, checked against *head*: a dev version's local segment is
    ``<branch>.<sha>.<date>``, ``.dirty`` appended for a tree no
    commit describes, so a wheel a previous pass left behind can never
    pin the loop. Refuses, naming the member, when a dist holds no
    wheel or its newest wheel is another commit's.
    """
    found: dict[str, Path] = {}
    for member in members:
        dist = root / "packages" / member / "dist"
        wheels = sorted(dist.glob("*.whl"), key=lambda wheel: wheel.stat().st_mtime)
        if not wheels:
            fail(f"no dev wheel in {dist}: the dev act built nothing for {member}")
        name, version = wheels[-1].name.split("-", 2)[:2]
        local = version.partition("+")[2].split(".")
        if local and local[-1] == "dirty":
            local.pop()
        # The sha as git describe spells it, ``g`` first; a hex sha
        # never starts with a ``g`` of its own.
        sha = local[-2].removeprefix("g") if len(local) >= 2 else ""
        if not sha or not head.startswith(sha):
            fail(
                f"the newest wheel in {dist} is {wheels[-1].name}, built from"
                f" {sha or 'no commit'}, not from HEAD {head[:12]}: the dev"
                f" act did not build this pass's {member}"
            )
        found[name.replace("_", "-")] = wheels[-1]
    return found


def _unchanged_since_release(root: Path, package: object) -> str:
    """The released version nothing unreleased has touched, or empty."""
    from livery.workshop import Package, derive_version, latest_released

    assert isinstance(package, Package)
    tag_ver = latest_released(git.tags(root)).get(package.path, "")
    derived = derive_version(root, package, released=tag_ver)
    return tag_ver if tag_ver and derived == tag_ver else ""


def _dev_split(
    root: Path, stack: Sequence[str] = ()
) -> tuple[list[str], dict[str, str]]:
    """The dev members this pass builds, and the release each other one pins, by member.

    A member nothing unreleased touches cannot be built as a dev
    wheel: that number would sort below its release and satisfy no
    floor naming it. The loop pins the release instead, and drops the
    member's stale rehearsal wheels from the registry, which a
    first-index resolve would otherwise pick over the release.
    """
    from livery.workshop import discover_packages

    packages = {package.member: package for package in discover_packages(root)}
    changed: list[str] = []
    released: dict[str, str] = {}
    for member in dev_members(root, tuple(stack) or None):
        version = _unchanged_since_release(root, packages[member])
        if version:
            released[member] = version
        else:
            changed.append(member)
    return changed, released


def write_dev_index(folder: Path, wheels: Collection[Path]) -> Path:
    """Lay *wheels* out at *folder* as a simple index uv reads; *folder*.

    One directory per project, named as PEP 503 normalises it, holding
    the project's wheels and a page that links them, and a root page
    that links the projects. Whatever *folder* held before goes, so a
    wheel an earlier pass built is never offered again.
    """
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    projects: dict[str, list[Path]] = {}
    for wheel in wheels:
        name = re.sub(r"[-_.]+", "-", wheel.name.split("-", 1)[0]).lower()
        projects.setdefault(name, []).append(wheel)
    import hashlib

    for name, files in sorted(projects.items()):
        (folder / name).mkdir()
        targets: list[tuple[str, str]] = []
        for wheel in sorted(files, key=lambda item: item.name):
            copied = Path(shutil.copy2(wheel, folder / name / wheel.name))
            digest = hashlib.sha256(copied.read_bytes()).hexdigest()
            targets.append((f"{wheel.name}#sha256={digest}", wheel.name))
        _index_page(folder / name, targets)
    _index_page(folder, [(f"{name}/", f"{name}/") for name in sorted(projects)])
    return folder


def _index_page(directory: Path, targets: Sequence[str | tuple[str, str]]) -> None:
    """Write *directory*'s ``index.html``: one link per target."""
    links = "".join(
        f'<a href="{item[0]}">{item[1]}</a>\n'
        if isinstance(item, tuple)
        else f'<a href="{item}">{item}</a>\n'
        for item in targets
    )
    (directory / "index.html").write_text(
        f"<!DOCTYPE html>\n<html><body>\n{links}</body></html>\n", "utf-8"
    )


def checkout_index(
    root: Path, folder: Path, extensions: Sequence[str] | None = None
) -> str:
    """Build what a newborn installs from *root* as a local index at *folder*; its URL.

    The members are [livery.workshop_e2e._e2e.dev_members][]: the workshop,
    what it depends on, and the extensions a birth lists. Each is built
    by `build_content_named`, at the version its manifest declares with
    a local segment naming its content, and
    [livery.workshop_e2e._e2e.write_dev_index][] lays the wheels out. Named
    first in ``UV_INDEX``, the index serves every distribution it holds,
    whatever its version, because uv takes a package from the first
    index that has it; every other package comes from the next.
    ``UV_FIND_LINKS`` would not do: a folder named there only adds
    candidates, and a stable release on PyPI beats a dev wheel
    (measured). This is how a workspace installs this checkout's code
    before a release, never the dev act, which on a main-family branch
    is the release train. *extensions* is the stack the birth lists,
    the stock list when None.
    """
    import tempfile

    from livery.workshop import discover_packages

    members = set(dev_members(root, extensions))
    with tempfile.TemporaryDirectory() as scratch:
        built = Path(scratch) / "wheels"
        for package in discover_packages(root):
            if package.member in members:
                build_content_named(package, root, built)
        write_dev_index(folder, sorted(built.glob("*.whl")))
    return folder.as_uri()


def build_content_named(package: Package, root: Path, out: Path) -> Path:
    """Build *package*'s wheel into *out*, at a version naming its content; the wheel.

    The build reads a copy of the package's directory, without its build
    outputs and environments. The copy's version gains a local segment,
    a digest of the copy's files, so the wheel's file name changes
    whenever its content does. uv caches an installed wheel by its file
    name and the place it came from, and installs the cached copy again
    without reading a newer file of that name (measured). The package's
    own files stay as they are. *root* is the workspace *package*
    belongs to, whose stamp phase writes the version.

    Raises:
        Failed: when nothing in the package's set answers its version,
            or adds a step to the stamp phase.
    """
    import tempfile

    import livery.tools as toolroom

    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / "copy" / package.member
        shutil.copytree(
            package.directory, copy, ignore=_skips_outputs(package.directory)
        )
        _stamp_content(replace(package, directory=copy), root)
        built = Path(scratch) / "built"
        toolroom.uv.opts(cwd=root, recorded=False)(
            "build", "--wheel", "--out-dir", str(built), str(copy)
        )
        (wheel,) = built.glob("*.whl")
        out.mkdir(parents=True, exist_ok=True)
        return Path(shutil.copy2(wheel, out / wheel.name))


def _skips_outputs(directory: Path) -> Callable[[str, list[str]], set[str]]:
    """A `shutil.copytree` filter that leaves out what builds and tools wrote.

    ``build`` and ``dist`` are outputs only at the top of *directory*,
    where the build tools write them. Deeper, they are source: a module
    path may have a part named ``build``.
    """
    anywhere = shutil.ignore_patterns(".venv", "__pycache__", "_docs", "*.egg-info")

    def skipped(folder: str, names: list[str]) -> set[str]:
        found = set(anywhere(folder, names))
        if Path(folder) == directory:
            found |= {"build", "dist"} & set(names)
        return found

    return skipped


def _stamp_content(package: Package, root: Path) -> None:
    """Give *package*'s version a local segment naming its tree's content.

    A rebuilt wheel at an unchanged version carries the last one's file
    name, and uv installs a cached wheel by its name: a birth installed
    the code from before a fix (measured). The segment is a digest of
    the package's files, so a change gets a new name and an unchanged
    tree the same one, and every floor the version met still holds, a
    local version sorting with its public one. The stamp phase of the
    package's set writes it, into the files the package keeps its
    version in.

    Raises:
        Failed: when nothing in the package's set answers its version,
            or adds a step to the stamp phase.
    """
    import hashlib

    from livery.workshop import current_version, stamp_package

    tree = package.directory
    digest = hashlib.sha256()
    for path in sorted(
        (path for path in tree.rglob("*") if path.is_file()),
        key=lambda p: p.as_posix(),
    ):
        digest.update(path.relative_to(tree).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    version = current_version(package)
    stamp_package(package, root, f"{version}+checkout.{digest.hexdigest()[:12]}")


def _dev_index(kind: str, stack: Sequence[str] = ()) -> str:
    """This checkout's index under the lane's home, for the birth to read; its URL.

    The birth locks the newborn before the pass publishes anything, and
    every extension the birth lists is in that first lock, released or
    not: [livery.workshop._e2e.checkout_index][] builds them.
    """
    from livery.workshop import workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    folder = _loop_home(kind).parent / f"{kind}-dev-index"
    url = checkout_index(root, folder, tuple(stack) or None)
    held = sum(1 for entry in folder.iterdir() if entry.is_dir())
    print(
        f"  checkout index: {held} distributions at {folder}, read first by the birth"
    )
    return url


def require_dev_branch(root: Path) -> None:
    """Refuse unless *root* stands on a branch whose release verb is the dev act.

    The loop builds the dev wheels it installs with `workflow.release`
    in this checkout, and the branch decides that verb's act. On
    ``main`` or a reserved ``workflow/`` branch it is the release train,
    which opens a real release on this repository's forge, and a merged
    one publishes to the real index; a detached HEAD names no act at all.
    """
    branch = git.current_branch(root)
    if branch and branch != "main" and not branch.startswith("workflow/"):
        return
    where = f"'{branch}'" if branch else "a detached HEAD"
    prog = footman.prog()
    fail(
        f"the loop builds its dev wheels with `{prog} workflow.release`, and on"
        f" {where} that is the release train, which opens a real release: start a"
        f" branch at this commit (`{prog} start chore/<slug>`) and run the loop there"
    )


@contextlib.contextmanager
def scratch_branch(root: Path | None, *, enabled: bool) -> Generator[None, None, None]:
    """Run a pass from a scratch branch where a build would be the release train.

    ``--from-main``: an audit's checkout stands on ``main``, where the
    loop's first build is the release train, so the pass moves to
    ``chore/loop-<stamp>`` at the same commit before anything builds
    and returns afterwards, deleting the branch when it gained no
    commit. A checkout already on a dev branch, or none, is left
    alone. A dirty tree refuses naming the paths, so the scratch branch
    holds exactly the commit it started from.

    Args:
        root: The driver checkout, None when the pass runs outside one.
        enabled: Whether ``--from-main`` was asked.

    Yields:
        Nothing; the pass runs inside.
    """
    if root is None or not enabled:
        yield
        return
    branch = git.current_branch(root)
    if branch and branch != "main" and not branch.startswith("workflow/"):
        yield
        return
    dirty = git.dirty_paths(root)
    if dirty:
        fail(
            "--from-main starts a scratch branch at this commit, and the working"
            f" tree has changes: {', '.join(dirty)}; commit or discard them first"
        )
    origin = branch or git.head_sha(root)
    scratch = f"chore/loop-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    git.create_branch(root, scratch)
    where = f"'{branch}'" if branch else "a detached HEAD"
    print(f"  from main: left {where} for {scratch} at {git.head_sha(root)[:12]}")
    try:
        yield
    finally:
        _leave_scratch(root, origin, scratch, branch)


def _leave_scratch(root: Path, origin: str, scratch: str, branch: str) -> None:
    """Return *root* to *origin*; *scratch* goes when it gained nothing."""
    if git.current_branch(root) != scratch:
        print(
            f"  from main: the checkout left {scratch} during the pass;"
            " nothing restored"
        )
        return
    if not git.is_clean(root):
        print(f"  from main: the tree has changes, so {scratch} stays checked out")
        return
    gained = git.commits_since(root, origin)
    if branch:
        git.switch(root, branch)
    else:
        git.detach(root, origin)
    back = branch or origin[:12]
    if gained:
        print(
            f"  from main: back on {back}; {scratch} holds {gained} commit(s) and stays"
        )
    else:
        git.delete_branch(root, scratch)
        print(f"  from main: back on {back}; {scratch} deleted")


def _publish_dev_wheels(kind: str, stack: Sequence[str] = ()) -> dict[str, str]:
    """Publish the workspace's dev wheels to the loop's registry; the pins.

    The loop installs the workshop being edited, so every pass
    publishes fresh dev wheels first: a lock pinned to an older dev
    version would test yesterday's code with today's templates. The
    dev act is idempotent at a given commit, and a re-publish of the
    same version walks past. A dirty tree is the exception: its dev
    version is the same for every edit, so the wheels it published
    before are dropped first, and the pass installs the tree as it is
    now. Returns the published versions by distribution name, for the
    loop's lock to pin exactly.
    """
    from livery.footman import run
    from livery.workshop import discover_packages, workspace_root

    root = workspace_root()
    if root is None:
        fail("no workspace: no workshop.toml above the working directory")
    require_dev_branch(root)
    lane, token = _dev_forge(kind)
    packages = {package.member: package for package in discover_packages(root)}
    changed, pinned = _dev_split(root, stack)
    released = {packages[member].name: version for member, version in pinned.items()}
    for member, version in pinned.items():
        print(
            f"  {member}: nothing unreleased since {version}; the loop pins the release"
        )
    if released:
        purged = _purge(lane, names=released)
        print(
            f"  registry: {len(purged)} stale rehearsal release(s) of the pinned"
            " member(s) dropped"
        )
    if changed and not git.is_clean(root):
        purged = _purge(lane, names={packages[member].name for member in changed})
        print(
            f"  registry: {len(purged)} dev wheel(s) of the dirty tree dropped,"
            " so this pass installs the tree as it is now"
        )
    if changed:
        run(
            # The runner under its own name: a branded instance is not
            # called `fm`, and a literal would spawn nothing there.
            [footman.prog(), "--yes", "workflow.release", *changed],
            cwd=root,
            # The whole environment, extended: env= replaces, and a bare
            # pair would strip PATH from under the child fm.
            env=child_environment(
                PYTHON_PUBLISH_INDEX=_lane(kind).publish(), UV_PUBLISH_TOKEN=token
            ),
        )
    pins = _dev_pins(root, git.head_sha(root), tuple(changed)) | released
    print("  dev wheels: published to the loop's registry")
    return pins


def _normalise_pkg_name(name: str) -> str:
    """Distribution name normalised per PEP 503 for registry comparisons."""
    return name.lower().replace("_", "-").replace(".", "-")


def _purge(
    lane: Forge,
    *,
    names: Collection[str] | None = None,
) -> list[str]:
    """Drop the loop's packages from *lane*'s registry: every one, or *names*.

    Uses the public ``Forge.admin`` protocol across both owner-scoped
    (Gitea) and project-scoped (GitLab) registries.
    """
    wanted = (
        {_normalise_pkg_name(name) for name in names} if names is not None else None
    )
    deleted: list[str] = []
    for pkg in lane.admin.list_packages(E2E_OWNER, kind="python", repo=E2E_REPO):
        if wanted is not None and _normalise_pkg_name(pkg.name) not in wanted:
            continue
        if lane.admin.delete_package_version(
            E2E_OWNER, "python", pkg.name, pkg.version, repo=E2E_REPO
        ):
            deleted.append(f"{pkg.name}=={pkg.version}")
    return deleted


def start_over(
    lane: Forge,
    token: str,
    root: Path,
    *,
    url: str,
    wait: float = 120.0,
    kind: str = "gitea",
) -> list[str]:
    """Delete the loop's repository, its registry releases, and *root*; the lines.

    Refuses while *root* holds commits its origin has not seen, since
    the repository they would land in is about to go. A repository or
    a release already gone is not an error: the next birth wants them
    absent, and a re-run of the reset is the recovery procedure. A
    delete the forge answers too slowly for the client completes on
    the server anyway, so the reset waits up to *wait* seconds for
    the repository to be gone before it refuses.
    """
    if (root / ".git").is_dir():
        unpushed = _unpushed_commits(root)
        if unpushed:
            listed = "\n".join(f"    {line}" for line in unpushed)
            fail(
                f"{root} holds commits its origin has not seen:\n{listed}\n"
                "  push or discard them before starting over"
            )
    lines: list[str] = []
    # Purge project-scoped packages before deleting the repository so GitLab
    # 18.x's delayed-deletion rename does not turn package reads into 301s.
    purged = _purge(lane)
    try:
        lane.delete_repo(E2E_OWNER, E2E_REPO)
    except ForgeError as error:
        if not _gone_within(lane, wait):
            raise ForgeError(
                f"{E2E_OWNER}/{E2E_REPO} is still on the dev forge after the"
                f" delete's wait: {error}"
            ) from error
        lines.append(
            f"  deleted {E2E_OWNER}/{E2E_REPO} on the dev forge (the delete"
            " outran the client's wait and finished on the server)"
        )
    else:
        lines.append(f"  deleted {E2E_OWNER}/{E2E_REPO} on the dev forge")
    lines.append(
        f"  purged {len(purged)} release(s) from the registry"
        + (f": {', '.join(purged)}" if purged else "")
    )
    if root.exists():
        _rmtree(root)
        lines.append(f"  removed {root}")
    return lines


def _gone_within(lane: Forge, wait: float) -> bool:
    """Whether the loop's repository is gone from the forge within *wait* seconds."""

    def gone() -> bool | Pending:
        return True if lane.get_repo(E2E_OWNER, E2E_REPO) is None else Pending()

    try:
        return follow(
            None,
            gone,
            subject="the loop's repository",
            interval=5.0,
            timeout=wait,
            quiet=None,
            retried=(),
        )
    except FollowTimedOut:
        return False


def _rmtree(path: Path) -> None:
    """Remove *path* whole; git's pack files are read-only, which Windows honours.

    A file that goes between the walk and its chmod is left to the
    removal: git's background maintenance drops its lock under
    ``.git/objects`` while a fresh clone is being torn down.
    """
    import stat

    for entry in path.rglob("*"):
        if entry.is_file() and not entry.is_symlink():
            try:
                entry.chmod(entry.stat().st_mode | stat.S_IWRITE)
            except FileNotFoundError:
                continue
    shutil.rmtree(path)


def _origin_main(root: Path) -> str:
    """The commit origin's main is at, asked of origin; empty when it cannot say."""
    try:
        return git.ls_remote(root, "refs/heads/main").get("refs/heads/main", "")
    except git.GitError:
        return ""


def _unpushed_commits(root: Path) -> list[str]:
    """The commits on any local branch of *root* that its origin does not hold."""
    try:
        git.fetch(root)
    except git.GitError:
        return []  # no reachable origin: nothing there could hold them anyway
    return git.unpushed(root)


def _docker_host_alias() -> str:
    """Host name reachable by both this host and local Docker containers."""
    import socket

    try:
        socket.getaddrinfo("host.docker.internal", None)
    except OSError:
        return "127.0.0.1"
    return "host.docker.internal"


@dataclass(frozen=True)
class LocalToolroomIndex:
    """An ephemeral locally built, signed, and HTTP-served toolroom index.

    Attributes:
        url: HTTP base URL serving ``pointer.cbor`` and content-addressed blobs.
        index_key: Ephemeral ``ed25519:<base64>`` public key verifying ``pointer.cbor``.
        directory: Temporary directory holding the built index files.
    """

    url: str
    index_key: str
    directory: Path


@contextlib.contextmanager
def serve_local_toolroom_index(
    driver: Path,
    *,
    mode: str = "host",
    records: Path | None = None,
) -> Generator[LocalToolroomIndex, None, None]:
    """Build, sign, and serve a local toolroom index from *driver*'s records.

    Builds ``packages/toolroom-registry/records`` (or *records* when given)
    into a temporary directory signed with a fresh ephemeral Ed25519 keypair,
    serves it over a background HTTP server, and tears down both the server
    and temporary directory on exit. In ``docker`` mode the server binds
    ``0.0.0.0`` and advertises ``host.docker.internal`` when resolvable so
    both host processes and container runners can fetch from it; in ``host``
    mode it binds ``127.0.0.1``.
    """
    import functools as _functools
    import socket
    import socketserver
    import tempfile
    import threading
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    from importlib.metadata import entry_points

    from livery.toolroom import generate_keypair

    records_dir = (
        records
        if records is not None
        else driver / "packages" / "toolroom-registry" / "records"
    )
    if not records_dir.is_dir():
        fail(f"--local-toolroom-index: records directory not found at {records_dir}")
    eps = list(entry_points(group="workshop.extensions", name="toolroom-registry"))
    if not eps:
        fail(
            "--local-toolroom-index requires livery-toolroom-registry"
            " in this environment"
        )
    build_toolroom_index = eps[0].load().build

    seed, public_key = generate_keypair()
    with tempfile.TemporaryDirectory(prefix="livery-e2e-toolroom-index-") as tmpdir:
        index_dir = Path(tmpdir) / "index"
        index_dir.mkdir(parents=True, exist_ok=True)
        build_toolroom_index(records_dir, index_dir, sign_seed=seed)

        class _QuietIndexHandler(SimpleHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                del format, args

        class _LoopbackServer(ThreadingHTTPServer):
            """Serve the index without a reverse DNS lookup at the bind.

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

        handler_cls = _functools.partial(_QuietIndexHandler, directory=str(index_dir))
        bind_host = "0.0.0.0" if mode == "docker" else "127.0.0.1"
        advertise_host = _docker_host_alias() if mode == "docker" else "127.0.0.1"
        _ = socket  # keep explicit import for static checks
        server = _LoopbackServer((bind_host, 0), handler_cls)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        thread.start()
        try:
            yield LocalToolroomIndex(
                url=f"http://{advertise_host}:{port}/",
                index_key=public_key,
                directory=index_dir,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)


def _birth(
    kind: str,
    url: str,
    index: str = "",
    stack: Sequence[str] = (),
    driver: Path | None = None,
    toolroom_index: str = "",
    toolroom_index_key: str = "",
) -> Path:
    """Birth or resume the loop's workspace; the root it lives at.

    ``fm new.project`` owns the whole half: seeds, git, repository,
    protection, and the setup pull request. It runs as a child of the
    pass, this interpreter's own footman with the pass's environment:
    a task run in-process starts from the run's pinned environment,
    and the pass's own settings, its unsigned commits, would never
    reach the birth's git. A workspace already there is resumed, so
    this is the recovery procedure too. *index*, when given, is
    searched before any other index the environment names
    ([livery.workshop._e2e._dev_index][]); *stack*, when given, is the
    extensions the workspace lists instead of the stock list, which the
    birth takes through ``--extensions``. The verb
    runs from *driver*, the checkout running the pass, whose own project
    mounts the workshop being edited, so a bare runner needs nothing
    self-added and the birth runs this checkout's code; the folder is
    then absolute, and the verb hands the finish to the newborn's own
    runner. Without a driver the machine's footman answers from the
    loop's home.
    """
    import sys

    home = _loop_home(kind)
    env = child_environment()
    if index:
        env["UV_INDEX"] = " ".join(filter(None, (index, os.environ.get("UV_INDEX"))))
    home.mkdir(parents=True, exist_ok=True)
    # A workspace already there is a birth to resume: the verb refuses
    # to start a second one in its folder.
    resume = ["--resume"] if (home / E2E_REPO / "workshop.toml").is_file() else []
    result = footman.run(
        [
            sys.executable,
            "-m",
            "livery.footman",
            "--yes",
            "new.project",
            str(home / E2E_REPO) if driver is not None else E2E_REPO,
            f"--forge={kind}",
            f"--owner={E2E_OWNER}",
            f"--url={_lane(kind).alias}",
            "--description=The workshop's local CI loop. Scratch; recreated freely.",
            *([f"--extensions={','.join(stack)}"] if stack else []),
            *([f"--toolroom-index={toolroom_index}"] if toolroom_index else []),
            *(
                [f"--toolroom-index-key={toolroom_index_key}"]
                if toolroom_index_key
                else []
            ),
            *resume,
        ],
        cwd=driver if driver is not None else home,
        env=env,
        nofail=True,
        timeout=900.0,
    )
    print(result.stdout.rstrip("\n"))
    if result.code != 0:
        fail(f"the loop's birth exited {result.code}:\n{result.stderr}")
    return home / E2E_REPO


def _enable_steps(contract_text: str, steps: tuple[str, ...]) -> str:
    """*contract_text* with a table turning on each of *steps* it does not have yet.

    A step is ``<phase>.<step>``, and its table is
    ``[phases.<phase>.<step>] enabled = true``, the root contract's
    spelling for a step its extension declares off.
    """
    for name in steps:
        phase, _, step = name.partition(".")
        table = f"[phases.{phase}.{step}]"
        if table in contract_text:
            continue
        contract_text = (
            contract_text.rstrip("\n")
            + f"\n\n# The {name} step, declared off, turned on for the pass.\n"
            + f"{table}\n"
            + "enabled = true\n"
        )
    return contract_text


def _has_remote(root: Path) -> bool:
    """Whether the loop's workspace at *root* has its forge remote."""
    return git.has_remote(root)


def _authenticate_remote(root: Path, token: str, kind: str = "gitea") -> None:
    """Embed the lane token in the scratch workspace's remote.

    Birth writes a credential-free remote by design and a human's
    pushes ride their credential helper; the loop is automation on a
    scratch workspace, so the token rides the remote URL instead.
    The URL is a [livery.footman.Secret][]: a profile trace and every
    other place a command line is shown carry ``***`` in its place,
    and git alone receives the value. Gitea validates the token and
    ignores the username (measured), and ``oauth2`` is the
    conventional stand-in.
    """
    bare = _lane(kind).alias.removeprefix("http://")
    url = footman.Secret(f"http://oauth2:{token}@{bare}/{E2E_OWNER}/{E2E_REPO}.git")
    try:
        git.set_remote_url(root, "origin", url)
    except git.GitError as error:
        fail(str(error))


def _lock_pins(root: Path, pins: dict[str, str]) -> None:
    """Lock the loop onto exactly the dev wheels this pass published.

    The dev number counts commits since the release tag, so a longer
    branch publishes a higher number and a lock left to upgrade
    freely keeps resolving that branch's wheels (measured: the loop
    ran one branch's emitter under another branch's wheels). The
    pins name the four versions outright; everything else keeps its
    locked version.
    """
    import livery.tools as toolroom

    args = [f"--upgrade-package={name}=={version}" for name, version in pins.items()]
    result = toolroom.uv.opts(cwd=root, nofail=True)("lock", *args)
    if result.code != 0:
        fail(
            f"uv lock in the loop workspace exited {result.code}:"
            f"\n{result.stdout}{result.stderr}"
        )


def _eat_dev_wheels(
    root: Path,
    pins: dict[str, str],
    kind: str = "gitea",
    *,
    enabled: tuple[str, ...] = (),
    with_queue: bool = False,
    queue_mode: str = "",
) -> str:
    """Point the workspace at this pass's dev wheels; the pushed head sha.

    The registry joins the contract, the lock pins the wheels the
    pass just published, and only then does the workspace re-render
    through its own fm, so the files the runner executes come from
    the templates and the emitter under test. Measured necessity: a
    released workshop predating the emitted verbs fails the docs job
    with "no task named", and a render before the re-lock ships the
    previous pass's workflows. The loop's fm then writes the tool lock
    against the contract the wiring edited, since CI's setup refuses a
    lock the contract has moved past. *enabled* names the steps the
    contract turns on, each at its own address, the steps the extension
    under test declares off. Idempotent: an already-wired workspace
    pushes nothing.
    """
    from livery.workshop.testing.harness import SETUP_BRANCH as _SETUP_BRANCH

    # main is protected by the birth's own assertion, so the wiring
    # rides the setup branch and its pull request proves the gate.
    # The branch is pass-owned: rebuilt from current main every
    # time, because a reused branch atop stale bases conflicts with
    # the very squashes it produced (measured: green statuses,
    # mergeable false, the merge API answering 'try again later'
    # forever).
    _fresh_branch(root, _SETUP_BRANCH)
    lane = _lane(kind)
    host_url = os.environ.get(lane.url_var, "")
    contract = root / "workshop.toml"
    if contract.is_file():
        body = contract.read_text("utf-8")
        if host_url and host_url in body:
            contract.write_text(body.replace(host_url, lane.alias), "utf-8")
    loop_index, loop_publish = lane.index(), lane.publish()
    # The registry lives in the contract, and the template renders it
    # into pyproject from there: every re-render preserves the wiring
    # (a roster change re-renders pyproject too, and an unwired
    # render re-locks the workshop back to the released index).
    contract_file = root / "workshop.toml"
    original = contract_file.read_text("utf-8")
    contract_text = original
    # No prerelease declaration: uv's default admits a prerelease
    # where only prereleases exist or a requirement names one, and
    # the first-index strategy serves the workshop from the loop
    # index alone, so the dev wheels resolve with nothing declared
    # (measured). A global "allow" is the measured trap: it resolved
    # mkdocs 2.0.dev3 from PyPI and the docs job lost
    # mkdocs.exceptions. The heal below removes any mode an earlier
    # pass declared.
    if "[[registries.python]]" not in contract_text:
        if "[registries.python]" in contract_text:
            contract_text = contract_text.replace(
                "[registries.python]", "[[registries.python]]", 1
            )
        else:
            contract_text = (
                contract_text.rstrip("\n")
                + "\n\n# The loop eats the workshop's dev wheels from the local\n"
                + "# registry; the compose hostname is true on both sides,\n"
                + "# the host through its /etc/hosts alias. The publish base\n"
                + "# is where the release wave uploads; without it the wave\n"
                + "# refuses rather than default an upload endpoint.\n"
                + "[[registries.python]]\n"
                + f'url = "{loop_index}"\n'
                + f'publish = "{loop_publish}"\n'
            )
    if f'publish = "{loop_publish}"' not in contract_text:
        contract_text = contract_text.replace(
            f'url = "{loop_index}"\n',
            f'url = "{loop_index}"\npublish = "{loop_publish}"\n',
            1,
        )
    contract_text = re.sub(r'prerelease = "[^"]*"\n', "", contract_text)
    if "[docs]" not in contract_text and "docs" in _listed_extensions(root):
        # The loop builds the site for real and publishes nowhere:
        # the runner container has no docker, and the release act
        # needs main green (an undeclared seam defaults to the forge
        # kind's, container on gitea, which dies on the missing
        # docker).
        contract_text = (
            contract_text.rstrip("\n")
            + "\n\n# The site builds for real; nothing serves it here.\n"
            + "[docs]\n"
            + 'publish = "none"\n'
        )
    if "python-versions" not in contract_text:
        # The fast shape: one python per point, the loop's whole
        # matrix; livery's own contract keeps the derived pair.
        marker = "\n[ci]\n"
        if marker not in contract_text:
            fail(
                "the loop's contract has no [ci] table to declare its"
                " python on; birth seeds one, so this workspace was not"
                " born by the loop"
            )
        contract_text = contract_text.replace(
            marker, marker + 'python-versions = ["3.14"]\naffected-legs = true\n', 1
        )
    if CURRENT.label != "ubuntu-latest":
        # The environment's runner answers to its own label, so the
        # workspace names it: the static/test legs run there, and the wheels
        # job builds there.
        contract_text = contract_text.replace(
            'runners = ["ubuntu-latest"]', f'runners = ["{CURRENT.label}"]', 1
        )
    if re.search(r"^shards *=", contract_text, re.MULTILINE) is None:
        # The test leg runs as shards on the environment's runner, the
        # one `[ci] runners` names, so every pass proves plan -> [static, test]
        # -> gate, the fold, and the durations row; a contract that declares a
        # count keeps it.
        contract_text = contract_text.replace(
            "\n[ci]\n", f'\n[ci]\nshards = {{ "{CURRENT.label}" = {SHARDS} }}\n', 1
        )
    if with_queue or QUEUE_EXTENSION in _listed_extensions(root):
        if re.search(r"^main-check *=", contract_text, re.MULTILINE) is None:
            # Queue passes set [ci] main-check = "never" explicitly so main
            # merges boot zero ci.yml/queue.yml push runs and queue promotes
            # proved/main directly.
            contract_text = contract_text.replace(
                "\n[ci]\n", '\n[ci]\nmain-check = "never"\n', 1
            )
        else:
            contract_text = re.sub(
                r'^main-check *= *"if-unproved"\s*$',
                'main-check = "never"',
                contract_text,
                count=1,
                flags=re.MULTILINE,
            )
    if queue_mode in ("batched", "speculative"):
        queue_lines: list[tuple[str, str]] = [
            ("mode", f'"{queue_mode}"'),
            ("batch-window-seconds", "0"),
        ]
        if queue_mode == "speculative":
            queue_lines.extend(
                [
                    ("max-batch-size", "2"),
                    ("max-speculative", "2"),
                ]
            )
        if "\n[queue]\n" not in contract_text and not contract_text.startswith(
            "[queue]\n"
        ):
            rendered = "\n".join(f"{key} = {val}" for key, val in queue_lines)
            contract_text = (
                contract_text.rstrip("\n") + "\n\n[queue]\n" + rendered + "\n"
            )
        else:
            for key, val in queue_lines:
                pattern = rf"^{re.escape(key)} *= *[^\n]+"
                if re.search(pattern, contract_text, re.MULTILINE):
                    contract_text = re.sub(
                        pattern,
                        f"{key} = {val}",
                        contract_text,
                        count=1,
                        flags=re.MULTILINE,
                    )
                else:
                    contract_text = contract_text.replace(
                        "[queue]\n", f"[queue]\n{key} = {val}\n", 1
                    )
    if "host-allowed" not in contract_text:
        # The allowance for the build tools: a runner with cmake and
        # ninja on PATH serves them from the host, one without takes
        # the store's, and the sync says which. The loop's container
        # runner has neither, so the pass proves the store's path.
        marker = "\n[toolroom]\n"
        if marker not in contract_text:
            fail(
                "the loop's contract has no [toolroom] table to allow host"
                " tools in; birth seeds one, so this workspace was not"
                " born by the loop"
            )
        contract_text = contract_text.replace(
            marker, marker + 'host-allowed = ["cmake", "ninja"]\n', 1
        )
    if "[[ci.tasks]]" not in contract_text:
        # Attach release verification to the audit trigger, so a dispatched
        # audit run proves a task declared through the contract with no YAML
        # change.
        contract_text = (
            contract_text.rstrip("\n")
            + "\n\n# The audit trigger verifies the released member.\n"
            + "[[ci.tasks]]\n"
            + 'trigger = "audit"\n'
            + f'task = "{VERIFY_TASK}"\n'
            + 'args = ["loop-echo", "--python={python}"]\n'
        )
    # An adopted loop keeps the entry its birth wrote: the entry's task
    # is set to the verb that verifies a release, whatever it named.
    contract_text = re.sub(
        r'task = "release\.[a-z-]+"\nargs = \["loop-echo"',
        f'task = "{VERIFY_TASK}"\nargs = ["loop-echo"',
        contract_text,
    )
    contract_text = _enable_steps(contract_text, enabled)
    if contract_text != original:
        contract_file.write_text(contract_text, "utf-8")
    # Birth's pyproject predates the registry in the contract, and the
    # lock below must already read the loop index to find the dev
    # wheels, before the loop's own fm can run them. The pass's own
    # workshop renders it, the code the dev wheels are built from, as
    # it rendered the birth. From nothing: an edit an earlier pass
    # committed would be a local override the render keeps and drift
    # refuses.
    (root / "pyproject.toml").unlink(missing_ok=True)
    _render_with_the_pass(root)
    # Lock first, render second: the loop's fm syncs its venv from
    # the lock, so the render runs the workshop this pass published,
    # and the workflows it emits are the emitter under test. The
    # render may rewrite pyproject (the registry wiring, the roster),
    # so the lock settles on the same pins once more afterwards; an
    # unchanged pyproject makes that a no-op.
    _lock_pins(root, pins)
    _loop_fm(root, "toolroom.lock")
    _loop_fm(root, "drift.check", "--fix")
    _lock_pins(root, pins)
    # Cleanliness is the truth, not this run's edits: a resumed
    # half-wired workspace still commits and pushes here.
    if git.is_clean(root):
        print("  dev wheels: already wired")
    else:
        git.commit_all(
            root,
            "chore: the loop eats the dev wheels\n\nThe registry index"
            " joins uv's config on the compose hostname, true on both"
            " sides, and the lock pins the workshop's own dev wheels,"
            " so the installed workshop matches the emitter that"
            " rendered these workflows.",
        )
        # Force: the branch is rebuilt from main each pass, so the
        # remote's copy is always superseded, like everything scratch.
        # The head this push supersedes keeps its runs moving with
        # nothing left to read them: they are cancelled after the push.
        previous = ""
        try:
            previous = git.remote_head(root, _SETUP_BRANCH)
        except Exception:  # no such branch on origin yet
            previous = ""
        git.push_force(root, _SETUP_BRANCH)
        if previous and previous != git.head_sha(root):
            from livery.workshop import cancel_superseded_runs

            forge_lane, _ = _dev_forge(kind)
            repo = forge_lane.repository(E2E_OWNER, E2E_REPO)
            for line in cancel_superseded_runs(repo, previous):
                print(line)
            if CURRENT.label != "ubuntu-latest":
                # Birth pushed main with runners = ["ubuntu-latest"]; cancel
                # any queued runs on that initial main commit so an unschedulable
                # queue.yml run does not hold the merge-queue concurrency group.
                with contextlib.suppress(Exception):
                    main_sha = git.remote_head(root, "main")
                    if main_sha:
                        for line in cancel_superseded_runs(repo, main_sha):
                            print(line)
        print("  dev wheels: wired and pushed")
    return git.head_sha(root)


def _runs_followed(
    repo: Repository,
    read: Callable[[tuple[Run, ...]], _A | Pending],
    *,
    head_sha: str = "",
    subject: str,
    timeout: float,
    interval: float,
    timed_out: Callable[[Pending], str],
) -> _A:
    """Poll the runs (of *head_sha*, or all) until *read* answers from them.

    A loaded local forge answers a runs listing in minutes, and the
    client's timeout is shorter: an unreadable poll is retried as the
    ``ci`` verbs retry theirs, and only a spent budget or the deadline
    is the verdict, each failing with its words. *read* answers a
    pending whose key says what it still waits for; at the deadline
    *timed_out* turns the last one into the failure's words.
    """
    try:
        return follow(
            repo,
            lambda: read(repo.checks.runs(head_sha=head_sha)),
            subject=subject,
            interval=interval,
            timeout=timeout,
            quiet=None,
        )
    except ForgeUnreachable as exc:
        fail(exc.line.strip())
    except FollowTimedOut as exc:
        fail(timed_out(exc.last))


def _watch_latest(kind: str, workflow: str, *, timeout: float = 900.0) -> None:
    """Follow the newest run of *workflow* to its verdict; red fails verbatim."""
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)

    def newest_completed(listed: tuple[Run, ...]) -> Run | Pending:
        runs = [run for run in listed if run.workflow.endswith(workflow)]
        latest = max(runs, key=lambda run: run.id, default=None)
        if latest is not None and latest.status == "completed":
            return latest
        return Pending(key="pending")

    latest = _runs_followed(
        repo,
        newest_completed,
        subject=f"{workflow}'s runs",
        timeout=timeout,
        interval=5,
        timed_out=lambda _last: (
            f"{workflow} did not complete within {timeout:.0f}s:"
            f" {repo.web_url()}/actions"
        ),
    )
    if latest.conclusion != "success":
        fail(
            f"{workflow} run {latest.id} ended {latest.conclusion}:"
            f" {repo.web_url()}/actions/runs/{latest.id}"
        )
    print(f"  {workflow:<14} {latest.conclusion}")
    RUNS.count += 1


def judge_runs(
    repo: Repository, runs: tuple[Run, ...], *, branch: str = ""
) -> list[str]:
    """One line per run; red fails with every red run named.

    A failed run is red. A cancelled run is red too, unless a twin
    for the same head took over and completed green, in which case
    the twin's verdict stands and the line says so; a successor for a
    moved head means the watched sha is no longer the branch's and is
    named as red, since the loop watches a sha of its own. A
    cancellation nobody took over stays red rather than quietly
    passing.
    """
    from livery.workshop.testing.harness import successor

    lines: list[str] = []
    failed: list[str] = []
    for run in runs:
        verdict: str = run.conclusion or run.status
        if run.conclusion == "cancelled":
            found = successor(repo, run, branch=branch)
            if found is None:
                verdict = "cancelled; no newer run for its head is known"
                failed.append(run.workflow)
            elif found.same_head and found.run.conclusion == "success":
                verdict = (
                    f"cancelled, superseded by run {found.run.id} for the same"
                    " head (success)"
                )
            elif found.same_head:
                verdict = (
                    f"cancelled, superseded by run {found.run.id} for the same head"
                    f" ({found.run.conclusion or found.run.status})"
                )
                failed.append(run.workflow)
            else:
                verdict = (
                    f"cancelled, superseded by run {found.run.id} for the moved head"
                    f" {found.run.head_sha[:12]}; the watched sha is no longer"
                    " the branch's"
                )
                failed.append(run.workflow)
        elif run.conclusion == "failure":
            failed.append(run.workflow)
        lines.append(f"  {run.workflow:14} {verdict}")
    if failed:
        names = ", ".join(failed)
        fail(f"red runs on the loop: {names}; logs: {repo.web_url()}/actions")
    return lines


def _jobs_settled(repo: Repository, run: Run, *, timeout: float = 600.0) -> None:
    """Wait until every job of *run* has completed.

    A job still moving past *timeout* seconds fails, named.
    """

    def settled() -> bool | Pending:
        moving = [
            job.name for job in repo.checks.jobs(run.id) if job.status != "completed"
        ]
        if not moving:
            return True
        return Pending(
            f"  waiting for {moving[0]} of run {run.id} before its re-run",
            key=", ".join(moving),
        )

    try:
        follow(
            repo,
            settled,
            subject=f"the jobs of run {run.id}",
            interval=5,
            timeout=timeout,
            quiet=None,
        )
    except ForgeUnreachable as exc:
        fail(exc.line.strip())
    except FollowTimedOut as exc:
        fail(
            f"run {run.id} ended failure but {exc.last.key} still"
            f" moved {timeout:.0f}s later; the re-run would race it"
        )


def _retry_red_once(repo: Repository, runs: tuple[Run, ...]) -> list[str]:
    """Re-run the failed jobs of every red run in *runs*; the runs re-queued.

    The loop's runner has failed a job on a build that left nothing
    and passed the same job on the re-run, so a red run gets one more
    attempt before it is judged. Returns the workflows re-run, empty
    when nothing was red.
    """
    retried: list[str] = []
    for run in runs:
        if run.conclusion != "failure":
            continue
        # A job of the old attempt still running would collect the new
        # attempt's halves: the re-run waits until every job has
        # completed, naming the one it waits on.
        _jobs_settled(repo, run)
        # The re-run keeps the latest attempt's logs alone, so the first
        # attempt's failure is said here or nowhere.
        print(red_jobs_text(repo, run))
        repo.checks.rerun(run.id, failed_only=True)
        print(f"  re-running {run.workflow} (run {run.id}) once: it ended failure")
        retried.append(run.workflow)
    return retried


def _watch(
    kind: str,
    url: str,
    sha: str,
    *,
    timeout: float = 900.0,
    require: tuple[str, ...] = (),
    branch: str = "",
    interval: float = 5.0,
) -> None:
    """Follow *sha*'s runs to their verdicts; red fails verbatim after one re-run.

    The runs judged are the ones this pass caused: every run the
    commit's own events started, and the dispatched runs *require*
    names. A run dispatched at the same commit by something else (a
    wave re-dispatched for an earlier failure there) is named once and
    left to the scenario that owns it, so a birth is never judged by a
    wave it did not cause. *require* names
    workflows that must appear before the wait ends: a workflow
    triggered by the push registers its run a beat after the others,
    and a watch that settles on the early arrivals would call the
    commit green while the required one is still unstarted. A run
    that ended failure is re-run once and followed again; red twice
    is the verdict.
    """
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    retried = False
    foreign: set[int] = set()

    def own(runs: tuple[Run, ...]) -> tuple[Run, ...]:
        mine: list[Run] = []
        for run in runs:
            if run.event != "workflow_dispatch" or run.workflow in require:
                mine.append(run)
            elif run.id not in foreign:
                foreign.add(run.id)
                print(
                    f"  {run.workflow} run {run.id} is not this pass's: dispatched"
                    f" at {sha[:10]} by something else; left to its own scenario"
                )
        return tuple(mine)

    def all_completed(runs: tuple[Run, ...]) -> tuple[Run, ...] | Pending:
        nonlocal retried
        mine = own(runs)
        present = {run.workflow for run in mine}
        if (
            mine
            and all(r.status == "completed" for r in mine)
            and all(name in present for name in require)
        ):
            if retried or not _retry_red_once(repo, mine):
                return mine
            retried = True
        missing = ", ".join(sorted(set(require) - present))
        return Pending(key=missing)

    def never_completed(last: Pending) -> str:
        waited = f"; never appeared: {last.key}" if last.key else ""
        return (
            f"the loop's runs did not complete within {timeout:.0f}s"
            f"{waited}: {repo.web_url()}/actions"
        )

    runs = _runs_followed(
        repo,
        all_completed,
        head_sha=sha,
        subject=f"{sha[:10]}'s runs",
        timeout=timeout,
        interval=interval,
        timed_out=never_completed,
    )
    RUNS.count += len(runs)
    for line in judge_runs(repo, runs, branch=branch):
        print(line)


def _align_main(root: Path) -> None:
    """Align the loop's main hard onto origin, superseded commits named.

    Origin is the loop's truth: every local byte is regenerable
    render output, and local main gathers aftercare commits the
    squashes supersede, so a fast-forward regularly cannot. What
    goes is printed, never silently vanished.
    """
    git.fetch(root)
    with contextlib.suppress(git.GitError):
        for line in git.oneline(root, "origin/main..main"):
            print(f"  superseded local commit: {line}")
    git.switch(root, "main")
    git.reset_hard(root, "origin/main")
    # Residue too: a failed pass's branch leaves untracked leftovers
    # (a member directory without its contract refuses discovery).
    # What `fm sync` materialises survives: the venv, the stubs under
    # typings/ and the receipts and fragments under .workshop/, which
    # the gate reads and no verb between two syncs rewrites (a member
    # is wired with `uv sync` alone); everything else is regenerable
    # by charter.
    residue = git.clean(root, keep=KEPT_BY_SYNC, dry_run=True)
    if residue:
        for line in residue:
            print(f"  cleaned: {line}")
        git.clean(root, keep=KEPT_BY_SYNC)
    # Local branches too: main is the loop's only durable ref, and
    # every other local branch is a past pass's residue (a prepared
    # release branch whose PR already merged makes the driver refuse
    # as stale). What goes is printed, never silently vanished.
    for name in git.local_branches(root, ""):
        if name == "main":
            continue
        with contextlib.suppress(git.GitError):
            for line in git.oneline(root, f"main..{name}"):
                print(f"  superseded branch commit: {line} ({name})")
        with contextlib.suppress(git.GitError):
            git.delete_branch(root, name)
        print(f"  pruned pass-owned branch: {name}")


def _main_settled(root: Path, kind: str) -> None:
    """Wait until main's push run at the aligned tip has completed.

    The loop cuts its next branch right after a merge, and the one
    runner may run the new pull request's test job before main's push
    job has written main's record; a leg then reads a record that holds
    nothing and measures every suite afresh. The push run is waited for
    here, so what a branch's leg reuses is on the record before the leg
    reads it. A red push run fails the pass as any red run does.
    """
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    _completed_run(repo, git.head_sha(root), event="push")


def _fresh_branch(root: Path, name: str) -> None:
    """A pass-owned branch, recreated from an aligned main.

    ``switch -C`` from a dirty tree drags or clobbers state, so the
    alignment and the switch are one operation here, never two calls
    a future edit can separate: the tree is reset to origin, cleaned,
    and swept of stale local branches before this one is recreated.
    """
    _align_main(root)
    git.switch_new(root, name)


def _render_with_the_pass(root: Path) -> None:
    """Render the loop's files at *root* with this pass's own workshop.

    A child of the pass's interpreter, as the birth is, with the uv
    handoff off: the loop's lock pins the workshop the loop last
    locked, and the handoff would run that one instead. The caller has
    deleted the loop's ``pyproject.toml`` so the render starts from
    nothing, and footman's project rung reads that file for the
    built-ins a project's dependencies offer, so here it offers none.
    The child mounts the workshop as a user built-in instead, through
    a config directory of its own: what a desk's global fm carries in
    its user config and a bare runner lacks. A failure also prints
    footman's ``--plugins`` listing from the same child: what mounted,
    and from which rung.
    """
    import sys
    import tempfile

    runner = [sys.executable, "-m", "livery.footman"]
    with tempfile.TemporaryDirectory(prefix="loop-render-") as config:
        (Path(config) / "config.toml").write_text(
            "# The pass's own workshop, mounted for the render alone.\n"
            '[builtins]\nuser = ["livery.workshop"]\n',
            "utf-8",
        )
        env = child_environment(FOOTMAN_NO_UV="1", FOOTMAN_CONFIG_DIR=config)
        result = footman.run(
            [*runner, "--yes", "drift.check", "--fix"],
            cwd=root,
            env=env,
            nofail=True,
            timeout=900.0,
        )
        print(result.stdout.rstrip("\n"))
        if result.code != 0:
            plugins = footman.run(
                [*runner, "--plugins"], cwd=root, env=env, nofail=True, timeout=120.0
            )
            fail(
                f"the pass's render of the loop exited {result.code}:"
                f"\n{result.stdout}{result.stderr}"
                f"\nfootman's plugins in the loop:\n{plugins.stdout}{plugins.stderr}"
            )


def _loop_fm(
    root: Path, *args: str, timeout: float = 900.0, nofail: bool = False
) -> int:
    """Run the loop's own fm, the dev wheels' one, inside the loop.

    The whole point of the substrate: the workspace under test runs
    the workshop being edited, so submit, release, and every other
    verb exercise the dev wheels end to end. ``--yes`` rides every
    call, because the loop is automation and silence never confirms.
    """
    import livery.tools as toolroom

    # The caller's VIRTUAL_ENV points at the worktree; the loop's uv
    # must resolve the loop's own venv, so the variable stays behind.
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    # Named here, not only in the pass's environment: a write to
    # os.environ inside a task is the task's, and the environment this
    # child gets is built from the process's, so the loop's own fm
    # (whose submit can amend a commit) would ask a developer's signer.
    # No --no-sync: the wiring moves the lock onto each pass's fresh
    # dev wheels, and a frozen venv would keep running yesterday's
    # workshop under today's lock (measured: a fixed bug stayed red
    # in the loop while the fix sat published in the registry).
    result = toolroom.uv.opts(cwd=root, nofail=True, timeout=timeout, env=env)(
        "run", "fm", "--yes", *args
    )
    if result.code != 0:
        if nofail:
            # The evidence prints either way; the caller owns the
            # verdict for one bounded retry, never a silent swallow.
            print(
                f"  the loop's `{footman.prog()} {' '.join(args)}` exited"
                f" {result.code}:\n{result.stdout}{result.stderr}"
            )
            return result.code
        fail(
            f"the loop's `{footman.prog()} {' '.join(args)}` exited"
            f" {result.code}:\n{result.stdout}{result.stderr}"
        )
    return 0


def members_for(names: Sequence[str] = ()) -> tuple[LoopMember, ...]:
    """The loop's members named *names*, in the loop's order; all when empty."""
    return tuple(member for member in LOOP_MEMBERS if not names or member.name in names)


def landed_members(named: Iterable[str]) -> tuple[str, ...]:
    """The loop's members a pass lands for steps naming *named*, by name, in order.

    A member lands for an extension a step names that its set holds and
    that no member whose set lies within its own holds too: the smaller
    member stands for that extension. loop-native's set holds
    loop-echo's, so a step naming python lands loop-echo alone, and one
    naming conan lands loop-native and loop-cpp. A pass carries the
    members its steps were written for, and no slower one besides.
    """
    wanted = set(named)
    sets = {member.name: frozenset(member.holds()) for member in LOOP_MEMBERS}
    landed: list[str] = []
    for member in LOOP_MEMBERS:
        held = sets[member.name]
        own = set(held)
        for other, smaller in sets.items():
            if other != member.name and smaller < held:
                own -= smaller
        if own & wanted:
            landed.append(member.name)
    return tuple(landed)


def steps_declared_off(name: str) -> tuple[str, ...]:
    """The steps extension *name* declares ``enabled = false``, by ``<phase>.<step>``.

    An extension pass turns each on in the newborn's root contract, so
    every step of the extension under test registers and runs.
    """
    from livery.workshop.testing.harness import declaration

    found = declaration(name)
    if found is None:
        return ()
    return tuple(record.name for record in found.additions.steps if not record.enabled)


def extension_under_test(name: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The list a pass births to test extension *name*, and the members it lands.

    The members are the loop's whose sets hold an extension *name*'s
    steps name, by name (`landed_members`), so each step has something
    of its own to judge. The list is *name* and what those members'
    templates need (`LoopMember.needs`), as their canonical list: a
    creation installs nothing, so the root lists them before the
    members are created, and the set takes in what each requires. The
    steps *name* declares off are turned on in the newborn's contract
    (`steps_declared_off`), so each of its steps registers.

    Raises:
        Failed: when no installed distribution declares *name*, naming
            the installed ones; when *name* registers no step.
    """
    from livery.workshop.testing.harness import (
        canonical_extensions,
        declaration,
        installed_extensions,
    )

    found = declaration(name)
    if found is None:
        installed = ", ".join(installed_extensions()) or "none"
        fail(
            f"extension {name!r}: no installed distribution declares it;"
            f" the installed ones are {installed}"
        )
    steps = found.additions.steps
    if not steps:
        fail(
            f"extension {name!r} registers no step: a pass would have"
            " nothing of its own to run"
        )
    named = {extension for record in steps for extension in record.extensions}
    members = landed_members(named)
    needs = [needed for member in members_for(members) for needed in member.needs()]
    return tuple(canonical_extensions([name, *needs])), members


def _ensure_members(
    root: Path,
    members: Sequence[str] = (),
    *,
    kind: str = "gitea",
    with_queue: bool = False,
) -> None:
    """Give the loop its *members*, by name, all when empty, in one pull request.

    Its template's verb, ``new.package.<template>``, renders and wires
    each missing member, a `[release] baseline` seeds the first
    release's number, the nanobind member's
    ``[nanobind] wheel-platforms`` names the loop's one runner, and the
    loop's own ``fm submit --armed`` lands them together: one branch,
    one pull request, one gate on the runner over every kind at once
    (it compiles the native member's editable install), and one merge,
    all on the dev wheels. One pull request rather than one per member:
    every member edits the same rendered root files, so pull requests
    in flight together conflict, and landing them one after another
    costs a gate run and a merge each; what the one gate drops is each
    kind's narrowed gate and its own submit. Idempotent: a member
    already on main is skipped, and nothing is submitted when none is
    missing. When *with_queue* is true, the pull request lands through
    the serial merge queue instead of waiting on forge auto-merge.
    """
    # Landed means on main: a failed pass leaves the working tree on
    # the feature branch with the member present, and judging that
    # tree would skip straight to the release act with nothing
    # merged. The alignment makes the glob read main's truth.
    _align_main(root)
    missing: list[tuple[str, str]] = []
    for wanted in members_for(members):
        if (root / "packages" / wanted.name).is_dir():
            print(f"  member {wanted.name}: already landed")
        else:
            missing.append((wanted.name, wanted.template))
    if not missing:
        return
    _fresh_branch(root, "feat/members")
    for name, template in missing:
        _loop_fm(root, f"new.package.{template}", name)
        member = root / "packages" / name / "workshop.toml"
        body = member.read_text("utf-8") if member.is_file() else ""
        # The nanobind template names the hosted runners under
        # [nanobind] wheel-platforms; the loop's fleet is its one runner,
        # and the leg must be schedulable. Another template names none,
        # and nothing changes.
        body = body.replace(
            'wheel-platforms = ["ubuntu-latest", "macos-latest", "windows-latest"]',
            f'wheel-platforms = ["{CURRENT.label}"]',
        )
        if "[release]" not in body:
            body = (
                body.rstrip("\n")
                + "\n\n[release]\n# The first release lands at the baseline.\n"
                + 'baseline = "0.1.0"\n'
            )
        if name == CONTRIBUTING_MEMBER and "[[ci.trigger]]" not in body:
            # The member contributes a trigger: the loop dispatches it
            # by hand, so the trigger is proven against the real runner
            # rather than against the renderer's own output.
            body = (
                body.rstrip("\n")
                + "\n\n# A trigger of this member's own, run by hand in the loop.\n"
                + "[[ci.trigger]]\n"
                + f'name = "{CONTRIBUTED_TRIGGER}"\n'
                + 'task = "extensions"\n'
                # The environment's runner, as the root's runners name
                # it: the hosted label on the docker rig, the host
                # runner's own label in host mode.
                + f'runners = ["{CURRENT.label}"]\n'
            )
        member.write_text(body.lstrip("\n"), "utf-8")
    # The baseline is a render input: cliff.toml was rendered before
    # the append, so it must settle again or the gate names it as
    # drift.
    _loop_fm(root, "drift.check", "--fix")
    names = ", ".join(name for name, _template in missing)
    git.commit_all(
        root,
        f"feat: the loop's members\n\n{names}: born through their templates' verbs on"
        " the dev wheels, with the release baseline seeded so the"
        " first release lands at 0.1.0.",
    )
    # Force for the same reason the setup branch pushes force: the
    # branch is pass-owned, rebuilt from main every time, so the
    # remote's copy is always superseded.
    if with_queue:
        head = git.head_sha(root)
        _loop_fm(root, "submit", "--force", "--armed", "--no-follow")
        forge, _ = _dev_forge(kind)
        repo = forge.repository(E2E_OWNER, E2E_REPO)
        pr = repo.pr.find_by_head("feat/members")
        if pr is None or pr.state != "open":
            fail("members PR for feat/members did not open before queue landing")
        _completed_run(repo, head, event="pull_request")
        _drive_queue(root, repo, expected_merged=(pr.number,))
    else:
        _loop_fm(root, "submit", "--force", "--armed")
    _align_main(root)
    print(f"  members {names}: landed through the loop's own gate, one pull request")


def red_jobs_text(repo: Repository, run: Run, *, lines: int = 60) -> str:
    """The failed jobs of *run* with the last *lines* of each log, as text to print.

    A run that went red on the loop's forge is readable at its page on
    a desk; inside a hosted job the forge vanishes with the job, so the
    pass prints what the page would show. Every job that ended in
    failure is named with its log's tail; a run whose jobs all passed
    or never ran gives the header line alone.
    """
    out = [f"  run {run.id} ended {run.conclusion}: {run.url or repo.web_url()}"]
    for job in repo.checks.jobs(run.id):
        if job.conclusion != "failure":
            continue
        tail = repo.checks.job_log(job.id).rstrip("\n").splitlines()[-lines:]
        out.append(f"  {job.name}: failure; the last {len(tail)} line(s) of its log:")
        out.extend(f"    {line}" for line in tail)
    return "\n".join(out)


def _completed_run(
    repo: Repository,
    sha: str,
    *,
    event: str,
    timeout: float = 900.0,
    interval: float = 5.0,
) -> tuple[Run, tuple[Job, ...]]:
    """The newest completed ``ci.yml`` run of *sha* for *event*, with its jobs.

    Waits for the run to register and complete; a run that ended
    failure is re-run once and waited for again, and a red run then
    fails verbatim, naming its page. The jobs carry their names, the
    test legs by their matrix display (``test (ubuntu-latest, 3.14)``),
    so a reader looks for the prefix it needs; the logs are
    read per job on demand, since a job the run skipped has none to
    serve.
    """
    retried = False

    def newest_completed(listed: tuple[Run, ...]) -> Run | Pending:
        nonlocal retried
        runs = [
            run
            for run in listed
            if run.workflow.endswith("ci.yml") and run.event == event
        ]
        run = max(runs, key=lambda run: run.id, default=None)
        if run is not None and run.status == "completed":
            if retried or not _retry_red_once(repo, (run,)):
                return run
            retried = True
        return Pending(key="pending")

    run = _runs_followed(
        repo,
        newest_completed,
        head_sha=sha,
        subject=f"{sha[:10]}'s {event} run",
        timeout=timeout,
        interval=interval,
        timed_out=lambda _last: (
            f"no completed {event} run for {sha[:10]} within {timeout:.0f}s:"
            f" {repo.web_url()}/actions"
        ),
    )
    RUNS.count += 1
    if run.conclusion != "success":
        print(red_jobs_text(repo, run))
        fail(
            f"run {run.id} ({event}, {sha[:10]}) ended {run.conclusion}:"
            f" {repo.web_url()}/actions/runs/{run.id}"
        )
    return run, repo.checks.jobs(run.id)


def _log_says(
    repo: Repository, run: Run, jobs: tuple[Job, ...], job: str, line: str
) -> None:
    """Fail unless the log of the job whose name starts with *job* carries *line*.

    The one read of a job's log the loop keeps: the publish job's word
    on whether it collected what the wheels job built has no row until
    conan's per-host artifact (phase 13 of the destination note), which
    the destination's temporary table names.
    """
    found = next((item for item in jobs if item.name.startswith(job)), None)
    if found is None:
        fail(f"run {run.id} has no {job} job: {repo.web_url()}/actions/runs/{run.id}")
    if line not in repo.checks.job_log(found.id):
        fail(
            f"run {run.id}'s {job} job did not say {line!r};"
            f" {repo.web_url()}/actions/runs/{run.id}"
        )


def _require_task(facts: RunFacts, prefix: str, task: str) -> None:
    """Fail unless a job of *facts* named by *prefix* ran *task*, by its row.

    A matrix job is several forge jobs under one name (``suite
    (ubuntu-latest, 3.14)``), so any one of them running the task is
    the proof.
    """
    found = [job for name, job in facts.jobs.items() if name.startswith(prefix)]
    if not found:
        fail(
            f"run {facts.run}: the row names no job starting with {prefix!r};"
            f" its jobs are {', '.join(sorted(facts.jobs)) or 'none'}"
        )
    if not any(task in job.tasks for job in found):
        ran = sorted({t for job in found for t in job.tasks})
        fail(
            f"run {facts.run}: no {prefix} job ran {task}; the row names"
            f" {', '.join(ran) or 'no task'}"
        )


def _require_scope(
    run: Run,
    facts: RunFacts,
    *,
    scope: str,
    packages: Collection[str] = (),
    composed: bool | None = None,
    job: str = "test",
) -> None:
    """Fail unless *run*'s *job* leg recorded *scope* over *packages*.

    *composed* says whether the leg must name the tree it measured from
    (a narrowed gate) or must not; None leaves it unjudged.
    """
    leg = facts.job(job)
    if leg.scope != scope or set(leg.packages) != set(packages):
        fail(
            f"run {run.id}: the {job} leg's row says {leg.scope} over"
            f" {sorted(leg.packages) or 'no package'}, expected {scope} over"
            f" {sorted(packages) or 'no package'}; {run.url}"
        )
    if composed is not None and bool(leg.base_tree) != composed:
        named = (
            f"names base tree {leg.base_tree[:12]}"
            if leg.base_tree
            else "names no base tree"
        )
        fail(
            f"run {run.id}: the {job} leg's row {named}, expected"
            f" {'one' if composed else 'none'}; {run.url}"
        )


def _require_judged(run: Run, facts: RunFacts, percents: Mapping[str, float]) -> None:
    """Fail unless the gate job's coverage section judged exactly *percents*."""
    if facts.coverage != dict(percents):
        fail(
            f"run {run.id}: the gate job judged {facts.coverage}, expected"
            f" {dict(percents)}; {run.url}"
        )


def _require_record(
    root: Path,
    run: Run,
    base: str,
    leg: str,
    *,
    fresh: Collection[str],
    carried: Collection[str],
) -> None:
    """Fail unless *base*'s record on *leg* holds the units as measured.

    *fresh* were measured by *run*; *carried* by another run.
    """
    units = record_units(root, base, leg)
    expected = set(fresh) | set(carried)
    sparse_delta = base != "main" and set(units) == set(fresh)
    if not sparse_delta and set(units) != expected:
        fail(
            f"run {run.id}: {base}'s record on {leg} holds {sorted(units)},"
            f" expected {sorted(expected)}"
        )
    stale = [unit for unit in fresh if units[unit].run != str(run.id)]
    remeasured = [
        unit for unit in carried if unit in units and units[unit].run == str(run.id)
    ]
    if stale or remeasured:
        fail(
            f"run {run.id}: {base}'s record on {leg} was to measure {sorted(fresh)}"
            f" afresh and carry {sorted(carried)}; measured by another run:"
            f" {stale}; measured again: {remeasured}"
        )


def _require_proved(root: Path, run: Run, *, branch: str = "") -> None:
    """Fail unless *run* recorded proved rows, naming *branch* when given."""
    rows = proved_by(root, run.id)
    if branch:
        branches = {entry.branch for _base, _leg, _row, entry in rows if entry.branch}
        if branch not in branches:
            fail(
                f"run {run.id}: proved rows name branches {sorted(branches)},"
                f" expected {branch!r}"
            )


def _require_mark(
    root: Path, package: str, *, value: float, kind: str, by: str = ""
) -> None:
    """Fail unless *package*'s mark is *value* of *kind*, and set by *by* when given."""
    current = marks(root).get(package)
    if current is None:
        fail(f"no mark on the store for {package}")
    if current.value != value or current.kind != kind or (by and current.by != by):
        fail(
            f"{package}'s mark is {current.value} ({current.kind} by {current.by}),"
            f" expected {value} ({kind}{' by ' + by if by else ''})"
        )


def _require_shards(run: Run, facts: RunFacts, *, count: int, ran: bool) -> None:
    """Fail unless *run*'s test leg is the fold of *count* shards, each with its row.

    The fold's row lists each shard with its job, and the forge's row of
    that job stands beside it. *ran* says whether the leg ran its gate:
    then the shards partitioned a set and ran its items; otherwise
    every shard skipped, so the fold names no item ran and no
    durations row read.
    """
    leg = facts.job("test")
    fold = leg.fold
    if fold is None:
        fail(
            f"run {run.id}: the test leg's row ({leg.leg}) is not a fold; the"
            f" loop's contract splits the leg into {count} shards; {run.url}"
        )
    labels = ", ".join(shard.leg for shard in fold.shards)
    if fold.count != count or len(fold.shards) != count:
        fail(
            f"run {run.id}: the test leg's row folds {fold.count} shard(s) and"
            f" lists {len(fold.shards)} ({labels or 'none'}), expected {count};"
            f" {run.url}"
        )
    missing = [shard.job for shard in fold.shards if shard.job not in facts.shard_jobs]
    if missing:
        fail(
            f"run {run.id}: the forge's rows of {', '.join(missing)} are not beside"
            " the folded row; the collect keeps each shard's job with its times;"
            f" {run.url}"
        )
    items = sum(shard.items for shard in fold.shards)
    if ran and (not fold.digest or not items):
        fail(
            f"run {run.id}: the test leg ran and its shards ({labels}) ran no"
            f" item; the fold recorded no partition; {run.url}"
        )
    if not ran and (items or fold.rows):
        fail(
            f"run {run.id}: every shard skipped, and the fold records {items}"
            f" item(s) ran and {len(fold.rows)} durations row(s) read ({labels});"
            f" {run.url}"
        )


def _require_durations(root: Path, run: Run, leg: str, *, written: bool) -> None:
    """Fail unless *run*'s durations row on *leg*'s platform is there, or is not.

    *written* says the gate job's collect wrote the row, naming at
    least one item; otherwise the leg ran no item and the series holds
    no row of the run.
    """
    row = durations_row(root, run.id, leg)
    if written and not row.items:
        fail(
            f"run {run.id}: no row {row.name} naming an item on {row.ref}; the"
            " gate job's collect wrote no seconds per item for the leg;"
            f" {run.url}"
        )
    if not written and row.items is not None:
        fail(
            f"run {run.id}: {row.ref} holds {row.name} with {len(row.items)}"
            " item(s), and every shard skipped; a leg that ran no item leaves no"
            f" durations; {run.url}"
        )


def _prove_shards(root: Path, run: Run, facts: RunFacts, *, ran: bool) -> None:
    """Prove *run*'s test leg ran as the loop's shards and folded into one leg.

    The loop's contract splits its one runner's test leg into `SHARDS`
    shards, so every full run's metrics row has the fold's row for the
    platform leg, with the forge's rows of the shards beside it. Where
    the leg ran its gate (*ran*), the shards partitioned the test files
    and the gate job's collect wrote the run's durations row on the
    platform leg's series; where every shard skipped, the fold names no
    item and no row is written.
    """
    _require_shards(run, facts, count=SHARDS, ran=ran)
    leg = facts.job("test").leg
    _require_durations(root, run, leg, written=ran)
    if ran:
        print(
            f"  shards: run {run.id}'s test leg ran as {SHARDS} shards folded into"
            f" {leg}; its durations row is on the store"
        )
    else:
        print(
            f"  shards: run {run.id}'s test leg skipped on every shard, folded into"
            f" {leg}; no durations row written"
        )


def _prove_right_sized_leg(root: Path, run: Run, facts: RunFacts, *, ran: bool) -> None:
    """Prove ``plan`` right-sized a narrowed ``test`` leg down to 1 unsharded VM."""
    leg_facts = facts.job("test")
    if leg_facts.fold is not None or facts.shard_jobs:
        fail(
            f"run {run.id}: expected narrowed test leg {leg_facts.leg} right-sized"
            f" to 1 unsharded job, got fold={leg_facts.fold!r} and"
            f" shard_jobs={facts.shard_jobs!r}; {run.url}"
        )
    _require_durations(root, run, leg_facts.leg, written=ran)
    if ran:
        print(
            f"  shards: run {run.id}'s narrowed test leg right-sized to 1 unsharded"
            f" job ({leg_facts.leg}); its durations row is on the store"
        )
    else:
        print(
            f"  shards: run {run.id}'s narrowed test leg right-sized to 1 unsharded"
            f" job ({leg_facts.leg}) running 0 suites; no durations row written"
        )


def _units(root: Path) -> tuple[list[str], bool]:
    """The newborn's units: its members' paths, and whether its own tests are one."""
    from livery.workshop import discover_packages, workspace_suite

    members = [package.path for package in discover_packages(root)]
    return members, workspace_suite(root) is not None


def _require_prebuilt(repo: Repository, run: Run, distribution: str) -> None:
    """Fail unless the wave *run* published *distribution* from the wheels job's wheels.

    The wave publishes a platform-wheel member either way: from the
    wheels the wheels job built and handed over, or from a build of its
    own on the publish job's runner. The served version is the same
    after both. The publish job's ``prebuilt:`` line tells them apart:
    the wave prints it for each member a job builds before the wave
    whose collected ``dist/`` held what the job built, naming the job.
    A publish job that did not end green proves nothing, so it fails
    here too, naming how it ended.
    """
    jobs = repo.checks.jobs(run.id)
    publish = next((job for job in jobs if job.name.startswith("publish")), None)
    if publish is not None and publish.conclusion != "success":
        fail(
            f"run {run.id}'s publish job ended {publish.conclusion or publish.status};"
            f" {repo.web_url()}/actions/runs/{run.id}"
        )
    _log_says(
        repo,
        run,
        jobs,
        "publish",
        f"prebuilt: {distribution}: the run collected what the wheels job built",
    )
    print(
        f"  release: the wave published the wheels the wheels job built for"
        f" {distribution} (run {run.id})"
    )


def _prove_skipped_check_run(
    root: Path,
    run: Run,
    jobs: Sequence[Job],
    facts: RunFacts,
    *,
    base: str = "",
    expected_branch: str = "",
    carried: Collection[str] = (),
) -> None:
    """Prove *run* skipped ``static``/``test`` VMs via ``plan`` and carried *base*."""
    ran_checks = [
        job.name
        for job in jobs
        if (
            job.name in ("static", "test")
            or job.name.startswith(("test (", "test: [", "test-"))
        )
        and job.conclusion not in ("skipped", "")
    ]
    if ran_checks:
        fail(
            f"run {run.id}: expected static/test skipped by plan, but forge ran"
            f" {', '.join(ran_checks)}; {run.url}"
        )
    ran_halves = [
        name
        for name, leg_facts in facts.jobs.items()
        if (name == "static" or name.startswith("test")) and leg_facts.tasks
    ]
    if ran_halves:
        fail(
            f"run {run.id}: expected zero static/test trace halves, found"
            f" {', '.join(ran_halves)}; {run.url}"
        )
    if expected_branch:
        branch = proved_branch(root)
        if branch != expected_branch:
            fail(
                f"run {run.id}: main's tree is proved by rows naming {branch!r},"
                f" expected {expected_branch!r}, the branch whose record main copies"
            )
    leg_key = f"test-{CURRENT.label}-3.14"
    _require_durations(root, run, leg_key, written=False)
    if base and carried:
        _require_record(root, run, base, leg_key, fresh=(), carried=carried)


def _prove_verified_skip(root: Path, kind: str) -> None:
    """Prove main's run after setup squash skips static/test VMs and promotes."""
    _align_main(root)
    head = git.head_sha(root)
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    from livery.workshop.testing.harness import SETUP_BRANCH as _SETUP_BRANCH

    run, jobs = _completed_run(repo, head, event="push")
    facts = run_facts(root, run.id)
    members, tests = _units(root)
    units = [*members, *(["tests"] if tests else [])]
    _prove_skipped_check_run(
        root,
        run,
        jobs,
        facts,
        base="main",
        expected_branch=_SETUP_BRANCH,
        carried=units,
    )
    print(
        f"  verified skip: proven on main's run {run.id}; plan skipped static and"
        f" test VMs, nothing was measured, and main promoted {_SETUP_BRANCH}'s record"
    )


#: The member the loop keeps under auto-ratchet, so every pass proves
#: the mark's first record, an accepted lowering, and the ratchet up.
RATCHET_MEMBER = "loop-native"


def _prepare_ratchet(root: Path, kind: str) -> None:
    """Put the ratchet member under auto-ratchet, then lower its mark for the proof.

    The member's template names no floor, so it is judged at the default
    floor until its contract gains ``[coverage] floor = "auto-ratchet"``,
    which lands through the loop's own gate: that pull request's run
    records the first mark, and main's run after the squash judges it;
    the pass waits for that run, or the accept below would be consumed
    there instead of by the member-only pull request. Then
    `fm coverage.accept` lowers the mark to 90 with a reason, so the
    pull request that follows judges from the accepted row and
    ratchets the mark back up. A refusal (a mark a pass that did not
    finish already lowered) is printed and the mark stands; the proof
    reads the same lines either way.
    """
    contract = root / "packages" / RATCHET_MEMBER / "workshop.toml"
    body = contract.read_text("utf-8") if contract.is_file() else ""
    if 'floor = "auto-ratchet"' not in body:
        if "[coverage]" in body:
            fail(
                f"{contract}: a [coverage] table the template does not write; the"
                " loop adds the member's own, with its floor the mark"
            )
        _fresh_branch(root, "chore/ratchet-member")
        _main_settled(root, kind)
        stripped = body.rstrip("\n")
        prefix = f"{stripped}\n\n" if stripped.strip() else ""
        contract.write_text(
            prefix
            + "[coverage]\n# The floor is the mark on the store.\n"
            + 'floor = "auto-ratchet"\n',
            "utf-8",
        )
        git.commit_all(
            root,
            f"chore({RATCHET_MEMBER}): the member's floor is the mark on the"
            " store\n\nUnder auto-ratchet the first gated run records the"
            " mark, and the loop proves the record, an accepted lowering,"
            " and the ratchet up on every pass.",
        )
        with contextlib.suppress(git.GitError):
            git.fetch(root, prune=True)
        _loop_fm(root, "submit", "--force", "--armed")
        _align_main(root)
        forge, _ = _dev_forge(kind)
        repo = forge.repository(E2E_OWNER, E2E_REPO)
        run, _jobs = _completed_run(repo, git.head_sha(root), event="push")
        print(
            f"  ratchet member: {RATCHET_MEMBER} landed under auto-ratchet;"
            f" main's run {run.id} judged the first mark"
        )
    code = _loop_fm(
        root,
        "coverage.accept",
        f"packages/{RATCHET_MEMBER}",
        "90",
        "--reason=the loop proves an accepted lowering",
        nofail=True,
    )
    if code == 0:
        print(f"  ratchet member: {RATCHET_MEMBER}'s mark accepted down to 90")
    else:
        print(
            f"  ratchet member: the accept was refused (exit {code}); the mark stands"
        )


def _prove_scoped_leg(root: Path, kind: str) -> None:
    """Prove the scoped test leg on a member-only pull request.

    The loop's other pull requests all touch the root (a template's verb
    wires the workspace, the release stamps the manifest), so their
    legs pay the full gate by the affected rule. This one rewrites a
    test file inside ``loop-echo`` and nothing else, lands it through
    the loop's gate, and reads the rows: the test leg narrowed to
    that one member against main; the branch's record holds that
    member measured by this run and the others carried from main's;
    the gate job judged every member; the ratchet member's mark, which
    the pass accepted down to 90, is back at 100 by this run; the stamp
    composed with main's verified tree; and the leg's shards
    partitioned the member's test files, folded into one leg, and the
    run's durations row is on the store. Main's push run after the
    squash then skips the gate on that composed row, measures nothing,
    and copies the branch's record into main's. Re-run on a pass-owned
    branch with main's tip as the stamp, so the diff is never empty.
    """
    _fresh_branch(root, "chore/scoped-leg")
    _main_settled(root, kind)
    stamp = git.head_sha(root)
    probe = root / "packages" / "loop-echo" / "tests" / "test_scoped_leg.py"
    probe.write_text(
        '"""A member-only change: the loop proves the scoped test leg on it."""\n'
        "\n"
        f'STAMP = "{stamp}"\n'
        "\n\n"
        "def test_the_stamp_is_a_commit():\n"
        "    assert len(STAMP) == 40\n",
        "utf-8",
    )
    git.commit_all(
        root,
        "chore(loop-echo): a member-only change for the scoped leg\n\nOne file"
        " under one member, so the test leg narrows to that member and"
        " says so.",
    )
    head = git.head_sha(root)
    # The last pass's merge deleted the branch on origin, and the clone's
    # tracking ref still names its final commit; the forced submit pushes
    # with a lease on that ref, which git refuses as stale against a
    # branch that is gone. A pruning fetch drops the stale ref (or
    # refreshes it when a failed pass left the branch behind).
    with contextlib.suppress(git.GitError):
        git.fetch(root, prune=True)
    _loop_fm(root, "submit", "--force", "--armed")
    _align_main(root)
    # The workspace's own tests are a unit once the tests leg landed
    # them, and the member's change moves their closure, so the leg
    # runs them too; a fresh birth has none.
    members, tests = _units(root)
    others = [path for path in members if path != "packages/loop-echo"]
    fresh = ["packages/loop-echo", *(["tests"] if tests else [])]
    judged = dict.fromkeys(members, 100.0)
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    pr_run, _jobs = _completed_run(repo, head, event="pull_request")
    facts = run_facts(root, pr_run.id)
    _require_scope(pr_run, facts, scope="affected", packages=fresh)
    leg = facts.job("test").leg
    _require_record(root, pr_run, "chore/scoped-leg", leg, fresh=fresh, carried=others)
    _require_judged(pr_run, facts, judged)
    _require_proved(root, pr_run, branch="chore/scoped-leg")
    _prove_right_sized_leg(root, pr_run, facts, ran=True)
    print(
        "  scoped leg: proven on a member-only pull request (affected:"
        " packages/loop-echo; the union reused the other members from main's"
        " record and wrote the branch's; the proved rows landed)"
    )
    # Main's push after the squash skips static and test VMs via plan,
    # measures nothing, and promotes the branch's rows, coverage record,
    # and ratcheted coverage mark inside gate.
    landed = git.head_sha(root)
    run, jobs = _completed_run(repo, landed, event="push")
    _require_mark(
        root,
        f"packages/{RATCHET_MEMBER}",
        value=100.0,
        kind="ratchet",
        by=f"run {pr_run.id}",
    )
    facts = run_facts(root, run.id)
    _prove_skipped_check_run(
        root,
        run,
        jobs,
        facts,
        base="main",
        expected_branch="chore/scoped-leg",
        carried=[*members, *(["tests"] if tests else [])],
    )
    print(
        f"  composed skip: proven on main's run {run.id} after the member-only"
        " squash; plan skipped static and test VMs and promoted the branch's record"
    )


def _prove_unproven_push(root: Path, kind: str) -> None:
    """Prove main's run narrows from its own record when a squash lands a new tree.

    Every other squash the loop lands is a tree a pull request's run
    proved, so main's run skips. This branch is cut from the commit
    the scoped-leg branch stood on and touches one other member, so
    its squash onto main, which carries the scoped-leg squash already,
    is a tree no run proved: main's push run cannot skip, measures
    from the previous push's tree, narrows to the member the branch
    touched, reuses the other suites from main's record, and composes
    its stamp on that tree. A push that paid the whole gate here, or
    skipped, is the failure this proof exists for.
    """
    _align_main(root)
    _main_settled(root, kind)
    before = git.head_sha(root)
    git.switch_new(root, "chore/unproven-push", f"{before}~1")
    probe = root / "packages" / "loop-native" / "tests" / "test_unproven_push.py"
    probe.write_text(
        '"""A member-only change behind main: the loop proves a push narrows."""\n'
        "\n"
        f'STAMP = "{before}"\n'
        "\n\n"
        "def test_the_stamp_is_a_commit():\n"
        "    assert len(STAMP) == 40\n",
        "utf-8",
    )
    git.commit_all(
        root,
        "chore(loop-native): a member-only change behind main\n\nCut from the"
        " commit before main's tip, so its squash lands a tree no run proved.",
    )
    with contextlib.suppress(git.GitError):
        git.fetch(root, prune=True)
    _loop_fm(root, "submit", "--force", "--armed")
    _align_main(root)
    landed = git.head_sha(root)
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    run, _jobs = _completed_run(repo, landed, event="push")
    facts = run_facts(root, run.id)
    # Cross-branch proof reuse carries loop-native from chore/unproven-push
    # and the other suites from main: static runs only the root workspace
    # checks (scope "nothing") while every test unit is verified ("verified").
    _require_scope(run, facts, scope="nothing", job="static")
    _require_scope(run, facts, scope="verified", job="test")
    members, tests = _units(root)
    carried = [*members, *(["tests"] if tests else [])]
    _require_record(
        root,
        run,
        "main",
        facts.job("test").leg,
        fresh=(),
        carried=carried,
    )
    _require_judged(run, facts, dict.fromkeys(members, 100.0))
    _require_proved(root, run)
    _prove_right_sized_leg(root, run, facts, ran=False)
    print(
        f"  unproven push: proven on main's run {run.id}; cross-branch proof reuse"
        " carried every suite and ran only the workspace-level checks"
    )


def _prove_prose_leg(root: Path, kind: str) -> None:
    """Prove a note-only pull request pays no package gate.

    The change is one markdown file under ``notes/`` and nothing
    else, landed through the loop's gate on a pass-owned branch with
    main's tip as the stamp so the diff is never empty. The check
    leg's row says nothing was affected; the branch's record holds
    every unit carried from main's; the gate job judged every member;
    the stamp composed with main's verified tree, so main's push run
    after the squash skips too.
    """
    _fresh_branch(root, "chore/prose-leg")
    _main_settled(root, kind)
    stamp = git.head_sha(root)
    note = root / "notes" / "loop-prose.md"
    note.parent.mkdir(exist_ok=True)
    note.write_text(
        "# The loop's prose probe\n\nA note-only change, so the test legs"
        f" skip their gate.\n\nStamp: {stamp}\n",
        "utf-8",
    )
    git.commit_all(
        root,
        "docs(notes): a note-only change for the prose leg\n\nOne markdown"
        " file under notes/, so the test leg finds nothing affected and"
        " skips its gate.",
    )
    head = git.head_sha(root)
    with contextlib.suppress(git.GitError):
        git.fetch(root, prune=True)
    _loop_fm(root, "submit", "--force", "--armed")
    _align_main(root)
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    run, jobs = _completed_run(repo, head, event="pull_request")
    facts = run_facts(root, run.id)
    members, tests = _units(root)
    units = [*members, *(["tests"] if tests else [])]
    _prove_skipped_check_run(root, run, jobs, facts)
    print(
        f"  prose leg: proven on a note-only pull request (run {run.id}:"
        " plan narrowed to no-check and skipped static and test VMs)"
    )
    landed = git.head_sha(root)
    run, main_jobs = _completed_run(repo, landed, event="push")
    _prove_skipped_check_run(
        root,
        run,
        main_jobs,
        run_facts(root, run.id),
        base="main",
        carried=units,
    )
    print(f"  composed skip: proven on main's run {run.id} after the note-only squash")


def _prove_tests_leg(root: Path, kind: str) -> None:
    """Prove a change under the workspace's own tests runs that unit alone.

    A new test file under the root ``tests/`` and nothing else: the
    test leg's row says it narrowed to the workspace tests; the
    branch's record holds that unit measured by this run and every
    member carried from main's; the gate job judged every member; the
    stamp composed with main's tree. Re-run on a pass-owned branch
    with main's tip as the stamp.
    """
    _fresh_branch(root, "chore/tests-leg")
    _main_settled(root, kind)
    stamp = git.head_sha(root)
    probe = root / "tests" / "test_tests_leg.py"
    # A fresh newborn has no workspace tests yet: this file is the first.
    probe.parent.mkdir(exist_ok=True)
    probe.write_text(
        '"""A workspace-tests change: the loop proves the tests leg on it."""\n'
        "\n"
        f'STAMP = "{stamp}"\n'
        "\n\n"
        "def test_the_stamp_is_a_commit():\n"
        "    assert len(STAMP) == 40\n",
        "utf-8",
    )
    git.commit_all(
        root,
        "chore(tests): a workspace-tests change for the tests leg\n\nOne file"
        " under the root tests directory, so the test leg narrows to the"
        " workspace tests and says so.",
    )
    head = git.head_sha(root)
    with contextlib.suppress(git.GitError):
        git.fetch(root, prune=True)
    _loop_fm(root, "submit", "--force", "--armed")
    _align_main(root)
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    run, _jobs = _completed_run(repo, head, event="pull_request")
    facts = run_facts(root, run.id)
    _require_scope(run, facts, scope="affected", packages=["tests"])
    members, _tests = _units(root)
    _require_record(
        root,
        run,
        "chore/tests-leg",
        facts.job("test").leg,
        fresh=["tests"],
        carried=members,
    )
    _require_judged(run, facts, dict.fromkeys(members, 100.0))
    _require_proved(root, run, branch="chore/tests-leg")
    _prove_right_sized_leg(root, run, facts, ran=True)
    print(
        f"  tests leg: proven on a workspace-tests pull request (run {run.id}: the"
        " test leg ran the workspace tests alone, the union reused every member"
        " from main's record, the stamp composed)"
    )
    landed = git.head_sha(root)
    run, main_jobs = _completed_run(repo, landed, event="push")
    _prove_skipped_check_run(
        root,
        run,
        main_jobs,
        run_facts(root, run.id),
        base="main",
        expected_branch="chore/tests-leg",
        carried=[*members, "tests"],
    )
    print(f"  composed skip: proven on main's run {run.id} after the tests-leg squash")


def _prove_audit(root: Path, kind: str) -> None:
    """Prove the audit trigger by hand: dispatched, followed to green.

    The loop's contract attaches the released member's verification to
    the ``audit`` trigger (``audit.yml``), which runs a unified
    read-only ``suite`` (each runner/Python leg once, with Ubuntu 3.14
    never duplicated) followed by ``audit-verdict`` stamping
    ``refs/workshop/audit-verdict``. After the release act, so the
    verification has a wheel to install.
    """
    code = _loop_fm(root, "ci.dispatch", "--trigger=audit", "--interval=5", nofail=True)
    if code:
        fail(f"the loop's `{footman.prog()} ci.dispatch --trigger=audit` exited {code}")
    if _loop_fm(root, "ci.status", "--trigger=audit", nofail=True):
        fail(
            f"the loop's `{footman.prog()} ci.status --trigger=audit` did not"
            " read the dispatched run green"
        )
    from livery.workshop.testing.harness import trigger_runs

    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    run = trigger_runs(repo, "audit", limit=1)[0]
    jobs = repo.checks.jobs(run.id)
    suite_jobs = [
        job
        for job in jobs
        if job.name == "suite" or job.name.startswith(("suite (", "suite: ["))
    ]
    if not suite_jobs:
        names = ", ".join(job.name for job in jobs) or "none"
        fail(f"run {run.id}: audit.yml ran no suite job; jobs: {names}")
    suite_names = [job.name for job in suite_jobs]
    if len(suite_names) != len(set(suite_names)):
        fail(
            f"run {run.id}: audit.yml ran duplicate suite leg(s):"
            f" {', '.join(suite_names)}"
        )
    verdict_job = next((job for job in jobs if job.name == "audit-verdict"), None)
    if verdict_job is None or verdict_job.conclusion != "success":
        state = (
            "missing"
            if verdict_job is None
            else (verdict_job.conclusion or verdict_job.status)
        )
        fail(
            f"run {run.id}: audit.yml's audit-verdict job is {state};"
            " expected conclusion='success'"
        )
    stamped = git.ls_remote(root, AUDIT_VERDICT_REF)
    if AUDIT_VERDICT_REF not in stamped:
        fail(
            f"run {run.id}: {AUDIT_VERDICT_REF} was not stamped on origin"
            " by audit-verdict"
        )
    # The audit run's metrics row names the release verification among the
    # tasks executed by suite.
    _require_task(run_facts(root, run.id), "suite", VERIFY_TASK)
    print(
        f"  audit: proven by hand (run {run.id}: dispatched, suite ran"
        f" {len(suite_jobs)} unique leg(s), audit-verdict stamped"
        f" {AUDIT_VERDICT_REF}, and {VERIFY_TASK} ran)"
    )


def _prove_dispatched_gate(root: Path, kind: str) -> None:
    """Prove the gate on command: dispatched on main, full, followed to green.

    A dispatched pull-request run pays the full gate whatever the contract's
    affected-legs key says: the check verb reads the event and
    narrows on a pull request alone, and sets the verified record
    aside the way audit runs do, so a tree main already proved is
    proved again rather than skipped. The test leg says so, and the
    run is read back green through the trigger's own reader.
    """
    code = _loop_fm(
        root, "ci.dispatch", "--trigger=pull-request", "--interval=5", nofail=True
    )
    if code:
        fail(
            f"the loop's `{footman.prog()} ci.dispatch --trigger=pull-request`"
            f" exited {code}"
        )
    if _loop_fm(root, "ci.status", "--trigger=pull-request", nofail=True):
        fail(
            f"the loop's `{footman.prog()} ci.status --trigger=pull-request` did not"
            " read the dispatched run green"
        )
    from livery.workshop.testing.harness import trigger_runs

    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    run = trigger_runs(repo, "pull-request", limit=1)[0]
    if run.event != "workflow_dispatch":
        fail(
            f"the newest gate run {run.id} is a {run.event} run, not the"
            f" dispatched one: {run.url}"
        )
    facts = run_facts(root, run.id)
    _require_scope(run, facts, scope="full")
    _prove_shards(root, run, facts, ran=True)
    print(
        f"  gate: proven by hand (run {run.id}: dispatched, followed to green,"
        " the full gate ran, and the trigger read back green)"
    )


def _prove_contributed_trigger(root: Path, kind: str) -> None:
    """Prove the member's trigger: dispatched, followed to green, task run.

    The member's contract declares the trigger; the rendered shell is
    the loop's own output, so the proof is the real runner running
    the declared task through ``ci.run`` and the trigger reading back
    green through the trigger's own reader.
    """
    code = _loop_fm(
        root,
        "ci.dispatch",
        f"--trigger={CONTRIBUTED_TRIGGER}",
        "--interval=5",
        nofail=True,
    )
    if code:
        fail(
            f"the loop's `{footman.prog()} ci.dispatch --trigger={CONTRIBUTED_TRIGGER}`"
            f" exited {code}"
        )
    if _loop_fm(root, "ci.status", f"--trigger={CONTRIBUTED_TRIGGER}", nofail=True):
        fail(
            f"the loop's `{footman.prog()} ci.status --trigger={CONTRIBUTED_TRIGGER}`"
            " did not read the dispatched run green"
        )
    from livery.workshop.testing.harness import trigger_runs

    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    run = trigger_runs(repo, CONTRIBUTED_TRIGGER, root)[0]
    # The trigger's job records the run's row itself; the row names the
    # member's declared task among the tasks the job ran.
    _require_task(run_facts(root, run.id), CONTRIBUTED_TRIGGER, "extensions")
    print(
        f"  {CONTRIBUTED_TRIGGER}: proven by hand (run {run.id}: the contributed"
        " trigger dispatched, its task run, and the trigger read back green)"
    )


def _require_queue_contract(root: Path, *, expected_mode: str = "") -> None:
    """Fail unless *root* lists ``queue`` and sets ``main-check = 'never'``."""
    from livery.workshop import main_check_policy, read_contract

    if QUEUE_EXTENSION not in _listed_extensions(root):
        fail(
            f"{root}: workshop.toml does not list {QUEUE_EXTENSION!r} in"
            " [workspace] extensions; queue scenarios require the queue extension"
        )
    policy = main_check_policy(root)
    if policy != "never":
        fail(
            f"{root}: [ci] main-check resolved to {policy!r}, expected 'never'"
            " for a queue pass"
        )
    if expected_mode:
        contract = read_contract(root)
        queue_table = contract.get("queue")
        raw_mode = queue_table.get("mode") if isinstance(queue_table, dict) else None
        mode = raw_mode if isinstance(raw_mode, str) and raw_mode else "serial"
        if mode != expected_mode:
            fail(
                f"{root}: [queue] mode resolved to {mode!r}, expected"
                f" {expected_mode!r} for a {expected_mode} queue pass"
            )


def _require_queue_labels(
    kind: str,
    *,
    label: str = QUEUE_LABEL,
    urgent_label: str = QUEUE_URGENT_LABEL,
) -> None:
    """Fail unless both *label* and *urgent_label* exist on the loop's forge repo."""
    present = _repo_labels(kind)
    missing = [name for name in (label, urgent_label) if name not in present]
    if missing:
        fail(
            f"{E2E_OWNER}/{E2E_REPO} ({kind}) is missing queue label(s):"
            f" {', '.join(missing)}; run `fm sync` and `govern` to create them"
        )
    print(f"  queue labels: {label} and {urgent_label} present on {kind}")


def _require_urgent_label(
    repo: Repository, number: int, *, urgent_label: str = QUEUE_URGENT_LABEL
) -> None:
    """Fail unless pull request *number* carries *urgent_label*."""
    pr = repo.pr.get(number)
    if pr is None:
        fail(f"PR #{number} disappeared before urgent-label verification")
    if urgent_label not in pr.labels:
        fail(
            f"PR #{number} does not carry {urgent_label!r}; labels:"
            f" {', '.join(pr.labels) or 'none'}"
        )


def _completed_red_run(
    repo: Repository,
    sha: str,
    *,
    event: str,
    timeout: float = 900.0,
    interval: float = 5.0,
) -> Run:
    """Wait for *sha*'s ``ci.yml`` run for *event* to complete with ``failure``.

    Refuses if the run unexpectedly passes green or times out.
    """

    def newest_completed(listed: tuple[Run, ...]) -> Run | Pending:
        runs = [
            run
            for run in listed
            if run.workflow.endswith("ci.yml") and run.event == event
        ]
        latest = max(runs, key=lambda run: run.id, default=None)
        if latest is not None and latest.status == "completed":
            return latest
        return Pending(key="pending")

    run = _runs_followed(
        repo,
        newest_completed,
        head_sha=sha,
        subject=f"{sha[:10]}'s expected-red {event} run",
        timeout=timeout,
        interval=interval,
        timed_out=lambda _last: (
            f"no completed {event} run for {sha[:10]} within {timeout:.0f}s:"
            f" {repo.web_url()}/actions"
        ),
    )
    RUNS.count += 1
    if run.conclusion != "failure":
        fail(
            f"run {run.id} ({event}, {sha[:10]}) ended {run.conclusion!r},"
            " expected 'failure' for eviction proof:"
            f" {repo.web_url()}/actions/runs/{run.id}"
        )
    return run


def _open_queue_pr(
    root: Path,
    repo: Repository,
    *,
    base_sha: str,
    branch: str,
    rel_path: str,
    content: str,
    title: str,
    body: str,
) -> tuple[int, str]:
    """Reset *branch* at *base_sha*, push *rel_path*, and open or reuse its PR.

    When an open PR for *branch* already sits directly on *base_sha* with the
    exact same *rel_path* content, reuse its head commit without force-pushing
    so resuming an interrupted pass keeps its completed CI runs intact.
    """
    with contextlib.suppress(git.GitError):
        git.fetch(root, prune=True)
    existing = repo.pr.find_by_head(branch, state="open")
    if existing is not None and existing.head_sha:
        try:
            parent = git.run(root, "rev-parse", f"{existing.head_sha}^").strip()
            current_blob = git.run(root, "show", f"{existing.head_sha}:{rel_path}")
        except git.GitError:
            parent = ""
            current_blob = ""
        if parent == base_sha and current_blob == content:
            if existing.title != title:
                repo.pr.update_title(existing.number, title)
            if existing.body != body:
                repo.pr.update_body(existing.number, body)
            return existing.number, existing.head_sha
    git.switch_new(root, branch, base_sha)
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, "utf-8")
    git.commit_all(root, f"{title}\n\n{body}")
    head = git.head_sha(root)
    git.push_force(root, branch)
    if existing is not None:
        if existing.title != title:
            repo.pr.update_title(existing.number, title)
        if existing.body != body:
            repo.pr.update_body(existing.number, body)
        return existing.number, head
    opened = repo.pr.open(branch, "main", title, body)
    return opened.number, head


def _drive_queue(
    root: Path,
    repo: Repository,
    *,
    expected_merged: Sequence[int],
    expected_evicted: Sequence[int] = (),
    label: str = QUEUE_LABEL,
    urgent_label: str = QUEUE_URGENT_LABEL,
    timeout: float = 2400.0,
    interval: float = 5.0,
    tick: Callable[[Path], int] | None = None,
) -> None:
    """Drive merge-queue ticks until expected PRs merge and bad ones evict.

    Refuses immediately if an expected-evicted pull request merges, or if an
    expected-merged pull request is evicted or closed without merging.
    """
    run_tick = tick or (lambda path: _loop_fm(path, "queue.tick"))
    merged_targets = tuple(expected_merged)
    evicted_targets = tuple(expected_evicted)
    queue_labels = {name for name in (label, urgent_label) if name}

    def settled() -> bool | Pending:
        pending_parts: list[str] = []
        for number in evicted_targets:
            pr = repo.pr.get(number)
            if pr is None:
                fail(f"PR #{number} (expected evicted) disappeared during queue run")
            if pr.merged:
                fail(
                    f"PR #{number} was expected to be evicted from the queue"
                    " but merged into main"
                )
            if queue_labels & set(pr.labels):
                pending_parts.append(f"#{number}:still-queued")
        for number in merged_targets:
            pr = repo.pr.get(number)
            if pr is None:
                fail(f"PR #{number} (expected merged) disappeared during queue run")
            if pr.merged:
                continue
            if pr.state == "closed":
                fail(f"PR #{number} was expected to merge but closed unmerged")
            if not (queue_labels & set(pr.labels)):
                fail(
                    f"PR #{number} was expected to merge but was evicted from"
                    " the queue (queue labels removed)"
                )
            pending_parts.append(f"#{number}:open({pr.head_sha[:8]})")
        if not pending_parts:
            return True
        run_tick(root)
        return Pending(
            f"  queue: waiting on {', '.join(pending_parts)}",
            key=", ".join(pending_parts),
        )

    try:
        follow(
            repo,
            settled,
            subject="serial merge queue",
            interval=interval,
            timeout=timeout,
            quiet=None,
        )
    except ForgeUnreachable as exc:
        fail(exc.line.strip())
    except FollowTimedOut as exc:
        fail(
            f"the merge queue did not settle within {timeout:.0f}s"
            f" (still pending: {exc.last.key})"
        )


def _require_evicted(
    kind: str,
    repo: Repository,
    number: int,
    *,
    label: str = QUEUE_LABEL,
    urgent_label: str = QUEUE_URGENT_LABEL,
) -> None:
    """Fail unless PR *number* was evicted unmerged with labels removed and comment."""
    pr = repo.pr.get(number)
    if pr is None:
        fail(f"evicted PR #{number} does not exist on {kind}")
    if pr.merged:
        fail(f"PR #{number} was expected to be evicted but is merged on {kind}")
    still = [name for name in (label, urgent_label) if name in pr.labels]
    if still:
        fail(
            f"PR #{number} was expected to be evicted, but still carries"
            f" label(s): {', '.join(still)}"
        )
    comments = _pr_comments(kind, number)
    has_reason = any(
        "Removed" in body and (label in body or urgent_label in body)
        for body in comments
    )
    if not has_reason:
        fail(
            f"PR #{number} had its queue label removed, but no eviction reason"
            f" comment was posted on {kind} (comments: {len(comments)})"
        )
    print(
        f"  queue eviction: PR #{number} evicted with label removed and reason comment"
    )


def _linear_commits(
    root: Path, base_sha: str, *, kind: str = ""
) -> tuple[tuple[str, str, str], ...]:
    """Commits in ``base_sha..HEAD`` oldest-first as ``(sha, subject, body)``.

    Refuses when no commit landed past *base_sha* or when any commit breaks
    the forge's expected linear landing spine. On GitHub and Gitea every
    squash landing has strictly one parent; on GitLab's default
    ``merge_method = "merge"`` each ``squash = true`` merge request lands as
    a two-parent squash-merge commit along ``--first-parent`` (with the
    squashed commit as its second parent), so ``kind == "gitlab"`` walks
    ``--first-parent`` and accepts one- or two-parent commits.
    """
    log_args = ["log"]
    if kind == "gitlab":
        log_args.append("--first-parent")
    log_args.extend(["--reverse", "--format=%H%x1f%P%x1f%s%x1e", f"{base_sha}..HEAD"])
    raw = git.run(root, *log_args)
    entries = [chunk.strip() for chunk in raw.split("\x1e") if chunk.strip()]
    if not entries:
        fail(f"main did not advance past {base_sha[:12]}; expected linear squashes")
    allowed_parents = (1, 2) if kind == "gitlab" else (1,)
    commits: list[tuple[str, str, str]] = []
    for entry in entries:
        sha, parents_str, subject = entry.split("\x1f", 2)
        parents = parents_str.split()
        if len(parents) not in allowed_parents:
            fail(
                f"commit {sha[:12]} ({subject!r}) has {len(parents)} parent(s);"
                " queue landings must be linear single-parent squashes"
            )
        commits.append((sha, subject, git.commit_message(root, sha)))
    return tuple(commits)


def _require_linear_squashes(
    root: Path,
    base_sha: str,
    *,
    expected_titles: Sequence[str],
    forbidden_titles: Sequence[str] = (),
    kind: str = "",
) -> tuple[tuple[str, str, str], ...]:
    """Fail unless *expected_titles* landed in exact linear order and none forbidden."""
    commits = _linear_commits(root, base_sha, kind=kind)
    subjects = [subject for _sha, subject, _body in commits]
    for bad in forbidden_titles:
        if any(bad in subject for subject in subjects):
            fail(f"evicted PR commit {bad!r} unexpectedly landed on main: {subjects}")
    cursor = 0
    for expected in expected_titles:
        found = next(
            (i for i in range(cursor, len(subjects)) if expected in subjects[i]),
            None,
        )
        if found is None:
            fail(
                f"expected linear squash {expected!r} in FIFO order on main"
                f" after index {cursor}; landed subjects: {subjects}"
            )
        cursor = found + 1
    return commits


def _require_main_check_never(
    repo: Repository,
    root: Path,
    sha: str,
) -> None:
    """Fail unless *sha* on ``main`` booted zero ``ci.yml``/``queue.yml`` push runs.

    Under ``[ci] main-check = "never"`` (when ``queue`` is enabled), neither
    ``ci.yml`` nor ``queue.yml`` triggers on ``push: [main]``; instead,
    ``queue`` promotes ``proved/main/*`` and ``proved-parts/coverage/main/*``
    directly upon landing.
    """
    runs = repo.checks.runs(head_sha=sha)
    ci_push = [
        run for run in runs if run.event == "push" and run.workflow.endswith("ci.yml")
    ]
    if ci_push:
        names = ", ".join(
            f"{run.workflow} #{run.id} ({run.conclusion or run.status})"
            for run in ci_push
        )
        fail(
            f"commit {sha[:12]}: ci.yml triggered on push to main ({names})"
            f" despite [ci] main-check = 'never'; {repo.web_url()}/actions"
        )
    queue_push = [
        run
        for run in runs
        if run.event == "push" and run.workflow.endswith("queue.yml")
    ]
    if queue_push:
        names = ", ".join(
            f"{run.workflow} #{run.id} ({run.conclusion or run.status})"
            for run in queue_push
        )
        fail(
            f"commit {sha[:12]}: queue.yml triggered on push to main ({names});"
            f" queue.yml must not trigger on push to main; {repo.web_url()}/actions"
        )
    proved_legs, coverage_legs = promoted_main_legs(root)
    if not proved_legs:
        fail(
            f"commit {sha[:12]}: no refs under {PROVED_FAMILY.prefix}main/*;"
            " queue did not promote proved/main directly"
        )
    if not coverage_legs:
        fail(
            f"commit {sha[:12]}: no refs under {COVERAGE_RECORD.prefix}main/*;"
            " queue did not promote proved-parts/coverage/main directly"
        )
    print(
        f"  main-check=never: proven at {sha[:12]}; zero ci.yml/queue.yml push runs"
        f" on main, proved/main ({', '.join(proved_legs)}) and"
        f" proved-parts/coverage/main ({', '.join(coverage_legs)}) promoted"
    )


def _prove_queue(root: Path, kind: str) -> None:
    """Prove the serial merge queue end to end on the local forge.

    Verifies that ``fm sync`` + ``govern`` created ``ci:queued`` and
    ``ci:urgent``, opens three pull requests (two valid, one carrying a
    failing test), queues them in FIFO order, drives ``fm queue.tick`` until
    the queue drains, and asserts:

    - the two valid pull requests land in order as single-parent linear
      squashes on ``main``,
    - the failing pull request is evicted with ``ci:queued`` removed and an
      eviction reason comment posted, and
    - ``main`` receives zero ``ci.yml`` or ``queue.yml`` push runs under
      ``[ci] main-check = "never"`` while ``proved/main`` and
      ``proved-parts/coverage/main`` are promoted directly by ``queue``.
    """
    _require_queue_contract(root)
    _require_queue_labels(kind)
    _align_main(root)
    base_sha = git.head_sha(root)
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)

    title1 = "chore(loop-echo): queue probe first"
    title2 = "chore(loop-echo): queue probe red"
    title3 = "chore(loop-echo): queue probe second"

    pr1, sha1 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_FIRST_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_first.py",
        content=(
            '"""First valid queued PR for the local-forge merge queue proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_first_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=title1,
        body="First valid PR in the serial merge queue e2e proof.",
    )
    pr2, sha2 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_RED_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_red.py",
        content=(
            '"""Failing queued PR for the local-forge eviction proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_red_evicts() -> None:\n"
            '    assert not STAMP, "intentional failure for eviction proof"\n'
        ),
        title=title2,
        body="Intentionally failing PR that the merge queue must evict.",
    )
    pr3, sha3 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_SECOND_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_second.py",
        content=(
            '"""Second valid queued PR for the local-forge merge queue proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_second_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=title3,
        body="Second valid PR that updates onto main and lands after the first.",
    )
    _align_main(root)

    _completed_run(repo, sha1, event="pull_request", timeout=1800.0)
    _completed_red_run(repo, sha2, event="pull_request", timeout=1800.0)
    _completed_run(repo, sha3, event="pull_request", timeout=1800.0)

    for number in (pr1, pr2, pr3):
        _loop_fm(root, "queue.add", f"--pr={number}")

    _drive_queue(root, repo, expected_merged=(pr1, pr3), expected_evicted=(pr2,))
    _require_evicted(kind, repo, pr2)
    with contextlib.suppress(ForgeError):
        repo.pr.close(pr2)
    with contextlib.suppress(ForgeError):
        repo.delete_branch(QUEUE_RED_BRANCH)

    _align_main(root)
    _require_linear_squashes(
        root,
        base_sha,
        expected_titles=(title1, title3),
        forbidden_titles=(title2,),
        kind=kind,
    )
    _require_main_check_never(repo, root, git.head_sha(root))
    print(
        f"  queue: proven on {kind} (PR #{pr1} and PR #{pr3} landed in FIFO"
        f" linear order; PR #{pr2} evicted; zero main ci.yml/queue.yml push runs"
        " with proved/main promoted directly)"
    )


def _require_no_queue_branches(root: Path) -> None:
    """Fail if any ``livery-queue/*`` synthetic branch lingers on ``origin``."""
    from livery.workshop import QUEUE_BRANCH_PREFIX

    leaked = git.remote_branches(root, QUEUE_BRANCH_PREFIX)
    if leaked:
        fail(
            "livery-queue/* branch(es) leaked on origin after settlement:"
            f" {', '.join(leaked)}"
        )
    print("  queue branches: all livery-queue/* branches deleted on remote")


def _require_merged_prs(kind: str, repo: Repository, numbers: Sequence[int]) -> None:
    """Fail unless every pull request in *numbers* reads Merged on *kind*."""
    for number in numbers:
        pr = repo.pr.get(number)
        if pr is None:
            fail(f"PR #{number} does not exist on {kind}")
        if not pr.merged:
            fail(
                f"PR #{number} was expected to read Merged on {kind},"
                f" got state={pr.state!r}"
            )


def _require_skip_ci_batch_commits(
    member_commit: tuple[str, str, str], tip_commit: tuple[str, str, str]
) -> None:
    """Fail unless intermediate batch commit carries ``[skip ci]`` and tip does not."""
    if "[skip ci]" not in member_commit[2].lower():
        fail(
            f"intermediate batch squash {member_commit[0][:12]}"
            f" ({member_commit[1]!r}) is missing '[skip ci]' in its commit message"
        )
    if "[skip ci]" in tip_commit[2].lower():
        fail(
            f"batch tip squash {tip_commit[0][:12]} ({tip_commit[1]!r})"
            " unexpectedly carries '[skip ci]' in its commit message"
        )


def _require_batch_proved_trees(
    root: Path,
    *,
    member_sha: str,
    tip_sha: str,
    allow_direct_member: bool = False,
) -> None:
    """Fail unless ``proved/trees`` holds ``direct`` tip + ``batch-member`` stamps.

    When *allow_direct_member* is True, an intermediate member whose exact tree
    was already directly proved on its own PR branch (so
    ``stamp_batch_proved_trees`` preserved its stronger ``direct`` stamp rather
    than downgrading it) is accepted alongside ``batch-member``.
    """
    from livery.workshop import read_proved_tree

    member_tree = git.run(root, "rev-parse", f"{member_sha}:").strip()
    tip_tree = git.run(root, "rev-parse", f"{tip_sha}:").strip()
    store = state_store(root)
    with git.remote_snapshot(store, fetch=("proved/trees",)):
        tip_record, tip_why = read_proved_tree(root, tip_tree, store=store)
        if tip_why or tip_record is None:
            fail(
                f"batch tip commit {tip_sha[:12]} (tree {tip_tree[:12]}) is"
                f" missing from proved/trees ({tip_why or 'not stamped'})"
            )
        if tip_record.kind != "direct":
            fail(
                f"batch tip tree {tip_tree[:12]} has kind={tip_record.kind!r},"
                " expected 'direct'"
            )
        member_record, member_why = read_proved_tree(root, member_tree, store=store)
        if member_why or member_record is None:
            fail(
                f"batch intermediate commit {member_sha[:12]}"
                f" (tree {member_tree[:12]}) is missing from proved/trees"
                f" ({member_why or 'not stamped'})"
            )
        if member_record.kind == "direct" and allow_direct_member:
            print(
                f"  proved/trees: direct tip {tip_tree[:12]} and already-direct"
                f" member {member_tree[:12]} verified"
            )
            return
        if member_record.kind != "batch-member":
            fail(
                f"batch intermediate tree {member_tree[:12]} has"
                f" kind={member_record.kind!r}, expected 'batch-member'"
            )
        if member_record.batch_tree != tip_tree:
            fail(
                f"batch intermediate tree {member_tree[:12]} references"
                f" batch_tree={member_record.batch_tree[:12]!r},"
                f" expected {tip_tree[:12]!r}"
            )
    print(
        f"  proved/trees: direct tip {tip_tree[:12]} and batch-member"
        f" {member_tree[:12]} verified"
    )


def _prove_queue_batched(root: Path, kind: str) -> None:
    """Prove the batched merge queue end to end on the local forge.

    Opens four pull requests (two disjoint healthy PRs, one PR with a cross-PR
    semantic failure when combined with PR 1, and one ``ci:urgent`` PR queued
    mid-flight while the normal batch is running), drives ``fm queue.tick``
    until settlement, and asserts:

    - the ``ci:urgent`` PR preempts the in-flight normal batch and lands first,
    - the normal batch bisects cleanly, evicting only the semantic culprit with
      stripped queue labels and an explanatory comment, and lands both innocent
      PRs together as linear squashes reading Merged (with ``[skip ci]`` on the
      intermediate commit only),
    - every ``livery-queue/*`` synthetic branch is deleted after settlement,
    - ``proved/trees`` carries ``direct`` and ``batch-member`` stamps, and
    - ``main`` receives zero ``ci.yml`` or ``queue.yml`` push runs while
      ``proved/main`` and ``proved-parts/coverage/main`` are promoted directly.
    """
    from livery.workshop import QUEUE_BRANCH_PREFIX

    _require_queue_contract(root, expected_mode="batched")
    _require_queue_labels(kind)
    _align_main(root)
    base_sha = git.head_sha(root)
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)

    title1 = "chore(loop-echo): queue batched probe first"
    title2 = "chore(loop-echo): queue batched probe second"
    title3 = "chore(loop-echo): queue batched probe culprit"
    title4 = "chore(loop-echo): queue batched probe urgent"

    pr1, sha1 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_BATCHED_FIRST_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_batched_first.py",
        content=(
            '"""First disjoint healthy PR for the batched merge queue proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_batched_first_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=title1,
        body="First healthy PR in the batched merge queue e2e proof.",
    )
    pr2, sha2 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_BATCHED_SECOND_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_batched_second.py",
        content=(
            '"""Second disjoint healthy PR for the batched merge queue proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_batched_second_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=title2,
        body="Second healthy PR in the batched merge queue e2e proof.",
    )
    pr3, sha3 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_BATCHED_CULPRIT_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_batched_culprit.py",
        content=(
            '"""Semantic-conflict PR for the batched merge queue bisect proof."""\n\n'
            "from pathlib import Path\n\n"
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_batched_semantic_conflict() -> None:\n"
            "    assert len(STAMP) == 40\n"
            '    sibling = Path(__file__).with_name("test_queue_batched_first.py")\n'
            "    assert not sibling.exists(), (\n"
            '        "intentional cross-PR semantic failure when combined with PR 1"\n'
            "    )\n"
        ),
        title=title3,
        body=(
            "Cross-PR semantic culprit: passes alone on its own branch,"
            " fails when combined with PR 1 while merging cleanly in git."
        ),
    )
    pr4, sha4 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_BATCHED_URGENT_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_batched_urgent.py",
        content=(
            '"""Urgent PR queued mid-flight for batched preemption proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_batched_urgent_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=title4,
        body="Urgent PR queued mid-flight to prove batched queue preemption.",
    )
    _align_main(root)

    # Every PR passes its own PR gate (including PR 3 on its own branch).
    for sha in (sha1, sha2, sha3, sha4):
        _completed_run(repo, sha, event="pull_request")

    # Queue the 3 normal PRs and start their batch in-flight.
    for number in (pr1, pr2, pr3):
        _loop_fm(root, "queue.add", f"--pr={number}")
    _loop_fm(root, "queue.tick")
    in_flight = git.remote_branches(root, QUEUE_BRANCH_PREFIX)
    if not in_flight:
        fail(
            "expected an active livery-queue/* batch branch after initial"
            " batched queue.tick before urgent preemption"
        )

    # Queue PR 4 mid-flight as ci:urgent to preempt the running normal batch.
    _loop_fm(root, "queue.add", f"--pr={pr4}", "--urgent")
    _require_urgent_label(repo, pr4)

    _drive_queue(
        root,
        repo,
        expected_merged=(pr4, pr1, pr2),
        expected_evicted=(pr3,),
    )
    _require_evicted(kind, repo, pr3)
    with contextlib.suppress(ForgeError):
        repo.pr.close(pr3)
    with contextlib.suppress(ForgeError):
        repo.delete_branch(QUEUE_BATCHED_CULPRIT_BRANCH)

    _require_no_queue_branches(root)
    _require_merged_prs(kind, repo, (pr4, pr1, pr2))

    _align_main(root)
    commits = _require_linear_squashes(
        root,
        base_sha,
        expected_titles=(title4, title1, title2),
        forbidden_titles=(title3,),
        kind=kind,
    )
    urgent_commit = next(c for c in commits if title4 in c[1])
    member_commit = next(c for c in commits if title1 in c[1])
    tip_commit = next(c for c in commits if title2 in c[1])
    _require_skip_ci_batch_commits(member_commit, tip_commit)
    _require_batch_proved_trees(
        root, member_sha=member_commit[0], tip_sha=tip_commit[0]
    )
    _require_main_check_never(repo, root, urgent_commit[0])
    _require_main_check_never(repo, root, tip_commit[0])
    print(
        f"  queue-batched: proven on {kind} (urgent PR #{pr4} preempted and"
        f" landed first; batch bisected, evicted semantic culprit PR #{pr3},"
        f" and landed PR #{pr1} + PR #{pr2} with direct/batch-member stamps"
        " and zero main ci.yml/queue.yml push runs)"
    )


def _require_speculative_overlap(root: Path) -> tuple[str, str]:
    """Fail unless two ``livery-queue/*`` trains overlap with chained provenance.

    Returns ``(train1_branch, train2_branch)`` where ``train2_branch``'s
    ``BatchProvenance.extra_bases`` names ``train1_branch``.
    """
    from livery.workshop import QUEUE_BRANCH_PREFIX, read_batch_provenance

    active = git.remote_branches(root, QUEUE_BRANCH_PREFIX)
    if len(active) < 2:
        fail(
            "expected at least 2 concurrent livery-queue/* speculative trains"
            f" after queue.tick, found {len(active)}: {', '.join(active) or 'none'}"
        )
    by_slug = {git.slug(branch): branch for branch in active}
    store = state_store(root)
    with git.remote_snapshot(store, fetch=("queue/batches",)):
        for branch in active:
            prov, why = read_batch_provenance(root, branch, store=store)
            if why or prov is None:
                fail(
                    f"speculative train {branch!r} is missing batch provenance"
                    f" ({why or 'not found'})"
                )
            for upstream in prov.extra_bases:
                matched = by_slug.get(git.slug(upstream))
                if matched is not None and matched != branch:
                    print(
                        f"  speculative overlap: train #1 ({matched}) and"
                        f" train #2 ({branch}) active concurrently"
                    )
                    return matched, branch
    fail(
        "expected speculative train #2's BatchProvenance.extra_bases to name"
        f" train #1 among active branches {', '.join(active)}"
    )


def _require_direct_proved_tree(root: Path, *, sha: str) -> None:
    """Fail unless *sha*'s tree carries a ``direct`` stamp in ``proved/trees``."""
    from livery.workshop import read_proved_tree

    tree = git.run(root, "rev-parse", f"{sha}:").strip()
    store = state_store(root)
    with git.remote_snapshot(store, fetch=("proved/trees",)):
        record, why = read_proved_tree(root, tree, store=store)
        if why or record is None:
            fail(
                f"commit {sha[:12]} (tree {tree[:12]}) is missing from"
                f" proved/trees ({why or 'not stamped'})"
            )
        if record.kind != "direct":
            fail(
                f"commit {sha[:12]} (tree {tree[:12]}) has"
                f" kind={record.kind!r}, expected 'direct'"
            )


def _prove_queue_speculative(root: Path, kind: str) -> None:
    """Prove the speculative merge queue end to end on the local forge.

    Runs two live speculative phases with ``max-batch-size = 2`` and
    ``max-speculative = 2``:

    1. **Overlap green landing:** queues four disjoint healthy PRs so Train #1
       ``[a1, a2]`` and speculative Train #2 ``[a3, a4]`` launch concurrently
       on ``livery-queue/*`` with chained provenance, then drives ticks until
       all four land linearly with ``[skip ci]`` on intermediate commits,
       ``direct``/``batch-member`` ``proved/trees`` stamps for both trains, and
       zero ``main`` ``ci.yml``/``queue.yml`` push runs.
    2. **Cascade-cancel + bisect + rebuild:** queues two PRs forming a
       cross-PR semantic failure in Train #1 ``[b1, b2]`` plus a healthy
       downstream PR in speculative Train #2 ``[b3]``, verifies both trains
       launch concurrently, and asserts that Train #1's failure cascade-cancels
       Train #2, bisects and evicts ``b2``, lands ``b1``, and rebuilds and
       lands ``b3`` with clean ``livery-queue/*`` teardown and ``proved/trees``
       stamps.
    """
    _require_queue_contract(root, expected_mode="speculative")
    _require_queue_labels(kind)
    _align_main(root)
    base_sha = git.head_sha(root)
    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)

    # --- Phase A: speculative overlap green landing (Train #1 + Train #2) ---
    ta1 = "chore(loop-echo): queue speculative overlap a1"
    ta2 = "chore(loop-echo): queue speculative overlap a2"
    ta3 = "chore(loop-echo): queue speculative overlap a3"
    ta4 = "chore(loop-echo): queue speculative overlap a4"

    pr_a1, sha_a1 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_SPECULATIVE_A1_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_spec_a1.py",
        content=(
            '"""First PR (Train #1 member 1) for speculative overlap proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_spec_a1_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=ta1,
        body="Train #1 member 1 in speculative overlap green landing proof.",
    )
    pr_a2, sha_a2 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_SPECULATIVE_A2_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_spec_a2.py",
        content=(
            '"""Second PR (Train #1 member 2) for speculative overlap proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_spec_a2_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=ta2,
        body="Train #1 member 2 in speculative overlap green landing proof.",
    )
    pr_a3, sha_a3 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_SPECULATIVE_A3_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_spec_a3.py",
        content=(
            '"""Third PR (Train #2 member 1) for speculative overlap proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_spec_a3_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=ta3,
        body="Train #2 member 1 in speculative overlap green landing proof.",
    )
    pr_a4, sha_a4 = _open_queue_pr(
        root,
        repo,
        base_sha=base_sha,
        branch=QUEUE_SPECULATIVE_A4_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_spec_a4.py",
        content=(
            '"""Fourth PR (Train #2 member 2) for speculative overlap proof."""\n\n'
            f'STAMP = "{base_sha}"\n\n\n'
            "def test_queue_spec_a4_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=ta4,
        body="Train #2 member 2 in speculative overlap green landing proof.",
    )
    _align_main(root)

    for sha in (sha_a1, sha_a2, sha_a3, sha_a4):
        _completed_run(repo, sha, event="pull_request")

    for number in (pr_a1, pr_a2, pr_a3, pr_a4):
        _loop_fm(root, "queue.add", f"--pr={number}")
    _loop_fm(root, "queue.tick")
    _require_speculative_overlap(root)

    _drive_queue(
        root,
        repo,
        expected_merged=(pr_a1, pr_a2, pr_a3, pr_a4),
    )
    _require_no_queue_branches(root)
    _require_merged_prs(kind, repo, (pr_a1, pr_a2, pr_a3, pr_a4))

    _align_main(root)
    commits_a = _require_linear_squashes(
        root,
        base_sha,
        expected_titles=(ta1, ta2, ta3, ta4),
        kind=kind,
    )
    c_a1 = next(c for c in commits_a if ta1 in c[1])
    c_a2 = next(c for c in commits_a if ta2 in c[1])
    c_a3 = next(c for c in commits_a if ta3 in c[1])
    c_a4 = next(c for c in commits_a if ta4 in c[1])
    _require_skip_ci_batch_commits(c_a1, c_a2)
    _require_skip_ci_batch_commits(c_a3, c_a4)
    _require_batch_proved_trees(
        root, member_sha=c_a1[0], tip_sha=c_a2[0], allow_direct_member=True
    )
    _require_batch_proved_trees(root, member_sha=c_a3[0], tip_sha=c_a4[0])
    _require_main_check_never(repo, root, c_a2[0])
    _require_main_check_never(repo, root, c_a4[0])

    # --- Phase B: cascade-cancel + culprit bisect + downstream rebuild ---
    part_b_base = git.head_sha(root)
    tb1 = "chore(loop-echo): queue speculative cascade b1"
    tb2 = "chore(loop-echo): queue speculative cascade b2 culprit"
    tb3 = "chore(loop-echo): queue speculative cascade b3 downstream"

    pr_b1, sha_b1 = _open_queue_pr(
        root,
        repo,
        base_sha=part_b_base,
        branch=QUEUE_SPECULATIVE_B1_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_spec_b1.py",
        content=(
            '"""Healthy Train #1 member 1 for speculative cascade-cancel proof."""\n\n'
            f'STAMP = "{part_b_base}"\n\n\n'
            "def test_queue_spec_b1_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=tb1,
        body="Healthy PR in Train #1 for speculative cascade-cancel proof.",
    )
    pr_b2, sha_b2 = _open_queue_pr(
        root,
        repo,
        base_sha=part_b_base,
        branch=QUEUE_SPECULATIVE_B2_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_spec_b2_culprit.py",
        content=(
            '"""Semantic culprit in Train #1 for speculative cascade proof."""\n\n'
            "from pathlib import Path\n\n"
            f'STAMP = "{part_b_base}"\n\n\n'
            "def test_queue_spec_b2_semantic_conflict() -> None:\n"
            "    assert len(STAMP) == 40\n"
            '    sibling = Path(__file__).with_name("test_queue_spec_b1.py")\n'
            "    assert not sibling.exists(), (\n"
            '        "intentional cross-PR semantic failure when combined with b1"\n'
            "    )\n"
        ),
        title=tb2,
        body=(
            "Cross-PR semantic culprit in Train #1: passes alone on its branch,"
            " fails when combined with b1 so Train #2 must cascade-cancel."
        ),
    )
    pr_b3, sha_b3 = _open_queue_pr(
        root,
        repo,
        base_sha=part_b_base,
        branch=QUEUE_SPECULATIVE_B3_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_spec_b3_downstream.py",
        content=(
            '"""Downstream Train #2 PR rebuilt after cascade-cancel."""\n\n'
            f'STAMP = "{part_b_base}"\n\n\n'
            "def test_queue_spec_b3_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=tb3,
        body="Downstream speculative Train #2 PR rebuilt after Train #1 bisect.",
    )
    _align_main(root)

    for sha in (sha_b1, sha_b2, sha_b3):
        _completed_run(repo, sha, event="pull_request")

    for number in (pr_b1, pr_b2, pr_b3):
        _loop_fm(root, "queue.add", f"--pr={number}")
    _loop_fm(root, "queue.tick")
    _require_speculative_overlap(root)

    _drive_queue(
        root,
        repo,
        expected_merged=(pr_b1, pr_b3),
        expected_evicted=(pr_b2,),
    )
    _require_evicted(kind, repo, pr_b2)
    with contextlib.suppress(ForgeError):
        repo.pr.close(pr_b2)
    with contextlib.suppress(ForgeError):
        repo.delete_branch(QUEUE_SPECULATIVE_B2_BRANCH)

    _require_no_queue_branches(root)
    _require_merged_prs(kind, repo, (pr_b1, pr_b3))

    _align_main(root)
    commits_b = _require_linear_squashes(
        root,
        part_b_base,
        expected_titles=(tb1, tb3),
        forbidden_titles=(tb2,),
        kind=kind,
    )
    c_b1 = next(c for c in commits_b if tb1 in c[1])
    c_b3 = next(c for c in commits_b if tb3 in c[1])
    _require_direct_proved_tree(root, sha=c_b1[0])
    _require_direct_proved_tree(root, sha=c_b3[0])
    _require_main_check_never(repo, root, c_b1[0])
    _require_main_check_never(repo, root, c_b3[0])
    print(
        f"  queue-speculative: proven on {kind} (overlap trains landed PRs"
        f" #{pr_a1}, #{pr_a2}, #{pr_a3}, #{pr_a4}; Train #1 failure"
        f" cascade-cancelled Train #2, evicted culprit PR #{pr_b2}, and"
        f" landed PR #{pr_b1} + rebuilt PR #{pr_b3} with proved/trees stamps"
        " and zero main ci.yml/queue.yml push runs)"
    )


def _land_release_via_queue(
    root: Path,
    kind: str,
    repo: Repository,
    names: tuple[str, ...],
    release_branch: str,
    before_sha: str,
) -> str:
    """Land a release PR as an urgent queued entry ahead of a normal queued PR.

    Returns the release squash commit SHA on ``main``.
    """
    _require_queue_contract(root)
    _require_queue_labels(kind)
    normal_title = "chore(loop-echo): normal PR queued behind urgent release"
    normal_pr, normal_sha = _open_queue_pr(
        root,
        repo,
        base_sha=before_sha,
        branch=QUEUE_BEHIND_RELEASE_BRANCH,
        rel_path="packages/loop-echo/tests/test_queue_behind_release.py",
        content=(
            '"""Normal PR queued ahead of an urgent release PR."""\n\n'
            f'STAMP = "{before_sha}"\n\n\n'
            "def test_normal_queued_pr_stamp() -> None:\n"
            "    assert len(STAMP) == 40\n"
        ),
        title=normal_title,
        body="Normal queued PR used to prove urgent release priority.",
    )
    _align_main(root)
    _completed_run(repo, normal_sha, event="pull_request", timeout=1800.0)

    _loop_fm(root, "workflow.release", *names, timeout=1800.0)
    release_pr = repo.pr.find_by_head(release_branch)
    if release_pr is None or release_pr.state != "open":
        fail(
            f"release PR for {release_branch} did not open after `fm workflow.release`"
        )
    if "Changelog-At:" not in release_pr.body:
        fail(f"release PR #{release_pr.number} body does not carry 'Changelog-At:'")
    _completed_run(repo, release_pr.head_sha, event="pull_request", timeout=1800.0)

    # Queue the normal PR first, then arm the release PR urgently so the
    # urgent tier must jump ahead of normal FIFO.
    _loop_fm(root, "queue.add", f"--pr={normal_pr}")
    _loop_fm(root, "submit.arm", f"--pr={release_pr.number}", "--urgent")
    _require_urgent_label(repo, release_pr.number)

    _drive_queue(root, repo, expected_merged=(release_pr.number, normal_pr))
    _align_main(root)
    commits = _require_linear_squashes(
        root,
        before_sha,
        expected_titles=(release_pr.title, normal_title),
        kind=kind,
    )
    release_commit = next(
        (commit for commit in commits if release_pr.title in commit[1]), None
    )
    if release_commit is None:
        fail(f"release squash for {release_pr.title!r} not found on main")
    release_sha, _subject, release_msg = release_commit
    if "Changelog-At:" not in release_msg:
        fail(
            f"release squash {release_sha[:12]} on main does not carry"
            " 'Changelog-At:' in its commit message"
        )
    print(
        f"  release queue: urgent release PR #{release_pr.number} jumped ahead"
        f" of normal PR #{normal_pr} and landed as linear squash"
        f" {release_sha[:12]} with Changelog-At:"
    )
    return release_sha


def _release_act(root: Path, kind: str, *, with_queue: bool = False) -> None:
    """Release the member through the loop; verify wheel and receipt.

    The armed release drives prepare, the isolated legs, the release
    pull request through the gate, and the merge; the emitted
    release workflow's wave then publishes to the forge's own
    registry and cuts the receipt tag. Done means measured: the
    served version and the annotated tag, never the exit code alone,
    and for the native member the publish job's line that the wave
    published the wheels the wheels job built. When *with_queue* is true,
    the release pull request arms urgently (``ci:urgent``), jumps ahead of
    a normal queued pull request, lands as a linear squash carrying
    ``Changelog-At:``, and skips check units on ``main`` under
    ``[ci] main-check = "never"``.
    """

    def release_name(members: tuple[str, ...]) -> str:
        joined = "+".join(sorted(members))
        if len(joined) <= 64:
            return f"release/{joined}"
        import hashlib

        digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]
        return f"release/{len(members)}-packages-{digest}"

    # Only the members without a receipt release: the driver refuses a
    # set with a member nothing unreleased touches, and a cut receipt
    # is exactly that. A fresh loop releases both in one set.
    all_tags = {
        member.name: f"packages/{member.name}/v0.1.0" for member in LOOP_MEMBERS
    }
    try:
        on_origin = git.ls_remote(root, *all_tags.values(), tags=True)
    except git.GitError:
        on_origin = {}
    cut = {name for name, tag in all_tags.items() if f"refs/tags/{tag}" in on_origin}
    for name in sorted(cut):
        _require_receipt_protected(root, all_tags[name], kind)
        print(f"  release: receipt {all_tags[name]} already on the loop")
    names = tuple(member.name for member in LOOP_MEMBERS if member.name not in cut)
    if not names:
        return
    tags = {name: all_tags[name] for name in names}
    _align_main(root)
    # A prepared release PR may survive an earlier pass. Fresh (its
    # branch still contains main) it is the driver's own recovery:
    # left alone, the re-run arms and merges it, which is also how
    # the forge's long post-open conflict-check window is ridden out
    # (measured outlasting the merge retry budget). Stale (main has
    # moved past it) the driver refuses and teaches `abandon`; the
    # loop follows the teach through the verb before releasing.
    release_branch = f"workflow/{release_name(names)}"
    forge, _ = _dev_forge(kind)
    survivor = forge.repository(E2E_OWNER, E2E_REPO).pr.find_by_head(release_branch)
    if survivor is not None and survivor.state == "open":
        git.fetch(root, release_branch)
        if git.is_ancestor(root, "origin/main", f"origin/{release_branch}"):
            print(f"  prepared release PR #{survivor.number} is fresh; recovering it")
        else:
            print(f"  abandoning stale prepared release PR #{survivor.number}")
            git.switch_new(root, release_branch, f"origin/{release_branch}")
            _loop_fm(root, "abandon")
            _align_main(root)
    # Bounded self-heal for the forge's post-open window: right after
    # a release PR opens, the arm can answer 405 for minutes while
    # the forge computes mergeability (measured: still refusing at
    # fifty seconds, mergeable when probed later). The verb's own
    # recovery arms the surviving fresh PR, so re-running it is the
    # ride-out; a failure with no fresh survivor is real and final.
    import time

    repo = forge.repository(E2E_OWNER, E2E_REPO)
    before_sha = _origin_main(root) or git.head_sha(root)
    squash = ""
    if with_queue:
        squash = _land_release_via_queue(
            root, kind, repo, names, release_branch, before_sha
        )
    else:
        for round_ in range(4):
            if round_:
                print("  waiting out the forge's post-open window (45s)")
                time.sleep(45)
            code = _loop_fm(
                root,
                "workflow.release",
                *names,
                "--armed",
                timeout=1800.0,
                nofail=True,
            )
            if code == 0:
                break
            # The wave's red run, readable here and nowhere else once a
            # hosted job's forge is gone.
            from livery.workshop.testing.harness import trigger_runs

            for run in trigger_runs(repo, "release", root, limit=3):
                if run.conclusion == "failure":
                    print(red_jobs_text(repo, run))
                    break
            survivor = repo.pr.find_by_head(release_branch)
            if survivor is None or survivor.state != "open":
                fail("the armed release failed with no fresh PR to recover; see above")
            _align_main(root)
            if not git.is_ancestor(root, "origin/main", f"origin/{release_branch}"):
                fail("the armed release failed and its PR went stale; see above")
        else:
            fail("the forge's post-open window never closed across 4 rounds")
        # The armed release returns at the merge, and the forge moves
        # the ref a beat later (measured: an immediate rev-parse watched
        # the pre-squash commit and called the wave skipped). Poll for
        # the movement; a main that never moves means the recovery arm
        # ran, which cuts receipts itself, and the probes below judge.
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            moved = _origin_main(root)
            if moved and moved != before_sha:
                squash = moved
                break
            time.sleep(3)
    if squash:
        # The wave runs on the squash asynchronously; its red must
        # surface verbatim, because a registry poll alone cannot say
        # whether the wave failed or is merely slow.
        _watch(kind, _lane(kind).alias, squash, require=("release.yml",))
    else:
        # The recovery arm dispatched the wave at the stamping commit,
        # which is not main's tip, so the newest release run is the
        # one to follow: its red surfaces verbatim instead of a blind
        # registry wait that expires on a slow wheels leg.
        print("  main unmoved: the recovery arm dispatched; following its wave")
        _watch_latest(kind, "release.yml")
    # The wave triggers directly on push to main (paths: .release-manifests/**)
    # or via workflow_dispatch (queue / workflow.release.dispatch).
    from livery.workshop.testing.harness import trigger_runs

    wave = trigger_runs(repo, "release", root, limit=1)[0]
    if wave.event not in ("push", "workflow_dispatch"):
        fail(
            f"the newest release wave run {wave.id} has event {wave.event!r},"
            f" expected 'push' or 'workflow_dispatch': {wave.url}"
        )
    for member in members_for(names):
        if "nanobind" in member.holds():
            _require_prebuilt(repo, wave, _contract_name(root, member.name))
    served_versions = _serving_probe(root)
    for name in names:
        _until(
            functools.partial(_serves, served_versions, name),
            timeout=300,
            failing=(
                "the wave is green but the registry never served"
                f" {_contract_name(root, name)} 0.1.0"
            ),
        )
    # The receipt push follows the publish inside the wave, so the
    # tag gets the same patience as the serving probe.
    for tag in tags.values():
        _until(
            functools.partial(_tag_on_remote, root, tag),
            timeout=120,
            failing=f"served, but the receipt tag {tag} is not on the loop",
            retried=(git.GitError,),
        )
        _require_receipt_protected(root, tag, kind)
    if with_queue:
        _require_main_check_never(repo, root, git.head_sha(root))
    served = ", ".join(f"{_contract_name(root, name)} 0.1.0" for name in names)
    print(f"  release: {served} served, receipts {', '.join(tags.values())} cut")


def _serves(probe: Callable[[str], Collection[str]], name: str) -> bool:
    """Whether the registry *probe* serves *name* at the loop's release version."""
    return "0.1.0" in probe(name)


def _tag_on_remote(root: Path, tag: str) -> bool:
    """Whether *tag* is on the loop's remote."""
    return f"refs/tags/{tag}" in git.ls_remote(root, tag, tags=True)


def _until(
    condition: Callable[[], bool],
    *,
    timeout: float,
    failing: str,
    retried: tuple[type[Exception], ...] = (),
) -> None:
    """Poll *condition* every five seconds until it holds.

    Past *timeout* seconds, fail with *failing*.
    """

    def holds() -> bool | Pending:
        return True if condition() else Pending()

    try:
        follow(
            None,
            holds,
            subject=failing,
            interval=5,
            timeout=timeout,
            quiet=None,
            retried=retried,
        )
    except (FollowTimedOut, ForgeUnreachable):
        fail(failing)


def _require_receipt_protected(root: Path, tag: str, kind: str = "gitea") -> None:
    """Prove the receipt's protection by attempting the crime.

    A refused delete is the strongest proof and ends it; GitLab
    refuses a protected tag's deletion over git to everyone, so there
    it is the only proof. Gitea ties creation, deletion, and movement
    to one whitelist, so the loop's own lane (the whitelisted admin)
    can delete; there the tag is pushed straight back and the proof is
    the protection's presence with the lane on its whitelist, read
    from the API, which is what binds everyone else.
    """
    import fnmatch
    import json
    import urllib.request

    # Forced: a receipt recut by a later wave is a new tag object, and
    # the workspace may still hold the one an earlier pass fetched.
    with contextlib.suppress(git.GitError):
        git.fetch_tag(root, tag)
    try:
        git.push_refspec(root, f":refs/tags/{tag}")
    except git.GitError:
        print(f"  receipt {tag}: delete refused; protection holds")
        return
    with contextlib.suppress(git.GitError):
        git.push_refspec(root, f"refs/tags/{tag}")
    if kind != "gitea":
        fail(
            f"the receipt tag {tag} was deletable on {kind}, whose protection"
            " refuses every deletion over git: the contract's assertion did"
            " not hold (the receipt was pushed back)"
        )
    url = os.environ.get("GITEA_URL", "")
    token = os.environ.get("GITEA_TOKEN", "")
    request = urllib.request.Request(
        f"{url}/api/v1/repos/{E2E_OWNER}/{E2E_REPO}/tag_protections",
        headers={"Authorization": f"token {token}"},
    )
    with urllib.request.urlopen(request, timeout=10) as answer:
        entries = json.load(answer)
    covering = [
        entry
        for entry in entries
        if fnmatch.fnmatch(tag, str(entry.get("name_pattern", "")))
    ]
    if not covering:
        fail(
            f"the receipt tag {tag} was deletable and no tag protection"
            " covers it: the contract's assertion did not hold (the"
            " receipt was pushed back)"
        )
    print(
        f"  receipt {tag}: protected; the configuring lane stays on the"
        " whitelist (gitea's one-whitelist model), everyone else is bound"
    )


def _merge_setup(kind: str, sha: str) -> None:
    """Merge the setup pull request when its green head is *sha*.

    Birth's own done-line prescribes it: merging the setup PR proves
    the gate and the protection wiring end to end. Patient through
    the forge's whole 405 family: the mergeability recompute's "try
    again later" and the beat where a finished run's required
    context has not propagated yet ("not all required status checks
    successful", measured seconds after the watch saw the run
    green). Already merged, or a head that moved on, is a quiet
    skip.
    """
    from livery.forge import classify_merge_refusal
    from livery.workshop import Pending, follow
    from livery.workshop.testing.harness import SETUP_BRANCH as _SETUP_BRANCH

    forge, _ = _dev_forge(kind)
    repo = forge.repository(E2E_OWNER, E2E_REPO)
    pr = repo.pr.find_by_head(_SETUP_BRANCH)
    if pr is None or pr.state != "open":
        print("  setup PR: already merged or gone")
        return
    head = getattr(pr, "head_sha", "")
    if head and head != sha:
        print("  setup PR: head moved on; leaving it to the next run")
        return

    def _try_merge() -> bool | Pending:
        try:
            repo.pr.merge_now(pr.number, title=pr.title)
            return True
        except ForgeError as exc:
            if exc.status not in (405, 422):
                raise
            current = repo.pr.get(pr.number)
            if current is None:
                raise
            hold = classify_merge_refusal(
                kind,
                str(exc),
                combined=repo.checks.status(current.head_sha),
                item_state=current.state,
                merged=current.merged,
                hold=repo.pr.merge_hold(pr.number),
            )
        if hold.category == "success":
            return True
        if hold.category == "in-progress":
            return Pending(f"  waiting: {hold.message}", key=hold.state)
        native = f"\n  the forge said: {hold.native}" if hold.native else ""
        fail(f"PR #{pr.number}: {hold.message}{native}")

    follow(
        repo,
        _try_merge,
        subject=f"PR #{pr.number}",
        interval=5.0,
        timeout=None,
        quiet=None,
        retried=(),
    )
    print(f"  setup PR #{pr.number}: merged; the gate is proven")


# --- the scenarios ---------------------------------------------------------------


@dataclass
class Pass:
    """What one pass carries between its scenarios.

    Attributes:
        forge: The lane's kind, ``gitea`` or ``gitlab``.
        url: The forge's host-side URL from the shared environment.
        fresh: Whether the pass starts over from nothing.
        root: The loop's workspace once ``birth`` has run; None before.
        timings: One entry per scenario run, in order.
        extension: The extension under test; empty for a plain pass.
        stack: The extensions the birth lists: the loop's own
            ([livery.workshop_e2e._e2e.loop_stack][]) or the extension
            under test's; empty for the stock list.
        members: The members the members scenario lands, by name; empty
            for all.
        with_queue: Whether this pass enables the merge queue
            extension and ``[ci] main-check = "never"``.
        queue_mode: Queue mode (``"serial"`` or ``"batched"``) when
            *with_queue* is true; empty otherwise.
        toolroom_index: Optional local toolroom index URL served for the
            pass; empty when using the default index.
        toolroom_index_key: Public key corresponding to *toolroom_index*;
            empty when using the default index.
    """

    forge: str
    url: str
    fresh: bool = False
    root: Path | None = None
    timings: list[Timing] = field(default_factory=list)
    extension: str = ""
    stack: tuple[str, ...] = ()
    members: tuple[str, ...] = ()
    with_queue: bool = False
    toolroom_index: str = ""
    toolroom_index_key: str = ""
    queue_mode: str = ""


@dataclass(frozen=True)
class Timing:
    """What one scenario cost.

    Attributes:
        name: The scenario.
        seconds: Its wall time.
        runs: The runner runs it followed.
        failed: Whether it ended in a refusal or an error.
    """

    name: str
    seconds: float
    runs: int
    failed: bool = False


@dataclass(frozen=True)
class Scenario:
    """One thing the loop proves, by name, with what must have run before it.

    Attributes:
        name: The name ``--scenario`` takes.
        needs: The scenarios this one builds on; a pass runs them
            first, once, whether or not they were named.
        run: The proof, given the pass.
        daemon: Whether it needs the runner's docker socket: the
            release builds the native member's wheel through
            cibuildwheel on the runner, and nothing else does.
    """

    name: str
    needs: tuple[str, ...]
    run: Callable[[Pass], None]
    daemon: bool = False


def _clear_lodge_workshop_config(lane: Forge, *urls: str) -> None:
    """Remove any ``<owner>/workshop-config`` repo and local cache on the e2e lodge.

    ``fm lodge.up`` seeds an organisation-wide ``workshop-config`` repository
    for mirror checkouts, whose ``[enforced.registries]`` and ``[enforced.ci]``
    tables would override ``ci-e2e-loop``'s own ``[[registries.python]]`` and
    shard configuration. Clearing both the forge repo and the local cache
    keeps the loop workspace self-contained on pre-existing lodges too.
    """
    from livery.footman import data_dir
    from livery.forge import ForgeError
    from livery.lodge import host_qualifier

    if hasattr(lane, "get_repo") and hasattr(lane, "delete_repo"):
        with contextlib.suppress(ForgeError):
            if lane.get_repo(E2E_OWNER, "workshop-config") is not None:
                lane.delete_repo(E2E_OWNER, "workshop-config")
                print(f"  cleared {E2E_OWNER}/workshop-config on the e2e lodge")
    cache_root = data_dir() / "workshop-config"
    for raw in urls:
        qualifier = host_qualifier(raw)
        if qualifier and (cached := cache_root / qualifier).is_dir():
            _rmtree(cached)


def _born(pass_: Pass) -> None:
    """Birth or resume the loop's workspace and merge its setup pull request.

    The repository, its protection and the setup pull request through
    ``fm new.project``, the secrets, the wiring to the workshop's own
    dev wheels, the pushed head's runs followed to their verdicts on
    the real runner, and the setup squash merged.
    """
    forge = pass_.forge
    lane, lane_token = _dev_forge(forge)
    _clear_lodge_workshop_config(lane, pass_.url, CURRENT.url, _lane(forge).alias)
    root = _loop_home(forge) / E2E_REPO
    if (root / ".git").is_dir() and _has_remote(root):
        # The origin names the forge of the pass that last wrote it,
        # which a fresh pass removed with its environment, so it is
        # pointed at this pass's forge before the start-over below asks
        # it for commits it has not seen.
        _authenticate_remote(root, lane_token, forge)
    listed = _listed_extensions(root)
    if listed and listed != _set_of(_stack_of(pass_)):
        # A workspace born for another list is not this pass's: an
        # extension pass and a plain one take turns in one environment.
        for line in start_over(lane, lane_token, root, url=pass_.url, kind=forge):
            print(line)
    elif pass_.fresh and CURRENT.mode != "host":
        # A fresh host-mode pass took a new environment: its forge
        # holds nothing yet. The docker rig is long-lived, so its
        # repository, releases and workspace go here.
        for line in start_over(lane, lane_token, root, url=pass_.url, kind=forge):
            print(line)
    elif pass_.fresh and root.exists():
        _rmtree(root)
    if (root / ".git").is_dir() and _has_remote(root):
        # A resumed birth pushes before it returns, so an existing
        # workspace authenticated above; birth resets the remote, so
        # it authenticates again after. Main then fast-forwards onto
        # the merges the loop itself made: without the reconcile,
        # birth's foreign-repo guard reads our own squash as a
        # stranger's history and refuses. A birth that failed before
        # the forge held the repository left no remote, and resumes
        # as a first birth does.
        _align_main(root)
    from livery.workshop import workspace_root

    birth_extra: dict[str, str] = {}
    if pass_.toolroom_index:
        birth_extra["toolroom_index"] = pass_.toolroom_index
    if pass_.toolroom_index_key:
        birth_extra["toolroom_index_key"] = pass_.toolroom_index_key
    root = _birth(
        forge,
        pass_.url,
        index=_dev_index(forge, pass_.stack),
        stack=pass_.stack,
        driver=workspace_root(),
        **birth_extra,
    )
    _authenticate_remote(root, lane_token, forge)
    provision(forge)
    # After the project exists: GitLab's registry belongs to the
    # project, and a fresh start's delete is asynchronous, so a
    # publish before the birth lands in the project being deleted.
    pins = _publish_dev_wheels(forge, pass_.stack)
    enabled = steps_declared_off(pass_.extension) if pass_.extension else ()
    sha = _eat_dev_wheels(
        root,
        pins,
        forge,
        enabled=enabled,
        with_queue=pass_.with_queue,
        queue_mode=pass_.queue_mode,
    )
    print(f"  watching {sha[:12]} on the runner")
    from livery.workshop.testing.harness import SETUP_BRANCH as _SETUP_BRANCH

    _watch(forge, pass_.url, sha, branch=_SETUP_BRANCH)
    print("  green: the loop's gate ran on the real runner")
    pre_merge_main = ""
    if CURRENT.label != "ubuntu-latest":
        with contextlib.suppress(Exception):
            pre_merge_main = git.remote_head(root, "main")
    _merge_setup(forge, sha)
    if pre_merge_main:
        from livery.workshop import cancel_superseded_runs

        with contextlib.suppress(Exception):
            for line in cancel_superseded_runs(
                lane.repository(E2E_OWNER, E2E_REPO), pre_merge_main
            ):
                print(line)
    pass_.root = root


def _stack_of(pass_: Pass) -> tuple[str, ...]:
    """The extensions *pass_*'s birth lists: its own stack, else the stock list."""
    from livery.workshop.testing.harness import SELF, birth_extensions

    return pass_.stack or tuple(birth_extensions([SELF]))


def _set_of(names: tuple[str, ...]) -> frozenset[str]:
    """*names* and every extension they require: the set a list of them names."""
    from livery.workshop import installed_declaration
    from livery.workshop.testing.harness import closure

    return frozenset(closure(names, installed_declaration))


#: The extension that builds the site, which a plain pass's birth leaves out.
SITE = "docs"


def loop_stack() -> tuple[str, ...]:
    """The extensions a plain pass's birth lists, as their canonical list.

    The stock list without the site, and what the loop's members'
    templates need (`LoopMember.needs`): a creation installs nothing,
    so the root lists them before the members are created. The site is
    the docs extension and every stock entry whose declaration requires
    it, directly or through another: the docs extension puts a docs job
    on every run of the loop's project, for a site nothing in a pass
    reads, and an extension that requires it brings it into the root's
    set. The pass proves the gate, the release train and the points,
    and ``fm ci.e2e --extension=docs`` proves the docs extension on its
    own. A stock entry no installed distribution declares requires
    nothing and stays.
    """
    from livery.workshop import installed_declaration
    from livery.workshop.testing.harness import (
        SELF,
        birth_extensions,
        canonical_extensions,
    )

    def builds_the_site(name: str, seen: frozenset[str]) -> bool:
        if name == SITE:
            return True
        found = installed_declaration(name)
        needed = found.requires if found is not None else ()
        return any(
            builds_the_site(other, seen | {name})
            for other in needed
            if other not in seen
        )

    stock = [
        entry
        for entry in birth_extensions([SELF])
        if not builds_the_site(entry, frozenset())
    ]
    needs = [needed for member in LOOP_MEMBERS for needed in member.needs()]
    return tuple(canonical_extensions([*stock, *needs]))


def queue_stack(stack: Sequence[str]) -> tuple[str, ...]:
    """*stack* with the ``queue`` extension added in canonical order."""
    from livery.workshop.testing.harness import canonical_extensions

    return tuple(canonical_extensions([*stack, QUEUE_EXTENSION]))


def _listed_extensions(root: Path) -> frozenset[str]:
    """The root's set of *root*'s contract: its list and what that requires.

    Empty with no contract. The set, not the list, so an extension
    another one requires counts whether the list writes it or not.
    """
    from livery.workshop.testing.harness import root_set

    if not (root / "workshop.toml").is_file():
        return frozenset()
    return frozenset(root_set(root))


def _at(pass_: Pass) -> Path:
    """The loop's workspace; a refusal when birth has not run in this pass."""
    if pass_.root is None:
        fail("the loop's workspace is not born yet; `birth` runs before every scenario")
    return pass_.root


#: Every scenario, in dependency order: a scenario's needs come
#: before it, so a chosen subset runs in this order too.
SCENARIOS: tuple[Scenario, ...] = (
    Scenario("birth", (), _born),
    Scenario(
        "verified-skip", ("birth",), lambda p: _prove_verified_skip(_at(p), p.forge)
    ),
    Scenario(
        "members",
        ("birth",),
        lambda p: _ensure_members(
            _at(p), p.members, kind=p.forge, with_queue=p.with_queue
        ),
    ),
    Scenario("ratchet", ("members",), lambda p: _prepare_ratchet(_at(p), p.forge)),
    Scenario("scoped-leg", ("ratchet",), lambda p: _prove_scoped_leg(_at(p), p.forge)),
    Scenario(
        "unproven-push",
        ("scoped-leg",),
        lambda p: _prove_unproven_push(_at(p), p.forge),
    ),
    Scenario("prose-leg", ("members",), lambda p: _prove_prose_leg(_at(p), p.forge)),
    Scenario("tests-leg", ("members",), lambda p: _prove_tests_leg(_at(p), p.forge)),
    Scenario("queue", ("members",), lambda p: _prove_queue(_at(p), p.forge)),
    Scenario(
        QUEUE_BATCHED_SCENARIO,
        ("members",),
        lambda p: _prove_queue_batched(_at(p), p.forge),
    ),
    Scenario(
        QUEUE_SPECULATIVE_SCENARIO,
        ("members",),
        lambda p: _prove_queue_speculative(_at(p), p.forge),
    ),
    Scenario(
        "release",
        ("members",),
        lambda p: _release_act(_at(p), p.forge, with_queue=p.with_queue),
        daemon=True,
    ),
    Scenario("audit", ("release",), lambda p: _prove_audit(_at(p), p.forge)),
    Scenario(
        "dispatched-gate",
        ("members",),
        lambda p: _prove_dispatched_gate(_at(p), p.forge),
    ),
    Scenario(
        "contributed-point",
        ("members",),
        lambda p: _prove_contributed_trigger(_at(p), p.forge),
    ),
)

#: Scenarios that assert ``main``'s push run runs ``ci.yml`` legs and therefore
#: conflict with a queue pass's ``[ci] main-check = "never"`` setting.
_MAIN_CHECK_SCENARIOS = frozenset(
    {"verified-skip", "scoped-leg", "unproven-push", "prose-leg", "tests-leg"}
)

#: Queue-specific scenario names excluded from ``all`` (they enforce
#: ``[ci] main-check = "never"``).
_QUEUE_SCENARIOS = frozenset(
    {QUEUE_EXTENSION, QUEUE_BATCHED_SCENARIO, QUEUE_SPECULATIVE_SCENARIO}
)

#: The named sets ``--scenario`` takes beside the scenarios' own names.
SETS: dict[str, tuple[str, ...]] = {
    "develop": ("birth", "verified-skip", "members", "scoped-leg", "unproven-push"),
    "release": (
        "birth",
        "verified-skip",
        "members",
        "scoped-leg",
        "unproven-push",
        "release",
    ),
    "points": ("audit", "dispatched-gate", "contributed-point"),
    "extension": ("birth", "members"),
    "all": tuple(
        scenario.name for scenario in SCENARIOS if scenario.name not in _QUEUE_SCENARIOS
    ),
}


def scenarios_for(spec: str, *, with_queue: bool = False) -> tuple[Scenario, ...]:
    """The scenarios *spec* names, their needs added, in the registry's order.

    *spec* is comma-separated set names and scenario names. A name
    that is neither refuses naming both lists; an empty *spec*
    refuses too. A need is run once however many names reach it.
    When *with_queue* is true or a queue scenario (``queue`` or
    ``queue-batched``) is named, the ``release`` set expands without
    the ``main-check``-dependent scenarios, and explicitly naming a
    scenario that requires ``check`` on ``main`` refuses cleanly.
    """
    by_name = {scenario.name: scenario for scenario in SCENARIOS}
    tokens = [part.strip() for part in spec.split(",") if part.strip()]
    requested_queue_modes = sorted(_QUEUE_SCENARIOS & set(tokens))
    if len(requested_queue_modes) > 1:
        joined = ", ".join(repr(name) for name in requested_queue_modes)
        fail(
            f"queue scenarios {joined} use incompatible modes and cannot"
            " run in the same pass; run each separately"
        )
    queue_mode = with_queue or bool(requested_queue_modes)
    wanted: set[str] = set()
    for token in tokens:
        if queue_mode and token == "release":
            wanted.update(("birth", "members", "release"))
        elif token in SETS:
            if queue_mode and (set(SETS[token]) & _MAIN_CHECK_SCENARIOS):
                fail(
                    f"scenario set {token!r} checks main push legs and cannot"
                    " run with queue enabled ([ci] main-check = 'never');"
                    " use --scenario=queue or --scenario=release --with-queue"
                )
            wanted.update(SETS[token])
        elif token in by_name:
            if queue_mode and token in _MAIN_CHECK_SCENARIOS:
                fail(
                    f"scenario {token!r} checks main push legs and cannot run"
                    " with queue enabled ([ci] main-check = 'never')"
                )
            wanted.add(token)
        else:
            fail(
                f"{token!r} is not a scenario or a set; the sets are"
                f" {', '.join(SETS)} and the scenarios {', '.join(by_name)}"
            )
    if not wanted:
        fail(f"--scenario names nothing; the sets are {', '.join(SETS)}")
    pending = list(wanted)
    while pending:
        for need in by_name[pending.pop()].needs:
            if need not in wanted:
                wanted.add(need)
                pending.append(need)
    return tuple(scenario for scenario in SCENARIOS if scenario.name in wanted)


def daemon_needed(scenarios: Sequence[Scenario]) -> bool:
    """Whether any of *scenarios* needs the runner's docker socket."""
    return any(scenario.daemon for scenario in scenarios)


def run_scenario(pass_: Pass, scenario: Scenario) -> None:
    """Run *scenario* for *pass_*, timed; a failure is timed and marked, then raised."""
    import time

    started = time.monotonic()
    runs_before = RUNS.count
    print(f"  scenario {scenario.name}")
    failed = True
    try:
        scenario.run(pass_)
        failed = False
    finally:
        pass_.timings.append(
            Timing(
                scenario.name,
                time.monotonic() - started,
                RUNS.count - runs_before,
                failed,
            )
        )


def timing_table(timings: Sequence[Timing]) -> list[str]:
    """The lines a pass ends with: each scenario's time and runs, then the total."""
    if not timings:
        return ["  timing: nothing ran"]
    width = max(len(timing.name) for timing in timings)
    lines = [
        f"  {timing.name:<{width}}  {timing.seconds:7.1f}s  {timing.runs} run(s)"
        + ("  failed" if timing.failed else "")
        for timing in timings
    ]
    total = sum(timing.seconds for timing in timings)
    runs = sum(timing.runs for timing in timings)
    lines.append(f"  {'total':<{width}}  {total:7.1f}s  {runs} run(s)")
    return lines


#: The local series a pass writes its rows to, declared with the
#: others so `fm store.show loop` reads it and the janitor bounds it.
LOOP_SERIES = LOOP


def record_pass(root: Path, pass_: Pass, asked: str) -> str:
    """Put the pass's timings on the local loop series; the line to print."""
    from datetime import UTC, datetime

    when = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    row: dict[str, object] = {
        "forge": pass_.forge,
        "asked": asked,
        **({"extension": pass_.extension} if pass_.extension else {}),
        "scenarios": [
            {
                "name": timing.name,
                "seconds": round(timing.seconds, 1),
                "runs": timing.runs,
                "failed": timing.failed,
            }
            for timing in pass_.timings
        ],
    }
    why = LOOP_SERIES.put(
        state_store(root),
        {f"pass-{when}.json": row},
        message=f"loop: pass {when} ({asked})",
    )
    if why:
        return f"  loop series: {why}; the pass is not recorded"
    return f"  loop series: pass {when} recorded ({len(pass_.timings)} scenario(s))"


# serial: the driver births into and pushes from its own
# directories, so it owns the process globals for the run.
@git.unsigned
def e2e(
    forge: str = "gitea",
    fresh: bool = False,
    scenario: str = "",
    env: str = "e2e",
    purge_cache: bool = False,
    extension: str = "",
    from_main: bool = False,
    with_queue: bool = False,
    local_toolroom_index: bool = False,
) -> None:
    """Exercise the CI and release story on a local environment, by scenario.

    ``--env`` names the environment the pass runs on, `e2e` by
    default: one that does not exist is brought up in host mode
    with one runner, ``--fresh`` removes it and brings it up
    again, so a fresh pass is a new forge, and ``--purge-cache``
    removes the rig's shared caches first. The docker-mode
    environment ``dev`` is the compose rig, addressed as before.
    Each variable an extension of the loop's set declares with a
    directory of its own is placed inside the environment, so what a
    release writes there goes with the environment's forge.
    ``--scenario`` names what the pass proves: scenario names, set
    names, or both, comma-separated. The sets are ``develop``
    (birth, the verified skip, the members, the scoped leg), the
    default, ``release`` (develop and the release act), ``points``
    (audit, the dispatched gate, the contributed trigger),
    ``extension`` (birth and the members) and ``all``; a scenario's
    needs run first, once. ``--scenario=queue`` enables the ``queue``
    extension and ``[ci] main-check = "never"``, opens three queued PRs
    (two valid and one red), drives queue ticks, and verifies FIFO linear
    squashes, red eviction, zero main ``ci.yml``/``queue.yml`` push runs,
    and direct ``proved/main`` + ``proved-parts/coverage/main`` promotion;
    ``--scenario=queue-batched`` enables ``[queue] mode = "batched"``,
    opens four PRs (two disjoint healthy, one cross-PR semantic culprit,
    and one ``ci:urgent`` queued mid-flight), and verifies urgent
    preemption, bisect eviction, ``livery-queue/*`` cleanup,
    ``direct``/``batch-member`` ``proved/trees`` stamps, and zero main
    ``ci.yml``/``queue.yml`` push runs; ``--scenario=queue-speculative`` enables
    ``[queue] mode = "speculative"`` with ``max-batch-size = 2`` and
    ``max-speculative = 2`` and proves both parallel two-train overlap
    green landing and upstream-failure cascade-cancel + bisect +
    downstream rebuild; ``--with-queue``
    enables the queue for ``--scenario=release`` so the release PR lands
    urgently ahead of normal queued PRs. ``--extension`` tests one
    extension in isolation, ``extension`` the default set: the birth
    lists that extension and what it requires instead of the loop's
    stack, and the members are the loop's whose sets hold an extension
    its steps name. ``birth`` builds
    this checkout's workshop, its dependencies and the extensions a
    birth lists into a local index, births or resumes the loop's
    workspace through ``fm new.project`` from that index (so an
    extension the birth lists needs no release), with its
    repository, protection and setup pull request, provisions the
    secrets, wires the workspace to the dev wheels in the forge's
    registry, and follows the pushed head's runs to their verdicts
    on the real runner. Re-running is the recovery procedure at every
    step. The pass ends with a table, each scenario's time and
    runs, and records the same rows on the local ``loop`` series.
    ``--fresh`` starts over from nothing: the loop's repository on
    the dev forge, its releases in the forge's registry, and the
    local workspace go, then the pass births everything anew. It
    refuses while the workspace holds commits the forge has not
    seen. ``--from-main`` moves a checkout standing on ``main`` or a
    reserved ``workflow/`` branch, where a build would be the release
    train, to a scratch branch at the same commit for the pass and
    back afterwards; an audit's checkout is one.
    """
    import os

    from livery.workshop import workspace_root

    driver = workspace_root()
    with scratch_branch(driver, enabled=from_main):
        if driver is not None:
            # Before anything is brought up: on a branch whose release
            # verb is the train, the first build would open a release.
            require_dev_branch(driver)
        asked = scenario or ("extension" if extension else "develop")
        chosen = scenarios_for(asked, with_queue=with_queue)
        queue_speculative = any(
            item.name == QUEUE_SPECULATIVE_SCENARIO for item in chosen
        )
        queue_batched = any(item.name == QUEUE_BATCHED_SCENARIO for item in chosen)
        queue_active = with_queue or any(
            item.name in _QUEUE_SCENARIOS for item in chosen
        )
        queue_mode = (
            "speculative"
            if queue_speculative
            else ("batched" if queue_batched else ("serial" if queue_active else ""))
        )
        stack, members = (
            extension_under_test(extension) if extension else (loop_stack(), ())
        )
        if queue_active:
            stack = queue_stack(stack)
        _lane(forge)
        if purge_cache:
            import livery.lodge as lodge_mod

            for line in lodge_mod.purge_cache():
                print(line)
        enter_environment(env, stack, fresh=fresh, forge=forge)
        # Every commit the pass makes, the driver's, the birth's and
        # the loop's own fm's, is unsigned and carries the tools'
        # identity: the task's marks and the git plugin put both in
        # the task's environment, which rides into each child. On a
        # hosted runner the job's CI markers would reach every child,
        # which would then refuse a fix and stamp its runs as the
        # runner's; the pass drives its project as a desk.
        scrubbed = edit_environments({}, remove=CI_MARKERS)
        if scrubbed:
            names = ", ".join(scrubbed)
            print(f"  ci markers removed for the pass's children: {names}")
        _require_host_alias(forge)
        if daemon_needed(chosen):
            _require_runner_docker(forge)
        with contextlib.ExitStack() as resources:
            toolroom_index_url = ""
            toolroom_index_key = ""
            if local_toolroom_index:
                if driver is None:
                    fail(
                        "--local-toolroom-index requires a source checkout"
                        " containing packages/toolroom-registry/records"
                    )
                served = resources.enter_context(
                    serve_local_toolroom_index(driver, mode=CURRENT.mode)
                )
                toolroom_index_url = served.url
                toolroom_index_key = served.index_key
                print(f"  local toolroom index: {toolroom_index_url}")
            pass_ = Pass(
                forge,
                CURRENT.url or os.environ.get(_lane(forge).url_var, ""),
                fresh,
                extension=extension,
                stack=stack,
                members=members,
                with_queue=queue_active,
                queue_mode=queue_mode,
                toolroom_index=toolroom_index_url,
                toolroom_index_key=toolroom_index_key,
            )
            RUNS.count = 0
            try:
                for item in chosen:
                    run_scenario(pass_, item)
            finally:
                for line in timing_table(pass_.timings):
                    print(line)
                driver = workspace_root()
                if driver is not None:
                    print(record_pass(driver, pass_, asked))
            names = ", ".join(item.name for item in chosen)
            print(f"  the loop proved {names}")
