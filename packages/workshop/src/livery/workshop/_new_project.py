"""``fm new.project``: birth, end to end, one idempotent verb.

Seed the contract, write the project's starters, lock and sync, deliver
the extension content, generate the CI files, initialise git, then the
forge half: create the repository, assert its configuration, push,
and open the unarmed setup pull request. Every step detects done
and walks past it, so re-running is the recovery procedure and a
kill between any two steps costs nothing. ``--local`` is everything
that stays on the machine and nothing that leaves it.

The task lives above any repository, so the workspace it makes never
needed one. The workspace's extensions are the stock list
(``birth_extensions``) unless ``--extensions`` names them, and the
birth writes them as their canonical list.
"""

from __future__ import annotations

import datetime
import re
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import livery.footman as footman
from livery import git
from livery.footman import Arg, doc, fail, group, hidden
from livery.forge import Forge, Repository
from livery.workshop._contract import toml_string
from livery.workshop._templates import NEW_HELP, PACKAGE_HELP

new_group = group("new", help=NEW_HELP)

#: The group of the templates' verbs: ``fm new.package.<template>``.
package = new_group.group("package", help=PACKAGE_HELP)

if TYPE_CHECKING:
    from livery.tools import Result

#: The web host each kind means when the contract carries no URL.
_PUBLIC_HOSTS = {"github": "https://github.com", "gitlab": "https://gitlab.com"}


#: The catalogue a newborn resolves its tools against: the published
#: central toolroom index.
PUBLISHED_INDEX = "https://tools.livery.sh/"


def _sync_tools(root: Path) -> None:
    """Write the newborn's first `toolroom.lock` and install what it names.

    Without this a newborn's own gate reaches for checkers the store
    never installed: the lock says what to install and nothing writes
    one for a project that has never had one. Idempotent, like every
    other step of the birth. The engine takes the newborn's root as a
    value: this runs inside the birth's own task, and a task may not
    change the process directory.
    """
    from livery.workshop._tool_tasks import sync_tools

    sync_tools(root)


def _hand_off(
    root: Path,
    *,
    forge: str = "",
    owner: str = "",
    url: str = "",
    local: bool = False,
    extension: str = "",
    toolroom_index: str = "",
    toolroom_index_key: str = "",
) -> None:
    """Finish the birth with the runner *root*'s environment holds, inside *root*.

    Run as ``new.project --resume`` from the project's own directory,
    where the project's extensions are mounted at the versions it
    locked: its tools, its composed and generated files and its forge
    half come from them, which a process started elsewhere cannot
    promise. The answers ride in the contract; the flags pass what it
    does not hold. The child shares the console and its failure is the
    birth's.

    Raises:
        Failed: when the environment has no runner, naming it.
    """
    from livery.workshop._pythons import runner_script

    prog = footman.prog()
    runner = runner_script(root / ".venv")
    if not runner.is_file():
        fail(
            f"{runner} is missing: {root}'s environment has no {prog} to finish"
            f" the birth with. `uv sync` in {root} installs it; then run"
            f" `{prog} new.project --resume` there"
        )
    argv = [str(runner), "new.project", "--resume"]
    argv += [
        f"--{key}={value}"
        for key, value in (
            ("forge", forge),
            ("owner", owner),
            ("url", url),
            ("extension", extension),
            ("toolroom-index", toolroom_index),
            ("toolroom-index-key", toolroom_index_key),
        )
        if value
    ]
    if local:
        argv.append("--local")
    print(f"  environment: the birth continues with {runner}")
    footman.run(argv, cwd=root, capture=False)


