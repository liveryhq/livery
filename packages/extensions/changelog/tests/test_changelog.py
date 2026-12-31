"""The changelog extension: git-cliff writes each entry, crediting authors it can."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from livery.footman import Failed
from livery.workshop import Package
from livery.workshop._sdk_host import WorkshopSdkHost, bind_workshop_host
from livery.workshop_sdk import (
    ActionRequest,
    ExecRequest,
    ExecResult,
    SdkError,
    bind_host,
)
from livery.workshop_sdk.testing import MemoryHost

_FAILURES = (SystemExit, Failed, SdkError)

CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)


def _workspace(root: Path, extensions: str, forge: str = "") -> Path:
    """A workspace listing *extensions*, on GitHub unless *forge* says otherwise."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(
        CONTRACT
        + f"extensions = {extensions}\n\n"
        + (forge or '[forge]\nkind = "github"\nowner = "acme-org"\n')
    )
    return root


def _member(
    root: Path, name: str, extensions: tuple[str, ...] = ("python",)
) -> Package:
    directory = root / "packages" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "pyproject.toml").write_text(
        f'[project]\nname = "acme-{name}"\nversion = "0.2.0"\n'
    )
    return Package(
        directory=directory,
        path=f"packages/{name}",
        name=f"acme-{name}",
        depends=(),
        extensions=extensions,
    )


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _commit(root: Path, where: str, subject: str) -> None:
    """Commit a change under ``packages/<where>`` with *subject*."""
    directory = root / "packages" / where
    count = len(list(directory.glob("change-*.txt")))
    (directory / f"change-{count}.txt").write_text(subject)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", subject)


def _repository(root: Path) -> None:
    """Make *root* a repository whose first commit holds the workspace."""
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "dev@acme.test")
    _git(root, "config", "user.name", "Acme")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "chore: seed")


# The fallbacks first: unlisted, the extension writes nothing and
# answers no notes; then a credential nobody holds, a refused lookup,
# a missing git-cliff and a package without its cliff.toml.


def test_unlisted_it_writes_no_cliff_toml_and_answers_no_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.footman import _registry as footman_registry
    from livery.workshop import _steps as registry
    from livery.workshop import release_notes
    from livery.workshop._extensions import mount_extensions
    from livery.workshop._shipped_files import deliver, shipped_drift

    root = _workspace(tmp_path / "ws", '["python"]')
    _member(root, "thing")
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    state = registry.snapshot()
    try:
        # python is listed, so python mounts; changelog, which no
        # list names, does not.
        with footman_registry.capture():
            assert mount_extensions(root) == ("python",)
        assert release_notes(root) is None
        deliver(root)
        assert not (root / "packages" / "thing" / "cliff.toml").exists()
        # Listed, the extension answers the release-notes query with its
        # provider, and the sync writes each member's cliff.toml, which
        # the gate then keeps.
        _workspace(root, '["changelog", "python"]')
        with footman_registry.capture():
            assert mount_extensions(root) == ("changelog", "python")
        notes_provider = release_notes(root)
        assert notes_provider is not None
        assert "packages/thing/cliff.toml: missing; `fm sync` writes it" in (
            shipped_drift(root)
        )
        assert "  wrote packages/thing/cliff.toml" in deliver(root)
        assert shipped_drift(root) == []
        (root / "packages" / "thing" / "cliff.toml").write_text("# edited by hand\n")
        (drift,) = shipped_drift(root)
        assert drift.startswith("packages/thing/cliff.toml: differs from what")
    finally:
        registry.restore(state)


def _cliff_workspace(tmp_path: Path, kind: str) -> tuple[Path, Package]:
    """A workspace whose contract names *kind*, with one package."""
    (tmp_path / "workshop.toml").write_text(
        f'[workspace]\n\n[forge]\nkind = "{kind}"\n'
    )
    directory = tmp_path / "packages" / "thing"
    directory.mkdir(parents=True)
    (directory / "cliff.toml").write_text("[changelog]\n")
    package = Package(
        directory=directory,
        path="packages/thing",
        name="livery-thing",
        depends=(),
        extensions=("python",),
    )
    return tmp_path, package


