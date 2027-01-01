"""Tests for ELF ABI inspection, host/glibc detection, static cross-satisfaction, and .tar.zst."""

from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from livery.strongroom import cbor
from livery.toolroom import (
    Artifact,
    Catalogue,
    CatalogueError,
    Component,
    Deployment,
    ElfAbi,
    Env,
    EnvError,
    Home,
    Lock,
    Locked,
    LockError,
    Record,
    RecordError,
    Requirement,
    UnpackError,
    artifact_format,
    glibc_version,
    host_key,
    inspect_elf,
    resolve_lock,
    unpack,
)
from livery.toolroom._catalogue import _parse_core
from livery.toolroom._cli import main as cli_main

_SHA_A = "a" * 64
_SHA_B = "b" * 64


def _ehdr(
    e_type: int,
    *,
    e_class: int = 2,
    e_data: int = 1,
    e_phoff: int = 0,
    e_phnum: int = 0,
    e_shoff: int = 0,
    e_shnum: int = 0,
) -> bytes:
    ident = b"\x7fELF" + bytes((e_class, e_data, 1, 0)) + b"\x00" * 8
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


def _phdr(
    p_type: int, p_offset: int, p_vaddr: int, p_filesz: int, p_memsz: int | None = None
) -> bytes:
    size = p_filesz if p_memsz is None else p_memsz
    return struct.pack(
        "<IIQQQQQQ", p_type, 5, p_offset, p_vaddr, p_vaddr, p_filesz, size, 8
    )


def _shdr(sh_type: int, sh_offset: int, sh_size: int, sh_link: int = 0) -> bytes:
    return struct.pack(
        "<IIQQQQIIQQ", 0, sh_type, 0, 0, sh_offset, sh_size, sh_link, 0, 8, 0
    )


def _build_glibc_elf(
    *,
    with_sections: bool = True,
    verneed_entries: tuple[str, ...] = (
        "GLIBC_2.17",
        "GLIBC_2.34",
        "GLIBC_PRIVATE",
        "GLIBC_x",
    ),
    include_interp: bool = True,
    map_strtab: bool = True,
) -> bytes:
    interp = b"/lib64/ld-linux-x86-64.so.2\x00" if include_interp else b""
    strtab = b"\x00libc.so.6\x00"
    offsets: list[int] = []
    for entry in verneed_entries:
        offsets.append(len(strtab))
        strtab += entry.encode("ascii") + b"\x00"

    ph_count = (1 if include_interp else 0) + 2
    interp_off = 64 + ph_count * 56
    strtab_off = interp_off + len(interp)
    dyn_off = strtab_off + len(strtab)

    dyn_pairs: list[tuple[int, int]] = [(1, 1)]
    if map_strtab:
        dyn_pairs.extend([(5, strtab_off), (10, len(strtab))])
    else:
        dyn_pairs.extend([(5, 0x99990000), (10, len(strtab))])

    # Calculate dyn_off + dyn_size for verneed_off.
    dyn_size = (len(dyn_pairs) + 3) * 16
    verneed_off = dyn_off + dyn_size
    dyn_pairs.extend([(0x6FFFFFFE, verneed_off), (0x6FFFFFFF, 1), (0, 0)])
    dyn = b"".join(struct.pack("<QQ", t, v) for t, v in dyn_pairs)

    aux_bytes = bytearray()
    for idx, name_off in enumerate(offsets):
        nxt = 0 if idx == len(offsets) - 1 else 16
        aux_bytes.extend(struct.pack("<IHHII", 0, 0, idx + 2, name_off, nxt))
    vn = struct.pack("<HHIII", 1, len(offsets), 1, 16, 0)
    verneed = vn + bytes(aux_bytes)

    shoff = verneed_off + len(verneed)
    sections = b""
    sh_num = 0
    if with_sections:
        sh0 = _shdr(0, 0, 0, 0)
        sh_str = _shdr(3, strtab_off, len(strtab), 0)
        sh_dyn = _shdr(6, dyn_off, len(dyn), 1)
        sh_vn = _shdr(0x6FFFFFFE, verneed_off, len(verneed), 1)
        sections = sh0 + sh_str + sh_dyn + sh_vn
        sh_num = 4

    phdrs = bytearray()
    if include_interp:
        phdrs.extend(_phdr(3, interp_off, interp_off, len(interp)))
    phdrs.extend(_phdr(1, 0, 0, shoff))
    phdrs.extend(_phdr(2, dyn_off, dyn_off, len(dyn)))

    return (
        _ehdr(
            3,
            e_phoff=64,
            e_phnum=ph_count,
            e_shoff=shoff if with_sections else 0,
            e_shnum=sh_num,
        )
        + bytes(phdrs)
        + interp
        + strtab
        + dyn
        + verneed
        + sections
    )


