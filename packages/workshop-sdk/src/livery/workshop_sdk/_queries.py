"""Typed handles of the questions extensions answer, and records they answer with."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Generic, Protocol, TypeVar

from livery.workshop_sdk._graph import Delta
from livery.workshop_sdk._packages import Package

T_co = TypeVar("T_co", covariant=True)


@dataclass(frozen=True)
class Query(Generic[T_co]):
    """A handle naming a declared query, typed by its answer.

    The handle is covariant in its answer: one typed by a tuple serves
    a reader that takes any iterable.

    Attributes:
        name: The key an extension answers it under: ``public-modules``.
        owner: Optional extension name that declares this query when it does
            not match the query's dotted prefix, keeping lookup scoped.
    """

    name: str
    owner: str = ""


class RequirementWriter(Protocol):
    """Write a package's requirement on a sibling into one ecosystem's manifest.

    An extension answers the ``requirement-writers`` query with its
    writers, and the ``test-requirement-writers`` query with the writers
    of a requirement the package's tests alone have. Every writer of a
    package's set is called for each requirement. A writer takes a
    sibling of its own ecosystem alone: for any other sibling it writes
    nothing and returns None, so the requirement lands in the manifest
    of the sibling's ecosystem. A requirement no writer of the set
    takes refuses, naming the sibling's set.
    """

    def __call__(
        self, package: Package, dependency: Package, floor: str
    ) -> list[str] | None:
        """Write *dependency* at *floor* into *package*'s manifest.

        Args:
            package: The package whose manifest gains the requirement.
            dependency: The sibling it requires.
            floor: The lowest version of *dependency* the requirement
                takes.

        Returns:
            The files changed, relative to the package; empty when the
            manifest names *dependency* already. None for a sibling
            outside the writer's ecosystem, which it leaves alone.
        """
        ...


def _noop_lock_update(root: Path, names: tuple[str, ...]) -> tuple[str, ...]:
    del root, names
    return ()


@dataclass(frozen=True)
class WorkspaceLock:
    """An ecosystem workspace lockfile managed alongside ``uv.lock``.

    Attributes:
        lock_file: Workspace-root-relative lockfile name.
        manifest_name: Basename of root/member manifests driving this lockfile.
        write: Callable ``(root, *, upgrade=False, check=False, offline=False) -> None``
            writing, upgrading, or checking the lockfile.
        stale: Callable ``(root) -> Sequence[str]`` reporting freshness problems
            under ``--locked`` and ``fm submit``.
        affected: Callable ``(root, before, now, delta) -> set[str] | None``
            attributing a lockfile diff to affected member paths (or ``None``
            when the whole workspace must run).
        update: Callable ``(root, names) -> Sequence[str]`` running ecosystem
            dependency upgrades for ``fm workflow.update``.
        cone_dirs: Optional root-relative directories to keep materialised in
            ``fm sparse`` cones when tracked in ``HEAD`` or present on disk.
        project_sparse: Optional callable ``(root, materialized_packages) -> None``
            projecting a cone-scoped workspace under ``.workshop/sparse/``.
    """

    lock_file: str
    manifest_name: str
    write: Callable[..., None]
    stale: Callable[[Path], Sequence[str]]
    affected: Callable[[Path, str, str, Delta], set[str] | None]
    update: Callable[[Path, tuple[str, ...]], Sequence[str]] = field(
        default=_noop_lock_update
    )
    cone_dirs: tuple[str, ...] = ()
    project_sparse: Callable[[Path, tuple[Package, ...]], None] | None = None


MODULE_ROOTS: Query[tuple[str, ...]] = Query("module-roots")
"""The names a package's modules are imported under, such as ``livery.git``."""
