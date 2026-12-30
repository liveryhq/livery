"""Tests for ELF ABI ingest checks, artifact stamping, and ledger normalization."""

from __future__ import annotations

import io
import json
import struct
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from livery.toolroom import (
    Deployment,
    Home,
    Record,
    Store,
)
from livery.toolroom_registry import _artifacts, _ingest, _tasks
from livery.toolroom_registry._drivers import Driver, Provision

_SHA = "a" * 64


def _ehdr(
    e_type: int,
    *,
    e_phoff: int = 0,
    e_phnum: int = 0,
    e_shoff: int = 0,
    e_shnum: int = 0,
) -> bytes:
    ident = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8
    return ident + struct.pack(
        "<HHIQQQIHHHHHH",
        e_type,
        62,
        1,
        0x401000,
        e_phoff,
        e_shoff,
        0,
        64,
        56 if e_phnum else 0,
        e_phnum,
        64 if e_shnum else 0,
        e_shnum,
        0,
    )


def _phdr(p_type: int, p_offset: int, p_vaddr: int, p_filesz: int) -> bytes:
    return struct.pack(
        "<IIQQQQQQ", p_type, 5, p_offset, p_vaddr, p_vaddr, p_filesz, p_filesz, 8
    )


def _shdr(sh_type: int, sh_offset: int, sh_size: int, sh_link: int = 0) -> bytes:
    return struct.pack(
        "<IIQQQQIIQQ", 0, sh_type, 0, 0, sh_offset, sh_size, sh_link, 0, 8, 0
    )


def _static_pie_elf() -> bytes:
    dyn_null = struct.pack("<QQ", 0, 0)
    return (
        _ehdr(3, e_phoff=64, e_phnum=2)
        + _phdr(1, 0, 0, 200)
        + _phdr(2, 176, 176, len(dyn_null))
        + dyn_null
    )


def _glibc_elf(version: str = "2.28") -> bytes:
    interp = b"/lib64/ld-linux-x86-64.so.2\x00"
    ver = f"GLIBC_{version}".encode("ascii")
    strtab = b"\x00libc.so.6\x00" + ver + b"\x00"
    interp_off = 64 + 3 * 56
    strtab_off = interp_off + len(interp)
    dyn_off = strtab_off + len(strtab)
    dyn = (
        struct.pack("<QQ", 1, 1)
        + struct.pack("<QQ", 5, strtab_off)
        + struct.pack("<QQ", 10, len(strtab))
        + struct.pack("<QQ", 0, 0)
    )
    vn_off = dyn_off + len(dyn)
    verneed = struct.pack("<HHIII", 1, 1, 1, 16, 0) + struct.pack(
        "<IHHII", 0, 0, 2, 11, 0
    )
    shoff = vn_off + len(verneed)
    sections = (
        _shdr(0, 0, 0)
        + _shdr(3, strtab_off, len(strtab))
        + _shdr(0x6FFFFFFE, vn_off, len(verneed), 1)
    )
    return (
        _ehdr(3, e_phoff=64, e_phnum=3, e_shoff=shoff, e_shnum=3)
        + _phdr(3, interp_off, interp_off, len(interp))
        + _phdr(1, 0, 0, shoff)
        + _phdr(2, dyn_off, dyn_off, len(dyn))
        + interp
        + strtab
        + dyn
        + verneed
        + sections
    )


def _musl_elf() -> bytes:
    interp = b"/lib/ld-musl-x86_64.so.1\x00"
    strtab = b"\x00libc.musl-x86_64.so.1\x00"
    interp_off = 64 + 3 * 56
    strtab_off = interp_off + len(interp)
    dyn_off = strtab_off + len(strtab)
    dyn = (
        struct.pack("<QQ", 1, 1)
        + struct.pack("<QQ", 5, strtab_off)
        + struct.pack("<QQ", 10, len(strtab))
        + struct.pack("<QQ", 0, 0)
    )
    return (
        _ehdr(3, e_phoff=64, e_phnum=3)
        + _phdr(3, interp_off, interp_off, len(interp))
        + _phdr(1, 0, 0, dyn_off + len(dyn))
        + _phdr(2, dyn_off, dyn_off, len(dyn))
        + interp
        + strtab
        + dyn
    )


def _dep(*, libc: str = "", min_glibc: str = "") -> Deployment:
    return Deployment(
        "https://example.test/t.tar.gz",
        _SHA,
        "",
        "",
        "tar",
        ("bin/tool",),
        ("bin",),
        {},
        {},
        (),
        libc=libc,
        min_glibc=min_glibc,
    )


