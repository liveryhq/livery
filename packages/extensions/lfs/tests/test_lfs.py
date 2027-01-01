"""The lfs extension: unlisted it does nothing; listed, it locks, hooks and fetches."""

from __future__ import annotations

import contextlib
import functools
import importlib
import sys
from collections.abc import Iterator
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

from livery.footman import Failed, installed_entry_points
from livery.workshop import _extensions as extensions
from livery.workshop import _steps as registry
from livery.workshop import _triggers as points
from livery.workshop._sdk_host import WorkshopSdkHost
from livery.workshop.testing import CLAUSES, Clause, Subject
from livery.workshop_sdk import (
    ExecRequest,
    ExecResult,
    StepInput,
    UnitResult,
    bind_host,
)
from livery.workshop_sdk.testing import MemoryHost

#: The package the extension's declaration sits in.
PACKAGE = "livery.extensions.lfs"

#: A born workspace's identity, the start of every contract here.
CONTRACT = (
    "[workspace]\n"
    'name = "acme"\n'
    'namespace = "acme"\n'
    'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
    'copyright-year = "2026"\n'
)

#: The attribute line the test extension routes its PNG files through LFS with.
LINE = "*.png filter=lfs diff=lfs merge=lfs -text"


def _workspace(root: Path, extensions: str) -> Path:
    """The workspace at *root*, its contract listing *extensions*, a TOML list."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "workshop.toml").write_text(CONTRACT + f"extensions = {extensions}\n")
    return root


def _here(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Resolve every reader's workspace to *root*, wherever the test runs."""
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )


@contextlib.contextmanager
def _mounted(root: Path) -> Iterator[tuple[str, ...]]:
    """Mount *root*'s extensions as a process started there does; the names.

    The registries are put back after the block.
    """
    from livery.footman import _registry as footman_registry

    held = (registry.snapshot(), points.snapshot(), extensions.snapshot())
    try:
        with footman_registry.capture():
            names = extensions.mount_extensions(root)
        yield names
    finally:
        registry.restore(held[0])
        points.restore(held[1])
        extensions.restore(held[2])


