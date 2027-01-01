"""Rust source piece splitter, ``#[cfg(test)]`` module discovery, and ``.o`` proof."""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import livery.footman as footman
from livery.extensions.rust._toolchain import resolve_rust_tool, rust_env
from livery.footman import fail
from livery.workshop import TOMLDecodeError, read_toml_section

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: Known inert crate-level ``#![...]`` attributes that never rewrite test items.
_INERT_CRATE_ATTRS: frozenset[str] = frozenset(
    {
        "allow",
        "cfg",
        "cfg_attr",
        "deny",
        "doc",
        "expect",
        "feature",
        "forbid",
        "no_main",
        "no_std",
        "recursion_limit",
        "type_length_limit",
        "warn",
        "windows_subsystem",
    }
)

#: Inert item-level ``#[...]`` attributes safe beside ``#[cfg(test)]``/``#[test]``.
_INERT_ITEM_ATTRS: frozenset[str] = frozenset(
    {
        "allow",
        "cfg",
        "cfg_attr",
        "cold",
        "deprecated",
        "derive",
        "doc",
        "expect",
        "forbid",
        "ignore",
        "inline",
        "must_use",
        "path",
        "repr",
        "should_panic",
        "track_caller",
        "warn",
    }
)

_MOD_DECL_RE = re.compile(
    r"^\s*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;",
    flags=re.MULTILINE,
)
_PATH_ATTR_RE = re.compile(r'path\s*=\s*"([^"]+)"')
_ITEM_MOD_RE = re.compile(
    r"^(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*\{"
)
_ATTR_NAME_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_:]*)")
_CFG_TEST_RE = re.compile(r"^\s*cfg\s*\(\s*test\s*\)\s*$")
_CFG_ALL_TEST_RE = re.compile(r"^\s*cfg\s*\(\s*all\s*\(\s*test\s*(?:,|\))")
_TEST_ATTR_RE = re.compile(r"^\s*test\s*$")

#: What a scan stops at outside code: a raw string, a quote, a comment. A
#: scan jumps from one stop to the next, because a crate's sources are
#: read for every digest and a loop over their bytes takes seconds.
_STOPS = rb"(?<![0-9A-Za-z_])[bc]?r#*\"|[\"']|//|/\*"
_STOP_RE = re.compile(_STOPS)
_BALANCED_RES = {
    (0x5B, 0x5D): re.compile(_STOPS + rb"|[\[\]]"),
    (0x7B, 0x7D): re.compile(_STOPS + rb"|[{}]"),
}
_ITEM_RE = re.compile(_STOPS + rb"|[()\[\];{]")
_STRING_REST_RE = re.compile(rb'(?:[^"\\]++|\\.)*+', flags=re.DOTALL)
_BLOCK_EDGE_RE = re.compile(rb"/\*|\*/")
_IN_LINE_RE = re.compile(rb"[^\r\n]")
_SPACE_RE = re.compile(rb"[ \t\r\n]*+")


@dataclass(frozen=True)
class _AttrSpan:
    start: int
    end: int
    body: str
    inner: bool


def _is_char_literal_end(data: bytes, start: int) -> int | None:
    """Return exclusive end index if ``data[start:]`` begins a char/byte literal."""
    n = len(data)
    if start >= n or data[start] != 0x27:  # '
        return None
    i = start + 1
    if i >= n:
        return None
    if data[i] == 0x5C:  # escape sequence
        i += 2
        while i < n and data[i] != 0x27:
            ch = data[i]
            if ch in (0x0A, 0x0D) or i - start > 12:
                return None
            i += 1
        return i + 1 if i < n and data[i] == 0x27 else None
    if i + 1 < n and data[i + 1] == 0x27:
        return i + 2
    # Multi-byte UTF-8 scalar char literal (up to 4 bytes).
    if data[i] >= 0x80:
        seq = 1
        while seq < 4 and i + seq < n and (data[i + seq] & 0xC0) == 0x80:
            seq += 1
        if i + seq < n and data[i + seq] == 0x27:
            return i + seq + 1
    return None


