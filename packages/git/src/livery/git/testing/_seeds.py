"""Copy repositories a test suite builds once in a process."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Concatenate, ParamSpec

_P = ParamSpec("_P")


@dataclass(frozen=True)
class _Seed:
    """One built seed: where it is, and the git configs that may name that place."""

    home: tempfile.TemporaryDirectory[str]
    root: Path
    configs: tuple[Path, ...]


#: Every seed this process built, by its builder and the builder's options.
#: Each directory is removed when the process ends.
_SEEDS: dict[tuple[str, str, str], _Seed] = {}


def seeded(
    build: Callable[Concatenate[Path, _P], object],
    destination: Path,
    /,
    *args: _P.args,
    **options: _P.kwargs,
) -> Path:
    """Copy what *build* makes into *destination*, running *build* once in the process.

    *build* gets an empty directory and makes files and repositories
    under it. The copy keeps their relative places. A remote, or any
    other config value, that names a path in the built directory names
    the same path under *destination* in the copy, so a push from one
    test never reaches another test's origin.

    A second call with the same *build* and equal options copies what
    the first one built. So *build* must depend on its options alone: a
    lambda, or a function that reads the variables of a function around
    it, is refused, and so is a `functools.partial`. What *build* returns
    is ignored.

    Args:
        build: makes the files and repositories under the directory it gets.
        destination: the directory the copy goes into, made when absent.
        *args: passed to *build* after the directory.
        **options: passed to *build*.

    Returns:
        *destination*.

    Raises:
        ValueError: *build* is no plain function or reads variables of a
            function around it, or it made a linked worktree, whose files
            name the built directory outside any config.
    """
    function = getattr(build, "__qualname__", "")
    name = f"{build.__module__}.{function or repr(build)}"
    if not function or "<lambda>" in function or getattr(build, "__closure__", None):
        raise ValueError(
            f"{name} cannot be built once and copied: pass what it needs as"
            " options to a module-level function"
        )
    key = (build.__module__, function, repr((args, sorted(options.items()))))
    seed = _SEEDS.get(key)
    if seed is None:
        home = tempfile.TemporaryDirectory(
            prefix="livery-git-seed-", ignore_cleanup_errors=True
        )
        root = Path(home.name)
        try:
            build(root, *args, **options)
            seed = _Seed(home, root, _configs(root))
        except BaseException:
            home.cleanup()
            raise
        _SEEDS[key] = seed
    shutil.copytree(seed.root, destination, symlinks=True, dirs_exist_ok=True)
    for config in seed.configs:
        copied = destination / config
        text = copied.read_text("utf-8")
        renamed = text
        # Git writes a path into a config as it was given, or with forward
        # slashes, and doubles every backslash.
        for spell in (_escaped, str, Path.as_posix):
            renamed = renamed.replace(spell(seed.root), spell(destination))
        if renamed != text:
            copied.write_text(renamed, "utf-8")
    return destination


def _escaped(path: PurePath) -> str:
    """*path* as git writes it in a config value, its backslashes doubled."""
    return str(path).replace("\\", "\\\\")


def _configs(root: Path) -> tuple[Path, ...]:
    """The config of every repository under *root*, relative to *root*."""
    found: list[Path] = []
    for head in sorted(root.rglob("HEAD"), key=lambda path: path.as_posix()):
        if (head.parent / "commondir").is_file():
            raise ValueError(
                f"the seed has a linked worktree at {head.parent.relative_to(root)}:"
                " add the worktree to the copy"
            )
        config = head.parent / "config"
        if config.is_file():
            found.append(config.relative_to(root))
    return tuple(found)