def _assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Install the test extension ``acme.assets`` for the test alone.

    It ships ``*.svg text`` as its own attribute line, and under
    ``content/for/lfs/`` the line that routes its PNG files through
    LFS, with the ``[for.lfs]`` table that line needs.
    """
    from livery.footman import _entries  # pyright: ignore[reportPrivateUsage]
    from livery.workshop import _contract_keys, _phases, _queries

    package = tmp_path / "site" / "acme" / "assets"
    (package / "content" / "root").mkdir(parents=True)
    (package / "content" / "for" / "lfs" / "root").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "extension.toml").write_text(
        "[extension]\n"
        'description = "Image files, stored in LFS while the workspace lists lfs."\n'
        "\n[for.lfs]\n"
    )
    (package / "content" / "root" / ".gitattributes").write_text("*.svg text\n")
    (package / "content" / "for" / "lfs" / "root" / ".gitattributes").write_text(
        f"{LINE}\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    importlib.invalidate_caches()
    for loaded in [key for key in sys.modules if key.split(".")[0] == "acme"]:
        monkeypatch.delitem(sys.modules, loaded, raising=False)
    fake = EntryPoint("acme.assets", "acme.assets", extensions.GROUP)
    scanned = installed_entry_points()
    monkeypatch.setattr(_entries, "_scan", lambda: (*scanned, fake))
    monkeypatch.setattr(_entries, "_SCAN", None)
    # Each is read once per process from the scan; read again for this test.
    for module, name in (
        (_contract_keys, "declarations"),
        (_phases, "declared_phases"),
        (_queries, "declared_queries"),
    ):
        monkeypatch.setattr(
            module, name, functools.cache(getattr(module, name).__wrapped__)
        )


# The fallbacks first: installed and not listed, the extension does nothing,
# and the key the base read before is one the contract does not take.


def test_unlisted_it_installs_no_hooks_locks_no_tool_and_fetches_no_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._ci_generate import generate
    from livery.workshop._lifecycle import sync
    from livery.workshop._tools import requirements

    root = _workspace(tmp_path / "ws", "[]")
    (root / ".git").mkdir()
    _here(monkeypatch, root)
    calls: list[tuple[str, ...]] = []

    def _fake_exec_lfs(_self: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        calls.append(req.argv)
        return ExecResult(0)

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _fake_exec_lfs)
    with _mounted(root) as names:
        assert "lfs" not in names
        assert "sync.lfs" not in registry.steps_by_name()
        sync((), root)
    assert calls == []
    assert "git_lfs" not in {found.name for found in requirements(root)}
    assert "lfs: true" not in generate(root)[".github/workflows/ci.yml"]


def test_a_contract_writing_lfs_in_its_workspace_table_meets_the_unknown_key_refusal(
    tmp_path: Path,
) -> None:
    from livery.workshop._contract import load_contract

    root = _workspace(tmp_path / "ws", "[]\nlfs = true")
    with pytest.raises(Failed, match=r"\[workspace\] has no key 'lfs': it takes "):
        load_contract(root / "workshop.toml")


def test_the_step_installs_nothing_outside_a_checkout_and_refuses_in_git_lfs_words(
    tmp_path: Path,
) -> None:
    from livery.extensions.lfs._hooks import install

    del tmp_path
    empty_host = MemoryHost(files={})
    with bind_host(empty_host):
        assert install(StepInput(target=".")) is None
    assert empty_host.exec_requests == []

    refused_host = MemoryHost(
        files={".git/HEAD": b"ref: refs/heads/main\n"},
        exec_handler=lambda _req: ExecResult(2, stderr=b"Not in a Git repository.\n"),
    )
    with bind_host(refused_host):
        res = install(StepInput(target="."))
    assert res == UnitResult(
        unit=".",
        status="failed",
        message="git lfs install --local failed: Not in a Git repository.",
    )


# Listed, it locks the tool, installs hooks, and pulls unsmudged pointers.


def test_listed_it_locks_the_tool_installs_the_hooks_and_skips_pull_when_smudged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._ci_generate import generate
    from livery.workshop._lifecycle import sync
    from livery.workshop._tools import requirements

    root = _workspace(tmp_path / "ws", '["lfs"]')
    (root / ".git").mkdir()
    _here(monkeypatch, root)
    calls: list[tuple[Path, tuple[str, ...]]] = []

    def _fake_exec(host: WorkshopSdkHost, req: ExecRequest) -> ExecResult:
        calls.append((host.root, req.argv))
        if req.argv[:2] == ("git-lfs", "ls-files"):
            return ExecResult(0, stdout=b"ee3e93d567 * assets/sample.bin\n")
        return ExecResult(0)

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _fake_exec)
    with _mounted(root) as names:
        assert names == ("lfs",)
        assert registry.steps_by_name()["sync.lfs"].extension == "lfs"
        sync((), root)
    assert [argv for _cwd, argv in calls] == [
        ("git-lfs", "install", "--local"),
        ("git-lfs", "ls-files"),
    ]
    assert calls[0][0] == root
    (tool,) = [found for found in requirements(root) if found.name == "git_lfs"]
    assert tool.site == "extension lfs"
    # CI checkout stays plain git; sync.lfs pulls via the pinned tool instead.
    assert "lfs: true" not in generate(root)[".github/workflows/ci.yml"]


def test_sync_lfs_handles_unborn_head_offline_pull_ci_env_and_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from livery.extensions.lfs._hooks import install

    del tmp_path
    git_files = {".git/HEAD": b"ref: refs/heads/main\n"}

    # Unborn HEAD (no commits yet): ls-files fails cleanly and pull is skipped.
    unborn_host = MemoryHost(
        files=git_files,
        exec_handler=lambda req: (
            ExecResult(2, stderr=b"no HEAD\n")
            if req.argv[:2] == ("git-lfs", "ls-files")
            else ExecResult(0)
        ),
    )
    with bind_host(unborn_host):
        assert install(StepInput(target=".")) is None
    assert [c.argv for c in unborn_host.exec_requests] == [
        ("git-lfs", "install", "--local"),
        ("git-lfs", "ls-files"),
    ]

    pointers_bytes = (
        b"ee3e93d567 - assets/sample.bin\n"
        b"0123456789 * assets/ready.bin\n"
        b"abcdef0123 - assets/extra.bin\n"
    )

    def _pointers_exec(
        pull_res: ExecResult | None = None,
    ):
        effective_pull = ExecResult(0) if pull_res is None else pull_res

        def _handler(req: ExecRequest) -> ExecResult:
            if req.argv[:2] == ("git-lfs", "ls-files"):
                return ExecResult(0, stdout=pointers_bytes)
            if req.argv[:2] == ("git-lfs", "pull"):
                return effective_pull
            return ExecResult(0)

        return _handler

    # Offline: announces the pending count and skips the network pull.
    offline_host = MemoryHost(files=git_files, exec_handler=_pointers_exec())
    with bind_host(offline_host):
        assert install(StepInput(target=".", config={"offline": True})) is None
    assert [c.argv for c in offline_host.exec_requests] == [
        ("git-lfs", "install", "--local"),
        ("git-lfs", "ls-files"),
    ]
    assert "2 Git LFS file(s) still pointers (--offline)" in capsys.readouterr().out

    # Online locally (no CI): announces and runs git lfs pull.
    monkeypatch.delenv("CI", raising=False)
    local_host = MemoryHost(files=git_files, exec_handler=_pointers_exec())
    with bind_host(local_host):
        res_local = install(StepInput(target="."))
    assert res_local == UnitResult(unit=".", status="ok")
    assert [c.argv for c in local_host.exec_requests] == [
        ("git-lfs", "install", "--local"),
        ("git-lfs", "ls-files"),
        ("git-lfs", "pull"),
    ]
    assert local_host.exec_requests[2].env == {}
    assert "downloading 2 Git LFS file(s)" in capsys.readouterr().out

    # Online in CI: disables interactive prompts and host credential helpers.
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
    ci_host = MemoryHost(files=git_files, exec_handler=_pointers_exec())
    with bind_host(ci_host):
        install(StepInput(target="."))
    ci_env = dict(ci_host.exec_requests[2].env)
    assert ci_env["GIT_TERMINAL_PROMPT"] == "0"
    assert ci_env["GIT_CONFIG_PARAMETERS"] == "'credential.helper='"

    # Existing GIT_CONFIG_PARAMETERS is preserved when appending.
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'safe.directory=*'")
    ci_host2 = MemoryHost(files=git_files, exec_handler=_pointers_exec())
    with bind_host(ci_host2):
        install(StepInput(target="."))
    ci_env2 = dict(ci_host2.exec_requests[2].env)
    assert ci_env2["GIT_CONFIG_PARAMETERS"] == "'safe.directory=*' 'credential.helper='"

    # Failure with stderr vs failure with empty stderr.
    err_host = MemoryHost(
        files=git_files,
        exec_handler=_pointers_exec(ExecResult(2, stderr=b"LFS: 404 Not Found\n")),
    )
    with bind_host(err_host):
        err_res = install(StepInput(target="."))
    assert err_res == UnitResult(
        unit=".",
        status="failed",
        message="git lfs pull failed: LFS: 404 Not Found",
    )

    empty_err_host = MemoryHost(
        files=git_files,
        exec_handler=_pointers_exec(ExecResult(2, stderr=b"")),
    )
    with bind_host(empty_err_host):
        empty_err_res = install(StepInput(target="."))
    assert empty_err_res == UnitResult(
        unit=".",
        status="failed",
        message="git lfs pull failed (exit 2)",
    )


def test_a_for_lfs_attribute_line_applies_only_while_lfs_is_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from livery.workshop._shipped_files import deliver, shipped_drift

    _assets(tmp_path, monkeypatch)
    root = _workspace(tmp_path / "ws", '["acme.assets"]')
    _here(monkeypatch, root)
    # lfs unlisted: the extension's own line, and not the LFS one.
    deliver(root)
    attributes = (root / ".gitattributes").read_text()
    assert "*.svg text\n" in attributes
    assert "filter=lfs" not in attributes
    assert shipped_drift(root) == []
    # lfs listed: the LFS line joins the file.
    _workspace(root, '["acme.assets", "lfs"]')
    deliver(root)
    assert f"{LINE}\n" in (root / ".gitattributes").read_text()
    assert shipped_drift(root) == []
    # The extension's root entry leaves lfs out: the line goes again.
    _workspace(root, '[{ name = "acme.assets", without = ["lfs"] }, "lfs"]')
    deliver(root)
    attributes = (root / ".gitattributes").read_text()
    assert "*.svg text\n" in attributes
    assert "filter=lfs" not in attributes
    assert shipped_drift(root) == []


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda clause: clause.name)
def test_lfs_conforms(
    clause: Clause, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path / "ws", '["lfs"]')
    _here(monkeypatch, root)
    with _mounted(root):
        subject = Subject(PACKAGE, steps=(registry.step_for("sync.lfs"),))
        assert clause.judge(subject) == []


def test_sync_lfs_prepends_receipted_git_lfs_dir_for_live_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WorkshopSdkHost resolves receipted git-lfs and keeps PATH across pull."""
    import subprocess

    from livery.extensions.lfs._hooks import install

    (tmp_path / ".git").mkdir()
    lfs_dir = tmp_path / "store-lfs"
    lfs_dir.mkdir()
    lfs_bin = lfs_dir / "git-lfs"
    lfs_bin.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        "livery.workshop._tools.try_deployed_tool",
        lambda _root, tool, _binary="": lfs_bin if tool == "git_lfs" else None,
    )
    monkeypatch.setattr(
        "livery.workshop._tools.locked_tool_versions",
        lambda _root: {"git_lfs": "3.5.1"},
    )
    seen_envs: list[dict[str, str]] = []

    def _fake_run(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        env = kwargs.get("env")
        if isinstance(env, dict) and "git-lfs" in Path(argv[0]).name:
            seen_envs.append(dict(env))
        stdout = (
            b"ee3e93d567 - assets/sample.bin\n" if argv[1:2] == ["ls-files"] else b""
        )
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("CI", raising=False)
    host = WorkshopSdkHost(
        tmp_path, extension="lfs", allowed_tools=("git_lfs", "git-lfs")
    )
    with bind_host(host):
        assert install(StepInput(target=".")) == UnitResult(unit=".", status="ok")
    assert seen_envs[0]["PATH"] == str(lfs_dir)
    assert seen_envs[2]["PATH"] == str(lfs_dir)

    seen_envs.clear()
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("PATH", "/usr/bin")
    with bind_host(host):
        assert install(StepInput(target=".")) == UnitResult(unit=".", status="ok")
    assert seen_envs[0]["PATH"].startswith(str(lfs_dir))
    assert seen_envs[2]["PATH"].startswith(str(lfs_dir))
    assert seen_envs[2]["GIT_TERMINAL_PROMPT"] == "0"
