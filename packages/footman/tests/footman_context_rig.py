"""Drive a task tree, and the small programs its calls run."""

from __future__ import annotations

import sys

from livery.footman import _manifest
from livery.footman._executor import run_chain
from livery.footman._registry import Group
from livery.footman._split import split_chain


def drive(build, line, **cfg):
    reg = Group("root")
    build(reg)
    tree = _manifest.build_manifest(reg)["tree"]
    _, segments = split_chain(tree, line.split())
    return reg, tree, run_chain(reg, segments, ctx_config=cfg)


READ_ENV = (
    "import os;"
    "print('FC=' + str(os.environ.get('FORCE_COLOR')),"
    "'NC=' + str(os.environ.get('NO_COLOR')))"
)


def sleep_then_print(seconds: float) -> list[str]:
    """A portable "sleep then print" — the interpreter is the one program
    every machine running this suite is guaranteed to have."""
    return [sys.executable, "-c", f"import time; time.sleep({seconds}); print('done')"]