def _write_record(directory: Path, name: str, lines: list[dict[str, Any]]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.jsonl"
    path.write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8"
    )
    return path


def test_inspect_elf_edge_cases(tmp_path: Path) -> None:
    # Missing path returns None.
    assert inspect_elf(tmp_path / "does-not-exist") is None
    # Non-ELF, 32-bit, big-endian, ET_REL all return None.
    assert inspect_elf(b"#!/bin/sh\necho hi\n") is None
    assert inspect_elf(_ehdr(2, e_class=1)) is None
    assert inspect_elf(_ehdr(2, e_data=2)) is None
    assert inspect_elf(_ehdr(1)) is None

    # Existing static-PIE file inspected via Path.
    dyn_null = struct.pack("<QQ", 0, 0)
    static_pie = (
        _ehdr(3, e_phoff=64, e_phnum=2)
        + _phdr(1, 0, 0, 200)
        + _phdr(2, 176, 176, len(dyn_null))
        + dyn_null
    )
    bin_path = tmp_path / "static-pie"
    bin_path.write_bytes(static_pie)
    assert inspect_elf(bin_path) == ElfAbi("static", "", "")

    # Stripped glibc ELF (no section headers) resolves min_glibc via DT_VERNEED.
    stripped = _build_glibc_elf(with_sections=False)
    assert inspect_elf(stripped) == ElfAbi(
        "glibc", "/lib64/ld-linux-x86-64.so.2", "2.34"
    )

    # Unmapped DT_STRTAB falls back to SHT_DYNAMIC's sh_link strtab.
    fallback = _build_glibc_elf(with_sections=True, map_strtab=False)
    assert inspect_elf(fallback) == ElfAbi(
        "glibc", "/lib64/ld-linux-x86-64.so.2", "2.34"
    )

    # Unmapped DT_STRTAB without section headers yields unknown DT_NEEDED -> glibc.
    unmapped = _build_glibc_elf(
        with_sections=False, include_interp=False, map_strtab=False
    )
    assert inspect_elf(unmapped) == ElfAbi("glibc", "", "")

    # musl detected via DT_NEEDED even when PT_INTERP is empty.
    m_str = b"\x00libc.musl-aarch64.so.1\x00"
    m_str_off = 64 + 2 * 56
    m_dyn_off = m_str_off + len(m_str)
    m_dyn = (
        struct.pack("<QQ", 1, 1)
        + struct.pack("<QQ", 5, m_str_off)
        + struct.pack("<QQ", 10, len(m_str))
        + struct.pack("<QQ", 0, 0)
    )
    musl_needed = (
        _ehdr(3, e_phoff=64, e_phnum=2)
        + _phdr(1, 0, 0, m_dyn_off + len(m_dyn))
        + _phdr(2, m_dyn_off, m_dyn_off, len(m_dyn))
        + m_str
        + m_dyn
    )
    assert inspect_elf(musl_needed) == ElfAbi("musl", "", "")


