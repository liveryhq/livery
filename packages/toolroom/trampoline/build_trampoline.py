"""Compile ``trampoline.c`` to deterministic PE32+ Windows executables.

Uses ``clang`` targeting ``x86_64-pc-windows-msvc`` or
``aarch64-pc-windows-msvc`` to compile ``trampoline.c`` into a single COFF
object file and links its ``.text`` and ``.rdata`` sections directly against
``KERNEL32.dll`` into a zero-CRT console executable at
``../src/livery/toolroom/_trampoline_x64.exe`` or
``../src/livery/toolroom/_trampoline_arm64.exe``.
"""

from __future__ import annotations

import argparse
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Arch = Literal["x64", "arm64"]

SECTION_ALIGNMENT = 0x1000
FILE_ALIGNMENT = 0x200
IMAGE_BASE = 0x140000000

MACHINE_AMD64 = 0x8664
MACHINE_ARM64 = 0xAA64

IMAGE_REL_AMD64_ADDR32NB = 0x0003
IMAGE_REL_AMD64_REL32 = 0x0004
IMAGE_REL_AMD64_REL32_5 = 0x0009

IMAGE_REL_ARM64_ADDR32NB = 0x0002
IMAGE_REL_ARM64_BRANCH26 = 0x0003
IMAGE_REL_ARM64_PAGEBASE_REL21 = 0x0004
IMAGE_REL_ARM64_PAGEOFFSET_12A = 0x0006
IMAGE_REL_ARM64_PAGEOFFSET_12L = 0x0007

_ARM64_BRK0 = b"\x00\x00\x20\xd4"
_HOMEBREW_CLANG = Path("/opt/homebrew/opt/llvm/bin/clang")

_ARCH_CONFIG: dict[Arch, tuple[str, int, str]] = {
    "x64": ("x86_64-pc-windows-msvc", MACHINE_AMD64, "_trampoline_x64.exe"),
    "arm64": ("aarch64-pc-windows-msvc", MACHINE_ARM64, "_trampoline_arm64.exe"),
}


def _align(value: int, alignment: int) -> int:
    return (value + alignment - 1) & ~(alignment - 1)