def test_a_workspace_on_no_named_forge_has_no_credential(tmp_path: Path) -> None:
    # git-cliff reads a token under a per-kind name; a contract that
    # names no forge has no name to hand one under.
    from livery.extensions.changelog import _cliff

    (tmp_path / "workshop.toml").write_text("[workspace]\n")
    with bind_workshop_host(tmp_path, extension="changelog"):
        assert _cliff._credential(tmp_path) == ("", "")


def test_a_per_kind_variable_already_set_wins_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.changelog import _cliff

    root, _package = _cliff_workspace(tmp_path, "gitea")
    monkeypatch.delenv("FORGE_TOKEN__GITEA_COM", raising=False)
    monkeypatch.setenv("FORGE_TOKEN", "the-workshop-s")
    monkeypatch.setenv("GITEA_TOKEN", "git-cliff-s-own")
    with bind_workshop_host(root, extension="changelog"):
        assert _cliff._credential(root) == ("GITEA_TOKEN", "git-cliff-s-own")

    # Host-qualified FORGE_TOKEN__<HOST> wins over an ambient bare GITEA_TOKEN
    # (for example, a local lodge token in .repo.shared.env).
    (root / "workshop.toml").write_text(
        '[workspace]\n\n[forge]\nkind = "gitea"\nurl = "https://gitea.example.com"\n'
    )
    monkeypatch.setenv("FORGE_TOKEN__GITEA_EXAMPLE_COM", "host-qualified-token")
    with bind_workshop_host(root, extension="changelog"):
        assert _cliff._credential(root) == ("GITEA_TOKEN", "host-qualified-token")


def test_the_changelog_credits_with_the_token_the_lane_connects_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No variable names a token, but the lane's backend finds one on
    # its own (the gh keyring): the changelog credits with it. A
    # backend that refuses to connect without a token means the lane
    # has none, and the entry goes offline as before.
    from types import SimpleNamespace

    from livery.extensions.changelog import _cliff
    from livery.forge import ForgeError

    root, _package = _cliff_workspace(tmp_path, "github")
    for name in ("GITHUB_TOKEN", "FORGE_TOKEN", "FORGE_TOKEN__GITHUB_COM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        "livery.workshop._forge_lane._connect",
        lambda kind, url, token: SimpleNamespace(token="from-the-keyring"),
    )
    with bind_workshop_host(root, extension="changelog"):
        assert _cliff._credential(root) == ("GITHUB_TOKEN", "from-the-keyring")
        assert _cliff.credit_is_reachable(root)

    def _refuses(kind: str, url: str, token: str | None) -> Any:
        raise ForgeError("no token")

    monkeypatch.setattr("livery.workshop._forge_lane._connect", _refuses)
    with bind_workshop_host(root, extension="changelog"):
        assert _cliff._credential(root) == ("", "")
        assert not _cliff.credit_is_reachable(root)


def test_the_changelog_runs_offline_when_no_credential_is_in_reach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A private repository answers the author lookup only for a caller
    # it can authenticate, and git-cliff stops rather than degrading.
    # Without the token the run must go offline instead, or every
    # release on a private forge dies at the changelog.
    from livery.extensions.changelog import _cliff

    root, package = _cliff_workspace(tmp_path, "gitea")
    for name in ("GITEA_TOKEN", "FORGE_TOKEN", "FORGE_TOKEN__GITEA_COM"):
        monkeypatch.delenv(name, raising=False)
    calls: list[ExecRequest] = []

    def _rec_100(_self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        calls.append(req)
        return ExecResult(0, stdout=b"## [1.0.0]\n")

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _rec_100)
    with bind_workshop_host(root, extension="changelog"):
        _cliff.unreleased_entry(root, package, "1.0.0")
    assert "--offline" in calls[0].argv
    out = capsys.readouterr().out
    assert "without its authors" in out and "FORGE_TOKEN" in out
    calls.clear()
    monkeypatch.setenv("FORGE_TOKEN", "a-token")
    with bind_workshop_host(root, extension="changelog"):
        _cliff.unreleased_entry(root, package, "1.0.0")
    assert "--offline" not in calls[0].argv
    assert calls[0].env.get("GITEA_TOKEN") == "a-token"