def test_artifact_deployment_libc_and_validation(tmp_path: Path) -> None:
    comp = Component("https://example.test/a.tar.gz", _SHA_A)
    art = Artifact(
        "https://example.test/a.tar.gz", _SHA_A, libc="glibc", min_glibc="2.17"
    )
    assert art.to_json() == {
        "url": "https://example.test/a.tar.gz",
        "sha256": _SHA_A,
        "libc": "glibc",
        "min_glibc": "2.17",
    }
    assert Artifact.from_json(art.to_json(), where="w") == art

    comp_art = Artifact(
        comp.url,
        _SHA_B,
        components=(comp,),
        libc="static",
    )
    assert comp_art.to_json()["libc"] == "static"
    assert Artifact.from_json(comp_art.to_json(), where="w").libc == "static"

    # Validation refusals on Artifact and Deployment.
    with pytest.raises(RecordError, match="libc"):
        Artifact(comp.url, _SHA_A, libc="bionic")
    with pytest.raises(RecordError, match="min_glibc"):
        Artifact(comp.url, _SHA_A, libc="musl", min_glibc="2.17")
    with pytest.raises(RecordError, match="min_glibc"):
        Artifact(comp.url, _SHA_A, libc="glibc", min_glibc="2")
    with pytest.raises(RecordError, match="min_glibc"):
        Artifact.from_json(
            {"components": [comp.to_json()], "min_glibc": "2.17"}, where="w"
        )

    dep_json = Deployment(
        comp.url,
        _SHA_A,
        "",
        "",
        "tar",
        ("bin/t",),
        ("bin",),
        {},
        {},
        (),
        libc="glibc",
        min_glibc="2.28",
    ).to_json()
    assert dep_json["libc"] == "glibc" and dep_json["min_glibc"] == "2.28"
    assert Deployment.from_json(dep_json, where="w").min_glibc == "2.28"
    with pytest.raises(RecordError, match="libc"):
        Deployment.from_json({**dep_json, "libc": "invalid"}, where="w")
    with pytest.raises(RecordError, match="min_glibc"):
        Deployment.from_json({**dep_json, "libc": "static"}, where="w")
    with pytest.raises(RecordError, match="min_glibc"):
        Deployment.from_json({**dep_json, "min_glibc": "x.y"}, where="w")

    # Record-level host/libc rules.
    base_tool = {
        "name": "t",
        "kind": "download",
        "hosts": ["macos-arm64", "linux-x64", "linux-x64-musl"],
        "layout": {"entry_points": ["bin/t"], "paths": ["bin"]},
    }
    for host, extra_art, match in (
        ("macos-arm64", {"libc": "static"}, "only valid on Linux"),
        ("linux-x64-musl", {"libc": "glibc", "min_glibc": "2.17"}, "musl host"),
        ("linux-x64", {"libc": "musl"}, "glibc host"),
    ):
        rec_path = _write_record(
            tmp_path,
            "t",
            [
                base_tool,
                {
                    "version": "1.0.0",
                    "artifacts": {
                        host: {
                            "url": "https://example.test/t.tar.gz",
                            "sha256": _SHA_A,
                            **extra_art,
                        }
                    },
                },
            ],
        )
        with pytest.raises(RecordError, match=match):
            Record.load(rec_path)


def test_host_key_live_probe_and_glibc_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.setattr(Path, "exists", lambda _self: True)
    assert host_key(environ={}) == "linux-x64"
    monkeypatch.setattr(Path, "exists", lambda _self: False)
    assert host_key(environ={}) == "linux-x64-musl"

    # glibc_version via non-Linux, os.confstr, and loader_runner fallback.
    monkeypatch.setattr(sys, "platform", "darwin")
    assert glibc_version() == ""
    assert (
        glibc_version(loader_runner=lambda _p: "GNU C Library (Ubuntu GLIBC 2.39-0)")
        == "2.39"
    )
    assert glibc_version(loader_runner=lambda _p: "no version here") == ""

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "confstr", lambda _k: "glibc 2.35", raising=False)
    assert glibc_version() == "2.35"

    def _no_confstr(_k: str) -> str:
        raise ValueError("unavailable")

    monkeypatch.setattr(os, "confstr", _no_confstr, raising=False)
    monkeypatch.setattr(Path, "exists", lambda _self: True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(stdout="ld.so version 2.31\n", stderr=""),
    )
    assert glibc_version() == "2.31"

    def _fail_run(*_a: Any, **_k: Any) -> Any:
        raise OSError("exec failed")

    monkeypatch.setattr(subprocess, "run", _fail_run)
    assert glibc_version() == ""


