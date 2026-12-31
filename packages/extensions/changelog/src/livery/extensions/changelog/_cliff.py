"""The changelog extension's engine: git-cliff, driven per package.

Each package carries a ``cliff.toml``, the extension's per-package
content, which states its tag line, its paths, and the entry's shape.
This module runs git-cliff against that config for the entry the
commits since the last release earn, and `NOTES`, the extension's
answer to the workshop's ``release-notes`` query, writes it into the
package's ``CHANGELOG.md``. The next version is not git-cliff's: the
workshop derives it from the same commits.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, Protocol

from livery.workshop_sdk import (
    ActionRequest,
    ActionResult,
    ExecRequest,
    ExecResult,
    SdkError,
    answer,
    read_text,
)
from livery.workshop_sdk import (
    exec as sdk_exec,
)

#: Where a package's changelog contract lives.
CONFIG_NAME = "cliff.toml"

#: git-cliff's own environment contract speaks per-kind names; this
#: is the one mapping site that feeds them, from FORGE_TOKEN. A
#: per-kind variable already in the environment reaches git-cliff
#: untouched.
TOKEN_VARIABLE = {
    "github": "GITHUB_TOKEN",
    "gitea": "GITEA_TOKEN",
    "gitlab": "GITLAB_TOKEN",
}

#: Runner-injected API endpoint variables that override ``cliff.toml``'s
#: server-root ``api_url`` (e.g. Gitea ``act_runner`` sets
#: ``GITEA_API_URL=https://<host>/api/v1``, doubling ``/api/v1/api/v1``).
AMBIENT_API_URL_VARIABLES: tuple[str, ...] = (
    "GITHUB_API_URL",
    "GITEA_API_URL",
    "GITLAB_API_URL",
)


class _PackageLike(Protocol):
    @property
    def directory(self) -> Path: ...

    @property
    def path(self) -> str: ...

    @property
    def member(self) -> str: ...


@dataclass(frozen=True)
class _PkgRef:
    directory: Path
    path: str
    member: str


def _fail(message: str) -> NoReturn:
    raise SdkError(message, code="exec_failed")


def _forge_info(*, probe_rate_limit: bool = False) -> dict[str, Any]:
    target = "probe-rate-limit" if probe_rate_limit else "."
    raw = answer("workshop.forge-info", target)
    return dict(raw) if isinstance(raw, Mapping) else {}


def _credential(root: Path) -> tuple[str, str]:
    """(git-cliff variable, value) for this forge, or two empties.

    Host-qualified ``FORGE_TOKEN__<HOST>`` wins first so a multi-forge
    checkout (such as a company Gitea beside a local lodge) never sends
    another host's bare ``GITEA_TOKEN``. Otherwise a per-kind variable
    already set wins untouched, then bare ``FORGE_TOKEN``, and failing
    that the backend's own lane token.
    """
    del root
    info = _forge_info()
    kind = str(info.get("kind") or "")
    variable = TOKEN_VARIABLE.get(kind, "")
    if not variable:
        return "", ""
    token = str(info.get("token") or "")
    source = str(info.get("token_source") or "")
    if token and "__" in source:
        return variable, token
    ambient = os.environ.get(variable, "")
    if ambient:
        return variable, ambient
    if not token:
        token = str(info.get("lane_token") or "")
    return (variable, token) if token else ("", "")


def credit_is_reachable(root: Path) -> bool:
    """Whether a credential is in reach to ask the forge who wrote what."""
    return bool(_credential(root)[1])


def config_path(root: Path, package: _PackageLike) -> str:
    """*package*'s workspace-relative changelog contract, or fail naming sync."""
    del root
    rel = f"{package.path}/{CONFIG_NAME}" if package.path else CONFIG_NAME
    if read_text(rel) is None:
        _fail(
            f"{package.path} has no {CONFIG_NAME}:"
            " run `fm sync`, which composes it from the changelog"
            " extension's fragment"
        )
    return rel


#: Substrings identifying transient network, TLS, or forge 5xx/429 failures
#: from git-cliff's HTTP client that warrant a short retry.
_TRANSIENT_MARKERS: tuple[str, ...] = (
    "httpclientmiddlewareerror",
    "unexpected-eof",
    "unexpected eof",
    "timed out",
    "timeout",
    "connection reset",
    "connection refused",
    "broken pipe",
    "502",
    "503",
    "504",
    "429",
)


def _is_transient(detail: str) -> bool:
    """Whether *detail* looks like a transient network, TLS, or forge 5xx/429 error."""
    lower = detail.lower()
    return any(marker in lower for marker in _TRANSIENT_MARKERS)