def test_a_dev_build_s_excerpt_asks_the_forge_for_no_author(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Nobody credits a dev build's authors, and the lookup pages through
    # every pull request the forge holds, once per package: the excerpt
    # goes offline with the credential in reach, and says nothing of it.
    from livery.extensions.changelog import _cliff

    root, package = _cliff_workspace(tmp_path, "gitea")
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    monkeypatch.setenv("FORGE_TOKEN", "a-token")
    calls: list[ExecRequest] = []

    def _rec_unrel(_self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        calls.append(req)
        return ExecResult(0, stdout=b"## [Unreleased]\n")

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _rec_unrel)
    with bind_workshop_host(root, extension="changelog"):
        _cliff.unreleased_entry(root, package)
    assert "--offline" in calls[0].argv
    assert "GITEA_TOKEN" not in calls[0].env
    assert "without its authors" not in capsys.readouterr().out


def _lookup_answers(monkeypatch: pytest.MonkeyPatch, refusal: Exception | None) -> None:
    """The forge lane's one read, answered with *refusal* or nothing."""
    from types import SimpleNamespace

    def get(number: int) -> None:
        del number
        if refusal is not None:
            raise refusal

    monkeypatch.setattr(
        "livery.workshop._forge_lane.this_repository",
        lambda root: SimpleNamespace(pr=SimpleNamespace(get=get)),
    )


def test_a_refused_author_lookup_says_what_to_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from livery.extensions.changelog import _cliff
    from livery.forge import ForgeError, RateLimited

    root, package = _cliff_workspace(tmp_path, "gitea")
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    monkeypatch.setenv("FORGE_TOKEN", "a-token")

    monkeypatch.setattr(
        WorkshopSdkHost,
        "exec_tool",
        lambda _self, _req: ExecResult(1, stderr=b"unknown field `bump`"),
    )
    with (
        bind_workshop_host(root, extension="changelog"),
        pytest.raises(_FAILURES) as caught,
    ):
        _cliff.unreleased_entry(root, package, "1.0.0")
    assert "git-cliff exited 1:\nunknown field `bump`" in str(caught.value)
    assert "FORGE_TOKEN" not in str(caught.value)

    monkeypatch.setattr(
        WorkshopSdkHost,
        "exec_tool",
        lambda _self, _req: ExecResult(
            101, stderr=b"Could not get gitea metadata: Status(403)"
        ),
    )
    renews = time.time() + 600
    _lookup_answers(monkeypatch, RateLimited("budget spent", reset_at=renews))
    with (
        bind_workshop_host(root, extension="changelog"),
        pytest.raises(_FAILURES) as caught,
    ):
        _cliff.unreleased_entry(root, package, "1.0.0")
    when = time.strftime("%H:%M", time.localtime(renews))
    assert f"the forge's API budget is spent: it renews at {when}" in str(caught.value)
    assert "api_url" not in str(caught.value)

    _lookup_answers(monkeypatch, RateLimited("budget spent", reset_at=None))
    with (
        bind_workshop_host(root, extension="changelog"),
        pytest.raises(_FAILURES) as caught,
    ):
        _cliff.unreleased_entry(root, package, "1.0.0")
    assert "it renews within the hour" in str(caught.value)

    for refusal in (ForgeError("refused"), None):
        _lookup_answers(monkeypatch, refusal)
        with (
            bind_workshop_host(root, extension="changelog"),
            pytest.raises(_FAILURES) as caught,
        ):
            _cliff.unreleased_entry(root, package, "1.0.0")
        message = str(caught.value)
        assert "FORGE_TOKEN" in message and "api_url" in message


def test_a_missing_git_cliff_names_the_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.changelog import _cliff

    root, package = _cliff_workspace(tmp_path, "github")

    def _absent(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("git-cliff")

    # Bound host raising exec_failed names the dependency cleanly.
    monkeypatch.setattr(subprocess, "run", _absent)
    with (
        bind_workshop_host(root, extension="changelog"),
        pytest.raises(_FAILURES) as caught,
    ):
        _cliff.unreleased_entry(root, package)
    assert "git-cliff" in str(caught.value) and "fm sync" in str(caught.value)

    err_host = MemoryHost(
        files={"packages/thing/cliff.toml": b"[changelog]\n"},
        answers={
            ("workshop.workspace-dir", "."): str(root),
            ("workshop.tool-versions", "."): {"git_cliff": "2.6.1"},
            ("workshop.tool-path:git_cliff:git-cliff", "."): None,
        },
    )
    with (
        bind_host(err_host),
        pytest.raises(_FAILURES, match="git-cliff is not installed"),
    ):
        _cliff.unreleased_entry(root, package)


def test_a_package_without_the_contract_is_named(tmp_path: Path) -> None:
    from livery.extensions.changelog import _cliff

    root, package = _cliff_workspace(tmp_path, "github")
    (package.directory / "cliff.toml").unlink()
    with bind_workshop_host(root, extension="changelog"):
        with pytest.raises(_FAILURES) as caught:
            _cliff.unreleased_entry(root, package)
        assert "cliff.toml" in str(caught.value)
        res = _cliff.ecosystem_action(
            ActionRequest(action="release-notes.entry", package="packages/thing")
        )
        assert not res.ok and "cliff.toml" in res.message


def test_a_member_born_while_it_is_listed_starts_its_history(tmp_path: Path) -> None:
    from livery.workshop._templates import render_member

    # Unlisted, a birth writes no history: the first record creates it.
    # The template needs python, which each root lists.
    bare = _workspace(tmp_path / "bare", '["python"]')
    render_member(bare, "thing", "python-library")
    assert not (bare / "packages" / "thing" / "CHANGELOG.md").exists()
    assert not (bare / "packages" / "thing" / "cliff.toml").exists()
    root = _workspace(tmp_path / "ws", '["changelog", "python"]')
    render_member(root, "thing", "python-library")
    text = (root / "packages" / "thing" / "CHANGELOG.md").read_text()
    assert "All notable changes to acme-thing are documented here." in text
    assert (root / "packages" / "thing" / "cliff.toml").is_file()


# Listed: every member's own cliff.toml, and the entries git-cliff
# writes through it.


def test_every_member_takes_a_cliff_toml_of_its_own_whatever_its_extensions(
    tmp_path: Path,
) -> None:
    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "ws", '["changelog", "python"]')
    _member(root, "thing")
    _member(root, "ext", ("cmake", "conan"))
    written = deliver(root)
    for name in ("thing", "ext"):
        assert f"  wrote packages/{name}/cliff.toml" in written
        body = (root / "packages" / name / "cliff.toml").read_text()
        assert f'include_paths = ["packages/{name}/**"]' in body
        assert f'tag_pattern = "^packages/{name}/v?(.+)$"' in body


@pytest.mark.parametrize(
    ("kind", "url", "api_url"),
    [
        ("gitlab", "http://gitlab:8929", "http://gitlab:8929/api/v4"),
        ("gitea", "http://gitea:3000", "http://gitea:3000"),
    ],
)
def test_the_remote_carries_the_api_prefix_gitlab_alone_needs(
    tmp_path: Path, kind: str, url: str, api_url: str
) -> None:
    # git-cliff completes a Gitea root with /api/v1 itself and a
    # GitLab address with nothing, so the render spells the prefix
    # for GitLab alone; a doubled prefix on Gitea answers 404.
    from livery.workshop._shipped_files import deliver

    forge = f'[forge]\nkind = "{kind}"\nowner = "acme-org"\nurl = "{url}"\n'
    root = _workspace(tmp_path / "ws", '["changelog", "python"]', forge)
    _member(root, "thing")
    assert "  wrote packages/thing/cliff.toml" in deliver(root)
    body = (root / "packages" / "thing" / "cliff.toml").read_text()
    assert f"[remote.{kind}]" in body
    assert f'api_url = "{api_url}"' in body


def test_an_entry_groups_the_package_s_commits_and_links_the_pull_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.extensions.changelog import _cliff
    from livery.workshop._shipped_files import deliver

    root = _workspace(tmp_path / "ws", '["changelog", "python"]')
    from livery.workshop.testing import materialise_test_env

    materialise_test_env(
        root, Path(__file__).resolve().parents[4], ("git_cliff",), offline=True
    )
    package = _member(root, "thing")
    _member(root, "other")
    deliver(root)
    _repository(root)
    _git(root, "tag", "packages/thing/v0.2.0")
    _commit(root, "thing", "feat: the tool grows a verb (#41)")
    _commit(root, "thing", "fix: a crash")
    _commit(root, "other", "feat: a sibling's verb")
    # No credential in reach: the entry is written offline, without
    # its authors, and nothing reaches for the forge.
    monkeypatch.setattr(_cliff, "_credential", lambda root: ("", ""))
    with bind_workshop_host(root, extension="changelog"):
        entry = _cliff.NOTES.entry(root, package, "0.3.0")
        unrel = _cliff.NOTES.entry(root, package)
    assert entry.startswith("## [0.3.0] - ")
    assert "### Added" in entry and "### Fixed" in entry
    assert (
        "- The tool grows a verb ([#41](https://github.com/acme-org/acme/pull/41))"
        in entry
    )
    assert "- A crash" in entry
    assert "sibling" not in entry
    # Unreleased, the same commits head an unreleased entry.
    assert unrel.startswith("## [Unreleased]")


def test_the_first_record_creates_the_history_and_a_stranded_entry_regenerates(
    tmp_path: Path,
) -> None:
    from livery.extensions.changelog import _cliff

    root = _workspace(tmp_path / "ws", '["changelog", "python"]')
    from livery.workshop.testing import materialise_test_env

    materialise_test_env(
        root, Path(__file__).resolve().parents[4], ("git_cliff",), offline=True
    )
    package = _member(root, "thing")
    changelog = package.directory / "CHANGELOG.md"
    # Nothing recorded yet: the version's notes are missing, and the
    # first record creates the history.
    assert _cliff.NOTES.verify(package, "0.1.0") == [
        "CHANGELOG.md has no '## 0.1.0' entry"
    ]
    assert _cliff.NOTES.record(package, "0.1.0", "## [0.1.0]\n\n- Born.") == [
        "CHANGELOG.md (review the entry before tagging)"
    ]
    assert changelog.read_text() == "# Changelog\n\n## [0.1.0]\n\n- Born.\n"
    assert _cliff.NOTES.verify(package, "0.1.0") == []
    # An empty entry for a version already recorded changes nothing.
    assert _cliff.NOTES.record(package, "0.1.0", "") == []
    # A newer entry goes on top; an empty one is a placeholder to write.
    _cliff.NOTES.record(package, "0.2.0", "")
    text = changelog.read_text()
    assert text.index("## [0.2.0]\n\n-") < text.index("## [0.1.0]")
    # A heading whose tag never cut is regenerated by a new entry, and
    # the same entry again changes nothing.
    assert _cliff.NOTES.record(package, "0.2.0", "## [0.2.0]\n\n- Grown.") == [
        "CHANGELOG.md (the stranded entry regenerated; review it)"
    ]
    assert "- Grown." in changelog.read_text()
    assert _cliff.NOTES.record(package, "0.2.0", "## [0.2.0]\n\n- Grown.") == []


#: (tag before this commit or "", subject, body, member) for one scenario.
Step = tuple[str, str, str, str]

#: The bump rules the template states: (baseline, steps).
SCENARIOS: dict[str, tuple[str, list[Step]]] = {
    "no tag yet: the baseline": ("0.1.0", [("", "feat: start", "", "thing")]),
    "no tag and no baseline": ("", [("", "feat: start", "", "thing")]),
    "a commit outside the member": (
        "",
        [("0.3.1", "feat: start", "", "thing"), ("", "feat: x", "", "other")],
    ),
    "a release commit alone": (
        "",
        [("0.3.1", "feat: start", "", "thing"), ("", "chore(release): x", "", "thing")],
    ),
    "an unconventional subject": (
        "",
        [("0.3.1", "feat: start", "", "thing"), ("", "tidy things", "", "thing")],
    ),
    "a feature before 1.0": (
        "",
        [("0.3.1", "feat: start", "", "thing"), ("", "feat(x): y", "", "thing")],
    ),
    "a break before 1.0": (
        "",
        [("0.3.1", "feat: start", "", "thing"), ("", "fix!: y", "", "thing")],
    ),
    "a fix after 1.0": (
        "",
        [("1.2.3", "feat: start", "", "thing"), ("", "fix: x", "", "thing")],
    ),
    "a break after 1.0": (
        "",
        [("1.2.3", "feat: start", "", "thing"), ("", "refactor!: x", "", "thing")],
    ),
    "a breaking footer after 1.0": (
        "",
        [
            ("1.2.3", "feat: start", "", "thing"),
            ("", "fix: x", "BREAKING CHANGE: the flag went", "thing"),
        ],
    ),
}


@pytest.mark.parametrize(("baseline", "steps"), SCENARIOS.values(), ids=SCENARIOS)
def test_git_cliff_bumps_as_the_workshop_derives(
    tmp_path: Path, baseline: str, steps: list[Step]
) -> None:
    # The release train derives the version itself and hands it to
    # git-cliff; the template's [bump] rules answer the same version,
    # so git-cliff run by hand agrees with the train.
    import livery.tools as tools
    from livery.workshop._shipped_files import deliver
    from livery.workshop._versions import derive_version

    root = _workspace(tmp_path / "ws", '["changelog", "python"]')
    from livery.workshop.testing import materialise_test_env

    materialise_test_env(
        root, Path(__file__).resolve().parents[4], ("git_cliff",), offline=True
    )
    package = _member(root, "thing")
    _member(root, "other")
    if baseline:
        contract = package.directory / "workshop.toml"
        existing = contract.read_text() if contract.exists() else ""
        contract.write_text(existing + f'\n[release]\nbaseline = "{baseline}"\n')
    deliver(root)
    _repository(root)
    for tag, subject, body, where in steps:
        if subject:
            _commit(root, where, subject + (f"\n\n{body}" if body else ""))
        if tag:
            _git(root, "tag", f"packages/thing/v{tag}")
    result = tools.git_cliff.opts(cwd=root, nofail=True, recorded=False)(
        "--config", "packages/thing/cliff.toml", "--bumped-version", "--offline"
    )
    assert result.code == 0, result.stderr
    bumped = result.stdout.strip().rsplit("/", 1)[-1].removeprefix("v")
    assert bumped == derive_version(root, package)


def test_git_cliff_retries_transient_errors_and_fails_fast_on_deterministic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.changelog import _cliff

    root, package = _cliff_workspace(tmp_path, "github")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")

    def _scripted(results: list[ExecResult]) -> list[int]:
        calls: list[int] = []
        queue = iter(results)

        def _fake_exec(_self: WorkshopSdkHost, _req: ExecRequest) -> ExecResult:
            calls.append(1)
            return next(queue)

        monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _fake_exec)
        return calls

    # 1. Transient TLS/network error succeeds on retry 2.
    sleeps: list[float] = []
    transient = ExecResult(
        1,
        stderr=b"HttpClientMiddlewareError: unexpected-eof while reading response",
    )
    ok = ExecResult(0, stdout=b"## [1.0.0]\n\n- Fixed\n")
    calls = _scripted([transient, ok])
    with bind_workshop_host(root, extension="changelog"):
        out = _cliff._run(
            root,
            package,
            "--unreleased",
            _retries=3,
            _backoff=(0.25, 0.5),
            _sleep=sleeps.append,
        )
    assert out == "## [1.0.0]\n\n- Fixed\n"
    assert len(calls) == 2
    assert sleeps == [0.25]
    printed = capsys.readouterr().out
    assert "git-cliff: transient error on thing, retrying (attempt 2/3)..." in printed

    # 2. Transient error exhausting retries fails after all attempts.
    sleeps.clear()
    timeout_err = ExecResult(1, stderr=b"request timed out (503 Service Unavailable)")
    calls = _scripted([timeout_err, timeout_err, timeout_err])
    with (
        bind_workshop_host(root, extension="changelog"),
        pytest.raises(_FAILURES, match="timed out"),
    ):
        _cliff._run(
            root,
            package,
            "--unreleased",
            _retries=3,
            _backoff=(0.25, 0.5),
            _sleep=sleeps.append,
        )
    assert len(calls) == 3
    assert sleeps == [0.25, 0.5]
    printed = capsys.readouterr().out
    assert "attempt 2/3" in printed and "attempt 3/3" in printed

    # 3. Deterministic error (401/403/404/bad config) fails immediately on attempt 1.
    sleeps.clear()
    bad_cfg = ExecResult(1, stderr=b"HTTP 404 Not Found")
    calls = _scripted([bad_cfg, ok])
    with (
        bind_workshop_host(root, extension="changelog"),
        pytest.raises(_FAILURES, match="404 Not Found"),
    ):
        _cliff._run(
            root,
            package,
            "--unreleased",
            _retries=3,
            _backoff=(0.25, 0.5),
            _sleep=sleeps.append,
        )
    assert len(calls) == 1
    assert sleeps == []