def test_a_zstd_archive_names_the_python_it_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    known = {k: v for k, v in tarfile.TarFile.OPEN_METH.items() if k != "zst"}
    monkeypatch.setattr(tarfile.TarFile, "OPEN_METH", known)
    for suffix in (".tar.zst", ".tzst"):
        archive = tmp_path / f"sample{suffix}"
        archive.write_bytes(b"any bytes")
        with pytest.raises(UnpackError, match=r"reads from version 3\.14") as caught:
            unpack(archive, tmp_path / "out")
        assert caught.value.code == "unsupported_archive"


@pytest.mark.skipif(
    "zst" not in tarfile.TarFile.OPEN_METH, reason="tarfile reads zstd from 3.14"
)
def test_tar_zst_and_tzst_unpack(tmp_path: Path) -> None:
    from typing import cast

    for suffix in (".tar.zst", ".tzst"):
        assert artifact_format(f"https://example.test/tool{suffix}") == "tar"
        archive = tmp_path / f"sample{suffix}"
        with tarfile.open(archive, mode=cast("Any", "w:zst")) as tf:
            payload = b"hello zstd\n"
            info = tarfile.TarInfo("bin/tool")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        out = tmp_path / f"out-{suffix.strip('.')}"
        unpack(archive, out)
        assert (out / "bin" / "tool").read_bytes() == b"hello zstd\n"


def test_static_cross_satisfaction_and_glibc_lock_and_env_preflight(
    tmp_path: Path,
) -> None:
    records_dir = tmp_path / "records"
    _write_record(
        records_dir,
        "statictool",
        [
            {
                "name": "statictool",
                "kind": "download",
                "hosts": ["linux-x64", "linux-arm64-musl"],
                "layout": {"entry_points": ["bin/s"], "paths": ["bin"]},
            },
            {
                "version": "1.0.0",
                "artifacts": {
                    "linux-x64": {
                        "url": "https://example.test/s-x64.tar.gz",
                        "sha256": _SHA_A,
                        "libc": "static",
                    },
                    "linux-arm64-musl": {
                        "url": "https://example.test/s-arm64.tar.gz",
                        "sha256": _SHA_B,
                        "libc": "static",
                    },
                },
            },
        ],
    )
    _write_record(
        records_dir,
        "glibctool",
        [
            {
                "name": "glibctool",
                "kind": "download",
                "hosts": ["linux-x64"],
                "layout": {"entry_points": ["bin/g"], "paths": ["bin"]},
            },
            {
                "version": "1.0.0",
                "artifacts": {
                    "linux-x64": {
                        "url": "https://example.test/g-1.tar.gz",
                        "sha256": _SHA_A,
                        "libc": "glibc",
                        "min_glibc": "2.17",
                    }
                },
            },
            {
                "version": "2.0.0",
                "artifacts": {
                    "linux-x64": {
                        "url": "https://example.test/g-2.tar.gz",
                        "sha256": _SHA_B,
                        "libc": "glibc",
                        "min_glibc": "2.34",
                    }
                },
            },
        ],
    )

    cat = Catalogue.of_records(records_dir)
    dep_musl = cat.deployment("statictool", "1.0.0", "linux-x64-musl")
    dep_arm_glibc = cat.deployment("statictool", "1.0.0", "linux-arm64")
    assert dep_musl.libc == "static" and dep_arm_glibc.libc == "static"
    assert cat.listed("statictool").abi_for("1.0.0", "linux-x64-musl") == (
        "static",
        "",
    )
    assert cat.listed("glibctool").deployment_digest("1.0.0", "linux-x64-musl") is None
    assert cat.listed("glibctool").abi_for("1.0.0", "linux-x64-musl") == ("", "")

    with pytest.raises(CatalogueError) as miss:
        cat.deployment("glibctool", "1.0.0", "linux-x64-musl")
    assert miss.value.code == "missing_deployment"

    # Parse core blob carries ABI metadata too.
    deps: dict[tuple[str, str, str], Deployment] = {}
    core_listed = _parse_core(
        "glibctool",
        {
            "tool": {
                "name": "glibctool",
                "kind": "download",
                "hosts": ["linux-x64"],
                "layout": {"entry_points": ["bin/g"], "paths": ["bin"]},
            },
            "versions": [
                {
                    "version": "2.0.0",
                    "hosts": {
                        "linux-x64": cat.deployment(
                            "glibctool", "2.0.0", "linux-x64"
                        ).to_json()
                    },
                }
            ],
        },
        deps,
        where="idx",
    )
    assert core_listed.abi_for("2.0.0", "linux-x64") == ("glibc", "2.34")
    assert cbor.encode({"ok": True})

    # Lock statictool across both linux-x64-musl and linux-arm64 via static peer!
    static_lock = resolve_lock(
        cat,
        [Requirement.parse("statictool")],
        hosts=("linux-x64-musl", "linux-arm64"),
    )
    assert static_lock.tools["statictool"].version == "1.0.0"

    # Lock glibctool with glibc floor picks 1.0.0 over 2.0.0.
    glibc_lock = resolve_lock(
        cat, [Requirement.parse("glibctool")], hosts=("linux-x64",), glibc="2.28"
    )
    assert glibc_lock.tools["glibctool"].version == "1.0.0"

    # Refuses when every version exceeds glibc floor, and on invalid glibc string.
    with pytest.raises(LockError, match=r"lowest required min_glibc is 2\.17"):
        resolve_lock(
            cat, [Requirement.parse("glibctool")], hosts=("linux-x64",), glibc="2.12"
        )
    with pytest.raises(LockError, match="invalid glibc"):
        resolve_lock(
            cat, [Requirement.parse("glibctool")], hosts=("linux-x64",), glibc="bad"
        )

    # Env.create() host glibc preflight rejects 2.0.0 on glibc 2.28.
    home = Home(tmp_path / "home")
    env = Env(tmp_path / ".toolroom")
    lock_2 = Lock(
        ("linux-x64",),
        {
            "glibctool": Locked(
                "2.0.0",
                {
                    "linux-x64": cat.deployment(
                        "glibctool", "2.0.0", "linux-x64"
                    ).digest()
                },
            )
        },
    )
    with pytest.raises(EnvError, match=r"requires glibc >= 2\.34, but this host has"):
        env.create(
            lock_2, cat, home=home, host="linux-x64", host_glibc="2.28", offline=True
        )
    non_strict = env.create(
        lock_2,
        cat,
        home=home,
        host="linux-x64",
        host_glibc="2.28",
        strict=False,
        offline=True,
    )
    assert non_strict[0].receipt is None
    assert "glibc >= 2.34" in non_strict[0].failure

    # CLI rejects invalid --host cleanly and rejects bad stub flags with codes.
    assert cli_main(["--host", "macos-" + "arm", "list"]) == 1
    assert cli_main(["stubs", "--add=rust"]) == 1
    assert cli_main(["stubs", "--remove=rust"]) == 1
    assert cli_main(["stubs", "--check", "--restub"]) == 1