def _scan_raw_string(data: bytes, start: int) -> int | None:
    """Return exclusive end index if ``data[start:]`` begins a raw Rust string."""
    n = len(data)
    i = start
    if i < n and data[i] in (0x62, 0x63):  # b or c
        i += 1
    if i >= n or data[i] != 0x72:  # r
        return None
    i += 1
    hashes = 0
    while i < n and data[i] == 0x23:  # #
        hashes += 1
        i += 1
    if i >= n or data[i] != 0x22:  # "
        return None
    i += 1
    closing = b'"' + b"#" * hashes
    pos = data.find(closing, i)
    return n if pos == -1 else pos + len(closing)


def _comment_end(data: bytes, start: int) -> int:
    """Return exclusive end index of the comment at *start*, its newline left out."""
    if data.startswith(b"//", start):
        end = data.find(b"\n", start)
        return len(data) if end == -1 else end
    depth = 1
    for edge in _BLOCK_EDGE_RE.finditer(data, start + 2):
        depth += 1 if edge.group() == b"/*" else -1
        if depth == 0:
            return edge.end()
    return len(data)


def _past(data: bytes, stop: re.Match[bytes]) -> int:
    """Return the index after the literal or comment that begins at *stop*."""
    start, token = stop.start(), stop.group()
    if token in (b"//", b"/*"):
        return _comment_end(data, start)
    if token == b'"':
        rest = _STRING_REST_RE.match(data, start + 1)
        end = start + 1 if rest is None else rest.end()
        return end + 1 if data.startswith(b'"', end) else len(data)
    if token == b"'":  # a lifetime such as 'a or 'static has no end of its own
        return _is_char_literal_end(data, start) or start + 1
    return _scan_raw_string(data, start) or len(data)


def _is_doc_comment(data: bytes, start: int) -> bool:
    """Whether the comment at *start* is ``///``, ``//!``, ``/**`` or ``/*!``."""
    third, fourth = data[start + 2 : start + 3], data[start + 3 : start + 4]
    if third == b"!":
        return True
    if data.startswith(b"//", start):
        return third == b"/" and fourth != b"/"
    return third == b"*" and fourth not in (b"*", b"/")


def mask_non_doc_comments(content: bytes) -> bytes:
    """Replace non-doc Rust comments with ASCII spaces, keeping lines and columns."""
    parts: list[bytes] = []
    kept = pos = 0
    while (stop := _STOP_RE.search(content, pos)) is not None:
        start, pos = stop.start(), _past(content, stop)
        if stop.group() in (b"//", b"/*") and not _is_doc_comment(content, start):
            parts.append(content[kept:start])
            parts.append(_IN_LINE_RE.sub(b" ", content[start:pos]))
            kept = pos
    parts.append(content[kept:])
    return b"".join(parts)


def _skip_ws_and_doc_comments(data: bytes, pos: int) -> int:
    """Advance *pos* past ASCII whitespace and Rust doc comments."""
    while True:
        space = _SPACE_RE.match(data, pos)
        pos = pos if space is None else space.end()
        if not data.startswith((b"//", b"/*"), pos):
            return pos
        pos = _comment_end(data, pos)


def _scan_balanced(data: bytes, open_idx: int, open_ch: int, close_ch: int) -> int:
    """Return index immediately after matching *close_ch*, or ``len(data)``."""
    stops = _BALANCED_RES[open_ch, close_ch]
    opening, closing = bytes((open_ch,)), bytes((close_ch,))
    depth = 1
    pos = open_idx + 1
    while (stop := stops.search(data, pos)) is not None:
        token = stop.group()
        if token == opening:
            depth += 1
            pos = stop.end()
        elif token == closing:
            depth -= 1
            pos = stop.end()
            if depth == 0:
                return pos
        else:
            pos = _past(data, stop)
    return len(data)


def _scan_item_end(data: bytes, start: int) -> int:
    """Return exclusive end index of a Rust item starting at *start*."""
    pos = start
    paren = bracket = 0
    while (stop := _ITEM_RE.search(data, pos)) is not None:
        token = stop.group()
        pos = stop.end()
        if token == b"(":
            paren += 1
        elif token == b")":
            paren = max(0, paren - 1)
        elif token == b"[":
            bracket += 1
        elif token == b"]":
            bracket = max(0, bracket - 1)
        elif token in (b";", b"{"):
            if paren == 0 and bracket == 0:
                if token == b";":
                    return pos
                return _scan_balanced(data, stop.start(), 0x7B, 0x7D)
        else:
            pos = _past(data, stop)
    return len(data)


