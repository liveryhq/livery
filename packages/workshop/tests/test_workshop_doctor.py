"""The uv cache doctor: a bad limit refuses, an oversize cache is pruned under --fix."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.workshop import _doctor


def _workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str = ""
) -> Path:
    root = tmp_path / "ws"
    root.mkdir(parents=True)
    line = f'uv-cache-limit = "{limit}"\n' if limit else ""
    root.joinpath("workshop.toml").write_text(
        f'[workspace]\nname = "acme"\nnamespace = "acme"\n{line}'
    )
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr(_doctor, "workspace_root", lambda start=None: root)
    return root


def _cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, megabytes: int) -> Path:
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    for n in range(megabytes):
        (cache / "archive-v0" / f"wheel-{n}").write_bytes(b"\0" * 1024 * 1024)
    monkeypatch.setattr(_doctor, "uv_cache_dir", lambda: cache)
    return cache


def test_sizes_parse_and_show_by_their_unit() -> None:
    with pytest.raises(ValueError, match="not a size"):
        _doctor.parse_size("ten gigs")
    with pytest.raises(ValueError, match="not a size"):
        _doctor.parse_size("10")
    assert _doctor.parse_size("10G") == 10 * 1024**3
    assert _doctor.parse_size("1.5 GB") == int(1.5 * 1024**3)
    assert _doctor.parse_size("500m") == 500 * 1024**2
    assert _doctor.show_size(47 * 1024**3 + 200 * 1024**2) == "47.2G"
    assert _doctor.show_size(725 * 1024**2) == "725.0M"
    assert _doctor.show_size(12) == "12B"


def test_a_bad_limit_in_the_contract_stands_naming_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(tmp_path, monkeypatch, limit="plenty")
    _cache(tmp_path, monkeypatch, 1)
    found = _doctor.uv_cache()
    assert [f.what for f in found] == ["uv cache"]
    assert found[0].found.startswith(
        "[workspace] uv-cache-limit: 'plenty' is not a size"
    )
    assert "workshop.toml" in found[0].fix and found[0].repair is None


def test_an_oversize_cache_stands_with_the_prune_and_the_limit_as_the_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(tmp_path, monkeypatch, limit="3M")
    cache = _cache(tmp_path, monkeypatch, 5)
    pruned: list[str] = []

    def prune() -> None:
        pruned.append("pruned")
        for wheel in sorted(cache.glob("archive-v0/wheel-*"))[:4]:
            wheel.unlink()

    monkeypatch.setattr(_doctor, "prune_uv_cache", prune)
    found = _doctor.uv_cache()
    assert [(f.what, f.found) for f in found] == [
        ("uv cache", "5.0M, over the 3M limit")
    ]
    assert "uv cache prune" in found[0].fix and "uv-cache-limit" in found[0].fix
    assert found[0].repair is not None
    found[0].repair()
    assert pruned == ["pruned"]
    under = [f.what for f in _doctor.uv_cache()]
    assert under == ["uv cache: 1.0M, under the 3M limit"]
    # The default when the contract says nothing, and a raised limit.
    _workspace(tmp_path / "quiet", monkeypatch)
    _cache(tmp_path / "quiet", monkeypatch, 2)
    quiet = [f.what for f in _doctor.uv_cache()]
    assert quiet == ["uv cache: 2.0M, under the 10G limit"]
    _workspace(tmp_path / "raised", monkeypatch, limit="20G")
    raised = [f.what for f in _doctor.uv_cache()]
    assert raised == ["uv cache: 2.0M, under the 20G limit"]


def test_a_uv_that_cannot_say_where_its_cache_is_stands_naming_the_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workspace(tmp_path, monkeypatch)

    def missing() -> Path:
        raise RuntimeError("uv cache dir exited 127: not found")

    monkeypatch.setattr(_doctor, "uv_cache_dir", missing)
    found = _doctor.uv_cache()
    assert found[0].found.startswith("uv cache dir exited 127")
    assert "fm sync" in found[0].fix


def test_uv_cache_dir_and_prune_fall_back_to_bootstrapped_uv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import stat
    import subprocess
    from types import SimpleNamespace

    import livery.footman as footman
    import livery.tools as tools

    # 1. UV_CACHE_DIR env fast-path bypasses invoking uv.
    env_cache = tmp_path / "env-uv-cache"
    monkeypatch.setenv("UV_CACHE_DIR", str(env_cache))
    assert _doctor.uv_cache_dir() == env_cache
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)

    # 2. Missing tools.uv with no bootstrapped binary raises RuntimeError.
    data_dir = tmp_path / "footman-data"
    monkeypatch.setattr(footman, "data_dir", lambda: data_dir)

    class _MissingUv:
        def opts(self, **_kw: object) -> _MissingUv:
            return self

        def __call__(self, *_args: str) -> object:
            raise FileNotFoundError("no executable 'uv' found on PATH")

    monkeypatch.setattr(tools, "uv", _MissingUv())
    with pytest.raises(RuntimeError, match="no executable 'uv' found on PATH"):
        _doctor.uv_cache_dir()
    with pytest.raises(RuntimeError, match="no executable 'uv' found on PATH"):
        _doctor.prune_uv_cache()

    # Empty uv dir without an executable binary also returns None.
    (data_dir / "uv" / "0.13.0").mkdir(parents=True)
    assert _doctor._bootstrapped_uv() is None

    # 3. Bootstrapped binary under <data_dir>/uv/<pin>/uv(.exe) is discovered and used.
    exe_name = "uv.exe" if os.name == "nt" else "uv"
    fake_uv = data_dir / "uv" / "0.13.0" / exe_name
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_uv.chmod(fake_uv.stat().st_mode | stat.S_IXUSR)
    assert _doctor._bootstrapped_uv() == fake_uv

    seen: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: object) -> SimpleNamespace:
        seen.append(cmd)
        if cmd[1:] == ["cache", "dir"]:
            return SimpleNamespace(
                returncode=0, stdout=f"{tmp_path}/boot-cache\n", stderr=""
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert _doctor.uv_cache_dir() == tmp_path / "boot-cache"
    _doctor.prune_uv_cache()
    assert seen == [[str(fake_uv), "cache", "dir"], [str(fake_uv), "cache", "prune"]]

    # 4. Non-zero exit from bootstrapped uv raises RuntimeError with stderr.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda _cmd, **_kw: SimpleNamespace(returncode=2, stdout="", stderr="boom\n"),
    )
    with pytest.raises(RuntimeError, match="uv cache dir exited 2: boom"):
        _doctor.uv_cache_dir()

    # 5. Non-zero exit and success from tools.uv directly.
    class _FailingUv:
        def opts(self, **_kw: object) -> _FailingUv:
            return self

        def __call__(self, *_args: str) -> SimpleNamespace:
            return SimpleNamespace(code=3, stdout="", stderr="nope\n")

    monkeypatch.setattr(tools, "uv", _FailingUv())
    with pytest.raises(RuntimeError, match="uv cache dir exited 3: nope"):
        _doctor.uv_cache_dir()

    class _OkUv:
        def opts(self, **_kw: object) -> _OkUv:
            return self

        def __call__(self, *args: str) -> SimpleNamespace:
            seen.append(["tools.uv", *args])
            return SimpleNamespace(code=0, stdout=f"{tmp_path}/ok-cache\n", stderr="")

    monkeypatch.setattr(tools, "uv", _OkUv())
    assert _doctor.uv_cache_dir() == tmp_path / "ok-cache"
    _doctor.prune_uv_cache()
    assert ["tools.uv", "cache", "prune"] in seen


def test_windows_volume_findings_advise_refs_dev_drive_without_failing_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch)
    # Off Windows, no volume findings are emitted.
    assert _doctor.windows_volume_findings(root, platform="linux") == []

    def _fake_fs(path: Path) -> str:
        return "ReFS" if "refs" in str(path) else "NTFS"

    monkeypatch.setattr(_doctor, "_volume_filesystem", _fake_fs)
    refs_temp = tmp_path / "refs-temp"
    findings = _doctor.windows_volume_findings(
        root,
        platform="win32",
        environ={"RUNNER_TEMP": str(refs_temp)},
    )
    assert len(findings) == 2
    assert all(f.found == "" for f in findings)
    assert (
        "NTFS" in findings[0].what
        and "Format-Volume -FileSystem ReFS -DevDrive" in findings[0].what
    )
    assert "is ReFS" in findings[1].what
