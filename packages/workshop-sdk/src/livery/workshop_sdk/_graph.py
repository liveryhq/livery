"""The parts, manifest edges and sub-targets an extension adds to the package graph."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from livery.workshop_sdk._footprint import clean_relpath
from livery.workshop_sdk._packages import Package
from livery.workshop_sdk._records import value_record

#: Canonical package part names in the repository dependency graph.
PART_SOURCE = "source"


PART_INTERFACE = "interface"


PART_TESTS = "tests"


PART_TEST_HARNESS = "test-harness"


PART_BENCHES = "benches"


PART_DOCS = "docs"


PART_EXAMPLES = "examples"


PART_CONFIG = "config"


PART_NAMES: tuple[str, ...] = (
    PART_SOURCE,
    PART_INTERFACE,
    PART_TESTS,
    PART_TEST_HARNESS,
    PART_BENCHES,
    PART_DOCS,
    PART_EXAMPLES,
    PART_CONFIG,
)


def node_id(owner: str, part: str) -> str:
    """Return the canonical graph node identifier ``<owner>:<part>``."""
    clean_owner = clean_relpath(owner).rstrip("/") or "."
    return f"{clean_owner}:{part}"


@value_record
@dataclass(frozen=True)
class PartRule:
    """File-ownership rule assigning paths inside an owner to a named *part*.

    Glob *patterns* are evaluated ahead of *directories* in descending
    *precedence* order (so colocated test patterns win over source directories).
    """

    part: str
    directories: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    precedence: int = 0


@value_record
@dataclass(frozen=True)
class ManifestEdge:
    """One sibling edge extracted from a native manifest by a language extension."""

    target: str
    kind: str
    floor: str = ""
    source_subtarget: str = ""


@value_record
@dataclass(frozen=True)
class SubTarget:
    """One extension-projected build or test sub-target inside a package."""

    name: str
    directory: str = ""
    part_rules: tuple[PartRule, ...] = ()
    edges: tuple[ManifestEdge, ...] = ()


@dataclass(frozen=True)
class Delta:
    """The packages that exist on one side of a change and not the other.

    Attributes:
        added: The packages the change adds, as discovery sees them now.
        removed: The removed packages' paths and distribution names,
            as their contracts said before the change.
        extra_tokens: Additional extension names and module prefixes
            declared by added or removed packages.
    """

    added: tuple[Package, ...]
    removed: tuple[tuple[str, str], ...]
    extra_tokens: tuple[str, ...] = ()

    @property
    def tokens(self) -> tuple[str, ...]:
        """Every path, distribution, and extension token naming a delta package."""
        names = [
            token for package in self.added for token in (package.path, package.name)
        ]
        names += [token for path, name in self.removed for token in (path, name)]
        names += list(self.extra_tokens)
        return tuple(dict.fromkeys(token for token in names if token))

    def holds(self, path: str) -> bool:
        """Whether *path* lies under a removed package's directory."""
        return any(path.startswith(f"{removed}/") for removed, _ in self.removed)


class ChangeSet(Protocol):
    """What changed since the tree a run measures from.

    A step's ``widen`` function and the functions that answer ``reaches``
    receive one.
    """

    @property
    def root(self) -> Path:
        """The workspace."""
        ...

    @property
    def paths(self) -> tuple[str, ...]:
        """The changed paths, deleted ones included, relative to the workspace."""
        ...

    def removed(self) -> tuple[str, ...]:
        """The changed paths the working tree no longer holds."""
        ...

    def text_before(self, path: str) -> str:
        """What *path* held before the change; empty when that is unknown."""
        ...
