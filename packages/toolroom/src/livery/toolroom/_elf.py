"""Pure-stdlib 64-bit little-endian ELF ABI inspection.

Classifies executable and shared-object binaries into ``"static"``,
``"glibc"``, or ``"musl"`` and extracts the highest ``GLIBC_*`` symbol
version requirement from ``.gnu.version_r`` / ``DT_VERNEED`` so the
registry records ABI metadata automatically on ingest without running
the binary.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

LIBCS: tuple[str, ...] = ("static", "glibc", "musl")
"""Closed set of Linux ABI classifications recorded on Linux artifacts."""

_ELF_MAGIC = b"\x7fELF"
_ELFCLASS64 = 2
_ELFDATA2LSB = 1
_ET_EXEC = 2
_ET_DYN = 3

_PT_LOAD = 1
_PT_DYNAMIC = 2
_PT_INTERP = 3

_SHT_STRTAB = 3
_SHT_DYNAMIC = 6
_SHT_GNU_VERNEED = 0x6FFFFFFE

_DT_NULL = 0
_DT_NEEDED = 1
_DT_STRTAB = 5
_DT_STRSZ = 10
_DT_VERNEED = 0x6FFFFFFE
_DT_VERNEEDNUM = 0x6FFFFFFF

_MAX_VERNEED_ENTRIES = 4096
_MAX_VERNAUX_ENTRIES = 4096
_MAX_DYNAMIC_ENTRIES = 4096


@dataclass(frozen=True)
class ElfAbi:
    """ABI metadata extracted from a 64-bit little-endian ELF binary.

    Attributes:
        libc: Closed ABI label: ``"static"``, ``"glibc"``, or ``"musl"``.
        interpreter: Value of ``PT_INTERP`` with trailing NUL stripped, or empty
            for static binaries.
        min_glibc: Highest required ``GLIBC_X.Y[.Z]`` version string for
            ``libc == "glibc"``, or empty otherwise.
    """

    libc: Literal["static", "glibc", "musl"]
    interpreter: str = ""
    min_glibc: str = ""


def _version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in version.split("."):
        if not (piece.isascii() and piece.isdigit()):
            return ()
        parts.append(int(piece))
    return tuple(parts)


def _is_glibc_numeric(version: str) -> bool:
    return bool(version) and bool(_version_tuple(version))


def _read_cstr(data: bytes, start: int, end: int | None = None) -> str:
    if start < 0 or start >= len(data):
        return ""
    limit = len(data) if end is None else min(end, len(data))
    if start >= limit:
        return ""
    nul = data.find(b"\x00", start, limit)
    stop = limit if nul == -1 else nul
    return data[start:stop].decode("utf-8", errors="replace")


def _vaddr_to_offset(
    segments: list[tuple[int, int, int, int]], vaddr: int
) -> int | None:
    for p_vaddr, _p_memsz, p_offset, p_filesz in segments:
        if p_vaddr <= vaddr < p_vaddr + p_filesz:
            return p_offset + (vaddr - p_vaddr)
    return None


def _parse_verneed(
    data: bytes,
    table_offset: int,
    strtab_offset: int,
    strtab_end: int,
    count_limit: int,
) -> list[str]:
    versions: list[str] = []
    offset = table_offset
    seen_vn: set[int] = set()
    entries = 0
    while entries < min(count_limit, _MAX_VERNEED_ENTRIES):
        if offset < 0 or offset + 16 > len(data) or offset in seen_vn:
            break
        seen_vn.add(offset)
        entries += 1
        _vn_version, vn_cnt, _vn_file, vn_aux, vn_next = struct.unpack_from(
            "<HHIII", data, offset
        )
        aux_offset = offset + vn_aux
        seen_aux: set[int] = set()
        for _ in range(min(vn_cnt, _MAX_VERNAUX_ENTRIES)):
            if aux_offset < 0 or aux_offset + 16 > len(data) or aux_offset in seen_aux:
                break
            seen_aux.add(aux_offset)
            _hash, _flags, _other, vna_name, vna_next = struct.unpack_from(
                "<IIHHI", data, aux_offset
            )
            name = _read_cstr(data, strtab_offset + vna_name, strtab_end)
            if name.startswith("GLIBC_"):
                ver = name[6:]
                if _is_glibc_numeric(ver):
                    versions.append(ver)
            if vna_next == 0:
                break
            aux_offset += vna_next
        if vn_next == 0:
            break
        offset += vn_next
    return versions


def _pick_max_glibc(versions: list[str]) -> str:
    best = ""
    best_key: tuple[int, ...] = ()
    for ver in versions:
        key = _version_tuple(ver)
        if not key:
            continue
        padded_len = max(len(key), len(best_key))
        k_pad = (*key, *(0,) * (padded_len - len(key)))
        b_pad = (*best_key, *(0,) * (padded_len - len(best_key)))
        if not best or k_pad > b_pad:
            best = ver
            best_key = key
    return best


def _parse_dynamic(
    data: bytes, dyn_offset: int, dyn_size: int
) -> tuple[list[int], int | None, int | None, int | None, int]:
    needed: list[int] = []
    strtab_va: int | None = None
    strsz: int | None = None
    verneed_va: int | None = None
    verneed_num = 0
    end = min(len(data), dyn_offset + dyn_size)
    pos = dyn_offset
    seen = 0
    while pos + 16 <= end and seen < _MAX_DYNAMIC_ENTRIES:
        d_tag, d_val = struct.unpack_from("<QQ", data, pos)
        pos += 16
        seen += 1
        if d_tag == _DT_NULL:
            break
        if d_tag == _DT_NEEDED:
            needed.append(d_val)
        elif d_tag == _DT_STRTAB:
            strtab_va = d_val
        elif d_tag == _DT_STRSZ:
            strsz = d_val
        elif d_tag == _DT_VERNEED:
            verneed_va = d_val
        elif d_tag == _DT_VERNEEDNUM:
            verneed_num = d_val
    return needed, strtab_va, strsz, verneed_va, verneed_num


def inspect_elf(source: Path | bytes) -> ElfAbi | None:
    """Inspect a 64-bit little-endian ELF executable or shared object.

    Accepts a filesystem path or raw bytes. Returns ``None`` for non-ELF
    inputs (including ``#!`` wrapper scripts, Mach-O, PE, relocatable
    object files, 32-bit/big-endian ELFs, or truncated headers).

    Any 64-bit ELF with no ``PT_INTERP`` and zero ``DT_NEEDED`` entries
    (including Rust ``*-unknown-linux-musl`` ``ET_DYN`` static-PIE binaries
    that carry ``PT_DYNAMIC`` for relocations) is classified as ``"static"``.
    """
    if isinstance(source, Path):
        try:
            data = source.read_bytes()
        except OSError:
            return None
    else:
        data = source

    if len(data) < 64 or data[:4] != _ELF_MAGIC:
        return None
    if data[4] != _ELFCLASS64 or data[5] != _ELFDATA2LSB:
        return None

    (
        e_type,
        _e_machine,
        _e_version,
        _e_entry,
        e_phoff,
        e_shoff,
        _e_flags,
        _e_ehsize,
        e_phentsize,
        e_phnum,
        e_shentsize,
        e_shnum,
        _e_shstrndx,
    ) = struct.unpack_from("<HHIQQQIHHHHHH", data, 16)

    if e_type not in (_ET_EXEC, _ET_DYN):
        return None

    interpreter = ""
    load_segments: list[tuple[int, int, int, int]] = []
    dyn_ranges: list[tuple[int, int]] = []

    if e_phoff > 0 and e_phentsize >= 56 and e_phnum > 0:
        for idx in range(e_phnum):
            ph_off = e_phoff + idx * e_phentsize
            if ph_off + 56 > len(data):
                break
            (
                p_type,
                _p_flags,
                p_offset,
                p_vaddr,
                _p_paddr,
                p_filesz,
                p_memsz,
                _p_align,
            ) = struct.unpack_from("<IIQQQQQQ", data, ph_off)
            if (
                p_type == _PT_INTERP
                and p_filesz > 0
                and p_offset + p_filesz <= len(data)
            ):
                interpreter = _read_cstr(data, p_offset, p_offset + p_filesz)
            elif p_type == _PT_LOAD:
                load_segments.append((p_vaddr, p_memsz, p_offset, p_filesz))
            elif p_type == _PT_DYNAMIC and p_filesz > 0:
                dyn_ranges.append((p_offset, p_filesz))

    needed_offsets: list[int] = []
    strtab_va: int | None = None
    strsz: int | None = None
    verneed_va: int | None = None
    verneed_num = 0

    for dyn_off, dyn_sz in dyn_ranges:
        n_offs, st_va, st_sz, vn_va, vn_num = _parse_dynamic(data, dyn_off, dyn_sz)
        needed_offsets.extend(n_offs)
        if strtab_va is None and st_va is not None:
            strtab_va = st_va
        if strsz is None and st_sz is not None:
            strsz = st_sz
        if verneed_va is None and vn_va is not None:
            verneed_va = vn_va
            verneed_num = vn_num

    # Read section headers for .gnu.version_r and fallback dynamic strtab.
    section_headers: list[tuple[int, int, int, int]] = []
    if e_shoff > 0 and e_shentsize >= 64 and e_shnum > 0:
        for idx in range(e_shnum):
            sh_off = e_shoff + idx * e_shentsize
            if sh_off + 64 > len(data):
                break
            (
                _sh_name,
                sh_type,
                _sh_flags,
                _sh_addr,
                sh_offset,
                sh_size,
                sh_link,
                _sh_info,
                _sh_addralign,
                _sh_entsize,
            ) = struct.unpack_from("<IIQQQQIIQQ", data, sh_off)
            section_headers.append((sh_type, sh_offset, sh_size, sh_link))

    # Resolve DT_NEEDED names.
    needed_names: list[str] = []
    dyn_str_off: int | None = None
    dyn_str_end = len(data)
    if strtab_va is not None:
        mapped = _vaddr_to_offset(load_segments, strtab_va)
        if mapped is not None:
            dyn_str_off = mapped
            if strsz is not None and strsz > 0:
                dyn_str_end = min(len(data), mapped + strsz)
    if dyn_str_off is None:
        for sh_type, _sh_offset, _sh_size, sh_link in section_headers:
            if sh_type == _SHT_DYNAMIC and 0 <= sh_link < len(section_headers):
                link_type, link_off, link_size, _ = section_headers[sh_link]
                if link_type == _SHT_STRTAB:
                    dyn_str_off = link_off
                    dyn_str_end = min(len(data), link_off + link_size)
                    break

    if dyn_str_off is not None:
        for name_off in needed_offsets:
            resolved = _read_cstr(data, dyn_str_off + name_off, dyn_str_end)
            if resolved:
                needed_names.append(resolved)
    elif needed_offsets:
        # DT_NEEDED entries are present even if the string table was unreadable.
        needed_names.extend("<unknown>" for _ in needed_offsets)

    # Extract GLIBC_* version requirements from SHT_GNU_verneed and/or DT_VERNEED.
    glibc_versions: list[str] = []
    for sh_type, sh_offset, sh_size, sh_link in section_headers:
        if (
            sh_type == _SHT_GNU_VERNEED
            and sh_size > 0
            and 0 <= sh_link < len(section_headers)
        ):
            link_type, link_off, link_size, _ = section_headers[sh_link]
            if link_type == _SHT_STRTAB:
                glibc_versions.extend(
                    _parse_verneed(
                        data,
                        sh_offset,
                        link_off,
                        min(len(data), link_off + link_size),
                        _MAX_VERNEED_ENTRIES,
                    )
                )
    if (
        not glibc_versions
        and verneed_va is not None
        and verneed_num > 0
        and dyn_str_off is not None
    ):
        vn_off = _vaddr_to_offset(load_segments, verneed_va)
        if vn_off is not None:
            glibc_versions.extend(
                _parse_verneed(data, vn_off, dyn_str_off, dyn_str_end, verneed_num)
            )

    if not interpreter and not needed_names:
        return ElfAbi(libc="static", interpreter="", min_glibc="")

    interp_lower = interpreter.lower()
    if "musl" in interp_lower or any("musl" in name.lower() for name in needed_names):
        return ElfAbi(libc="musl", interpreter=interpreter, min_glibc="")

    return ElfAbi(
        libc="glibc",
        interpreter=interpreter,
        min_glibc=_pick_max_glibc(glibc_versions),
    )
