"""Portable logical runners, platform-runner mapping, and per-package runner routing.

Workspaces may declare abstract logical platform names (``linux``, ``macos``,
``windows``) or specialized tiers (``linux-gpu``, ``macos-coreml``) in root
``[ci] runners`` and ``[ci] optional-runners``, and map them to forge-specific
labels via ``[ci.platform-runners]`` (or an organisation's ``workshop-config``).

Logical runner identity remains canonical everywhere inside ``livery-workshop``
(``[ci.shards]``, ``[ci.pull-request-shards]``, ``[ci.runner-env]``, ``proved``
leg keys, ``ci.timings``, ``ci.balance``, and ``ci.degrade``). Translation to
concrete forge runner labels happens only at workflow emission and runner
dispatch time.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery.footman import fail
from livery.workshop._contract import load_contract
from livery.workshop._shard import platform_leg

if TYPE_CHECKING:
    from livery.workshop._ci_context import RunContext
    from livery.workshop._packages import Package

#: Environment variable carrying the active logical runner name to CI entries.
RUNNER_VARIABLE = "FM_CI_RUNNER"

#: Built-in logical platform mappings used when ``[ci.platform-runners]`` does
#: not override them. Literal labels not listed here pass through unchanged.
DEFAULT_PLATFORM_RUNNERS: Mapping[str, tuple[str, ...]] = {
    "linux": ("ubuntu-latest",),
    "macos": ("macos-latest",),
    "windows": ("windows-latest",),
}

#: Normalized OS families recognized for local host filtering.
KNOWN_OS_FAMILIES: frozenset[str] = frozenset({"linux", "macos", "windows"})

#: Pattern matching ``<logical-runner>-<python-version>`` at the tail of a leg.
_LEG_PYTHON_RE = re.compile(r"^(?P<runner>.+)-\d+\.\d+[a-z0-9]*$")


def _validate_label(value: object, *, where: str) -> str:
    """Validate a single runner name or forge runner label, refusing bad values."""
    if not isinstance(value, str):
        fail(f"{where}: runner label {value!r} must be a non-empty string")
    if (
        not value
        or value != value.strip()
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        fail(
            f"{where}: invalid runner label {value!r}; labels must be non-empty"
            " without whitespace or control characters"
        )
    return value


def root_runners(ci: Mapping[str, Any]) -> tuple[str, ...]:
    """Default logical runners from root ``[ci] runners`` (ubuntu-latest default)."""
    raw = ci.get("runners") or ["ubuntu-latest"]
    return tuple(str(runner) for runner in raw)


def optional_runners(ci: Mapping[str, Any]) -> tuple[str, ...]:
    """Validated specialized logical runners from root ``[ci] optional-runners``.

    Refuses non-list values, invalid or empty labels, duplicate entries, and
    any runner already listed in ``[ci] runners``.
    """
    raw = ci.get("optional-runners")
    if raw is None:
        return ()
    if not isinstance(raw, list):
        fail(f"[ci] optional-runners is {raw!r}; it must be a list of runner names")
    base = set(root_runners(ci))
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        label = _validate_label(item, where="[ci] optional-runners")
        if label in seen:
            fail(f"[ci] optional-runners lists {label!r} more than once")
        if label in base:
            fail(
                f"[ci] optional-runners names {label!r}, which is already listed"
                " in [ci] runners; a runner cannot be both default and optional"
            )
        seen.add(label)
        cleaned.append(label)
    return tuple(cleaned)


def allowed_runners(ci: Mapping[str, Any]) -> tuple[str, ...]:
    """Every logical runner permitted in this workspace (default + optional)."""
    return (*root_runners(ci), *optional_runners(ci))


def platform_runners(root_contract: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    """Resolved logical-to-forge runner label mapping for *root_contract*.

    Merges validated ``[ci.platform-runners]`` entries over
    `DEFAULT_PLATFORM_RUNNERS`. Each entry maps a logical runner name to a
    non-empty tuple of forge runner labels (from either a single string or a
    non-empty list of strings).
    """
    resolved: dict[str, tuple[str, ...]] = dict(DEFAULT_PLATFORM_RUNNERS)
    ci = root_contract.get("ci") or {}
    if not isinstance(ci, Mapping):
        return resolved
    raw_table = ci.get("platform-runners")
    if raw_table is None:
        return resolved
    if not isinstance(raw_table, Mapping):
        fail(
            f"[ci.platform-runners] is {raw_table!r}; it must be a table mapping"
            " logical runner names to a label string or non-empty list of labels"
        )
    for key, raw in raw_table.items():
        logical = _validate_label(key, where="[ci.platform-runners]")
        where = f"[ci.platform-runners] {logical}"
        if isinstance(raw, str):
            resolved[logical] = (_validate_label(raw, where=where),)
        elif isinstance(raw, list):
            if not raw:
                fail(f"{where}: runner label list must not be empty")
            labels = tuple(_validate_label(item, where=where) for item in raw)
            resolved[logical] = labels
        else:
            fail(
                f"{where}: value {raw!r} must be a non-empty string or non-empty"
                " list of strings"
            )
    return resolved


def resolve_runner_labels(
    logical: str, mapping: Mapping[str, tuple[str, ...]]
) -> tuple[str, ...]:
    """Resolve *logical* runner name through *mapping*, defaulting to ``(logical,)``."""
    found = mapping.get(logical)
    if found:
        return tuple(found)
    return (logical,)


def has_remapped_runners(
    runners: Sequence[str], mapping: Mapping[str, tuple[str, ...]]
) -> bool:
    """Whether any runner in *runners* resolves to a different or multi-label value."""
    return any(
        resolve_runner_labels(runner, mapping) != (runner,) for runner in runners
    )


def effective_package_runners(
    pkg: Package, root_ci: Mapping[str, Any]
) -> tuple[str, ...]:
    """The logical runners *pkg* runs on, validated against root ``[ci]``.

    Returns *pkg*'s declared ``[ci] runners`` when set, otherwise root
    ``[ci] runners``. Refuses any runner not declared in root ``[ci] runners``
    or ``[ci] optional-runners``.
    """
    base = root_runners(root_ci)
    opt = optional_runners(root_ci)
    if not pkg.runners:
        return base
    allowed = set(base) | set(opt)
    unknown = [runner for runner in pkg.runners if runner not in allowed]
    if unknown:
        opt_shown = ", ".join(opt) if opt else "none"
        fail(
            f"{pkg.path}: [ci] runners names {', '.join(unknown)}, which is not"
            f" declared in root [ci] runners ({', '.join(base)}) or"
            f" [ci] optional-runners ({opt_shown})"
        )
    return pkg.runners


def runner_of_leg(leg: str, known_runners: Sequence[str] = ()) -> str:
    """Extract the logical runner name from a CI leg label, or ``""``.

    Handles hyphenated logical runner names (such as ``linux-gpu`` or
    ``ubuntu-latest``) and sharded suffixes (``check-linux-gpu-3.14-1of2`` ->
    ``linux-gpu``).
    """
    if not leg:
        return ""
    base = platform_leg(leg)
    for prefix in ("check-", "suite-"):
        if base.startswith(prefix):
            body = base[len(prefix) :]
            break
    else:
        return ""
    if known_runners:
        for runner in sorted(known_runners, key=len, reverse=True):
            if body == runner or body.startswith(f"{runner}-"):
                return runner
    matched = _LEG_PYTHON_RE.match(body)
    if matched is not None:
        return matched.group("runner")
    return ""


def runner_os_family(
    runner: str,
    mapping: Mapping[str, tuple[str, ...]] | None = None,
) -> str:
    """Derive a normalized OS family (``linux``/``macos``/``windows``) or ``""``."""
    from livery.workshop._proved import Platform

    family = Platform(os=runner, image="", python="").os_family
    if family in KNOWN_OS_FAMILIES:
        return family
    if mapping:
        for label in mapping.get(runner, ()):
            mapped = Platform(os=label, image="", python="").os_family
            if mapped in KNOWN_OS_FAMILIES:
                return mapped
    return ""


def package_os_families(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    runner_mapping: Mapping[str, tuple[str, ...]] | None = None,
) -> frozenset[str]:
    """Normalized OS families derived from *pkg*'s effective runner set."""
    effective = effective_package_runners(pkg, root_ci)
    return frozenset(runner_os_family(runner, runner_mapping) for runner in effective)