def _attr_name(body: str) -> str:
    match = _ATTR_NAME_RE.match(body)
    return match.group(1) if match else ""


def _parse_attr_sequence(data: bytes, start: int) -> tuple[list[_AttrSpan], int]:
    """Parse contiguous ``#[...]`` / ``#![...]`` attributes starting at *start*."""
    attrs: list[_AttrSpan] = []
    n = len(data)
    i = start
    while i < n:
        pos = _skip_ws_and_doc_comments(data, i)
        if pos >= n or data[pos] != 0x23:  # #
            break
        inner = pos + 1 < n and data[pos + 1] == 0x21  # !
        bracket_idx = pos + 2 if inner else pos + 1
        if bracket_idx >= n or data[bracket_idx] != 0x5B:  # [
            break
        end = _scan_balanced(data, bracket_idx, 0x5B, 0x5D)
        body = data[bracket_idx + 1 : end - 1].decode("utf-8", errors="replace")
        attrs.append(_AttrSpan(start=pos, end=end, body=body, inner=inner))
        i = end
    return attrs, i


def _is_test_attr(body: str) -> bool:
    return bool(
        _CFG_TEST_RE.match(body)
        or _CFG_ALL_TEST_RE.match(body)
        or _TEST_ATTR_RE.match(body)
    )


def _is_inert_item_attr(body: str) -> bool:
    return _is_test_attr(body) or _attr_name(body) in _INERT_ITEM_ATTRS


def _collect_inline_test_spans(
    masked: bytes, start: int, end: int, out_spans: list[tuple[int, int]]
) -> None:
    """Collect byte ranges of module-level test items in ``[start, end)``."""
    segment = masked[start:end]
    base = start
    seg_len = len(segment)
    pos = 0
    while pos < seg_len:
        cur = _skip_ws_and_doc_comments(segment, pos)
        if cur >= seg_len:
            break
        attrs, after_attrs = _parse_attr_sequence(segment, cur)
        if attrs and all(a.inner for a in attrs):
            pos = after_attrs
            continue
        item_start = attrs[0].start if attrs else cur
        body_start = _skip_ws_and_doc_comments(segment, after_attrs if attrs else cur)
        if body_start >= seg_len:
            break
        item_end = _scan_item_end(segment, body_start)
        outer_attrs = [a for a in attrs if not a.inner]
        has_test = any(_is_test_attr(a.body) for a in outer_attrs)
        all_inert = all(_is_inert_item_attr(a.body) for a in outer_attrs)
        if has_test and all_inert:
            out_spans.append((base + item_start, base + item_end))
        elif all_inert:
            head_text = segment[body_start:item_end].decode("utf-8", errors="replace")
            mod_match = _ITEM_MOD_RE.match(head_text)
            if mod_match is not None:
                brace_idx = segment.find(b"{", body_start, item_end)
                if brace_idx != -1:
                    _collect_inline_test_spans(
                        masked, base + brace_idx + 1, base + item_end - 1, out_spans
                    )
        pos = item_end


def _has_non_inert_crate_attr(masked: bytes) -> bool:
    attrs, _ = _parse_attr_sequence(masked, 0)
    for attr in attrs:
        if attr.inner and _attr_name(attr.body) not in _INERT_CRATE_ATTRS:
            return True
    return False