def _pad_text_section(text_buf: bytearray, arch: Arch) -> None:
    if arch == "arm64":
        to_four = _align(len(text_buf), 4) - len(text_buf)
        text_buf.extend(b"\x00" * to_four)
        rem = _align(len(text_buf), 16) - len(text_buf)
        text_buf.extend(_ARM64_BRK0 * (rem // 4))
    else:
        pad = _align(len(text_buf), 16) - len(text_buf)
        text_buf.extend(b"\xcc" * pad)


def _apply_amd64_reloc(
    buf: bytearray, buf_off: int, patch_rva: int, target_rva: int, rtype: int
) -> None:
    addend = struct.unpack_from("<i", buf, buf_off)[0]
    if IMAGE_REL_AMD64_REL32 <= rtype <= IMAGE_REL_AMD64_REL32_5:
        extra = rtype - IMAGE_REL_AMD64_REL32
        disp = target_rva - (patch_rva + 4 + extra) + addend
        struct.pack_into("<i", buf, buf_off, disp)
    elif rtype == IMAGE_REL_AMD64_ADDR32NB:
        struct.pack_into("<I", buf, buf_off, (target_rva + addend) & 0xFFFFFFFF)
    else:
        raise ValueError(f"Unsupported AMD64 COFF relocation type 0x{rtype:x}")


def _apply_arm64_reloc(
    buf: bytearray, buf_off: int, patch_rva: int, target_rva: int, rtype: int
) -> None:
    if rtype == IMAGE_REL_ARM64_ADDR32NB:
        addend = struct.unpack_from("<i", buf, buf_off)[0]
        struct.pack_into("<I", buf, buf_off, (target_rva + addend) & 0xFFFFFFFF)
    elif rtype == IMAGE_REL_ARM64_BRANCH26:
        diff = target_rva - patch_rva
        if diff & 3:
            raise ValueError(
                f"Unaligned ARM64 BRANCH26 target delta: 0x{diff:x} "
                f"(patch 0x{patch_rva:x} -> target 0x{target_rva:x})"
            )
        imm26 = diff >> 2
        if not (-(1 << 25) <= imm26 < (1 << 25)):
            raise ValueError(
                f"ARM64 BRANCH26 target out of range: {imm26} words "
                f"(patch 0x{patch_rva:x} -> target 0x{target_rva:x})"
            )
        insn = struct.unpack_from("<I", buf, buf_off)[0]
        patched = (insn & 0xFC000000) | (imm26 & 0x03FFFFFF)
        struct.pack_into("<I", buf, buf_off, patched)
    elif rtype == IMAGE_REL_ARM64_PAGEBASE_REL21:
        page_delta = ((target_rva & ~0xFFF) - (patch_rva & ~0xFFF)) >> 12
        if not (-(1 << 20) <= page_delta < (1 << 20)):
            raise ValueError(
                f"ARM64 PAGEBASE_REL21 target out of range: {page_delta} pages"
            )
        immlo = page_delta & 0x3
        immhi = (page_delta >> 2) & 0x7FFFF
        insn = struct.unpack_from("<I", buf, buf_off)[0]
        patched = (insn & ~0x60FFFFE0) | (immlo << 29) | (immhi << 5)
        struct.pack_into("<I", buf, buf_off, patched)
    elif rtype == IMAGE_REL_ARM64_PAGEOFFSET_12A:
        page_off = target_rva & 0xFFF
        insn = struct.unpack_from("<I", buf, buf_off)[0]
        patched = (insn & ~0x003FFC00) | (page_off << 10)
        struct.pack_into("<I", buf, buf_off, patched)
    elif rtype == IMAGE_REL_ARM64_PAGEOFFSET_12L:
        insn = struct.unpack_from("<I", buf, buf_off)[0]
        scale = 4 if ((insn >> 26) & 1) and ((insn >> 23) & 1) else ((insn >> 30) & 3)
        page_off = target_rva & 0xFFF
        if page_off & ((1 << scale) - 1):
            raise ValueError(
                f"Unaligned ARM64 PAGEOFFSET_12L offset 0x{page_off:x} "
                f"for scale {scale}"
            )
        scaled = page_off >> scale
        patched = (insn & ~0x003FFC00) | (scaled << 10)
        struct.pack_into("<I", buf, buf_off, patched)
    else:
        raise ValueError(f"Unsupported ARM64 COFF relocation type 0x{rtype:x}")


@dataclass
class _CoffSection:
    index: int
    name: str
    data: bytearray
    relocs: list[tuple[int, int, int]]
    characteristics: int
    rva: int = 0


@dataclass
class _CoffSymbol:
    name: str
    value: int
    section_num: int
    storage_class: int


def _parse_coff(
    raw: bytes, expected_machine: int = MACHINE_AMD64
) -> tuple[list[_CoffSection], dict[int, _CoffSymbol]]:
    machine, num_sections, _ts, sym_off, num_syms, opt_size, _chars = (
        struct.unpack_from("<HHIIIHH", raw, 0)
    )
    if machine != expected_machine:
        raise ValueError(
            f"Expected COFF machine 0x{expected_machine:04x}, got 0x{machine:04x}"
        )
    strtab_off = sym_off + num_syms * 18
    strtab_size = struct.unpack_from("<I", raw, strtab_off)[0]
    strtab = raw[strtab_off : strtab_off + strtab_size]

    def _read_name(field: bytes) -> str:
        zero, offset = struct.unpack_from("<II", field, 0)
        if zero == 0:
            end = strtab.index(b"\x00", offset)
            return strtab[offset:end].decode("ascii")
        return field.rstrip(b"\x00").decode("ascii")

    sections: list[_CoffSection] = []
    sec_pos = 20 + opt_size
    for idx in range(1, num_sections + 1):
        (
            name_b,
            _vsize,
            _vaddr,
            raw_size,
            raw_ptr,
            reloc_ptr,
            _line_ptr,
            num_relocs,
            _num_lines,
            chars,
        ) = struct.unpack_from("<8sIIIIIIHHI", raw, sec_pos)
        sec_pos += 40
        name = _read_name(name_b)
        data = bytearray(raw[raw_ptr : raw_ptr + raw_size]) if raw_ptr else bytearray()
        relocs: list[tuple[int, int, int]] = []
        rpos = reloc_ptr
        for _ in range(num_relocs):
            r_vaddr, r_sym, r_type = struct.unpack_from("<IIH", raw, rpos)
            rpos += 10
            relocs.append((r_vaddr, r_sym, r_type))
        sections.append(_CoffSection(idx, name, data, relocs, chars))

    symbols: dict[int, _CoffSymbol] = {}
    i = 0
    while i < num_syms:
        pos = sym_off + i * 18
        name_b, value, sec_num, _sym_type, storage_class, num_aux = struct.unpack_from(
            "<8sIhHBB", raw, pos
        )
        symbols[i] = _CoffSymbol(_read_name(name_b), value, sec_num, storage_class)
        i += 1 + num_aux

    return sections, symbols


def link_pe32plus(
    coff_bytes: bytes,
    entry_name: str = "mainCRTStartup",
    arch: Arch = "x64",
) -> bytes:
    """Link an AMD64 or ARM64 COFF object's code and read-only data into PE32+."""
    if arch not in _ARCH_CONFIG:
        raise ValueError(f"Unsupported architecture: {arch!r}")
    _triple, machine, _filename = _ARCH_CONFIG[arch]

    sections, symbols = _parse_coff(coff_bytes, expected_machine=machine)
    code_secs = [s for s in sections if s.name.startswith(".text") and s.data]
    ro_secs = [s for s in sections if s.name.startswith(".rdata") and s.data]
    sec_by_idx = {s.index: s for s in sections}

    text_rva = SECTION_ALIGNMENT
    text_buf = bytearray()
    for sec in code_secs:
        _pad_text_section(text_buf, arch)
        sec.rva = text_rva + len(text_buf)
        text_buf.extend(sec.data)

    rdata_rva = _align(text_rva + max(len(text_buf), 1), SECTION_ALIGNMENT)
    rdata_buf = bytearray()
    for sec in ro_secs:
        pad = _align(len(rdata_buf), 16) - len(rdata_buf)
        rdata_buf.extend(b"\x00" * pad)
        sec.rva = rdata_rva + len(rdata_buf)
        rdata_buf.extend(sec.data)

    imports: list[str] = []
    seen_imports: set[str] = set()
    for sec in (*code_secs, *ro_secs):
        for _off, sym_idx, _rtype in sec.relocs:
            sym = symbols[sym_idx]
            if sym.section_num == 0 and sym.name.startswith("__imp_"):
                fn = sym.name.removeprefix("__imp_")
                if fn not in seen_imports:
                    seen_imports.add(fn)
                    imports.append(fn)
    imports.sort()

    rdata_buf.extend(b"\x00" * (_align(len(rdata_buf), 8) - len(rdata_buf)))
    iat_off = len(rdata_buf)
    iat_rva = rdata_rva + iat_off
    iat_size = (len(imports) + 1) * 8
    rdata_buf.extend(b"\x00" * iat_size)

    ilt_off = len(rdata_buf)
    ilt_rva = rdata_rva + ilt_off
    rdata_buf.extend(b"\x00" * iat_size)

    idata_off = len(rdata_buf)
    idata_rva = rdata_rva + idata_off
    rdata_buf.extend(b"\x00" * 40)

    dll_name_rva = rdata_rva + len(rdata_buf)
    rdata_buf.extend(b"KERNEL32.dll\x00")
    if len(rdata_buf) % 2:
        rdata_buf.append(0)

    imp_slot_rva: dict[str, int] = {}
    for idx, fn in enumerate(imports):
        if len(rdata_buf) % 2:
            rdata_buf.append(0)
        hn_rva = rdata_rva + len(rdata_buf)
        rdata_buf.extend(struct.pack("<H", 0))
        rdata_buf.extend(fn.encode("ascii") + b"\x00")
        struct.pack_into("<Q", rdata_buf, ilt_off + idx * 8, hn_rva)
        struct.pack_into("<Q", rdata_buf, iat_off + idx * 8, hn_rva)
        imp_slot_rva[f"__imp_{fn}"] = iat_rva + idx * 8

    struct.pack_into(
        "<IIIII", rdata_buf, idata_off, ilt_rva, 0, 0, dll_name_rva, iat_rva
    )

    def _sym_rva(sym: _CoffSymbol) -> int:
        if sym.section_num == 0:
            if sym.name in imp_slot_rva:
                return imp_slot_rva[sym.name]
            raise ValueError(f"Unresolved external symbol: {sym.name}")
        target_sec = sec_by_idx[sym.section_num]
        if target_sec.rva == 0:
            raise ValueError(
                f"Symbol {sym.name!r} in unplaced section {target_sec.name!r}"
            )
        return target_sec.rva + sym.value

    apply_reloc = _apply_arm64_reloc if arch == "arm64" else _apply_amd64_reloc
    for sec in (*code_secs, *ro_secs):
        buf = text_buf if sec in code_secs else rdata_buf
        base_rva = text_rva if sec in code_secs else rdata_rva
        for rel_off, sym_idx, rtype in sec.relocs:
            sym = symbols[sym_idx]
            target_rva = _sym_rva(sym)
            buf_off = (sec.rva - base_rva) + rel_off
            patch_rva = sec.rva + rel_off
            apply_reloc(buf, buf_off, patch_rva, target_rva, rtype)

    entry_rva = 0
    for sym in symbols.values():
        if sym.name == entry_name and sym.section_num > 0:
            entry_rva = _sym_rva(sym)
            break
    if entry_rva == 0:
        raise ValueError(f"Entry symbol {entry_name!r} not found")

    dos_header = bytearray(0x80)
    dos_header[0:2] = b"MZ"
    struct.pack_into("<I", dos_header, 0x3C, 0x80)

    pe_sig = b"PE\x00\x00"
    coff_header = struct.pack(
        "<HHIIIHH",
        machine,
        2,
        0,
        0,
        0,
        240,
        0x0022,
    )

    text_raw_size = _align(len(text_buf), FILE_ALIGNMENT)
    rdata_raw_size = _align(len(rdata_buf), FILE_ALIGNMENT)
    size_of_headers = FILE_ALIGNMENT
    text_raw_ptr = size_of_headers
    rdata_raw_ptr = text_raw_ptr + text_raw_size
    size_of_image = _align(rdata_rva + max(len(rdata_buf), 1), SECTION_ALIGNMENT)

    opt_header = bytearray(240)
    struct.pack_into(
        "<HBBIIIIIQIIHHHHHHIIIIHHQQQQII",
        opt_header,
        0,
        0x020B,
        14,
        0,
        text_raw_size,
        rdata_raw_size,
        0,
        entry_rva,
        text_rva,
        IMAGE_BASE,
        SECTION_ALIGNMENT,
        FILE_ALIGNMENT,
        6,
        0,
        0,
        0,
        6,
        0,
        0,
        size_of_image,
        size_of_headers,
        0,
        3,
        0x8100,
        0x100000,
        0x1000,
        0x100000,
        0x1000,
        0,
        16,
    )
    struct.pack_into("<II", opt_header, 112 + 1 * 8, idata_rva, 40)
    struct.pack_into("<II", opt_header, 112 + 12 * 8, iat_rva, iat_size)

    def _sec_hdr(
        name: bytes, vsize: int, vaddr: int, raw_size: int, raw_ptr: int, chars: int
    ) -> bytes:
        return struct.pack(
            "<8sIIIIIIHHI", name, vsize, vaddr, raw_size, raw_ptr, 0, 0, 0, 0, chars
        )

    sec_headers = _sec_hdr(
        b".text\x00\x00\x00",
        len(text_buf),
        text_rva,
        text_raw_size,
        text_raw_ptr,
        0x60000020,
    ) + _sec_hdr(
        b".rdata\x00\x00",
        len(rdata_buf),
        rdata_rva,
        rdata_raw_size,
        rdata_raw_ptr,
        0x40000040,
    )

    headers = bytes(dos_header) + pe_sig + coff_header + bytes(opt_header) + sec_headers
    if len(headers) > size_of_headers:
        raise ValueError(f"PE headers exceed {size_of_headers} bytes")
    image = bytearray()
    image.extend(headers)
    image.extend(b"\x00" * (size_of_headers - len(headers)))
    image.extend(text_buf)
    image.extend(b"\x00" * (text_raw_size - len(text_buf)))
    image.extend(rdata_buf)
    image.extend(b"\x00" * (rdata_raw_size - len(rdata_buf)))
    return bytes(image)


def _find_clang() -> str:
    if _HOMEBREW_CLANG.is_file():
        return str(_HOMEBREW_CLANG)
    return shutil.which("clang") or "/usr/bin/clang"


def build(src: Path, dst: Path, arch: Arch = "x64") -> bytes:
    """Compile *src* with ``clang`` and write the linked PE32+ executable to *dst*."""
    if arch not in _ARCH_CONFIG:
        raise ValueError(f"Unsupported architecture: {arch!r}")
    triple, _machine, _filename = _ARCH_CONFIG[arch]
    clang = _find_clang()
    cmd = [
        clang,
        f"--target={triple}",
        "-Os",
        "-ffreestanding",
        "-fno-builtin",
        "-fno-stack-protector",
    ]
    if arch == "x64":
        cmd.append("-mno-stack-arg-probe")
    cmd.extend(
        [
            "-fno-asynchronous-unwind-tables",
            "-fno-unwind-tables",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-c",
            str(src),
            "-o",
        ]
    )
    with tempfile.TemporaryDirectory() as tmp:
        obj = Path(tmp) / "trampoline.obj"
        cmd.append(str(obj))
        subprocess.run(cmd, check=True)
        exe = link_pe32plus(obj.read_bytes(), arch=arch)
    dst.write_bytes(exe)
    return exe


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and build the requested trampoline executable(s)."""
    parser = argparse.ArgumentParser(
        description="Build Windows PE32+ trampoline executable(s) from trampoline.c."
    )
    parser.add_argument(
        "--arch",
        choices=("x64", "arm64", "all"),
        default="all",
        help="Target architecture to build (default: all).",
    )
    args = parser.parse_args(argv)
    here = Path(__file__).resolve().parent
    src = here / "trampoline.c"
    out_dir = here.parent / "src" / "livery" / "toolroom"
    targets: tuple[Arch, ...] = ("x64", "arm64") if args.arch == "all" else (args.arch,)
    for arch in targets:
        _triple, _machine, filename = _ARCH_CONFIG[arch]
        out_path = out_dir / filename
        out = build(src, out_path, arch=arch)
        print(f"Built {arch} {len(out)} bytes -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
