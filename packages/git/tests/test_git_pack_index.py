"""How a pack index is opened, and how hard a loose object is compressed."""

from __future__ import annotations

import mmap
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest
from dulwich.objects import Blob

from livery import git
from livery.git import _objects
from livery.git.testing import seeded


def _packed(root: Path) -> None:
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    for args in (("init", "-q"), ("add", "a.txt"), ("commit", "-qm", "a")):
        git.run(root, *args)
    git.run(root, "repack", "-adq")


@pytest.fixture
def mapped(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The length of each file mapped while the test runs."""
    sizes: list[int] = []
    real = mmap.mmap

    def counted(fd: int, length: int, **options: Any) -> mmap.mmap:
        sizes.append(length)
        return real(fd, length, **options)

    monkeypatch.setattr(mmap, "mmap", counted)
    return sizes


def _index(root: Path) -> Path:
    (found,) = (root / ".git" / "objects" / "pack").glob("*.idx")
    return found


def _holds_head(root: Path) -> bool:
    with _objects.opened(root) as repo:
        index = _objects.read_index_whole(_index(root), repo.object_format)
        try:
            return repo.head() in index
        finally:
            index.close()


def test_a_very_large_index_is_mapped(
    tmp_path: Path, mapped: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seeded(_packed, tmp_path / "repo")
    size = _index(root).stat().st_size
    monkeypatch.setattr(_objects, "INDEX_READ_WHOLE", size - 1)
    assert _holds_head(root)
    assert mapped == [size]


def test_an_index_up_to_the_limit_is_read_and_never_mapped(
    tmp_path: Path, mapped: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seeded(_packed, tmp_path / "repo")
    monkeypatch.setattr(_objects, "INDEX_READ_WHOLE", _index(root).stat().st_size)
    assert _holds_head(root)
    assert mapped == []


def test_an_index_that_is_gone_raises(tmp_path: Path) -> None:
    root = seeded(_packed, tmp_path / "repo")
    with _objects.opened(root) as repo, pytest.raises(FileNotFoundError):
        _objects.read_index_whole(tmp_path / "gone.idx", repo.object_format)


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS flushes on a map")
def test_on_macos_an_object_read_maps_the_pack_and_not_its_index(
    tmp_path: Path, mapped: list[int]
) -> None:
    root = seeded(_packed, tmp_path / "repo")
    assert git.object_id(root, "HEAD:")
    assert mapped == [_index(root).with_suffix(".pack").stat().st_size]


def _loose_level_byte(root: Path, text: bytes) -> int:
    """The second byte of a new loose object's file, where zlib names its level."""
    with _objects.opened(root) as repo:
        blob = Blob.from_string(text)
        repo.object_store.add_object(blob)
        name = blob.id.decode()
    return (root / ".git" / "objects" / name[:2] / name[2:]).read_bytes()[1]


def test_a_loose_object_is_written_at_the_level_git_writes_it_at(
    tmp_path: Path,
) -> None:
    root = seeded(_packed, tmp_path / "repo")
    assert _loose_level_byte(root, b"new\n") == zlib.compress(b"", 1)[1]
    # A level the repository sets stands.
    git.run(root, "config", "core.looseCompression", "9")
    assert _loose_level_byte(root, b"newer\n") == zlib.compress(b"", 9)[1]