def package_runs_on_leg(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    run: RunContext | None,
    leg: str = "",
    local_os: str | None = None,
    runner_mapping: Mapping[str, tuple[str, ...]] | None = None,
) -> bool:
    """Whether *pkg* should run on this CI leg (or on the local host OS).

    - In CI (or when *leg* names a runner leg): returns True iff the leg's
      logical runner appears in ``effective_package_runners(pkg, root_ci)``.
    - Outside CI: when *pkg* declares ``[ci] runners``, derives the allowed OS
      families from its runners and returns True iff the local host's OS family
      is among them (failing open if any declared runner has an unrecognized OS
      family). Packages without ``[ci] runners`` always run locally.
    """
    from livery.workshop._proved import Platform, current_platform

    effective = effective_package_runners(pkg, root_ci)
    active_leg = leg or (run.leg if run is not None else "")
    if active_leg or run is not None:
        allowed = allowed_runners(root_ci)
        active_runner = runner_of_leg(active_leg, allowed)
        if not active_runner and run is not None and not leg:
            env_runner = os.environ.get(RUNNER_VARIABLE, "").strip()
            if env_runner in set(allowed):
                active_runner = env_runner
        if not active_runner:
            return True
        return active_runner in effective

    if not pkg.runners:
        return True
    families = frozenset(
        runner_os_family(runner, runner_mapping) for runner in effective
    )
    if not families or "" in families:
        return True
    host_raw = local_os if local_os is not None else current_platform().os_family
    host_family = Platform(os=host_raw, image="", python="").os_family
    return host_family in families