def _apply_toolroom_overrides(
    contract_path: Path,
    *,
    toolroom_index: str = "",
    toolroom_index_key: str = "",
) -> None:
    """Update ``[toolroom] index`` and ``index-key`` when overridden."""
    idx = toolroom_index.strip()
    key = toolroom_index_key.strip()
    if not idx and not key:
        return
    original = contract_path.read_text("utf-8")
    header = re.search(r"^\[toolroom\]\s*$", original, flags=re.MULTILINE)
    if header is None:
        additions = ["", "[toolroom]"]
        if idx:
            additions.append(f"index = {toml_string(idx)}")
        if key:
            additions.append(f"index-key = {toml_string(key)}")
        updated = original.rstrip("\n") + "\n" + "\n".join(additions) + "\n"
    else:
        body_start = header.end()
        next_header = re.search(r"^\[", original[body_start:], flags=re.MULTILINE)
        body_end = (
            body_start + next_header.start()
            if next_header is not None
            else len(original)
        )
        section = original[body_start:body_end]
        if idx:
            idx_line = f"index = {toml_string(idx)}"
            if re.search(r"^index\s*=.*$", section, flags=re.MULTILINE):
                section = re.sub(
                    r"^index\s*=.*$",
                    lambda _: idx_line,
                    section,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                section = f"\n{idx_line}" + section
        if key:
            key_line = f"index-key = {toml_string(key)}"
            if re.search(r"^index-key\s*=.*$", section, flags=re.MULTILINE):
                section = re.sub(
                    r"^index-key\s*=.*$",
                    lambda _: key_line,
                    section,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                idx_match = re.search(r"^index\s*=.*$", section, flags=re.MULTILINE)
                if idx_match is not None:
                    section = (
                        section[: idx_match.end()]
                        + f"\n{key_line}"
                        + section[idx_match.end() :]
                    )
                else:
                    section = f"\n{key_line}" + section
        updated = original[:body_start] + section + original[body_end:]
    if updated != original:
        contract_path.write_text(updated, encoding="utf-8", newline="\n")


def _git(root: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    """Run git under *root*; stdout, or fail with git's own words."""
    try:
        return git.run(root, *args, env=env)
    except git.GitError as error:
        fail(str(error))


def _git_outside(*args: str) -> Result:
    """Run git where no repository is implied; the result, never a refusal.

    The birth verb runs above any repository, and several of its
    questions must not be answered by whatever repository the
    person happens to stand in. The temporary directory is that
    nowhere. Every caller reads the exit code itself.
    """
    return git.call(Path(tempfile.gettempdir()), *args)


def _git_config(name: str) -> str:
    """A global git config value, empty when unset."""
    result = _git_outside("config", "--global", "--get", name)
    return result.stdout.strip() if result.code == 0 else ""


def _clone_url(kind: str, url: str, owner: str, name: str) -> str:
    """The remote the newborn pushes to, credential-free."""
    web = (url or _PUBLIC_HOSTS.get(kind, "")).rstrip("/")
    if not web:
        fail("the forge needs a URL: pass --url (gitea has no public default)")
    return f"{web}/{owner}/{name}.git"


def _remote_is_foreign(clone_url: str) -> bool:
    """Whether the remote already has commits (foreign, never adopted)."""
    listing = _git_outside("ls-remote", clone_url)
    return listing.code == 0 and bool(listing.stdout.strip())


def _connect(kind: str, url: str) -> tuple[Forge, str]:
    """The target forge on the everyday token ladder, and the token.

    The token rides back so the pushes can authenticate via
    ``git.auth_env`` without placing credentials in ``origin`` or git
    argv: the committed remote stays credential-free (a human's pushes
    ride their credential helper).
    """
    from livery.workshop._forge_lane import _connect as connect
    from livery.workshop._tokens import forge_token

    token, _ = forge_token(kind, url)
    forge = connect(kind, url, token or None)
    if not token:
        # The connection resolved its own dialect variable; the push
        # credential mirrors that resolution or automation cannot
        # push at all.
        token = forge.token
    return forge, token


#: The extensions a stock App's birth lists, as their canonical list:
#: the type checker's, the changelog's, coverage's, the site's API
#: reference, which requires the site's, the test runner's, python and
#: the python formatter's. python is the language of the workspace's own
#: tests and ``tasks.py``: those tests hold the root's set, and run while
#: it holds python. An agent's files are a choice the project makes, so
#: no agent's extension is among them.
STOCK = (
    "basedpyright",
    "changelog",
    "coverage",
    "issues",
    "mkdocstrings",
    "pytest",
    "python",
    "ruff",
)


def birth_extensions(builtin: list[str] | tuple[str, ...]) -> list[str]:
    """The extensions a birth lists, from the running App's builtin providers.

    Footman's own providers and the base are never listed. A stock App
    (the base among its builtins) lists the stock list (``STOCK``), and
    a branded App its own extensions beside them, all as their
    canonical list (``canonical_extensions``). A brand's extension
    takes another's file or step by requiring it and declaring the
    replacement, never by where it is listed.
    """
    kept = [entry for entry in builtin if not entry.startswith("footman.")]
    kept = kept or ["livery.workshop"]
    listed = [entry for entry in kept if entry != "livery.workshop"]
    if "livery.workshop" in kept:
        listed[:0] = STOCK
    return canonical_extensions(listed)


def canonical_extensions(names: list[str] | tuple[str, ...]) -> list[str]:
    """*names* as the canonical list a birth writes.

    The minimal list of their set in composition order, as the installed
    declarations compose it: an extension another one requires is left
    out, and a name no installed distribution declares requires
    nothing.

    Raises:
        Failed: when the set's declared order has no start, naming the
            cycle.
    """
    from livery.workshop._composition import OrderCycle, canonical
    from livery.workshop._extensions import (
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
    )

    try:
        return list(canonical(names, _requires_lookup()))
    except OrderCycle as error:
        fail(f"the extensions cannot be listed: {error}")


@new_group.task(name="project", expose="always", interactive=True, cwd="asinvoked")
def new_project(
    folder: Annotated[
        Arg[str],
        doc("where the project is born, an empty or new folder; this one by default"),
    ] = "",
    name: Annotated[
        str, doc("the workspace's name, also the repository's; the folder's by default")
    ] = "",
    forge: Annotated[str, doc("github, gitea, or gitlab; github by default")] = "",
    owner: Annotated[
        str, doc("the owner or organisation the repository lives under")
    ] = "",
    url: Annotated[
        str, doc("the forge server (empty for github.com and gitlab.com)")
    ] = "",
    description: Annotated[str, doc("one sentence for the virtual root")] = "",
    author: Annotated[str, doc("the authors entry's name (default: git config)")] = "",
    email: Annotated[str, doc("the authors entry's email (default: git config)")] = "",
    namespace: Annotated[str, doc("dotted namespace packages live in")] = "",
    extension: Annotated[
        str,
        doc(
            "also scaffold this named extension package, with its branded App,"
            " and self-host it: the workspace becomes the extension's home"
        ),
    ] = "",
    local: Annotated[
        bool, doc("everything that stays on the machine, nothing that leaves it")
    ] = False,
    extensions: Annotated[
        str,
        doc(
            "the extensions the workspace lists, comma-separated, each by name,"
            " written as their canonical list; the stock list by default, which"
            " names python for the workspace's own tests"
        ),
    ] = "",
    toolroom_index: Annotated[
        str,
        doc(
            "toolroom catalogue URL or path written to [toolroom] index"
            " (default: the published central toolroom index)"
        ),
    ] = "",
    toolroom_index_key: Annotated[
        str,
        doc(
            "pinned root public key(s) written to [toolroom] index-key"
            " (default: the published index's built-in root keys)"
        ),
    ] = "",
    resume: Annotated[bool, hidden] = False,
) -> None:
    """Create a workspace in an empty or new folder, end to end, as one verb.

    The birth seeds the contract, whose ``[workspace] extensions`` is
    the stock list or the one ``--extensions`` names, written as its
    canonical list: no extension another one requires, in composition
    order. The stock list names python: the workspace's own tests hold
    the root's set, and run while it holds python. It writes the
    project's files, locks and syncs its environment, then hands the
    rest to the runner that environment holds, run as
    ``new.project --resume`` inside the project. There the project's
    own extensions are mounted, so its
    tools, its composed and generated files and its forge half come
    from them at the versions it locked. A folder that holds a project
    refuses, naming ``--resume``, which finishes that project's birth:
    every step of it detects done and walks past it, so it is also
    the recovery after a birth that stopped part way. Headless runs
    never hang; a missing required answer is a refusal listing what to
    pass.
    """
    # The task's directory is the launch directory (`asinvoked`), not
    # the directory of whichever tasks file mounted the verb: the folder
    # means where the caller stands.
    here = footman.cwd()
    root = (here / folder).resolve() if folder else here
    prog = footman.prog()
    held = (root / "workshop.toml").is_file()
    if resume:
        if not held:
            fail(
                f"{root} holds no project to resume: `{prog} new.project`"
                " births one into an empty or new folder"
            )
        from livery.workshop._extensions import workspace_root

        # Inside the project this process is its own runner; elsewhere
        # the project's runner finishes it.
        finish = _finish if workspace_root() == root else _hand_off
        finish(
            root,
            forge=forge,
            owner=owner,
            url=url,
            local=local,
            extension=extension,
            toolroom_index=toolroom_index,
            toolroom_index_key=toolroom_index_key,
        )
        return
    if held:
        fail(
            f"{root} holds a project already; `{prog} new.project --resume`"
            " finishes its birth"
        )
    if root.exists() and any(root.iterdir()):
        fail(f"{root} is not empty: a project is born into an empty or new folder")
    name = name or root.name
    forge = forge or "github"
    _check_answers(name, forge=forge, owner=owner, url=url, local=local)
    # The contract: a birth-time seed the render never touches. The
    # list is the running App's own builtin providers, minus footman's
    # and the base, which is never listed (contract 19): a branded App's
    # children carry its extensions. Stock fm's carry the stock list,
    # whose distributions the newborn's sync installs.
    # footman.BUILTIN is an import-time snapshot of the stock brand;
    # the running App's own list lives in _paths.builtin() (a public
    # runtime accessor is footman#536's family). It is composed before
    # the folder is made, so a list that cannot be written leaves none.
    from livery.footman import builtins

    named = [e.strip() for e in extensions.split(",") if e.strip()]
    listed = canonical_extensions(named) if named else birth_extensions(builtins())
    root.mkdir(parents=True, exist_ok=True)
    contract = root / "workshop.toml"
    spelled = ", ".join(f'"{entry}"' for entry in listed)
    year = str(datetime.datetime.now(tz=datetime.UTC).year)
    author_name = author or _git_config("user.name") or f"{name} authors"
    author_email = email or _git_config("user.email")
    person = f"{{ name = {toml_string(author_name)}"
    if author_email:
        person += f", email = {toml_string(author_email)}"
    person += " }"
    lines = [
        "[workspace]",
        f"name = {toml_string(name)}",
        "description = "
        + toml_string(description or f"The {name} monorepo (virtual root)."),
        f"namespace = {toml_string(namespace or name.replace('-', '_'))}",
        f"authors = [{person}]",
        f'copyright-year = "{year}"',
        f"extensions = [{spelled}]",
    ]
    lines += ["", "[forge]", f'kind = "{forge}"']
    if owner:
        lines.append(f'owner = "{owner}"')
    if url:
        lines.append(f'url = "{url}"')
    index_value = toolroom_index.strip() or PUBLISHED_INDEX
    index_key_value = toolroom_index_key.strip()
    lines += [
        "",
        "[toolroom]",
        f"index = {toml_string(index_value)}",
    ]
    if index_key_value:
        lines.append(f"index-key = {toml_string(index_key_value)}")
    lines += [
        "",
        "[ci]",
        'runners = ["ubuntu-latest"]',
        'required-context = "gate"',
    ]
    if "queue" in listed:
        # Before branch protection is enabled, let the initial birth push run
        # checks and seed proved/trees cleanly; the setup PR removes this line
        # so queue inherits its default ("never") once protection is active.
        lines.append('main-check = "if-unproved"')
    contract.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print("  workshop.toml: seeded")

    _prepare(root)
    _hand_off(
        root,
        local=local,
        extension=extension,
        toolroom_index=index_value if toolroom_index.strip() else "",
        toolroom_index_key=index_key_value,
    )


def _check_answers(name: str, *, forge: str, owner: str, url: str, local: bool) -> None:
    """Refuse answers no birth can use, listing what to pass."""
    if not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        fail(
            f"project name {name!r}: use lowercase letters, digits, hyphens"
            " (the folder's name, unless --name gives one)"
        )
    if forge not in ("github", "gitea", "gitlab"):
        fail(f"unknown forge kind {forge!r}: use github, gitea, or gitlab")
    if not local and not owner:
        fail(
            "answers missing for the forge half: pass --owner (and --url"
            " for a self-hosted server), or --local for everything that"
            " stays on the machine"
        )
    if forge == "gitea" and not local and not url:
        fail("gitea has no public default server: pass --url")


def _prepare(root: Path) -> None:
    """Deliver what a newborn starts with, then lock and sync its environment.

    Written-once starter files and kept composed files both arrive
    through `deliver`: written-once files are recorded in the root
    receipt and never rewritten on resume, and the project file is
    composed before the first lock reads it.
    """
    from livery.workshop._shipped_files import deliver
    from livery.workshop._uv import run_uv

    delivered = deliver(root)
    for line in delivered:
        print(line)
    if not delivered:
        print("  delivery: already current")
    run_uv("lock", root=root)
    run_uv("sync", root=root)
    print("  environment: locked and synced")


def _finish(
    root: Path,
    *,
    forge: str = "",
    owner: str = "",
    url: str = "",
    local: bool = False,
    extension: str = "",
    toolroom_index: str = "",
    toolroom_index_key: str = "",
) -> None:
    """Finish *root*'s birth from inside it: everything after its environment.

    The answers come from the contract the birth seeded; a flag passes
    what it does not hold, the owner a local birth left out, say.
    """
    from livery.workshop._contract import load_contract

    _apply_toolroom_overrides(
        root / "workshop.toml",
        toolroom_index=toolroom_index,
        toolroom_index_key=toolroom_index_key,
    )
    contract = load_contract(root / "workshop.toml")
    workspace = contract.get("workspace") or {}
    seeded = contract.get("forge") or {}
    name = str(workspace.get("name", root.name))
    description = str(workspace.get("description", ""))
    forge = forge or str(seeded.get("kind", "github"))
    owner = owner or str(seeded.get("owner", ""))
    url = url or str(seeded.get("url", ""))
    _check_answers(name, forge=forge, owner=owner, url=url, local=local)
    _prepare(root)

    _sync_tools(root)

    from livery.workshop._sync import sync_workspace

    for line in sync_workspace(root):
        print(line)

    from livery.workshop._templates import apply_project

    for changed in apply_project(root):
        print(f"  rendered: {changed}")

    if extension:
        _add_extension(root, extension)

    if not (root / ".git").is_dir():
        _git(root, "init", "-q", "--initial-branch=main")
        print("  git: initialised")
    else:
        print("  git: already initialised")
    if not git.has_commits(root):
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "chore: birth")
        print("  git: birth committed")
    else:
        _git(root, "add", "-A")
        status = _git(root, "status", "--porcelain")
        if status.strip():
            _git(root, "commit", "-q", "-m", "chore: birth aftercare")
            print("  git: aftercare committed")

    if local:
        print(
            "  --local: done. Skipped, because they leave the machine:"
            " repo.create, the repository configuration, the push, and"
            f" the setup PR. `{footman.prog()} new.project --resume"
            " --owner=...` here finishes the forge half."
        )
        return

    clone_url = _clone_url(forge, url, owner, name)
    target, push_token = _connect(forge, url)
    push_env = git.auth_env(clone_url, push_token) if push_token else None
    existing = target.get_repo(owner, name)
    created_now = False
    if existing is None:
        target.create_repo(
            owner,
            name,
            private=True,
            description=description or f"The {name} monorepo (virtual root).",
        )
        created_now = True
        print(f"  repository: created {owner}/{name}")
    elif _remote_is_foreign(clone_url) and not _pushed_by_us(root, clone_url):
        fail(
            f"{owner}/{name} already exists on the forge with its own"
            " history: pick another name, or delete the foreign"
            " repository first. Nothing was pushed."
        )
    else:
        print(f"  repository: {owner}/{name} already exists; adopting")

    remotes = _git(root, "remote")
    if "origin" in remotes.split():
        _git(root, "remote", "set-url", "origin", clone_url)
    else:
        _git(root, "remote", "add", "origin", clone_url)
    if created_now:
        # The protocol initialises a created repository with a default
        # branch, so the birth history replaces that init commit; the
        # repository is seconds old and this checkout is its author.
        _push_created_default_branch(root, push_env=push_env)
        print("  pushed: main")
    else:
        pushed = git.call(root, "push", "-q", "-u", "origin", "main", env=push_env)
        if pushed.code == 0:
            print("  pushed: main")
        elif "protected branch" in f"{pushed.stdout}{pushed.stderr}":
            # The resumed repository already governs itself: main
            # moves through pull requests now, so local aftercare
            # stays here and rides the next submitted branch.
            print(
                "  main is protected (the birth already configured it):"
                " the local commits stay here; submit them as a pull"
                f" request with `{footman.prog()} submit`"
            )
        else:
            fail(f"git push exited {pushed.code}:\n{pushed.stdout}{pushed.stderr}")

    from livery.workshop._governance import assert_configuration

    assert_configuration(root)

    _open_setup_pr(root, target.repository(owner, name), push_env=push_env)
    print(
        "  done: merge the setup PR to prove the gate; the repository"
        " is protected and live"
    )
    print(
        "  secrets: place CI tokens in protected scopes with"
        f" `{footman.prog()} workflow.secret.set <NAME>` and verify with"
        f" `{footman.prog()} security.check`"
    )


def _add_extension(root: Path, extension: str) -> None:
    """Scaffold *extension* and self-host it: the workspace becomes its home.

    The extension package is born from the ``workshop-extension``
    template with its branded App, a script named after the extension's
    directory, and the contract's list gains its import path, written
    again as its canonical list, so the home composes with its own
    extension at HEAD from the first commit. Idempotent: an
    already-listed extension walks past.
    """
    from livery.workshop._sync import sync_workspace
    from livery.workshop._templates import render_member, resolve_member_target

    _pkg_root, _member_rel, pkg_path = resolve_member_target(root, extension)
    if (root / pkg_path).exists():
        print(f"  extension: {pkg_path} already scaffolded")
        return
    app = extension.rsplit("/", 1)[-1]
    import_path = render_member(root, extension, "workshop-extension", {"app": app})
    # Wired in the birth's own process: the template needs python, which
    # the root's list holds, so this process mounted it already, and a
    # list without python refused the render above.
    wire_member(root, extension)
    contract = root / "workshop.toml"
    text = contract.read_text("utf-8")
    if f'"{import_path}"' not in text:
        from livery.workshop._toml import parse_toml_text

        match = re.search(r"^extensions = \[(.*)\]$", text, flags=re.M)
        if match is None:
            fail(
                f"cannot self-host {import_path}: the contract has no"
                " extensions line; add it by hand"
            )
        workspace = parse_toml_text(text).get("workspace", {})
        named = [str(entry) for entry in workspace.get("extensions", [])]
        listed = canonical_extensions([*named, import_path])
        written = ", ".join(f'"{entry}"' for entry in listed)
        text = text[: match.start()] + f"extensions = [{written}]" + text[match.end() :]
        contract.write_text(text, encoding="utf-8", newline="\n")
        print(f"  extensions: {import_path} self-hosted")
    # The stack changed: re-deliver content and re-render through the
    # composed source, so the home's files carry its own overlay.
    from livery.workshop._templates import apply_project as reapply

    for line in sync_workspace(root):
        print(line)
    for changed in reapply(root):
        print(f"  rendered: {changed}")


def _push_created_default_branch(
    root: Path,
    *,
    push_env: Mapping[str, str] | None = None,
    attempts: int = 10,
    delay: float = 0.5,
) -> None:
    """Force-push initial birth ``main``, absorbing GitLab unprotect cache lag."""
    attempt = 0
    while True:
        pushed = git.call(
            root, "push", "-q", "--force", "-u", "origin", "main", env=push_env
        )
        if pushed.code == 0:
            return
        detail = f"{pushed.stdout}{pushed.stderr}"
        attempt += 1
        if "protected branch" not in detail or attempt >= attempts:
            fail(f"git push -q --force -u origin main exited {pushed.code}:\n{detail}")
        time.sleep(delay)


def _pushed_by_us(root: Path, clone_url: str) -> bool:
    """Whether the remote's main is this checkout's history (a resume)."""
    try:
        sha = git.ls_remote(root, "refs/heads/main", remote=clone_url).get(
            "refs/heads/main", ""
        )
    except git.GitError:
        sha = ""
    if not sha:
        return True  # exists but empty: get-or-create proceeds
    return git.tracks(root, sha)


#: The setup branch: a trivial change whose PR proves the gate wires
#: end to end before any real work rides it.
_SETUP_BRANCH = "chore/setup-check"

#: The bootstrap ``[ci] main-check`` line seeded at birth when ``queue`` is
#: listed so the initial unprotected push to ``main`` runs checks green before
#: the setup PR switches to ``queue``'s default (``"never"``).
_BIRTH_MAIN_CHECK_LINE = 'main-check = "if-unproved"\n'


def _has_birth_queue_main_check(root: Path) -> bool:
    """Whether *root* lists ``queue`` and still carries birth's ``if-unproved``."""
    from livery.workshop._triggers import queue_enabled

    if not queue_enabled(root):
        return False
    return _BIRTH_MAIN_CHECK_LINE in (root / "workshop.toml").read_text("utf-8")


def _switch_queue_main_check_to_default(root: Path) -> None:
    """Drop birth's ``main-check = "if-unproved"`` and re-render CI workflows."""
    from livery.workshop._templates import apply_project

    contract = root / "workshop.toml"
    text = contract.read_text("utf-8")
    updated = text.replace(_BIRTH_MAIN_CHECK_LINE, "", 1)
    if updated != text:
        contract.write_text(updated, encoding="utf-8", newline="\n")
        for changed in apply_project(root):
            print(f"  rendered: {changed}")


def _open_setup_pr(
    root: Path,
    repo: Repository,
    push_target: str = "origin",
    *,
    push_env: Mapping[str, str] | None = None,
) -> None:
    """Send the birth setup verification change through ``change.send``."""
    from livery.workshop._queries import CHANGE_SEND, ChangeRequest, answer

    sender = answer(root, CHANGE_SEND) if (root / "workshop.toml").is_file() else None
    if sender is not None:
        transition_queue = _has_birth_queue_main_check(root)
        body = (
            "The birth verb's proof: CI runs, the gate reports, branch"
            " protection holds, and `[ci] main-check` switches to `queue`'s"
            ' default (`"never"`) now that `main` is protected. Merge when'
            " green."
            if transition_queue
            else (
                "The birth verb's proof: CI runs, the gate reports, branch"
                " protection holds. Merge when green; the squash evaporates"
                " the empty commit."
            )
        )
        result = sender(
            root,
            ChangeRequest(
                branch=_SETUP_BRANCH,
                type="chore",
                subject="setup check",
                body=body,
                apply=(
                    _switch_queue_main_check_to_default if transition_queue else None
                ),
                armed=False,
                allow_empty=True,
                push_target=push_target,
                push_env=push_env,
                local_check=False,
                repo=repo,
            ),
        )
        if result.kind == "pull-request":
            if result.reference.startswith("already-open:"):
                print(f"  setup PR: already open (#{result.pr_number})")
            else:
                print(f"  setup PR: opened #{result.pr_number}, unarmed")
        else:
            print(f"  setup check: sent ({result.kind}) {result.reference}")
        return
    print("  setup check: no change.send workflow listed; main is pushed and live")


@new_group.task(name="wire", hidden=True)
def new_wire(
    name: Annotated[str, doc("the package's path under a configured package root")],
) -> None:
    """Wire the package at *name* into the workspace.

    Writes the project files again, so every per-package list picks the
    member up, then locks and syncs the environment and the tools. A
    template's verb runs it in the runner the workspace's environment
    holds once the member is written, and it is the recovery after a
    wiring that stopped part way. A member that does not hold the
    runtime language joins the roster without a dev-group entry: there
    is no distribution to install.
    """
    from livery.workshop._templates import _root

    wire_member(_root(), name)


def wire_member(root: Path, name: str) -> None:
    """Wire the package at *name* into *root*.

    Writes the composed and generated files again, so every
    per-package list picks the member up, then locks and syncs the
    environment and the tools. ``fm new.wire`` runs it in the runner
    the workspace's environment holds, after a template's verb wrote the
    member.

    Raises:
        Failed: when *name* breaks the package naming rule, or
            the target holds no package.
    """
    from livery.workshop._packages import (
        _root_is_package_predicate,  # pyright: ignore[reportPrivateUsage]
    )
    from livery.workshop._templates import apply_project, resolve_member_target
    from livery.workshop._tool_tasks import sync_tools
    from livery.workshop._uv import run_uv

    _pkg_root, _member_rel, pkg_path = resolve_member_target(root, name)
    target_dir = root / pkg_path
    is_pkg = _root_is_package_predicate(root)
    if not (target_dir / "workshop.toml").is_file() and not (
        is_pkg is not None and is_pkg(target_dir)
    ):
        fail(
            f"{pkg_path} holds no package to wire:"
            f" `{footman.prog()} new.package.<template> {name}` creates one"
        )
    for changed in apply_project(root):
        print(f"  rendered: {changed}")
    run_uv("lock", root=root)
    run_uv("sync", root=root)
    # A member's extensions bring tools of their own (a native
    # member's build tools and the steps that judge it), so the tool
    # lock moves with the member and the store supplies what it names:
    # the gate that follows finds them, as it does after a birth.
    sync_tools(root)
    print(f"  {pkg_path}: seeded, wired, and installed")


def _parse_answer(raw: str, *, kind: str = "") -> str | int | bool:
    """Parse a CLI answer string *raw* into its scalar value."""
    if kind == "bool":
        lowered = raw.lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
        fail(f"expected a bool (true or false), got {raw!r}")
    if kind == "int":
        try:
            return int(raw)
        except ValueError:
            fail(f"expected an int, got {raw!r}")
    if kind == "str":
        return raw
    if raw.lower() == "true":
        return True
    if raw.lower() == "false":
        return False
    if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()):
        return int(raw)
    return raw


def set_answer(
    root: Path,
    key: str,
    value: str | int | bool,
    *,
    package: str = "",
) -> list[str]:
    """Re-answer *key* in the root's or a package's receipt and deliver.

    *key* may be spelled in kebab-case or snake_case; it is stored as
    its template variable name (snake_case). When *value* is a string
    from the CLI and matches a declared option's type/choices, it is
    coerced and validated against that option. Runs `deliver(root)`
    afterwards so any `when`-guarded written-once fragments whose
    condition now holds are delivered.
    """
    from livery.workshop._fragment_engine import read_answers, write_answers
    from livery.workshop._scaffolding import (
        available_templates,
        chain_options,
        template_chain,
    )
    from livery.workshop._shipped_files import deliver
    from livery.workshop._templates import resolve_member_target

    variable = key.strip().replace("-", "_")
    if not variable.isidentifier():
        fail(f"answer name {key!r}: use letters, digits, hyphens or underscores")
    if package:
        from livery.workshop._packages import (
            _root_is_package_predicate,  # pyright: ignore[reportPrivateUsage]
        )

        _pkg_root, _member_rel, pkg_path = resolve_member_target(root, package)
        directory = root / pkg_path
        is_pkg = _root_is_package_predicate(root)
        if not (directory / "workshop.toml").is_file() and not (
            is_pkg is not None and is_pkg(directory)
        ):
            fail(f"{pkg_path} holds no package")
    else:
        directory = root

    # Validate against a declared option of the same name when one exists.
    parsed: str | int | bool = value
    try:
        available = available_templates()
    except Exception:
        available = {}
    for name in available:
        try:
            options, _fixed = chain_options(template_chain(name, available))
        except Exception:
            continue
        for option in options.values():
            if option.variable == variable:
                if isinstance(value, str):
                    parsed = _parse_answer(value, kind=option.type)
                if refusal := option.refusal(parsed):
                    fail(f"cannot set {key}: {refusal}")
                break
        else:
            continue
        break
    else:
        if isinstance(value, str):
            parsed = _parse_answer(value)

    current = read_answers(directory)
    current[variable] = parsed
    write_answers(directory, current)
    return deliver(root)


@new_group.task(name="answer")
def new_answer(
    key: Annotated[
        str,
        doc("the birth option name (kebab-case or snake_case) to re-answer"),
    ],
    value: Annotated[str, doc("the new answer value")],
    package: Annotated[
        str,
        doc("package path under packages/ (e.g. foo); workspace root when omitted"),
    ] = "",
) -> None:
    """Re-answer a birth option in the root's or a package's receipt and sync.

    Records the updated answer in `.workshop-rendered` (`$answers`) and
    runs delivery so any `when`-guarded written-once fragments whose
    condition now holds are written cleanly.
    """
    from livery.workshop._templates import _root, resolve_member_target

    root = _root()
    lines = set_answer(root, key, value, package=package)
    where = resolve_member_target(root, package)[2] if package else "root"
    print(f"  answer: {where} {key.replace('-', '_')} = {value!r}")
    for line in lines:
        print(line)


SETUP_BRANCH = _SETUP_BRANCH