def _exec_cliff(
    root: Path,
    command: list[str],
    env_overrides: Mapping[str, str],
) -> ExecResult:
    """Execute ``git-cliff`` via the bound SDK host."""
    del root
    versions = answer("workshop.tool-versions")
    if (
        isinstance(versions, Mapping)
        and "git_cliff" in versions
        and answer("workshop.tool-path:git_cliff:git-cliff") is None
    ):
        _fail(
            "git-cliff is not installed: it writes the changelogs, and the"
            " lock supplies it. Run `fm sync`."
        )
    try:
        return sdk_exec(ExecRequest(("git-cliff", *command), env=env_overrides))
    except SdkError:
        _fail(
            "git-cliff is not installed: it writes the changelogs, and the"
            " lock supplies it. Run `fm sync`."
        )


def _run(
    root: Path,
    package: _PackageLike,
    *args: str,
    offline: bool = False,
    _retries: int = 3,
    _backoff: tuple[float, ...] = (1.0, 3.0),
    _sleep: Callable[[float], None] | None = None,
) -> str:
    """Run git-cliff for *package* under *root*; stdout, or fail."""
    pause = time.sleep if _sleep is None else _sleep
    cfg_rel = config_path(root, package)
    command = ["--config", cfg_rel, *args]
    variable, token = ("", "") if offline else _credential(root)
    if offline:
        command.append("--offline")
    elif not token:
        print("  writing the entry without its authors: set FORGE_TOKEN to credit them")
        command.append("--offline")
    env_overrides: dict[str, str] = dict.fromkeys(AMBIENT_API_URL_VARIABLES, "\x00")
    if token:
        env_overrides[variable] = token
    total = max(1, _retries)
    attempt = 1
    while True:
        result = _exec_cliff(root, command, env_overrides)
        if result.exit_code == 0:
            return result.stdout.decode("utf-8", errors="replace")
        stderr_txt = result.stderr.decode("utf-8", errors="replace").strip()
        stdout_txt = result.stdout.decode("utf-8", errors="replace").strip()
        detail = stderr_txt or stdout_txt or "(no output)"
        if attempt < total and _is_transient(detail):
            delay = _backoff[min(attempt - 1, len(_backoff) - 1)]
            print(
                f"  git-cliff: transient error on {package.member},"
                f" retrying (attempt {attempt + 1}/{total})..."
            )
            pause(delay)
            attempt += 1
            continue
        if (
            "429" in detail or "too many requests" in detail.lower()
        ) and "--offline" not in command:
            print(
                "  writing the entry without its authors: forge rate-limited"
                f" author lookup on {package.member}"
            )
            offline_res = _exec_cliff(root, [*command, "--offline"], env_overrides)
            if offline_res.exit_code == 0:
                return offline_res.stdout.decode("utf-8", errors="replace")
            off_err = offline_res.stderr.decode("utf-8", errors="replace").strip()
            off_out = offline_res.stdout.decode("utf-8", errors="replace").strip()
            detail = off_err or off_out or "(no output)"
            result = offline_res
        if "metadata" in detail:
            detail += _refused_lookup(root)
        _fail(f"git-cliff exited {result.exit_code}:\n{detail}")


def _refused_lookup(root: Path) -> str:
    """Why the forge refused the author lookup the credit needs, as the next act."""
    del root
    info = _forge_info(probe_rate_limit=True)
    if info.get("rate_limited"):
        reset_at = info.get("rate_reset_at")
        renews = (
            f"it renews at {time.strftime('%H:%M', time.localtime(int(reset_at)))}"
            if isinstance(reset_at, int | float) and not isinstance(reset_at, bool)
            else "it renews within the hour"
        )
        return f"\n  the forge's API budget is spent: {renews}; run this again then"
    return (
        "\n  the forge refused the author lookup: check FORGE_TOKEN"
        f" can read this repository, and that {CONFIG_NAME}'s api_url"
        " names the server root (with /api/v4 on GitLab)"
    )


def unreleased_entry(
    root: Path,
    package: _PackageLike,
    version: str = "",
    *,
    offline: bool | None = None,
) -> str:
    """The changelog entry for what is unreleased in *package*."""
    args = ["--unreleased", "--strip", "all"]
    if version:
        args += ["--tag", f"{package.path}/v{version}"]
    use_offline = (not version) if offline is None else offline
    return _run(root, package, *args, offline=use_offline).strip()


