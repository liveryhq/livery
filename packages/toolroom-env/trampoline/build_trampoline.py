"""Compile ``trampoline.c`` to a deterministic PE32+ x86_64 Windows executable.

Uses ``clang --target=x86_64-pc-windows-msvc`` to compile ``trampoline.c``
into a single AMD64 COFF object file and links its ``.text`` and ``.rdata``
sections directly against ``KERNEL32.dll`` into a zero-CRT console executable
at ``../src/livery/toolroom/store/_trampoline_x64.exe``.
"""

from __future__ import annotations

import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

SECTION_ALIGNMENT = 0x1000
FILE_ALIGNMENT = 0x200
IMAGE_BASE = 0x140000000
IMAGE_REL_AMD64_ADDR32NB = 0x0003
IMAGE_REL_AMD64_REL32 = 0x0004
IMAGE_REL_AMD64_REL32_5 = 0x0009


def _align(value: int, alignment: int) -> int:
    return (value + alignment - 1) & ~(alignment - 1)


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


def _parse_coff(raw: bytes) -> tuple[list[_CoffSection], dict[int, _CoffSymbol]]:
    machine, num_sections, _ts, sym_off, num_syms, opt_size, _chars = (
        struct.unpack_from("<HHIIIHH", raw, 0)
    )
    if machine != 0x8664:
        raise ValueError(f"Expected AMD64 COFF (0x8664), got 0x{machine:04x}")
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


def link_pe32plus(coff_bytes: bytes, entry_name: str = "mainCRTStartup") -> bytes:
    """Link an AMD64 COFF object's code and read-only data into a PE32+ executable."""
    sections, symbols = _parse_coff(coff_bytes)
    code_secs = [s for s in sections if s.name.startswith(".text") and s.data]
    ro_secs = [s for s in sections if s.name.startswith(".rdata") and s.data]
    sec_by_idx = {s.index: s for s in sections}

    text_rva = SECTION_ALIGNMENT
    text_buf = bytearray()
    for sec in code_secs:
        pad = _align(len(text_buf), 16) - len(text_buf)
        text_buf.extend(b"\xcc" * pad)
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

    for sec in (*code_secs, *ro_secs):
        buf = text_buf if sec in code_secs else rdata_buf
        base_rva = text_rva if sec in code_secs else rdata_rva
        for rel_off, sym_idx, rtype in sec.relocs:
            sym = symbols[sym_idx]
            target_rva = _sym_rva(sym)
            buf_off = (sec.rva - base_rva) + rel_off
            patch_rva = sec.rva + rel_off
            addend = struct.unpack_from("<i", buf, buf_off)[0]
            if IMAGE_REL_AMD64_REL32 <= rtype <= IMAGE_REL_AMD64_REL32_5:
                extra = rtype - IMAGE_REL_AMD64_REL32
                disp = target_rva - (patch_rva + 4 + extra) + addend
                struct.pack_into("<i", buf, buf_off, disp)
            elif rtype == IMAGE_REL_AMD64_ADDR32NB:
                struct.pack_into("<I", buf, buf_off, target_rva + addend)
            else:
                raise ValueError(f"Unsupported COFF relocation type 0x{rtype:x}")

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
        0x8664,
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


def build(src: Path, dst: Path) -> bytes:
    """Compile *src* with ``clang`` and write the linked PE32+ executable to *dst*."""
    clang = shutil.which("clang") or "/usr/bin/clang"
    with tempfile.TemporaryDirectory() as tmp:
        obj = Path(tmp) / "trampoline.obj"
        subprocess.run(
            [
                clang,
                "--target=x86_64-pc-windows-msvc",
                "-Os",
                "-ffreestanding",
                "-fno-builtin",
                "-fno-stack-protector",
                "-mno-stack-arg-probe",
                "-fno-asynchronous-unwind-tables",
                "-fno-unwind-tables",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-c",
                str(src),
                "-o",
                str(obj),
            ],
            check=True,
        )
        exe = link_pe32plus(obj.read_bytes())
    dst.write_bytes(exe)
    return exe


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    out_path = (
        here.parent / "src" / "livery" / "toolroom" / "store" / "_trampoline_x64.exe"
    )
    out = build(here / "trampoline.c", out_path)
    print(f"Built {len(out)} bytes -> {out_path}")