def split_rust_pieces(
    content: bytes,
    *,
    has_build_script: bool = False,
    is_test_only_file: bool = False,
) -> tuple[bytes, bytes]:
    """Split a Rust file into ``(source_piece, tests_piece)`` bytes.

    Non-doc comments are masked with spaces so code tokens preserve exact line
    and column numbers. When *has_build_script* is True or crate-level
    non-inert attributes apply, the entire file stays in ``source_piece``.
    """
    masked = mask_non_doc_comments(content)
    if is_test_only_file:
        return b"", masked.strip()
    if has_build_script or _has_non_inert_crate_attr(masked):
        return masked.rstrip(b" \t\r\n"), b""
    spans: list[tuple[int, int]] = []
    _collect_inline_test_spans(masked, 0, len(masked), spans)
    if not spans:
        return masked.rstrip(b" \t\r\n"), b""
    source_buf = bytearray(masked)
    test_chunks: list[bytes] = []
    for s_start, s_end in spans:
        test_chunks.append(masked[s_start:s_end].strip())
        for idx in range(s_start, s_end):
            if source_buf[idx] not in (0x0A, 0x0D):
                source_buf[idx] = 0x20
    return bytes(source_buf).rstrip(b" \t\r\n"), b"\n".join(test_chunks)


def _crate_has_build_script(crate_dir: Path) -> bool:
    if (crate_dir / "build.rs").is_file():
        return True
    manifest = crate_dir / "Cargo.toml"
    if manifest.is_file():
        try:
            build_val = read_toml_section(manifest, "package.build")
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            return False
        if build_val not in (None, False):
            return True
    return False


def _cfg_test_mods(content: bytes) -> tuple[tuple[str, str | None], ...]:
    """Each ``#[cfg(test)] mod name;`` in *content*: its name, and its ``path``."""
    masked = mask_non_doc_comments(content)
    found: list[tuple[str, str | None]] = []
    pos = 0
    seg_len = len(masked)
    while pos < seg_len:
        cur = _skip_ws_and_doc_comments(masked, pos)
        if cur >= seg_len:
            break
        attrs, after_attrs = _parse_attr_sequence(masked, cur)
        body_start = _skip_ws_and_doc_comments(masked, after_attrs if attrs else cur)
        if body_start >= seg_len:
            break
        item_end = _scan_item_end(masked, body_start)
        outer_attrs = [a for a in attrs if not a.inner]
        has_test = any(_is_test_attr(a.body) for a in outer_attrs)
        all_inert = all(_is_inert_item_attr(a.body) for a in outer_attrs)
        if has_test and all_inert:
            decl_text = masked[body_start:item_end].decode("utf-8", errors="replace")
            decl_match = _MOD_DECL_RE.match(decl_text)
            if decl_match is not None:
                overrides = (_PATH_ATTR_RE.search(attr.body) for attr in outer_attrs)
                path = next((m.group(1) for m in overrides if m is not None), None)
                found.append((decl_match.group(1), path))
        pos = item_end
    return tuple(found)


_DECLARED: dict[tuple[Path, int, int], tuple[tuple[str, str | None], ...]] = {}


def _declared_test_mods(rs_file: Path) -> tuple[tuple[str, str | None], ...]:
    """`_cfg_test_mods` of *rs_file*, read once for its path, size and time.

    Digesting one source asks which files of its crate are tests alone,
    so without this a crate is read whole for each of its sources.
    """
    try:
        status = rs_file.stat()
        key = (rs_file, status.st_size, status.st_mtime_ns)
        if key not in _DECLARED:
            _DECLARED[key] = _cfg_test_mods(rs_file.read_bytes())
    except OSError:
        return ()
    return _DECLARED[key]


def discover_cfg_test_mod_files(crate_dir: Path) -> tuple[str, ...]:
    """Return crate-relative paths of files declared under ``#[cfg(test)] mod``."""
    src_dir = crate_dir / "src"
    if not src_dir.is_dir():
        return ()
    found: set[str] = set()
    for rs_file in sorted(src_dir.rglob("*.rs"), key=lambda p: p.as_posix()):
        for mod_name, path_override in _declared_test_mods(rs_file):
            parent = rs_file.parent
            if path_override is not None:
                candidates = [(parent / path_override).resolve()]
            else:
                stem = rs_file.stem
                sub_dir = parent if stem in ("lib", "main", "mod") else parent / stem
                candidates = [
                    (sub_dir / f"{mod_name}.rs").resolve(),
                    (sub_dir / mod_name / "mod.rs").resolve(),
                ]
            for cand in candidates:
                try:
                    rel = cand.relative_to(crate_dir.resolve()).as_posix()
                except ValueError:
                    continue
                if cand.is_file():
                    found.add(rel)
                if rel.endswith("/mod.rs"):
                    found.add(rel.removesuffix("mod.rs") + "**")
                elif rel.endswith(".rs"):
                    sibling_dir = cand.with_suffix("")
                    if sibling_dir.is_dir():
                        sub_rel = sibling_dir.relative_to(
                            crate_dir.resolve()
                        ).as_posix()
                        found.add(f"{sub_rel}/**")
    return tuple(sorted(found))