def test_elf_and_abi_branch_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import platform
    import subprocess
    import sys

    from livery.toolroom import _elf, _record, _table

    # _elf helper edges
    assert _elf._read_cstr(b"abc", -1) == ""
    assert _elf._read_cstr(b"abc", 5) == ""
    assert _elf._read_cstr(b"abc", 2, 1) == ""
    assert _elf._pick_max_glibc(["not-a-ver", "2.28", "2.17"]) == "2.28"

    # _parse_verneed: count_limit=0, OOB table, vn_cnt=0, OOB aux, non-GLIBC aux, chained
    assert _elf._parse_verneed(b"", 0, 0, 0, 0) == []
    assert _elf._parse_verneed(b"", 0, 0, 0, 4) == []
    strtab = b"\x00libx\x00GLIBC_2.17\x00FOO_1\x00"
    vn_oob_aux = struct.pack("<HHIII", 1, 1, 1, 999, 0)
    assert _elf._parse_verneed(vn_oob_aux, 0, 0, len(strtab), 4) == []
    vn_zero_cnt = struct.pack("<HHIII", 1, 0, 1, 16, 0)
    assert _elf._parse_verneed(vn_zero_cnt, 0, 0, len(strtab), 4) == []
    # Two verneed entries chained via vn_next=32; first has non-GLIBC aux + GLIBC_2.17
    vn_first = (
        struct.pack("<HHIII", 1, 2, 1, 16, 48)
        + struct.pack("<IHHII", 0, 0, 2, 17, 16)
        + struct.pack("<IHHII", 0, 0, 2, 6, 0)
    )
    vn_second = struct.pack("<HHIII", 1, 0, 1, 16, 0)
    blob = vn_first + vn_second + strtab
    assert _elf._parse_verneed(
        blob, 0, len(vn_first) + len(vn_second), len(blob), 4
    ) == ["2.17"]

    # _parse_dynamic: unknown tag and full loop without DT_NULL
    dyn_unknown = struct.pack("<QQ", 0x1234, 42)
    assert _elf._parse_dynamic(dyn_unknown, 0, len(dyn_unknown)) == (
        [],
        None,
        None,
        None,
        0,
    )

    # inspect_elf: e_phoff=0, truncated phdr, PT_NOTE, truncated shdr, non-strtab sh_link,
    # unmapped DT_VERNEED, SHT_DYNAMIC with empty needed name & non-STRTAB link.
    assert inspect_elf(_ehdr(3, e_phoff=0, e_phnum=0)) == ElfAbi(libc="static")
    # Truncated program header table
    trunc_ph = _ehdr(3, e_phoff=64, e_phnum=2)
    assert inspect_elf(trunc_ph) == ElfAbi(libc="static")
    # Truncated section header table
    trunc_sh = _ehdr(3, e_shoff=64, e_shnum=2)
    assert inspect_elf(trunc_sh) == ElfAbi(libc="static")
    # PT_NOTE ignored, SHT_DYNAMIC with non-STRTAB sh_link, SHT_GNU_verneed non-STRTAB
    dyn_with_needed = (
        struct.pack("<QQ", 1, 0)  # DT_NEEDED -> empty string at offset 0
        + struct.pack("<QQ", 0x6FFFFFFE, 0x900000)  # unmapped DT_VERNEED
        + struct.pack("<QQ", 0x6FFFFFFF, 1)  # DT_VERNEEDNUM
        + struct.pack("<QQ", 0, 0)
    )
    dyn_off = 64 + 2 * 56
    str_off = dyn_off + len(dyn_with_needed)
    mini_str = b"\x00libz.so\x00"
    sh_off = str_off + len(mini_str)
    shdrs = (
        _shdr(0, 0, 0)
        + _shdr(6, dyn_off, len(dyn_with_needed), 0)  # SHT_DYNAMIC -> non-STRTAB
        + _shdr(3, str_off, len(mini_str))  # SHT_STRTAB
        + _shdr(0x6FFFFFFE, dyn_off, 16, 0)  # SHT_GNU_verneed -> non-STRTAB
    )
    elf_edges = (
        _ehdr(3, e_phoff=64, e_phnum=2, e_shoff=sh_off, e_shnum=4)
        + _phdr(4, 0, 0, 0)  # PT_NOTE
        + _phdr(2, dyn_off, dyn_off, len(dyn_with_needed))
        + dyn_with_needed
        + mini_str
        + shdrs
    )
    assert inspect_elf(elf_edges) == ElfAbi(libc="glibc")

    # SHT_DYNAMIC with valid SHT_STRTAB link and non-zero DT_NEEDED (empty resolves skip)
    dyn_mixed = (
        struct.pack("<QQ", 1, 0)  # resolves to "" -> skipped
        + struct.pack("<QQ", 1, 1)  # resolves to "libz.so"
        + struct.pack("<QQ", 0x6FFFFFFE, 0x900000)  # unmapped DT_VERNEED
        + struct.pack("<QQ", 0x6FFFFFFF, 1)
        + struct.pack("<QQ", 0, 0)
    )
    dyn_off2 = 64 + 2 * 56
    str_off2 = dyn_off2 + len(dyn_mixed)
    sh_off2 = str_off2 + len(mini_str)
    shdrs2 = (
        _shdr(0, 0, 0)
        + _shdr(6, dyn_off2, len(dyn_mixed), 2)
        + _shdr(3, str_off2, len(mini_str))
    )
    elf_mixed = (
        _ehdr(3, e_phoff=64, e_phnum=2, e_shoff=sh_off2, e_shnum=3)
        + _phdr(1, 0, 0, sh_off2)
        + _phdr(2, dyn_off2, dyn_off2, len(dyn_mixed))
        + dyn_mixed
        + mini_str
        + shdrs2
    )
    assert inspect_elf(elf_mixed) == ElfAbi(libc="glibc")

    # DT_STRTAB present without DT_STRSZ (strsz is None branch)
    str_off3 = 64 + 2 * 56 + 3 * 16
    dyn_no_strsz = (
        struct.pack("<QQ", 5, str_off3)
        + struct.pack("<QQ", 1, 1)
        + struct.pack("<QQ", 0, 0)
    )
    elf_no_strsz = (
        _ehdr(3, e_phoff=64, e_phnum=2)
        + _phdr(1, 0, 0, str_off3 + len(mini_str))
        + _phdr(2, 64 + 2 * 56, 64 + 2 * 56, len(dyn_no_strsz))
        + dyn_no_strsz
        + mini_str
    )
    assert inspect_elf(elf_no_strsz) == ElfAbi(libc="glibc")

    # _table.validate_table: empty glibc string is allowed.
    assert _table.validate_table({"glibc": ""}, where="t") == {"glibc": ""}

    # _catalogue.abi_for: non-Linux host with no peer.
    records_dir = tmp_path / "rec2"
    records_dir.mkdir()
    (records_dir / "onlywin.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "name": "onlywin",
                        "kind": "download",
                        "hosts": ["linux-x64"],
                        "layout": {"entry_points": ["bin/g"], "paths": ["bin"]},
                    }
                ),
                json.dumps(
                    {
                        "version": "1.0.0",
                        "artifacts": {
                            "linux-x64": {
                                "url": "https://example.test/g.tar.gz",
                                "sha256": _SHA_A,
                                "libc": "glibc",
                                "min_glibc": "2.34",
                            }
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cat2 = Catalogue.of_records(records_dir)
    assert cat2.listed("onlywin").abi_for("1.0.0", "windows-x64") == ("", "")

    # _lock.py: host with glibc ok when another host fails (line 786->762)
    with pytest.raises(LockError, match="no version has host linux-arm64"):
        resolve_lock(
            cat2,
            [Requirement.parse("onlywin")],
            hosts=("linux-x64", "linux-arm64"),
            glibc="2.34",
        )

    # _env.py: host_glibc="" skips preflight; host_glibc="2.40" passes preflight.
    home = Home(tmp_path / "home2")
    lock_ow = Lock(
        ("linux-x64",),
        {
            "onlywin": Locked(
                "1.0.0",
                {
                    "linux-x64": cat2.deployment(
                        "onlywin", "1.0.0", "linux-x64"
                    ).digest()
                },
            )
        },
    )
    res_empty = Env(tmp_path / ".e1").create(
        lock_ow,
        cat2,
        home=home,
        host="linux-x64",
        host_glibc="",
        strict=False,
        offline=True,
    )
    assert res_empty[0].receipt is None
    res_ok = Env(tmp_path / ".e2").create(
        lock_ow,
        cat2,
        home=home,
        host="linux-x64",
        host_glibc="2.40",
        strict=False,
        offline=True,
    )
    assert res_ok[0].receipt is None

    # _record.glibc_version: Linux confstr failure/non-match, missing loader, non-match.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")

    def _bad_confstr(_name: str) -> str:
        raise OSError("no confstr")

    monkeypatch.setattr(os, "confstr", None, raising=False)
    monkeypatch.setattr(Path, "exists", lambda _self: False)
    assert _record.glibc_version() == ""

    monkeypatch.setattr(os, "confstr", _bad_confstr, raising=False)
    monkeypatch.setattr(Path, "exists", lambda _self: False)
    assert _record.glibc_version() == ""

    monkeypatch.setattr(os, "confstr", lambda _name: "unknown", raising=False)
    monkeypatch.setattr(Path, "exists", lambda _self: True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess(
            [], 0, stdout="no version", stderr=""
        ),
    )
    assert _record.glibc_version() == ""