def _compute_recorded_changelog(
    existing_text: str | None,
    version: str,
    entry: str,
) -> tuple[str | None, list[str]]:
    text = existing_text if existing_text is not None else "# Changelog\n"
    if f"## {version}" not in text and f"## [{version}]" not in text:
        insert = "\n" + (entry or f"## [{version}]\n\n-").strip() + "\n"
        first_entry = text.find("\n## ")
        if first_entry == -1:
            text = text.rstrip("\n") + "\n" + insert
        else:
            text = text[:first_entry] + insert + text[first_entry:]
        text = text.rstrip("\n") + "\n"
        return text, ["CHANGELOG.md (review the entry before tagging)"]
    if entry:
        rewritten = _replace_entry(text, version, entry).rstrip("\n") + "\n"
        if rewritten != text:
            return rewritten, [
                "CHANGELOG.md (the stranded entry regenerated; review it)"
            ]
    return None, []


def _verify_changelog_text(body: str, version: str) -> list[str]:
    if f"## {version}" in body or f"## [{version}]" in body:
        return []
    return [f"CHANGELOG.md has no '## {version}' entry"]


class CliffChangelog:
    """Release notes as git-cliff entries in each package's ``CHANGELOG.md``."""

    def entry(
        self,
        root: Path,
        package: _PackageLike,
        version: str = "",
        *,
        offline: bool | None = None,
    ) -> str:
        """The entry git-cliff writes for what is unreleased in *package*."""
        return unreleased_entry(root, package, version, offline=offline)

    def record(self, package: _PackageLike, version: str, entry: str) -> list[str]:
        """Write *version*'s *entry* at the top of ``CHANGELOG.md``."""
        changelog = package.directory / "CHANGELOG.md"
        existing = changelog.read_text("utf-8") if changelog.is_file() else None
        updated, changed = _compute_recorded_changelog(existing, version, entry)
        if updated is not None:
            changelog.write_text(updated, encoding="utf-8")
        return changed

    def verify(self, package: _PackageLike, version: str) -> list[str]:
        """A missing ``## <version>`` entry in ``CHANGELOG.md``, or nothing."""
        changelog = package.directory / "CHANGELOG.md"
        body = changelog.read_text("utf-8") if changelog.is_file() else ""
        return _verify_changelog_text(body, version)


def _replace_entry(text: str, version: str, entry_body: str) -> str:
    """*text* with *version*'s entry block replaced by *entry_body*."""
    pattern = re.compile(
        rf"^## \[?{re.escape(version)}\]?[^\n]*\n.*?(?=^## |\Z)",
        flags=re.M | re.S,
    )
    replacement = entry_body.strip() + "\n\n"
    rewritten, count = pattern.subn(lambda _m: replacement, text, count=1)
    return rewritten if count else text


#: Standalone release-notes helper retained for unit tests.
NOTES = CliffChangelog()


def ecosystem_action(request: ActionRequest) -> ActionResult:
    """Handle ``release-notes.*`` actions across the value-in/value-out SDK seam."""
    ws_root = Path(str(answer("workshop.workspace-dir")))
    pkg_rel = request.package if request.package != "." else ""
    pkg_dir = ws_root / pkg_rel if pkg_rel else ws_root
    pkg = _PkgRef(
        directory=pkg_dir,
        path=pkg_rel,
        member=Path(pkg_rel).name if pkg_rel else ws_root.name,
    )
    changelog_rel = f"{pkg_rel}/CHANGELOG.md" if pkg_rel else "CHANGELOG.md"

    if request.action == "release-notes.entry":
        version = str(request.payload.get("version") or "")
        raw_off = request.payload.get("offline")
        offline = raw_off if isinstance(raw_off, bool) else None
        try:
            entry = unreleased_entry(ws_root, pkg, version, offline=offline)
        except SdkError as err:
            return ActionResult(ok=False, message=str(err))
        return ActionResult(ok=True, data={"entry": entry})

    if request.action == "release-notes.record":
        version = str(request.payload.get("version") or "")
        entry = str(request.payload.get("entry") or "")
        existing = read_text(changelog_rel)
        updated, changed = _compute_recorded_changelog(existing, version, entry)
        writes = {changelog_rel: updated.encode("utf-8")} if updated is not None else {}
        return ActionResult(
            ok=True,
            files_written=writes,
            data={"changed": changed},
        )

    if request.action == "release-notes.verify":
        version = str(request.payload.get("version") or "")
        body = read_text(changelog_rel) or ""
        return ActionResult(
            ok=True,
            data={"problems": _verify_changelog_text(body, version)},
        )

    return ActionResult(
        ok=False,
        message=f"unsupported changelog ecosystem action {request.action!r}",
    )
