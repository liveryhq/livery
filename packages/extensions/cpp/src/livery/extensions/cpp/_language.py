"""What the C and C++ languages tell the workshop about a package's files.

The answers a C or C++ package gives where a python package names
modules: none, since other packages reach its code through headers and
libraries, never an import path.

Nothing here answers the ``references`` query, so the layering phase
reads no C or C++ source for references: a header of another member,
included with no requirement on that member, goes unseen.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from livery.workshop import PART_INTERFACE, PART_TESTS, PartRule, PieceDigester

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from livery.workshop import Package

#: C/C++/CUDA header suffixes forming a native package's public interface.
HEADER_SUFFIXES: tuple[str, ...] = (
    ".h",
    ".hh",
    ".hpp",
    ".hxx",
    ".cuh",
    ".inl",
    ".ipp",
)

#: C/C++/CUDA implementation suffixes excluded from downstream static interfaces.
SOURCE_SUFFIXES: tuple[str, ...] = (".c", ".cc", ".cpp", ".cxx", ".cu")

#: Constant digest emitted for implementation-file ``"interface"`` piece lookups.
_IMPL_INTERFACE_DIGEST = hashlib.sha256(b"cpp:impl-no-interface").hexdigest()


def module_roots(package: Package) -> tuple[str, ...]:
    """Nothing: other packages reach C or C++ code through headers, not imports.

    A consumer names the package by its recipe or its CMake target,
    which the package's own build files declare.
    """
    del package
    return ()


def public_modules(package: Package) -> tuple[str, ...]:
    """Nothing: a C or C++ package has no importable API to verify."""
    del package
    return ()


def part_rules(package: Package) -> tuple[PartRule, ...]:
    """Precedence-ordered ownership rules splitting C/C++ headers from sources."""
    del package
    header_patterns = tuple(f"src/**/*{suffix}" for suffix in HEADER_SUFFIXES) + tuple(
        f"*{suffix}" for suffix in HEADER_SUFFIXES
    )
    return (
        PartRule(part=PART_TESTS, directories=("tests",), precedence=25),
        PartRule(
            part=PART_INTERFACE,
            directories=("include",),
            patterns=header_patterns,
            precedence=15,
        ),
    )


def strip_c_comments(content: bytes) -> bytes:
    """Remove C/C++ ``//`` and ``/* */`` comments while preserving literals."""
    out = bytearray()
    n = len(content)
    i = 0
    while i < n:
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else -1
        if ch in (0x22, 0x27):  # " or '
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                cur = content[i]
                out.append(cur)
                i += 1
                if cur == 0x5C and i < n:  # backslash escape
                    out.append(content[i])
                    i += 1
                elif cur == quote:
                    break
            continue
        if ch == 0x2F and nxt == 0x2F:  # //
            i += 2
            while i < n and content[i] != 0x0A:
                i += 1
            continue
        if ch == 0x2F and nxt == 0x2A:  # /*
            i += 2
            while i < n:
                if content[i] == 0x2A and i + 1 < n and content[i + 1] == 0x2F:
                    i += 2
                    break
                if content[i] == 0x0A:
                    out.append(0x0A)
                i += 1
            continue
        out.append(ch)
        i += 1
    lines = bytes(out).split(b"\n")
    return b"\n".join(line.rstrip(b" \t\r") for line in lines)


def digest_cpp_impl_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest a C/C++ implementation file (constant for ``"interface"`` piece)."""
    del root, path
    if piece == "interface":
        return _IMPL_INTERFACE_DIGEST
    return hashlib.sha256(content).hexdigest()


def digest_cpp_header_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest a C/C++ header file (comment-stripped for ``"interface"`` piece)."""
    del root, path
    if piece == "interface":
        return hashlib.sha256(strip_c_comments(content)).hexdigest()
    return hashlib.sha256(content).hexdigest()


def package_detect(root: Path) -> Callable[[Path], bool]:
    """Answer ``package.detect`` for standalone C/C++ CMake directories."""
    from livery.workshop import package_file_bytes

    return lambda directory: (
        package_file_bytes(root, directory, "CMakeLists.txt") is not None
        and package_file_bytes(root, directory, "pyproject.toml") is None
        and package_file_bytes(root, directory, "Cargo.toml") is None
    )


def piece_digesters(root: Path) -> Mapping[str, PieceDigester]:
    """Answer ``graph.piece-digesters`` for C/C++/CUDA headers and sources."""
    del root
    table: dict[str, PieceDigester] = {}
    for suffix in SOURCE_SUFFIXES:
        table[suffix] = digest_cpp_impl_piece
    for suffix in HEADER_SUFFIXES:
        table[suffix] = digest_cpp_header_piece
    return table