def filter_packages_for_leg(
    root: Path,
    packages: tuple[Package, ...],
    *,
    run: RunContext | None = None,
    leg: str = "",
    local_os: str | None = None,
    announce: bool = False,
) -> tuple[Package, ...]:
    """Filter *packages* to those targeting the active CI leg or local host OS.

    When *announce* is True outside CI, prints a one-line skip notice for each
    package skipped due to host OS family mismatch.
    """
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return packages
    contract = load_contract(contract_path)
    ci = contract.get("ci") or {}
    mapping = platform_runners(contract)
    kept: list[Package] = []
    host_family = ""
    if announce and run is None and not leg:
        from livery.workshop._proved import Platform, current_platform

        host_raw = local_os if local_os is not None else current_platform().os_family
        host_family = Platform(os=host_raw, image="", python="").os_family
    for pkg in packages:
        if package_runs_on_leg(
            pkg,
            ci,
            run=run,
            leg=leg,
            local_os=local_os,
            runner_mapping=mapping,
        ):
            kept.append(pkg)
        elif announce and run is None and not leg:
            families = sorted(
                f for f in package_os_families(pkg, ci, runner_mapping=mapping) if f
            )
            needed = ", ".join(families) or ", ".join(pkg.runners)
            print(f"  skip: {pkg.path} (requires {needed}; host is {host_family})")
    return tuple(kept)


def suite_runs_on_leg(
    root: Path,
    *,
    run: RunContext | None = None,
    leg: str = "",
) -> bool:
    """Whether the workspace's own ``tests/`` suite runs on this CI leg."""
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return True
    active_leg = leg or (run.leg if run is not None else "")
    if not active_leg and run is None:
        return True
    contract = load_contract(contract_path)
    ci = contract.get("ci") or {}
    allowed = allowed_runners(ci)
    active_runner = runner_of_leg(active_leg, allowed)
    if not active_runner and run is not None and not leg:
        env_runner = os.environ.get(RUNNER_VARIABLE, "").strip()
        if env_runner in set(allowed):
            active_runner = env_runner
    if not active_runner:
        return True
    return active_runner in root_runners(ci)


def targeted_optional_runners(
    root: Path,
    packages: Sequence[Package],
    ci: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Optional runners in root ``[ci] optional-runners`` targeted by >= 1 package."""
    if ci is None:
        contract_path = root / "workshop.toml"
        if not contract_path.is_file():
            return ()
        raw_ci = load_contract(contract_path).get("ci")
        effective_ci: Mapping[str, Any] = raw_ci if isinstance(raw_ci, Mapping) else {}
    else:
        effective_ci = ci
    opt = optional_runners(effective_ci)
    if not opt:
        return ()
    targeted: set[str] = set()
    for pkg in packages:
        for runner in effective_package_runners(pkg, effective_ci):
            if runner in opt:
                targeted.add(runner)
    return tuple(runner for runner in opt if runner in targeted)