def test_git_cliff_falls_back_to_offline_after_429_rate_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """HTTP 429 exhausting retries falls back to --offline; offline failure fails."""
    from livery.extensions.changelog import _cliff

    root, package = _cliff_workspace(tmp_path, "gitlab")
    monkeypatch.setenv("GITLAB_TOKEN", "tok")

    def _scripted(results: list[ExecResult]) -> list[tuple[str, ...]]:
        seen: list[tuple[str, ...]] = []
        queue = iter(results)

        def _fake_exec(_self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
            seen.append(req.argv)
            return next(queue)

        monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _fake_exec)
        return seen

    rate_limited = ExecResult(101, stderr=b"HTTP 429 Too Many Requests")
    ok = ExecResult(0, stdout=b"## [0.1.0]\n\n- Added\n")
    sleeps: list[float] = []
    seen = _scripted([rate_limited, rate_limited, ok])
    with bind_workshop_host(root, extension="changelog"):
        out = _cliff._run(
            root,
            package,
            "--unreleased",
            _retries=2,
            _backoff=(0.1,),
            _sleep=sleeps.append,
        )
    assert out == "## [0.1.0]\n\n- Added\n"
    assert len(seen) == 3
    assert "--offline" in seen[-1]
    assert sleeps == [0.1]
    assert "forge rate-limited author lookup on thing" in capsys.readouterr().out

    # Offline fallback failure surfaces git-cliff's error.
    offline_fail = ExecResult(1, stderr=b"offline config error")
    _scripted([rate_limited, offline_fail])
    with (
        bind_workshop_host(root, extension="changelog"),
        pytest.raises(_FAILURES, match="offline config error"),
    ):
        _cliff._run(
            root,
            package,
            "--unreleased",
            _retries=1,
            _backoff=(),
            _sleep=sleeps.append,
        )