def _targz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, data in files.items():
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_inspect_linux_tree_abi_variants(tmp_path: Path) -> None:
    # Non-Linux host is skipped.
    assert _ingest.inspect_linux_tree_abi("macos-arm64", _dep(), tmp_path) == (
        "",
        "",
        [],
    )

    # Static-PIE passes on both glibc and musl Linux hosts.
    static_tree = tmp_path / "static"
    (static_tree / "bin").mkdir(parents=True)
    (static_tree / "bin" / "tool").write_bytes(_static_pie_elf())
    assert _ingest.inspect_linux_tree_abi("linux-x64", _dep(), static_tree) == (
        "static",
        "",
        [],
    )
    assert _ingest.inspect_linux_tree_abi("linux-x64-musl", _dep(), static_tree) == (
        "static",
        "",
        [],
    )

    # In-tree symlink resolves; #! wrapper skips script and inspects inner ELF.
    wrap_tree = tmp_path / "wrap"
    (wrap_tree / "bin").mkdir(parents=True)
    (wrap_tree / "lib").mkdir(parents=True)
    (wrap_tree / "lib" / "tool-real").write_bytes(_glibc_elf("2.28"))
    (wrap_tree / "bin" / "tool").write_text(
        "#!/usr/bin/env bash\nexec ../lib/tool-real\n", encoding="utf-8"
    )
    assert _ingest.inspect_linux_tree_abi("linux-x64", _dep(), wrap_tree) == (
        "glibc",
        "2.28",
        [],
    )

    # Out-of-tree symlink is ignored safely; pure data tree returns empty.
    outside = tmp_path / "outside-elf"
    outside.write_bytes(_glibc_elf("2.34"))
    esc_tree = tmp_path / "esc"
    (esc_tree / "bin").mkdir(parents=True)
    (esc_tree / "bin" / "tool").symlink_to(outside)
    assert _ingest.inspect_linux_tree_abi("linux-x64", _dep(), esc_tree) == (
        "",
        "",
        [],
    )

    # Mismatched glibc on musl host, musl on glibc host, and declared ABI drift.
    glibc_tree = tmp_path / "glibc"
    (glibc_tree / "bin").mkdir(parents=True)
    (glibc_tree / "bin" / "tool").write_bytes(_glibc_elf("2.28"))
    _, _, musl_findings = _ingest.inspect_linux_tree_abi(
        "linux-x64-musl", _dep(), glibc_tree
    )
    assert musl_findings and musl_findings[0].check == "abi"
    _, _, decl_findings = _ingest.inspect_linux_tree_abi(
        "linux-x64", _dep(libc="static"), glibc_tree
    )
    assert decl_findings and "libc='static'" in decl_findings[0].detail
    _, _, min_findings = _ingest.inspect_linux_tree_abi(
        "linux-x64", _dep(libc="glibc", min_glibc="2.17"), glibc_tree
    )
    assert min_findings and "min_glibc='2.17'" in min_findings[0].detail

    musl_tree = tmp_path / "musl"
    (musl_tree / "bin").mkdir(parents=True)
    (musl_tree / "bin" / "tool").write_bytes(_musl_elf())
    libc_m, min_m, findings_m = _ingest.inspect_linux_tree_abi(
        "linux-x64", _dep(), musl_tree
    )
    assert libc_m == "musl" and min_m == ""
    assert findings_m and "musl ELF" in findings_m[0].detail


def test_record_version_stamps_elf_abi_and_refuses_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(Home(tmp_path / "home"))
    rec_path = tmp_path / "demo.jsonl"
    rec_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "name": "demo",
                        "kind": "download",
                        "hosts": ["linux-x64", "linux-x64-musl"],
                        "layout": {"entry_points": ["bin/tool"], "paths": ["bin"]},
                    }
                ),
                json.dumps(
                    {
                        "version": "1.0.0",
                        "date": "2026-01-01",
                        "read": {
                            "platforms": ["Linux"],
                            "extractor": 1,
                            "help": "",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    rec = Record.load(rec_path)
    driver = Driver("demo", source="manual", provision=Provision("github", "o/r"))
    archive = _targz({"bin/tool": _glibc_elf("2.28")})
    monkeypatch.setattr(_artifacts, "_fetch", lambda _url: archive)
    monkeypatch.setattr(
        _artifacts,
        "_assets",
        lambda *_a: [
            (
                "demo-linux-x86_64.tar.gz",
                "https://example.test/demo-linux-x86_64.tar.gz",
            )
        ],
    )
    updated, _done = _artifacts.record_version(
        rec, driver, "1.0.0", "v1.0.0", store=store, hosts=("linux-x64",)
    )
    art = updated.delta_for("1.0.0").artifacts["linux-x64"]
    assert art.libc == "glibc" and art.min_glibc == "2.28"

    # glibc ELF fetched for linux-x64-musl is rejected.
    monkeypatch.setattr(
        _artifacts,
        "_assets",
        lambda *_a: [
            (
                "demo-linux-x86_64-musl.tar.gz",
                "https://example.test/demo-linux-x86_64-musl.tar.gz",
            )
        ],
    )
    with pytest.raises(_artifacts.VerificationRejectedError, match="ABI check failed"):
        _artifacts.record_version(
            rec, driver, "1.0.0", "v1.0.0", store=store, hosts=("linux-x64-musl",)
        )


def test_git_baseline_ledger_parses_native_arm64_and_published_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "packages" / "toolroom-registry" / "immutability.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("", encoding="utf-8")
    native_line = json.dumps(
        {
            "tool": "demo",
            "version": "1.0.0",
            "host": "macos-arm64",
            "sha256": _SHA,
            "published_at": "2026-12-01T00:00:00Z",
        }
    )

    def _fake_run(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "merge-base":
            return SimpleNamespace(returncode=0, stdout="deadbeef\n")  # type: ignore[return-value]
        return SimpleNamespace(returncode=0, stdout=native_line + "\n")  # type: ignore[return-value]

    monkeypatch.setattr(subprocess, "run", _fake_run)
    parsed = _tasks._git_baseline_ledger(tmp_path, ledger)
    assert parsed is not None
    entry = parsed[("demo", "1.0.0", "macos-arm64")]
    assert entry.sha256 == _SHA
    assert entry.published_at == "2026-12-01T00:00:00Z"