def _find_crate_dir(root: Path, rel_path: str) -> Path | None:
    cur = (root / rel_path).parent
    root_res = root.resolve()
    while True:
        if (cur / "Cargo.toml").is_file():
            return cur
        if cur.resolve() == root_res or cur == cur.parent:
            return None
        cur = cur.parent


def _matches_test_pattern(crate_rel: str, patterns: Sequence[str]) -> bool:
    for pat in patterns:
        if pat.endswith("/**"):
            prefix = pat[:-2]
            if crate_rel.startswith(prefix):
                return True
        elif crate_rel == pat:
            return True
    return False


def digest_rust_source_piece(root: Path, path: str, piece: str, content: bytes) -> str:
    """Digest one named *piece* (``source``, ``interface``, ``tests``) of ``.rs``."""
    if piece not in ("source", "interface", "tests"):
        return hashlib.sha256(content).hexdigest()
    norm = path.replace("\\", "/").lstrip("./")
    crate_dir = _find_crate_dir(root, norm)
    has_build = _crate_has_build_script(crate_dir) if crate_dir is not None else False
    is_test_only = False
    if crate_dir is not None:
        try:
            crate_rel = (
                (root / norm).resolve().relative_to(crate_dir.resolve()).as_posix()
            )
        except ValueError:
            crate_rel = norm
        if crate_rel.startswith(("tests/", "benches/")):
            is_test_only = True
        elif crate_rel != "build.rs":
            is_test_only = _matches_test_pattern(
                crate_rel, discover_cfg_test_mod_files(crate_dir)
            )
    src_bytes, test_bytes = split_rust_pieces(
        content, has_build_script=has_build, is_test_only_file=is_test_only
    )
    selected = test_bytes if piece == "tests" else src_bytes
    return hashlib.sha256(selected).hexdigest()


def extract_rlib_objects(rlib_bytes: bytes) -> dict[str, str]:
    """Parse a GNU/BSD ``ar`` ``.rlib`` archive and hash every ``.o`` object member."""
    magic = b"!<arch>\n"
    if not rlib_bytes.startswith(magic):
        return {}
    pos = len(magic)
    n = len(rlib_bytes)
    gnu_names = b""
    objects: dict[str, str] = {}
    while pos + 60 <= n:
        header = rlib_bytes[pos : pos + 60]
        if header[58:60] != b"`\n":
            break
        raw_name = header[0:16].decode("latin-1").rstrip(" ")
        size_str = header[48:58].decode("latin-1").strip()
        try:
            size = int(size_str)
        except ValueError:
            break
        data_start = pos + 60
        data_end = data_start + size
        if data_end > n:
            break
        payload = rlib_bytes[data_start:data_end]
        pos = data_end + (size & 1)
        member_name = raw_name
        if member_name == "//":
            gnu_names = payload
            continue
        if member_name in ("/", "/SYM64/", ""):
            continue
        if member_name.startswith("#1/"):
            name_len = int(member_name[3:])
            member_name = payload[:name_len].rstrip(b"\x00").decode("utf-8", "replace")
            payload = payload[name_len:]
        elif member_name.startswith("/") and member_name[1:].isdigit():
            offset = int(member_name[1:])
            end_idx = gnu_names.find(b"/\n", offset)
            if end_idx == -1:
                end_idx = gnu_names.find(b"\n", offset)
            if end_idx != -1:
                member_name = gnu_names[offset:end_idx].decode("utf-8", "replace")
        member_name = member_name.rstrip("/")
        if member_name.startswith("__.SYMDEF") or member_name == "lib.rmeta":
            continue
        if member_name.endswith(".o"):
            objects[member_name] = hashlib.sha256(payload).hexdigest()
    return objects