def test_notes_entry_explicit_offline_flag_forces_offline_even_with_version_and_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit offline=True runs git-cliff --offline even with version and token."""
    from livery.extensions.changelog import _cliff

    root, package = _cliff_workspace(tmp_path, "github")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("FORGE_TOKEN", "live-token")
    calls: list[ExecRequest] = []

    def _rec_100(_self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        calls.append(req)
        return ExecResult(0, stdout=b"## [1.0.0]\n")

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _rec_100)
    with bind_workshop_host(root, extension="changelog"):
        _cliff.NOTES.entry(root, package, "1.0.0", offline=True)
    assert "--offline" in calls[0].argv
    assert "GITHUB_TOKEN" not in calls[0].env

    calls.clear()
    with bind_workshop_host(root, extension="changelog"):
        _cliff.NOTES.entry(root, package, "1.0.0")
    assert "--offline" not in calls[0].argv
    assert calls[0].env.get("GITHUB_TOKEN") == "live-token"


def test_multi_root_package_uses_package_path_in_cliff_config_and_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-root packages use <package.path>/v<semver> in cliff.toml and --tag."""
    from livery.extensions.changelog import _cliff
    from livery.workshop import Package
    from livery.workshop._shipped_files import deliver

    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'package-roots = ["apps", "libs"]\n'
        'extensions = ["changelog"]\n'
        '\n[forge]\nkind = "github"\nowner = "acme"\n',
        encoding="utf-8",
    )
    billing_dir = root / "apps" / "billing"
    billing_dir.mkdir(parents=True)
    (billing_dir / "workshop.toml").write_text(
        'name = "acme-billing"\n', encoding="utf-8"
    )
    written = deliver(root)
    assert "  wrote apps/billing/cliff.toml" in written
    body = (billing_dir / "cliff.toml").read_text("utf-8")
    assert 'initial_tag = "apps/billing/v0.1.0"' in body
    assert 'tag_pattern = "^apps/billing/v?(.+)$"' in body
    assert 'include_paths = ["apps/billing/**"]' in body

    pkg = Package(
        directory=billing_dir,
        path="apps/billing",
        name="acme-billing",
        depends=(),
    )
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("FORGE_TOKEN", raising=False)
    calls: list[ExecRequest] = []

    def _rec_010(_self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        calls.append(req)
        return ExecResult(0, stdout=b"## [0.1.0]\n")

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _rec_010)
    with bind_workshop_host(root, extension="changelog"):
        _cliff.unreleased_entry(root, pkg, "0.1.0", offline=True)
    assert "--tag" in calls[0].argv
    tag_index = calls[0].argv.index("--tag")
    assert calls[0].argv[tag_index + 1] == "apps/billing/v0.1.0"


