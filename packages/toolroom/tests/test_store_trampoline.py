"""Native Windows PE32+ trampoline: payload format, dispatch, and live execution."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import platform
import struct
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from livery.toolroom import (
    Artifact,
    Home,
    Layout,
    Record,
    RecordDelta,
    Store,
    _engine,
    _trampoline,
    is_script_target,
    read_trampoline,
    write_trampoline,
)


def test_is_script_target_matches_windows_batch_suffixes() -> None:
    assert is_script_target(Path("basedpyright.cmd")) is True
    assert is_script_target(Path("TOOL.CMD")) is True
    assert is_script_target(Path("helper.bat")) is True
    assert is_script_target(Path("helper.BAT")) is True
    assert is_script_target(Path("git.exe")) is False
    assert is_script_target(Path("GIT.EXE")) is False
    assert is_script_target(Path("git")) is False


def test_format_command_prefix_quotes_target_and_args() -> None:
    target = Path(r"C:\Program Files\tool\bin\tool.exe")
    assert _trampoline.format_command_prefix(target) == f'"{target}"'
    assert (
        _trampoline.format_command_prefix(target, ("-c", 'print("hi there")'))
        == f'"{target}" -c "print(\\"hi there\\")"'
    )


def test_write_and_read_trampoline_round_trip_and_replace_existing(
    tmp_path: Path,
) -> None:
    target = tmp_path / "real" / "git.exe"
    target.parent.mkdir()
    target.write_bytes(b"real-binary")
    dest = tmp_path / "bin" / "git.exe"

    placed = write_trampoline(dest, target, ("--flag", "a b"))
    assert placed == dest
    raw = dest.read_bytes()
    assert raw[:2] == b"MZ"
    assert raw[-4:] == _trampoline.TRAILER_MAGIC
    parsed = read_trampoline(dest)
    assert parsed == (str(target), f'"{target}" --flag "a b"')

    # Overwriting an existing file or symlink replaces it cleanly without
    # modifying the previous symlink target.
    untouched = tmp_path / "untouched.bin"
    untouched.write_bytes(b"keep-me")
    link = tmp_path / "bin" / "linked.exe"
    try:
        link.symlink_to(untouched)
    except OSError:
        link.write_bytes(b"placeholder")
    write_trampoline(link, target)
    assert not link.is_symlink()
    assert untouched.read_bytes() == b"keep-me"
    assert read_trampoline(link) == (str(target), f'"{target}"')


def test_read_trampoline_rejects_invalid_and_malformed_trailers(tmp_path: Path) -> None:
    short = tmp_path / "short.exe"
    short.write_bytes(b"MZ123")
    assert read_trampoline(short) is None

    wrong_magic = tmp_path / "wrong_magic.exe"
    wrong_magic.write_bytes(b"MZ" + b"\x00" * 16 + b"NOPE")
    assert read_trampoline(wrong_magic) is None

    zero_len = tmp_path / "zero_len.exe"
    zero_len.write_bytes(b"MZ" + b"\x00" * 10 + struct.pack("<I", 0) + b"LSHM")
    assert read_trampoline(zero_len) is None

    oversized = tmp_path / "oversized.exe"
    oversized.write_bytes(b"MZ" + struct.pack("<I", 9999) + b"LSHM")
    assert read_trampoline(oversized) is None

    no_nul = tmp_path / "no_nul.exe"
    payload = b"missing-separator"
    no_nul.write_bytes(b"MZ" + payload + struct.pack("<I", len(payload)) + b"LSHM")
    assert read_trampoline(no_nul) is None

    empty_target = tmp_path / "empty_target.exe"
    payload = b"\x00prefix"
    empty_target.write_bytes(
        b"MZ" + payload + struct.pack("<I", len(payload)) + b"LSHM"
    )
    assert read_trampoline(empty_target) is None

    empty_prefix = tmp_path / "empty_prefix.exe"
    payload = b"target\x00"
    empty_prefix.write_bytes(
        b"MZ" + payload + struct.pack("<I", len(payload)) + b"LSHM"
    )
    assert read_trampoline(empty_prefix) is None

    bad_utf8 = tmp_path / "bad_utf8.exe"
    payload = b"\xff\xfe\x00prefix"
    bad_utf8.write_bytes(b"MZ" + payload + struct.pack("<I", len(payload)) + b"LSHM")
    assert read_trampoline(bad_utf8) is None


def test_engine_launcher_dispatches_trampoline_for_binaries_and_cmd_for_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    # Native binary gets an .exe trampoline and cleans any stale .cmd shim.
    stale_cmd = bin_dir / "git.cmd"
    stale_cmd.write_text("@echo off\r\n", encoding="utf-8")
    native_target = tmp_path / "store" / "git.exe"
    placed_exe = _engine._launcher(native_target, bin_dir / "git.exe")
    assert placed_exe == bin_dir / "git.exe"
    assert not stale_cmd.exists()
    assert read_trampoline(placed_exe) == (str(native_target), f'"{native_target}"')

    # Batch targets (.cmd / .bat) stay behind a .cmd wrapper, clean stale .exe,
    # and never overwrite an existing symlink's target.
    stale_exe = bin_dir / "basedpyright.exe"
    stale_exe.write_bytes(b"MZstale")
    batch_target = tmp_path / "store" / "basedpyright.cmd"
    batch_target.parent.mkdir(parents=True, exist_ok=True)
    batch_original = "@echo ORIGINAL\r\n"
    batch_target.write_text(batch_original, encoding="utf-8", newline="")
    existing_cmd = bin_dir / "basedpyright.cmd"
    existing_cmd.symlink_to(batch_target)
    placed_cmd = _engine._launcher(batch_target, existing_cmd)
    assert placed_cmd == existing_cmd
    assert not stale_exe.exists()
    assert not placed_cmd.is_symlink()
    assert placed_cmd.read_text(encoding="utf-8").startswith("@echo off")
    assert str(batch_target) in placed_cmd.read_text(encoding="utf-8")
    assert batch_target.read_bytes() == batch_original.encode("utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="executes PE32+ binary on Windows")
def test_windows_trampoline_preserves_cmd_metacharacters_and_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows, a PE32+ trampoline delivers ^, %PATH%, &, and quotes unchanged."""
    script = tmp_path / "echo_argv.py"
    script.write_text(
        "import json, sys\n"
        "if sys.argv[1:2] == ['--exit']:\n"
        "    raise SystemExit(int(sys.argv[2]))\n"
        "print(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )

    tricky = [
        "origin/x^{commit}",
        'a^b %PATH% & "quoted"',
        'keep ^%USERNAME%^ & "a\\"b"',
        "",
        "plain",
    ]

    # 1. End-to-end Store.ensure + Store.link from a zip archive with symlinks refused.
    inner_exe = write_trampoline(
        tmp_path / "stage" / "echo-tool.exe", Path(sys.executable), (str(script),)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("echo-tool-1.0.0/bin/echo-tool.exe", inner_exe.read_bytes())
    archive_bytes = buf.getvalue()
    sha = hashlib.sha256(archive_bytes).hexdigest()
    url = "https://example.invalid/echo-tool-1.0.0.zip"
    record = Record(
        "echo-tool",
        kind="download",
        hosts=("windows-x64",),
        layout=Layout(
            root="echo-tool-1.0.0",
            entry_points=("bin/echo-tool.exe",),
            paths=("bin",),
        ),
        deltas=(RecordDelta(1, "1.0.0", "", {"windows-x64": Artifact(url, sha)}),),
    )
    monkeypatch.setattr(_engine, "download", lambda _url: archive_bytes)

    def _refuse(_target: Path, _link: Path) -> None:
        raise OSError("symlinks refused here")

    monkeypatch.setattr(_engine, "symlink", _refuse)
    store = Store(Home(tmp_path / "home"), host="windows-x64")
    ensured = store.ensure(record, "1.0.0")
    (linked,) = store.link([ensured], tmp_path / "linked-bin")
    assert linked.name == "echo-tool.exe"
    assert read_trampoline(linked) is not None

    ran_linked = subprocess.run(
        [str(linked), *tricky],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran_linked.returncode == 0, ran_linked.stderr
    assert json.loads(ran_linked.stdout) == tricky

    # 2. Direct trampoline with no baked args.
    direct = write_trampoline(
        tmp_path / "bin" / "python-shim.exe", Path(sys.executable)
    )
    ran_direct = subprocess.run(
        [str(direct), str(script), *tricky],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran_direct.returncode == 0, ran_direct.stderr
    assert json.loads(ran_direct.stdout) == tricky

    # 3. No arguments passed at all.
    ran_empty = subprocess.run(
        [str(linked)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran_empty.returncode == 0, ran_empty.stderr
    assert json.loads(ran_empty.stdout) == []

    # 4. Non-zero exit code propagates unchanged.
    ran_fail = subprocess.run(
        [str(linked), "--exit", "42"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran_fail.returncode == 42


def _load_build_trampoline() -> ModuleType:
    script = Path(__file__).resolve().parents[1] / "trampoline" / "build_trampoline.py"
    spec = importlib.util.spec_from_file_location("build_trampoline", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_pe_machine_and_imports(raw: bytes) -> tuple[int, int, list[str]]:
    assert raw[:2] == b"MZ"
    (pe_off,) = struct.unpack_from("<I", raw, 0x3C)
    assert raw[pe_off : pe_off + 4] == b"PE\x00\x00"
    machine, num_sections, _ts, _sym_off, _num_syms, opt_size, _chars = (
        struct.unpack_from("<HHIIIHH", raw, pe_off + 4)
    )
    opt_off = pe_off + 24
    (magic,) = struct.unpack_from("<H", raw, opt_off)
    (import_rva, import_size) = struct.unpack_from("<II", raw, opt_off + 112 + 8)
    assert import_rva > 0 and import_size >= 20

    sections: list[tuple[int, int, int]] = []
    sec_off = opt_off + opt_size
    for idx in range(num_sections):
        _name, vsize, vaddr, raw_size, raw_ptr = struct.unpack_from(
            "<8sIIII", raw, sec_off + idx * 40
        )
        sections.append((vaddr, max(vsize, raw_size), raw_ptr))

    def _rva_to_off(rva: int) -> int:
        for vaddr, span, raw_ptr in sections:
            if vaddr <= rva < vaddr + span:
                return raw_ptr + (rva - vaddr)
        raise AssertionError(f"RVA 0x{rva:x} not mapped in any PE section")

    dlls: list[str] = []
    desc_off = _rva_to_off(import_rva)
    while True:
        ilt_rva, _ts, _fwd, name_rva, iat_rva = struct.unpack_from(
            "<IIIII", raw, desc_off
        )
        if ilt_rva == 0 and name_rva == 0 and iat_rva == 0:
            break
        name_off = _rva_to_off(name_rva)
        end = raw.index(b"\x00", name_off)
        dlls.append(raw[name_off:end].decode("ascii"))
        desc_off += 20
    return machine, magic, dlls


def _build_synthetic_coff(
    machine: int,
    text_data: bytes,
    text_relocs: list[tuple[int, int, int]],
    rdata_data: bytes,
    symbols: list[tuple[str, int, int]],
) -> bytes:
    """Build a minimal two-section COFF object (.text + .rdata) for unit tests."""
    num_sections = 2
    header_size = 20
    sec_hdr_size = 40
    text_raw_off = header_size + num_sections * sec_hdr_size
    rdata_raw_off = text_raw_off + len(text_data)
    text_reloc_off = rdata_raw_off + len(rdata_data)
    sym_off = text_reloc_off + len(text_relocs) * 10

    strtab = bytearray(4)
    sym_records = bytearray()
    for name, value, sec_num in symbols:
        enc = name.encode("ascii")
        if len(enc) <= 8:
            name_field = enc.ljust(8, b"\x00")
        else:
            offset = len(strtab)
            strtab.extend(enc + b"\x00")
            name_field = struct.pack("<II", 0, offset)
        sym_records.extend(struct.pack("<8sIhHBB", name_field, value, sec_num, 0, 2, 0))
    struct.pack_into("<I", strtab, 0, len(strtab))

    header = struct.pack(
        "<HHIIIHH", machine, num_sections, 0, sym_off, len(symbols), 0, 0
    )
    text_hdr = struct.pack(
        "<8sIIIIIIHHI",
        b".text\x00\x00\x00",
        0,
        0,
        len(text_data),
        text_raw_off,
        text_reloc_off if text_relocs else 0,
        0,
        len(text_relocs),
        0,
        0x60000020,
    )
    rdata_hdr = struct.pack(
        "<8sIIIIIIHHI",
        b".rdata\x00\x00",
        0,
        0,
        len(rdata_data),
        rdata_raw_off,
        0,
        0,
        0,
        0,
        0x40000040,
    )
    reloc_bytes = b"".join(
        struct.pack("<IIH", off, sym_idx, rtype) for off, sym_idx, rtype in text_relocs
    )
    return (
        header
        + text_hdr
        + rdata_hdr
        + text_data
        + rdata_data
        + reloc_bytes
        + bytes(sym_records)
        + bytes(strtab)
    )


@pytest.mark.parametrize(
    ("stub_name", "expected_machine"),
    [
        ("_trampoline_x64.exe", 0x8664),
        ("_trampoline_arm64.exe", 0xAA64),
    ],
)
def test_shipped_trampoline_stubs_have_valid_pe32plus_headers(
    stub_name: str, expected_machine: int
) -> None:
    stub_path = Path(_trampoline.__file__).with_name(stub_name)
    assert stub_path.is_file()
    machine, magic, dlls = _parse_pe_machine_and_imports(stub_path.read_bytes())
    assert machine == expected_machine
    assert magic == 0x020B
    assert dlls == ["KERNEL32.dll"]


@pytest.mark.parametrize(
    ("arch", "expected_machine"),
    [
        ("x64", 0x8664),
        ("windows-x64", 0x8664),
        ("amd64", 0x8664),
        ("x86_64", 0x8664),
        ("arm64", 0xAA64),
        ("windows-arm64", 0xAA64),
        ("aarch64", 0xAA64),
    ],
)
def test_write_trampoline_selects_requested_arch_and_round_trips(
    tmp_path: Path, arch: str, expected_machine: int
) -> None:
    target = tmp_path / "tool.exe"
    dest = tmp_path / f"shim-{arch}.exe"
    write_trampoline(dest, target, ("--ok",), arch=arch)
    machine, magic, dlls = _parse_pe_machine_and_imports(dest.read_bytes())
    assert machine == expected_machine
    assert magic == 0x020B
    assert dlls == ["KERNEL32.dll"]
    assert read_trampoline(dest) == (str(target), f'"{target}" --ok')


def test_write_trampoline_infers_arch_and_rejects_unknown_arch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "tool.exe"
    monkeypatch.setattr(platform, "machine", lambda: "ARM64")
    arm_dest = tmp_path / "inferred-arm.exe"
    write_trampoline(arm_dest, target)
    arm_machine, _magic, _dlls = _parse_pe_machine_and_imports(arm_dest.read_bytes())
    assert arm_machine == 0xAA64

    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    x64_dest = tmp_path / "inferred-x64.exe"
    write_trampoline(x64_dest, target)
    x64_machine, _magic, _dlls = _parse_pe_machine_and_imports(x64_dest.read_bytes())
    assert x64_machine == 0x8664

    with pytest.raises(ValueError, match="Unsupported Windows trampoline architecture"):
        write_trampoline(tmp_path / "bad.exe", target, arch="riscv64")


def test_link_pe32plus_synthetic_arm64_relocations_and_determinism() -> None:
    bt = _load_build_trampoline()

    # .text layout (placed at RVA 0x1000):
    #   0x00: adrp x0, __imp_ExitProcess   (PAGEBASE_REL21 = 0x0004)
    #   0x04: ldr  x0, [x0, #0]            (PAGEOFFSET_12L = 0x0007, scale=3)
    #   0x08: adrp x1, ro_msg              (PAGEBASE_REL21 = 0x0004)
    #   0x0c: add  x1, x1, #0              (PAGEOFFSET_12A = 0x0006)
    #   0x10: bl   helper                  (BRANCH26       = 0x0003)
    #   0x14: .long ro_msg (addend = 4)    (ADDR32NB       = 0x0002)
    #   0x18: ret (helper)
    # .rdata layout (placed at RVA 0x2000):
    #   0x00..0x0f: b"0123456789abcdef"
    #   0x10..0x1f: b"hello\x00" padded to 16 bytes (ro_msg at RVA 0x2010)
    #   0x20..0x27: IAT[0] = __imp_ExitProcess (RVA 0x2020)
    text_data = struct.pack(
        "<7I",
        0x90000000,  # adrp x0, #0
        0xF9400000,  # ldr  x0, [x0, #0]  (size=3 => scale=3)
        0x90000001,  # adrp x1, #0
        0x91000021,  # add  x1, x1, #0
        0x94000000,  # bl   #0
        0x00000004,  # ADDR32NB addend = 4
        0xD65F03C0,  # ret
    )
    rdata_data = b"0123456789abcdef" + b"hello\x00".ljust(16, b"\x00")
    symbols = [
        ("mainCRTStartup", 0x00, 1),
        ("helper", 0x18, 1),
        ("ro_msg", 0x10, 2),
        ("__imp_ExitProcess", 0x00, 0),
    ]
    relocs = [
        (0x00, 3, bt.IMAGE_REL_ARM64_PAGEBASE_REL21),
        (0x04, 3, bt.IMAGE_REL_ARM64_PAGEOFFSET_12L),
        (0x08, 2, bt.IMAGE_REL_ARM64_PAGEBASE_REL21),
        (0x0C, 2, bt.IMAGE_REL_ARM64_PAGEOFFSET_12A),
        (0x10, 1, bt.IMAGE_REL_ARM64_BRANCH26),
        (0x14, 2, bt.IMAGE_REL_ARM64_ADDR32NB),
    ]
    coff = _build_synthetic_coff(
        bt.MACHINE_ARM64, text_data, relocs, rdata_data, symbols
    )

    image_a = bt.link_pe32plus(coff, arch="arm64")
    image_b = bt.link_pe32plus(coff, arch="arm64")
    assert image_a == image_b

    machine, magic, dlls = _parse_pe_machine_and_imports(image_a)
    assert machine == 0xAA64
    assert magic == 0x020B
    assert dlls == ["KERNEL32.dll"]

    text_off = bt.FILE_ALIGNMENT
    insns = struct.unpack_from("<7I", image_a, text_off)

    def _decode_adrp_pages(insn: int) -> int:
        immlo = (insn >> 29) & 0x3
        immhi = (insn >> 5) & 0x7FFFF
        val = (immhi << 2) | immlo
        if val & (1 << 20):
            val -= 1 << 21
        return val

    # adrp x0 -> page 0x2000 from page 0x1000 => +1 page
    assert (insns[0] & 0x9F00001F) == 0x90000000
    assert _decode_adrp_pages(insns[0]) == 1
    # ldr x0, [x0, #0x20] => scaled imm12 = 0x20 >> 3 = 4
    assert (insns[1] & 0xFFC003FF) == 0xF9400000
    assert ((insns[1] >> 10) & 0xFFF) == (0x20 >> 3)
    # adrp x1 -> page 0x2000 from page 0x1000 => +1 page
    assert (insns[2] & 0x9F00001F) == 0x90000001
    assert _decode_adrp_pages(insns[2]) == 1
    # add x1, x1, #0x10 => imm12 = 0x10
    assert (insns[3] & 0xFFC003FF) == 0x91000021
    assert ((insns[3] >> 10) & 0xFFF) == 0x10
    # bl helper: 0x1010 -> 0x1018 => +8 bytes => +2 words
    assert (insns[4] & 0xFC000000) == 0x94000000
    assert (insns[4] & 0x03FFFFFF) == 2
    # ADDR32NB: ro_msg (0x2010) + addend (4) = 0x2014
    assert insns[5] == 0x2014
    # ret preserved verbatim
    assert insns[6] == 0xD65F03C0

    # Unaligned PAGEOFFSET_12L (offset 0x10, SIMD 128-bit q-register scale 4 -> aligned ok;
    # offset 0x04, x-register scale 3 -> rejected).
    bad_ldr_text = struct.pack("<I", 0xF9400000)
    bad_coff = _build_synthetic_coff(
        bt.MACHINE_ARM64,
        bad_ldr_text,
        [(0x00, 1, bt.IMAGE_REL_ARM64_PAGEOFFSET_12L)],
        b"0123abcd",
        [("mainCRTStartup", 0x00, 1), ("misaligned", 0x04, 2)],
    )
    with pytest.raises(ValueError, match="Unaligned ARM64 PAGEOFFSET_12L"):
        bt.link_pe32plus(bad_coff, arch="arm64")

    # Unaligned BRANCH26 target raises ValueError.
    bad_br_coff = _build_synthetic_coff(
        bt.MACHINE_ARM64,
        struct.pack("<I", 0x94000000),
        [(0x00, 1, bt.IMAGE_REL_ARM64_BRANCH26)],
        b"0123",
        [("mainCRTStartup", 0x00, 1), ("odd", 0x02, 1)],
    )
    with pytest.raises(ValueError, match="Unaligned ARM64 BRANCH26"):
        bt.link_pe32plus(bad_br_coff, arch="arm64")

    # 128-bit SIMD ldr q (V=1 bit 26, opc[1]=1 bit 23 => scale=4) encodes offset >> 4.
    q_coff = _build_synthetic_coff(
        bt.MACHINE_ARM64,
        struct.pack("<I", 0x3DC00000),
        [(0x00, 1, bt.IMAGE_REL_ARM64_PAGEOFFSET_12L)],
        b"\x00" * 0x20,
        [("mainCRTStartup", 0x00, 1), ("qdata", 0x10, 2)],
    )
    q_img = bt.link_pe32plus(q_coff, arch="arm64")
    (q_insn,) = struct.unpack_from("<I", q_img, text_off)
    assert ((q_insn >> 10) & 0xFFF) == (0x10 >> 4)