def _build_rlib_object_hashes(
    work_dir: Path, crate_name: str, env: Mapping[str, str], cargo: Path
) -> tuple[str, ...]:
    target_dir = work_dir / "target-eq"
    shutil.rmtree(target_dir, ignore_errors=True)
    res = footman.run(
        [
            str(cargo),
            "build",
            "--lib",
            "--locked",
            "-p",
            crate_name,
            "--target-dir",
            str(target_dir),
        ],
        cwd=work_dir,
        env=dict(env),
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        detail = f"{res.stdout or ''}{res.stderr or ''}".strip()
        fail(f"object-equivalence build failed for {crate_name}:\n{detail}")
    norm_name = crate_name.replace("-", "_")
    rlibs = sorted(
        (target_dir / "debug" / "deps").glob(f"lib{norm_name}-*.rlib"),
        key=lambda p: p.as_posix(),
    )
    if not rlibs:
        return ()
    return tuple(sorted(extract_rlib_objects(rlibs[0].read_bytes()).values()))


def verify_split_object_equivalence(
    root: Path,
    *,
    base_ref: str = "HEAD~1",
    changed_files: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Prove split-skipped ``.rs`` edits between *base_ref* and ``HEAD`` keep ``.o``."""
    from livery import git

    if changed_files is None:
        try:
            changed = git.changed_between(root, base_ref, "HEAD", ("*.rs",))
        except git.GitError:
            return ()
    else:
        changed = list(changed_files)
    rs_files = [p for p in changed if p.endswith(".rs") and (root / p).is_file()]
    if not rs_files:
        return ()
    skipped_files: list[str] = []
    before_bytes: dict[str, bytes] = {}
    affected_crates: set[str] = set()
    for rel in rs_files:
        try:
            oids = git.object_ids(root, base_ref, (rel,))
            old_oid = oids.get(rel)
            if not old_oid:
                continue
            blobs = git.blobs_at(root, (old_oid,))
            old_raw = blobs.get(old_oid, "").encode("utf-8")
        except git.GitError:
            continue
        new_raw = (root / rel).read_bytes()
        if old_raw.replace(b"\r\n", b"\n") == new_raw.replace(b"\r\n", b"\n"):
            continue
        if digest_rust_source_piece(
            root, rel, "source", old_raw
        ) == digest_rust_source_piece(root, rel, "source", new_raw):
            skipped_files.append(rel)
            before_bytes[rel] = old_raw
            cdir = _find_crate_dir(root, rel)
            if cdir is not None and (cdir / "Cargo.toml").is_file():
                try:
                    cname = str(
                        read_toml_section(cdir / "Cargo.toml", "package.name") or ""
                    )
                    if cname:
                        affected_crates.add(cname)
                except (OSError, TOMLDecodeError, UnicodeDecodeError):
                    continue
    if not skipped_files or not affected_crates:
        return ()

    cargo = resolve_rust_tool(root, "cargo")
    env = rust_env(root)
    verified: list[str] = []
    with tempfile.TemporaryDirectory(prefix="livery-rs-eq-") as tmp:
        scratch = Path(tmp) / "ws"
        shutil.copytree(
            root,
            scratch,
            ignore=shutil.ignore_patterns("target", ".git", ".venv", ".workshop"),
        )
        after_bytes = {rel: (root / rel).read_bytes() for rel in skipped_files}
        for crate in sorted(affected_crates):
            for rel, old_data in before_bytes.items():
                (scratch / rel).write_bytes(old_data)
            before_hashes = _build_rlib_object_hashes(scratch, crate, env, cargo)
            for rel, new_data in after_bytes.items():
                (scratch / rel).write_bytes(new_data)
            after_hashes = _build_rlib_object_hashes(scratch, crate, env, cargo)
            if before_hashes != after_hashes:
                fail(
                    f"rust splitter object-equivalence proof failed for {crate}:"
                    f" split-skipped edits {skipped_files} changed .o object files"
                )
            verified.append(crate)
    return tuple(verified)
