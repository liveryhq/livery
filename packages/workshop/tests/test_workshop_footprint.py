"""Unit tests for `livery.workshop._footprint` (100% line and branch coverage)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from livery import git
from livery.workshop._footprint import (
    _TRACKED_CACHE,
    FOOTPRINT_V2_SCHEMA,
    Footprint,
    ItemReadSet,
    PathTable,
    _ancestor_dirs,
    _git_index_stamp,
    _gitignore_dir_names,
    _is_ignored_dir_entry,
    decode_footprint_blob,
    decode_footprints_v2,
    digest_piece,
    dir_listing_digest,
    encode_footprints_v2,
    file_digest,
    footprint_matches,
    footprint_matches_cached,
    inside,
    normalize_relpath,
    tracked_repo_paths,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_normalize_relpath_preserves_dotfiles() -> None:
    assert normalize_relpath("/.coveragerc") == ".coveragerc"
    assert normalize_relpath("././packages\\foo/bar.py") == "packages/foo/bar.py"
    assert normalize_relpath("./.") == ""
    assert normalize_relpath(".") == ""


def test_file_digest_and_digest_piece(tmp_path: Path) -> None:
    target = tmp_path / "pkg" / "cfg.toml"
    target.parent.mkdir(parents=True)
    raw = b"[a]\nx = 1\n[b]\ny = 2\n"
    target.write_bytes(raw)

    assert file_digest(tmp_path, "pkg/missing.toml") == "missing"
    assert file_digest(tmp_path, "pkg/cfg.toml") == _sha(raw)
    assert digest_piece(tmp_path, "pkg/missing.toml", "a") == "missing"
    assert digest_piece(tmp_path, "pkg/cfg.toml", "") == _sha(raw)
    assert digest_piece(tmp_path, "pkg/cfg.toml", "a", content=raw) == _sha(raw)

    def _toml_piece(_root: Path, _path: str, piece: str, content: bytes) -> str:
        return _sha(f"{piece}:{len(content)}".encode())

    # Exact basename takes precedence over suffix.
    exact = digest_piece(
        tmp_path,
        "pkg/cfg.toml",
        "a",
        digesters={
            "cfg.toml": _toml_piece,
            ".toml": lambda _r, _p, _k, _c: "suffix",
        },
    )
    assert exact == _sha(f"a:{len(raw)}".encode())
    assert (
        digest_piece(
            tmp_path,
            "pkg/cfg.toml",
            "a",
            digesters={".toml": lambda _r, _p, _k, _c: "suffix"},
        )
        == "suffix"
    )
    # Extensionless file with no matching digester falls back to raw digest.
    no_ext = tmp_path / "Makefile"
    no_ext.write_bytes(b"all:\n")
    assert digest_piece(
        tmp_path, "Makefile", "all", digesters={".toml": _toml_piece}
    ) == _sha(b"all:\n")

    # Unreadable directory entry handled gracefully via monkeypatch.
    dir_as_file = tmp_path / "unreadable.toml"
    dir_as_file.mkdir()
    assert file_digest(tmp_path, "unreadable.toml") == "missing"


def test_file_digest_and_digest_piece_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.txt"
    target.write_text("hello", encoding="utf-8")

    def _boom(self: Path) -> bytes:
        raise OSError("denied")

    monkeypatch.setattr(Path, "read_bytes", _boom)
    assert file_digest(tmp_path, "a.txt") == "unreadable"
    assert digest_piece(tmp_path, "a.txt", "p") == "unreadable"


def test_path_table_round_trip() -> None:
    table = PathTable(["packages/a/x.py", "./packages/b/y.py"])
    assert len(table) == 2
    assert "packages/a/x.py" in table
    assert "./packages/b/y.py" in table
    assert "packages/c/z.py" not in table
    assert 123 not in table
    assert table.intern("packages/a/x.py") == 0
    assert table.get_id("packages/b/y.py") == 1
    assert table.get_id("packages/missing.py") is None
    assert table.path_of(1) == "packages/b/y.py"
    restored = PathTable.from_list(table.to_list())
    assert restored.to_list() == ["packages/a/x.py", "packages/b/y.py"]


def test_footprint_v1_compat_and_v2_codec() -> None:
    assert ItemReadSet is Footprint

    # v1 payload omits pieces and writes when empty.
    v1_fp = Footprint(
        files={"packages/a/src/mod.py": "a" * 64},
        absent=("packages/a/opt.toml",),
        dirs={"packages/a": "b" * 64},
        dists={"pkg": "1.0.0"},
        native_tools=("tool",),
        native_tool_versions={"tool": "2.0"},
    )
    v1_dict = v1_fp.to_dict()
    assert "pieces" not in v1_dict
    assert "writes" not in v1_dict
    assert Footprint.from_dict(v1_dict) == v1_fp
    assert decode_footprint_blob(v1_dict) == v1_fp

    # v1 payload with pieces, writes, and fallback_fingerprint.
    rich = Footprint(
        files={"packages/a/src/mod.py": "a" * 64},
        absent=("packages/a/missing.toml",),
        dirs={"packages/a": "b" * 64},
        dists={"pkg": "1.0.0"},
        native_tools=("tool",),
        native_tool_versions={"tool": "2.0"},
        unrecorded=False,
        fallback_fingerprint="c" * 64,
        pieces={("packages/a/config.toml", "key"): "d" * 64},
        writes=("packages/a/out.tmp",),
    )
    rich_dict = rich.to_dict()
    assert rich_dict["pieces"] == [["packages/a/config.toml", "key", "d" * 64]]
    assert rich_dict["writes"] == ["packages/a/out.tmp"]
    assert Footprint.from_dict(rich_dict) == rich
    # Malformed piece entry ignored cleanly.
    bad_dict = dict(rich_dict, pieces=[["only-two"], "bad"])
    assert Footprint.from_dict(bad_dict).pieces == {}

    # Unrecorded fingerprint ignores partial files.
    u1 = Footprint(files={"a": "1"}, unrecorded=True, fallback_fingerprint="fb")
    u2 = Footprint(files={"b": "2"}, unrecorded=True, fallback_fingerprint="fb")
    assert u1.fingerprint() == u2.fingerprint()
    assert u1.fingerprint() != rich.fingerprint()

    # Single-footprint compact v2 round-trip.
    compact = rich.to_compact_dict()
    assert compact["schema"] == FOOTPRINT_V2_SCHEMA
    assert Footprint.from_compact_dict(compact) == rich
    assert decode_footprint_blob(compact) == rich

    # Batch v2 round-trip with shared table and significant compression.
    shared_files = {
        f"packages/core/src/livery/core/module_{i:02d}.py": _sha(f"m{i}".encode())
        for i in range(60)
    }
    batch = {
        f"packages/suite/tests/test_{k:03d}.py": Footprint(
            files=shared_files,
            pieces={("packages/core/manifest.toml", "deps"): _sha(b"deps")},
        )
        for k in range(100)
    }
    encoded = encode_footprints_v2(batch, table=PathTable(["root.toml"]))
    assert decode_footprints_v2(encoded) == batch

    raw_v1_bytes = len(
        json.dumps({k: v.to_dict() for k, v in batch.items()}, separators=(",", ":"))
    )
    raw_v2_bytes = len(json.dumps(encoded, separators=(",", ":")))
    assert raw_v2_bytes * 10 < raw_v1_bytes

    # Minimal empty footprint entry in v2.
    empty_encoded = encode_footprints_v2({"empty": Footprint()})
    assert decode_footprints_v2(empty_encoded) == {"empty": Footprint()}

    with pytest.raises(ValueError, match="unsupported footprint schema"):
        decode_footprints_v2({"schema": 99, "paths": [], "digests": [], "entries": {}})


def test_dir_listing_digest_and_tracked_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _is_ignored_dir_entry("__pycache__")
    assert _is_ignored_dir_entry(".pytest_cache")
    assert _is_ignored_dir_entry(".coverage")
    assert _is_ignored_dir_entry(".coverage.1")
    assert _is_ignored_dir_entry("fm-profile.json")
    assert not _is_ignored_dir_entry("src")
    assert _ancestor_dirs(["a/b/c.py"]) == frozenset({"a", "a/b"})

    # Non-git directory returns empty tracked sets and handles missing dir.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert tracked_repo_paths(plain) == (frozenset(), frozenset())
    assert _git_index_stamp(plain) is None
    assert _gitignore_dir_names(plain) == frozenset()
    assert dir_listing_digest(plain, "nope") == "missing"

    # Git repo with .gitignore patterns and tracked `build` directory.
    repo = tmp_path / "repo"
    (repo / "build").mkdir(parents=True)
    (repo / "build" / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "tmp_ignored").mkdir()
    (repo / "tmp_ignored" / "junk").write_text("j\n", encoding="utf-8")
    (repo / ".gitignore").write_text(
        "# comment\n!neg/\ntmp_ignored/\nsub/**/nested_ignored/\nsub/**/a*b/\n*.pyc\n",
        encoding="utf-8",
    )
    git.run(repo, "init", "-b", "main")
    git.run(repo, "config", "user.name", "Test")
    git.run(repo, "config", "user.email", "test@example.com")
    git.run(repo, "add", ".")
    git.run(repo, "commit", "-m", "init")

    tracked_files, tracked_dirs = tracked_repo_paths(repo)
    assert "build/keep.py" in tracked_files
    assert "build" in tracked_dirs
    assert _git_index_stamp(repo) is not None
    # Second call hits cache.
    assert tracked_repo_paths(repo) == (tracked_files, tracked_dirs)
    assert _gitignore_dir_names(repo) == frozenset({"tmp_ignored", "nested_ignored"})

    # Digest with explicit tracked list and implicit repo lookup match.
    d1 = dir_listing_digest(repo, "")
    d2 = dir_listing_digest(repo, "", tracked=tracked_files)
    assert d1 == d2
    assert len(d1) == 64

    # Worktree-style .git file handling.
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("not-a-gitdir\n", encoding="utf-8")
    assert _git_index_stamp(wt) is None
    real_gitdir = tmp_path / "gitdir"
    real_gitdir.mkdir()
    (real_gitdir / "index").write_bytes(b"idx")
    (wt / ".git").write_text(f"gitdir: {real_gitdir}\n", encoding="utf-8")
    assert _git_index_stamp(wt) is not None
    # Relative gitdir pointing to missing index returns None.
    (wt / ".git").write_text("gitdir: missing_dir\n", encoding="utf-8")
    assert _git_index_stamp(wt) is None
    # Unreadable .git file returns None.
    orig_read_text = Path.read_text

    def _bad_read(self: Path, *args: object, **kwargs: object) -> str:
        if self.name in (".git", ".gitignore"):
            raise OSError("denied")
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _bad_read)
    assert _git_index_stamp(wt) is None
    assert _gitignore_dir_names(repo) == frozenset()
    monkeypatch.setattr(Path, "read_text", orig_read_text)

    # Cache eviction when over 64 entries.
    _TRACKED_CACHE.clear()
    for i in range(65):
        _TRACKED_CACHE[tmp_path / f"fake-{i}"] = ((i, i, i), frozenset(), frozenset())
    tracked_repo_paths(repo)
    assert len(_TRACKED_CACHE) == 1

    # Missing git index stamp bypasses cache read and write.
    from livery.workshop import _footprint as _fp_mod

    monkeypatch.setattr(_fp_mod, "_git_index_stamp", lambda _r: None)
    _TRACKED_CACHE.clear()
    assert tracked_repo_paths(repo) == (tracked_files, tracked_dirs)
    assert _TRACKED_CACHE == {}
    monkeypatch.undo()

    # git ls-files failure returns empty sets.
    orig_call = git.call
    monkeypatch.setattr(
        git,
        "call",
        lambda *_a, **_k: type(
            "_Res", (), {"code": 1, "stdout": "", "stderr": "err"}
        )(),
    )
    _TRACKED_CACHE.clear()
    assert tracked_repo_paths(repo) == (frozenset(), frozenset())
    monkeypatch.setattr(git, "call", orig_call)

    # Unreadable directory listing returns "unreadable".
    def _bad_iterdir(self: Path) -> object:
        raise OSError("denied")

    monkeypatch.setattr(Path, "iterdir", _bad_iterdir)
    assert dir_listing_digest(repo, "build") == "unreadable"


def test_inside_and_footprint_matches(tmp_path: Path) -> None:
    def _locate(path: str) -> str | None:
        if path.startswith("packages/a/"):
            return "packages/a:source"
        if path.startswith("packages/b/"):
            return "packages/b:source"
        return None

    ok_fp = Footprint(
        files={"packages/a/src/x.py": "1"},
        pieces={("packages/a/cfg.toml", "k"): "2"},
        dirs={"": "root", "packages/a/src": "3"},
        absent=("packages/a/nope.py",),
    )
    assert inside(ok_fp, {"packages/a:source"}, _locate) == (True, ())

    bad_fp = Footprint(
        files={"packages/b/src/y.py": "1"},
        pieces={("outside.txt", "k"): "2"},
        dirs={"packages/b/src": "3"},
        absent=("packages/b/missing.py",),
    )
    ok, violations = inside(bad_fp, {"packages/a:source"}, _locate)
    assert not ok
    assert violations == (
        "outside.txt",
        "packages/b/missing.py",
        "packages/b/src",
        "packages/b/src/y.py",
    )

    # Matching on disk across files, pieces, absent, dirs, dists, tools.
    pkg = tmp_path / "packages" / "a"
    pkg.mkdir(parents=True)
    src = pkg / "x.py"
    src.write_bytes(b"v1")
    cfg = pkg / "cfg.toml"
    cfg.write_bytes(b"k = 1\n")
    digesters = {".toml": lambda _r, _p, piece, content: _sha(piece.encode() + content)}
    dir_dig = dir_listing_digest(tmp_path, "packages/a")

    fp = Footprint(
        files={"packages/a/x.py": _sha(b"v1")},
        pieces={("packages/a/cfg.toml", "k"): _sha(b"kk = 1\n")},
        absent=("packages/a/absent.py",),
        dirs={"packages/a": dir_dig},
        dists={"dep": "1.2.3"},
        native_tools=("tool",),
        native_tool_versions={"tool": "9.0"},
    )
    assert footprint_matches(
        fp,
        tmp_path,
        digesters=digesters,
        installed_dists={"dep": "1.2.3"},
        tool_versions={"tool": "9.0"},
    ) == (True, "")

    # Unrecorded default & callback.
    unrec = Footprint(unrecorded=True, fallback_fingerprint="fb")
    assert footprint_matches(unrec, tmp_path) == (
        False,
        "unrecorded (child lost observer hook)",
    )
    assert footprint_matches_cached(
        unrec,
        tmp_path,
        file_cache={},
        dir_cache={},
        unrecorded_check=lambda _f: (True, ""),
    ) == (True, "")

    # Check each mismatch branch.
    assert footprint_matches(
        fp,
        tmp_path,
        digesters=digesters,
        installed_dists={},
        tool_versions={"tool": "9.0"},
    ) == (False, "dist:dep")
    assert footprint_matches_cached(
        fp,
        tmp_path,
        file_cache={},
        dir_cache={},
        digesters=digesters,
        installed_dists_loader=lambda: {},
        check_missing_dists=False,
        tool_versions_loader=lambda _r: {"tool": "9.0"},
        tool_lookup=lambda t, m: m.get(t, ""),
    ) == (True, "")
    assert footprint_matches(
        fp,
        tmp_path,
        digesters=digesters,
        installed_dists={"dep": "1.2.3"},
        tool_versions={"tool": "8.0"},
    ) == (False, "tool:tool")

    # Piece mismatch.
    assert footprint_matches(
        fp,
        tmp_path,
        digesters={".toml": lambda _r, _p, _k, _c: "wrong"},
        installed_dists={"dep": "1.2.3"},
        tool_versions={"tool": "9.0"},
    ) == (False, "packages/a/cfg.toml#k")

    # Absent file created triggers mismatch (and dir mismatch too).
    (pkg / "absent.py").write_text("hi", encoding="utf-8")
    assert footprint_matches(
        fp,
        tmp_path,
        digesters=digesters,
        installed_dists={"dep": "1.2.3"},
        tool_versions={"tool": "9.0"},
    ) == (False, "packages/a/absent.py")
    (pkg / "absent.py").unlink()

    # Dir listing mismatch.
    (pkg / "extra.py").write_text("hi", encoding="utf-8")
    assert footprint_matches(
        fp,
        tmp_path,
        digesters=digesters,
        installed_dists={"dep": "1.2.3"},
        tool_versions={"tool": "9.0"},
    ) == (False, "packages/a")
    (pkg / "extra.py").unlink()

    # File mismatch.
    src.write_bytes(b"v2")
    assert footprint_matches(
        fp,
        tmp_path,
        digesters=digesters,
        installed_dists={"dep": "1.2.3"},
        tool_versions={"tool": "9.0"},
    ) == (False, "packages/a/x.py")

    # Pre-populated caches hit fast path without disk reads; v2 encodes unrecorded.
    file_cache: dict[str, str] = {"packages/a/x.py": _sha(b"v1")}
    piece_cache: dict[tuple[str, str], str] = {
        ("packages/a/cfg.toml", "k"): _sha(b"kk = 1\n")
    }
    dir_cache: dict[str, str] = {"packages/a": dir_dig}
    assert footprint_matches_cached(
        fp,
        tmp_path,
        file_cache=file_cache,
        dir_cache=dir_cache,
        piece_cache=piece_cache,
        digesters=digesters,
        installed_dists={"dep": "1.2.3"},
        tool_versions={"tool": "9.0"},
    ) == (True, "")
    blob = encode_footprints_v2({"t::unrec": Footprint(unrecorded=True)})
    assert decode_footprints_v2(blob)["t::unrec"].unrecorded is True