def test_changelog_record_normalizes_trailing_blank_lines(tmp_path: Path) -> None:
    from livery.extensions.changelog import _cliff

    _root, package = _cliff_workspace(tmp_path, "github")
    changelog = package.directory / "CHANGELOG.md"
    _cliff.NOTES.record(package, "0.1.0", "## [0.1.0]\n\n- Added\n\n\n")
    assert changelog.read_text() == "# Changelog\n\n## [0.1.0]\n\n- Added\n"

    # Regenerating a stranded entry also keeps a single trailing newline.
    _cliff.NOTES.record(package, "0.1.0", "## [0.1.0]\n\n- Updated\n\n")
    assert changelog.read_text() == "# Changelog\n\n## [0.1.0]\n\n- Updated\n"
    # _replace_entry leaves text untouched when version heading is absent.
    assert (
        _cliff._replace_entry("# Changelog\n", "9.9.9", "## [9.9.9]") == "# Changelog\n"
    )


def test_git_cliff_strips_ambient_runner_api_url_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Runner-injected ``*_API_URL`` vars never override ``cliff.toml`` ``api_url``."""
    from livery.extensions.changelog import _cliff

    root, package = _cliff_workspace(tmp_path, "gitea")
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    monkeypatch.delenv("FORGE_TOKEN__GITEA_COM", raising=False)
    monkeypatch.setenv("FORGE_TOKEN", "a-token")
    monkeypatch.setenv("GITEA_API_URL", "https://gitea.example.test/api/v1")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.com")
    monkeypatch.setenv("GITLAB_API_URL", "https://gitlab.example.test/api/v4")
    seen_envs: list[dict[str, str]] = []

    def _fake_subproc(
        argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[bytes]:
        env = kwargs.get("env")
        if isinstance(env, dict):
            seen_envs.append(dict(env))
        return subprocess.CompletedProcess(argv, 0, stdout=b"## [1.0.0]\n", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_subproc)
    with bind_workshop_host(root, extension="changelog"):
        _cliff.unreleased_entry(root, package, "1.0.0")
    child_env = seen_envs[0]
    assert "GITEA_API_URL" not in child_env
    assert "GITHUB_API_URL" not in child_env
    assert "GITLAB_API_URL" not in child_env
    assert child_env.get("GITEA_TOKEN") == "a-token"

    # Exercise ecosystem_action entry, record, verify, and unsupported action.
    with bind_workshop_host(root, extension="changelog"):
        ea_entry = _cliff.ecosystem_action(
            ActionRequest(
                action="release-notes.entry",
                package="packages/thing",
                payload={"version": "1.0.0", "offline": True},
            )
        )
        assert ea_entry.ok and ea_entry.data["entry"] == "## [1.0.0]"
        ea_rec = _cliff.ecosystem_action(
            ActionRequest(
                action="release-notes.record",
                package="packages/thing",
                payload={"version": "1.0.0", "entry": "## [1.0.0]\n\n- Added"},
            )
        )
        assert ea_rec.ok and "packages/thing/CHANGELOG.md" in ea_rec.files_written
        (package.directory / "CHANGELOG.md").write_bytes(
            ea_rec.files_written["packages/thing/CHANGELOG.md"]
        )
        ea_ver = _cliff.ecosystem_action(
            ActionRequest(
                action="release-notes.verify",
                package="packages/thing",
                payload={"version": "1.0.0"},
            )
        )
        assert ea_ver.ok and ea_ver.data["problems"] == []
        ea_bad = _cliff.ecosystem_action(
            ActionRequest(action="release-notes.unknown", package="packages/thing")
        )
        assert not ea_bad.ok
