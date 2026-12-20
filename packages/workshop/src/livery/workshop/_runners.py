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
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from livery.footman import fail
from livery.workshop._contract import contract_eval_cache, load_contract
from livery.workshop._packages import TestRoute as TestRoute
from livery.workshop._packages import is_platform_neutral
from livery.workshop._roots import TRIGGER_VARIABLE
from livery.workshop._shard import platform_leg

if TYPE_CHECKING:
    from livery.workshop._ci_context import RunContext
    from livery.workshop._packages import Package, SubtreeConfig

#: Environment variable carrying the active logical runner name to CI entries.
RUNNER_VARIABLE = "FM_CI_RUNNER"

#: Environment variable allowing a developer to opt into a logical runner locally.
LOCAL_RUNNER_VARIABLE = "FM_RUNNER"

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

_Fn = TypeVar("_Fn", bound=Callable[..., Any])


def _not_a_test(fn: _Fn) -> _Fn:
    """Mark a ``test_*`` helper so pytest never collects it when imported."""
    setattr(fn, "__test__", False)  # noqa: B010
    return fn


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


def _parse_platform_runners_table(
    raw_table: object, *, where: str
) -> dict[str, tuple[str, ...]]:
    """Validate one ``platform-runners`` mapping table into logical -> labels."""
    if raw_table is None:
        return {}
    if not isinstance(raw_table, Mapping):
        fail(
            f"{where} is {raw_table!r}; it must be a table mapping"
            " logical runner names to a label string or non-empty list of labels"
        )
    parsed: dict[str, tuple[str, ...]] = {}
    for key, raw in raw_table.items():
        logical = _validate_label(key, where=where)
        entry_where = f"{where} {logical}"
        if isinstance(raw, str):
            parsed[logical] = (_validate_label(raw, where=entry_where),)
        elif isinstance(raw, list):
            if not raw:
                fail(f"{entry_where}: runner label list must not be empty")
            parsed[logical] = tuple(
                _validate_label(item, where=entry_where) for item in raw
            )
        else:
            fail(
                f"{entry_where}: value {raw!r} must be a non-empty string or non-empty"
                " list of strings"
            )
    return parsed


def platform_runners(root_contract: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    """Resolved logical-to-forge runner label mapping for *root_contract*.

    Merges validated ``[ci.platform-runners]`` and
    ``[subtrees."<prefix>".platform-runners]`` entries over
    `DEFAULT_PLATFORM_RUNNERS`. Each entry maps a logical runner name to a
    non-empty tuple of forge runner labels (from either a single string or a
    non-empty list of strings). Refuses conflicting definitions for the same
    logical runner name across root and subtree mappings.
    """
    resolved: dict[str, tuple[str, ...]] = dict(DEFAULT_PLATFORM_RUNNERS)
    explicit: dict[str, tuple[str, tuple[str, ...]]] = {}
    ci = root_contract.get("ci") or {}
    if isinstance(ci, Mapping):
        for logical, labels in _parse_platform_runners_table(
            ci.get("platform-runners"), where="[ci.platform-runners]"
        ).items():
            resolved[logical] = labels
            explicit[logical] = ("[ci.platform-runners]", labels)
    raw_subtrees = root_contract.get("subtrees")
    if isinstance(raw_subtrees, Mapping):
        for prefix in sorted(raw_subtrees, key=str):
            sub_table = raw_subtrees[prefix]
            if not isinstance(sub_table, Mapping):
                continue
            where = f'[subtrees."{prefix}".platform-runners]'
            for logical, labels in _parse_platform_runners_table(
                sub_table.get("platform-runners"), where=where
            ).items():
                prev = explicit.get(logical)
                if prev is not None and prev[1] != labels:
                    fail(
                        f"{where} {logical}: conflicts with {prev[0]}"
                        f" ({list(prev[1])} vs {list(labels)})"
                    )
                resolved[logical] = labels
                explicit[logical] = (where, labels)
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


def _enforced_ci_table(root: Path | None) -> Mapping[str, Any]:
    """Return ``[enforced.ci]`` from *root*'s active workshop-config, or empty."""
    if root is None:
        return {}
    from livery.workshop._forge_config import active_forge_config

    cfg = active_forge_config(root)
    if cfg is None:
        return {}
    ci = cfg.enforced.get("ci")
    return ci if isinstance(ci, Mapping) else {}


def _pkg_workspace_root(pkg: Package) -> Path | None:
    """Walk up from *pkg.directory* to locate the workspace root ``workshop.toml``."""
    cur = pkg.directory.parent
    while True:
        if (cur / "workshop.toml").is_file():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _workspace_enforced_extra_runners(
    ws_root: Path | None, root_ci: Mapping[str, Any]
) -> frozenset[str]:
    """Additional logical runners accepted when ``[enforced.ci]`` replaces runners."""
    enforced_ci = _enforced_ci_table(ws_root)
    if not enforced_ci or not enforced_ci.get("runners"):
        return frozenset()
    extras: set[str] = set(KNOWN_OS_FAMILIES)
    raw_pr = root_ci.get("platform-runners")
    if isinstance(raw_pr, Mapping):
        extras.update(str(k) for k in raw_pr)
    if ws_root is not None:
        raw_path = ws_root / "workshop.toml"
        if raw_path.is_file():
            import tomllib

            try:
                raw_doc = tomllib.loads(raw_path.read_text("utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                raw_doc = {}
            raw_ci = raw_doc.get("ci")
            if isinstance(raw_ci, Mapping):
                for key in ("runners", "optional-runners"):
                    vals = raw_ci.get(key)
                    if isinstance(vals, list):
                        extras.update(v for v in vals if isinstance(v, str))
    return frozenset(extras)


def _enforced_extra_runners(
    pkg: Package, root_ci: Mapping[str, Any], *, root: Path | None = None
) -> frozenset[str]:
    """Additional logical runners accepted when ``[enforced.ci]`` replaces runners.

    When a forge or local lodge enforces ``[enforced.ci] runners`` (for example,
    a single-host macOS lodge replacing a 3-OS repo's runners), package runner
    lists and ``[[ci.test-routes]]`` referencing the repo's own committed
    runners or canonical OS families remain valid instead of failing sync;
    absent runners simply skip on the lodge's legs.
    """
    ws_root = root if root is not None else _pkg_workspace_root(pkg)
    return _workspace_enforced_extra_runners(ws_root, root_ci)


def _runner_matches(
    active_runner: str,
    targets: Sequence[str],
    mapping: Mapping[str, tuple[str, ...]] | None = None,
) -> bool:
    """Whether *active_runner* matches any logical runner in *targets*.

    Matches directly (``active_runner in targets``) or when *mapping*
    (``[ci.platform-runners]``) maps a target logical runner to a concrete label
    equal to *active_runner* (such as a lodge runner matching logical ``macos``).
    """
    if active_runner in targets:
        return True
    if mapping and active_runner not in mapping:
        for target in targets:
            if mapping.get(target) == (active_runner,):
                return True
    return False


def filter_enforced_job_runners(
    root: Path | None, labels: Sequence[str]
) -> tuple[str, ...]:
    """Filter matrix runner labels (e.g. wheel-platforms) under ``[enforced.ci]``.

    When ``workshop-config`` enforces ``[enforced.ci] runners`` (such as a local
    lodge), keeps only labels backed by an enforced runner or enforced platform
    mapping so release wheel jobs never queue forever for unavailable OSes.
    """
    enforced_ci = _enforced_ci_table(root)
    if not enforced_ci or not enforced_ci.get("runners"):
        return tuple(labels)
    enforced_list = root_runners(enforced_ci)
    enforced_set = set(enforced_list)
    raw_pr = enforced_ci.get("platform-runners")
    enforced_pr_keys = set(raw_pr.keys()) if isinstance(raw_pr, Mapping) else set()
    enforced_families = {
        fam
        for fam in (
            *(runner_os_family(r) for r in enforced_list),
            *(k for k in enforced_pr_keys if k in KNOWN_OS_FAMILIES),
        )
        if fam
    }
    kept: list[str] = []
    for label in labels:
        chosen = ""
        if label in enforced_set or label in enforced_pr_keys:
            chosen = label
        else:
            fam = runner_os_family(label)
            if fam and fam in enforced_pr_keys:
                chosen = fam
            elif fam and fam in enforced_families:
                chosen = next(
                    (r for r in enforced_list if runner_os_family(r) == fam), ""
                )
        if chosen and chosen not in kept:
            kept.append(chosen)
    return tuple(kept)


def _inherited_subtree_runners(
    pkg: Package,
    *,
    subtrees: Mapping[str, SubtreeConfig] | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Nearest enclosing ``[subtrees."<prefix>"] runners`` for *pkg*, or empty."""
    from livery.workshop._packages import enclosing_subtrees, load_subtrees

    active_subtrees = subtrees
    if active_subtrees is None:
        try:
            ws_root = pkg.root
        except ValueError:
            return "", ()
        if not (ws_root / "workshop.toml").is_file():
            return "", ()
        try:
            active_subtrees = load_subtrees(ws_root)
        except ValueError as error:
            fail(str(error))
    if not active_subtrees:
        return "", ()
    matched = [
        cfg for cfg in enclosing_subtrees(pkg.path, active_subtrees) if cfg.runners
    ]
    if not matched:
        return "", ()
    nearest = matched[-1]
    return nearest.prefix, nearest.runners


def _resolve_package_runners(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    subtrees: Mapping[str, SubtreeConfig] | None = None,
    enforced_extras: frozenset[str] | None = None,
) -> tuple[tuple[str, ...], bool]:
    """Return ``(effective_runners, has_package_or_subtree_runners)`` for *pkg*."""
    base = root_runners(root_ci)
    opt = optional_runners(root_ci)
    if pkg.runners:
        chosen = pkg.runners
        where = f"{pkg.path}: [ci] runners"
    else:
        st_prefix, inherited = _inherited_subtree_runners(pkg, subtrees=subtrees)
        if not inherited:
            return base, False
        chosen = inherited
        where = f'{pkg.path}: [subtrees."{st_prefix}"] runners'
    extras = (
        enforced_extras
        if enforced_extras is not None
        else _enforced_extra_runners(pkg, root_ci)
    )
    allowed = set(base) | set(opt) | extras
    unknown = [runner for runner in chosen if runner not in allowed]
    if unknown:
        opt_shown = ", ".join(opt) if opt else "none"
        fail(
            f"{where} names {', '.join(unknown)}, which is not"
            f" declared in root [ci] runners ({', '.join(base)}) or"
            f" [ci] optional-runners ({opt_shown})"
        )
    return chosen, True


def effective_package_runners(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    subtrees: Mapping[str, SubtreeConfig] | None = None,
    enforced_extras: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """The logical runners *pkg* runs on, validated against root ``[ci]``.

    Returns *pkg*'s declared ``[ci] runners`` when set, else the nearest
    enclosing ``[subtrees."<prefix>"] runners`` when set, otherwise root
    ``[ci] runners``. Refuses any runner not declared in root ``[ci] runners``
    or ``[ci] optional-runners``.
    """
    return _resolve_package_runners(
        pkg, root_ci, subtrees=subtrees, enforced_extras=enforced_extras
    )[0]


def match_route_path(rel_posix: str, pattern: str) -> bool:
    """Whether package-relative POSIX path *rel_posix* matches glob *pattern*.

    Supports ``**`` across zero or more path segments, ``*`` within a single
    segment, and ``?`` for one non-separator character.
    """
    norm_path = rel_posix.strip().replace("\\", "/")
    while norm_path.startswith("./"):
        norm_path = norm_path[2:]
    norm_pattern = pattern.strip().replace("\\", "/")
    while norm_pattern.startswith("./"):
        norm_pattern = norm_pattern[2:]
    if not norm_path or not norm_pattern:
        return False
    if norm_pattern == "**":
        return True
    segments = norm_pattern.split("/")
    parts: list[str] = []
    for idx, segment in enumerate(segments):
        is_last = idx == len(segments) - 1
        if segment == "**":
            parts.append(".*" if is_last else "(?:.*/)?")
        else:
            escaped = re.escape(segment).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
            parts.append(escaped if is_last else escaped + "/")
    return re.match("^" + "".join(parts) + "$", norm_path) is not None


def _normalize_pkg_rel_path(pkg: Package, rel_path: str) -> str:
    """Normalize package-relative or repo-relative *rel_path* to package-relative."""
    norm = rel_path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    prefix = f"{pkg.path}/"
    if pkg.path and pkg.path != "." and norm.startswith(prefix):
        norm = norm[len(prefix) :]
    return norm


def _validate_route_runners(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    enforced_extras: frozenset[str] | None = None,
) -> None:
    """Refuse any runner in *pkg*'s ``[[ci.test-routes]]`` not declared in root."""
    if not pkg.test_routes:
        return
    base = root_runners(root_ci)
    opt = optional_runners(root_ci)
    extras = (
        enforced_extras
        if enforced_extras is not None
        else _enforced_extra_runners(pkg, root_ci)
    )
    allowed = set(base) | set(opt) | extras
    unknown = list(
        dict.fromkeys(
            runner
            for route in pkg.test_routes
            for runner in route.runners
            if runner not in allowed
        )
    )
    if unknown:
        opt_shown = ", ".join(opt) if opt else "none"
        fail(
            f"{pkg.path}: [[ci.test-routes]] names {', '.join(unknown)}, which is"
            f" not declared in root [ci] runners ({', '.join(base)}) or"
            f" [ci] optional-runners ({opt_shown})"
        )


@_not_a_test
def test_file_route(pkg: Package, rel_path: str) -> TestRoute | None:
    """The matching `TestRoute` for *rel_path* in *pkg*, or ``None`` if unrouted.

    Accepts either a package-relative path (``tests/gpu/test_a.py``) or a
    workspace-relative path (``packages/ml/tests/gpu/test_a.py``). Refuses
    when *rel_path* matches multiple routes declaring conflicting runner sets.
    """
    if not pkg.test_routes:
        return None
    rel = _normalize_pkg_rel_path(pkg, rel_path)
    matched = [
        route
        for route in pkg.test_routes
        if any(match_route_path(rel, pattern) for pattern in route.paths)
    ]
    if not matched:
        return None
    if len({frozenset(route.runners) for route in matched}) > 1:
        details = ", ".join(
            f"{list(route.paths)} -> {list(route.runners)}" for route in matched
        )
        fail(
            f"{pkg.path}: test file {rel!r} matches conflicting"
            f" [[ci.test-routes]] entries ({details})"
        )
    return matched[0]


def validate_package_test_routes(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    enforced_extras: frozenset[str] | None = None,
) -> None:
    """Validate *pkg*'s ``[[ci.test-routes]]`` against root allow-list and overlaps."""
    if not pkg.test_routes:
        return
    _validate_route_runners(pkg, root_ci, enforced_extras=enforced_extras)
    seen_patterns: dict[str, TestRoute] = {}
    for route in pkg.test_routes:
        for pat in route.paths:
            prev = seen_patterns.get(pat)
            if prev is not None and frozenset(prev.runners) != frozenset(route.runners):
                fail(
                    f"{pkg.path}: [[ci.test-routes]] pattern {pat!r} is assigned"
                    f" to conflicting runner sets ({list(prev.runners)} vs"
                    f" {list(route.runners)})"
                )
            seen_patterns[pat] = route
    tests_dir = pkg.directory / "tests"
    if tests_dir.is_dir():
        for path in sorted(tests_dir.rglob("*.py"), key=lambda p: p.as_posix()):
            if path.is_file() and (
                path.name.startswith("test_") or path.name.endswith("_test.py")
            ):
                rel = path.relative_to(pkg.directory).as_posix()
                test_file_route(pkg, rel)


@_not_a_test
def test_file_runners(
    pkg: Package,
    rel_path: str,
    root_ci: Mapping[str, Any],
    *,
    subtrees: Mapping[str, SubtreeConfig] | None = None,
    enforced_extras: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """The logical runners *rel_path* in *pkg* runs on, validated against root."""
    route = test_file_route(pkg, rel_path)
    if route is not None:
        _validate_route_runners(pkg, root_ci, enforced_extras=enforced_extras)
        return route.runners
    return effective_package_runners(
        pkg, root_ci, subtrees=subtrees, enforced_extras=enforced_extras
    )


def package_test_route_runners(pkg: Package) -> tuple[str, ...]:
    """Deduplicated logical runners named across *pkg*'s ``[[ci.test-routes]]``."""
    return tuple(
        dict.fromkeys(runner for route in pkg.test_routes for runner in route.runners)
    )


def package_all_runners(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    subtrees: Mapping[str, SubtreeConfig] | None = None,
    enforced_extras: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """Union of *pkg*'s effective runners and its ``[[ci.test-routes]]`` runners."""
    base = effective_package_runners(
        pkg, root_ci, subtrees=subtrees, enforced_extras=enforced_extras
    )
    _validate_route_runners(pkg, root_ci, enforced_extras=enforced_extras)
    return tuple(dict.fromkeys((*base, *package_test_route_runners(pkg))))


def _active_ci_runner(
    root_ci: Mapping[str, Any],
    *,
    run: RunContext | None,
    leg: str = "",
) -> str:
    """Resolve the active logical CI runner from *leg*, *run*, or ``FM_CI_RUNNER``."""
    active_leg = leg or (run.leg if run is not None else "")
    if not active_leg and run is None:
        return ""
    allowed = allowed_runners(root_ci)
    active_runner = runner_of_leg(active_leg, allowed)
    if not active_runner and run is not None and not leg:
        env_runner = os.environ.get(RUNNER_VARIABLE, "").strip()
        if env_runner in set(allowed):
            active_runner = env_runner
    return active_runner


def _is_full_audit_leg(
    active_leg: str,
    run: RunContext | None,
    *,
    explicit_leg: bool = False,
) -> bool:
    """Whether this CI leg is a full cross-OS audit/suite run."""
    if active_leg.startswith("suite-"):
        return True
    if explicit_leg or run is None:
        return False
    if run.event == "schedule":
        return True
    if getattr(run, "job", "") == "suite" or getattr(run, "trigger", "") in (
        "scheduled",
        "audit",
    ):
        return True
    return os.environ.get(TRIGGER_VARIABLE, "").strip() in ("scheduled", "audit")


def _primary_runner_from_ci(
    root: Path | None,
    root_ci: Mapping[str, Any],
    *,
    run: RunContext | None,
    use_env_run: bool = True,
) -> str:
    """Resolve the active primary logical runner from *root_ci* and *run*."""
    import contextlib

    from livery.workshop._degrade import (
        active_degraded_runners,
        apply_degraded_runners,
        is_degradable_run,
    )

    eff_run = run
    if eff_run is None and use_env_run:
        from livery.workshop._ci_context import run_context

        eff_run = run_context()
    if (
        eff_run is not None
        and eff_run.event == "pull_request"
        and "ci:every-runner" not in eff_run.labels
        and root_ci.get("pull-request-runners")
    ):
        runners = tuple(str(r) for r in root_ci["pull-request-runners"])
    else:
        runners = root_runners(root_ci)
    if not runners:
        return ""
    if root is not None and (
        eff_run is None or is_degradable_run(eff_run.event, eff_run.ref)
    ):
        degraded = active_degraded_runners(root)
        if degraded:
            kept, _ = apply_degraded_runners(runners, degraded)
            if kept:
                return kept[0]
        pinned_raw = os.environ.get("WORKSHOP_PINNED_DEGRADED", "").strip()
        if pinned_raw:
            degraded_set = {r.strip() for r in pinned_raw.split(",") if r.strip()}
            remaining = tuple(r for r in runners if r not in degraded_set)
            if remaining:
                return remaining[0]
        if eff_run is not None and eff_run.run_id:
            from livery.workshop._shard import read_degraded_runners

            planned_degraded: tuple[str, ...] = ()
            with contextlib.suppress(Exception):
                planned_degraded, _ = read_degraded_runners(root, eff_run.run_id)
            if planned_degraded:
                degraded_set = set(planned_degraded)
                remaining = tuple(r for r in runners if r not in degraded_set)
                if remaining:
                    return remaining[0]
    return runners[0]


def package_runs_test_routes_only_on_leg(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    run: RunContext | None,
    leg: str = "",
    runner_mapping: Mapping[str, tuple[str, ...]] | None = None,
    subtrees: Mapping[str, SubtreeConfig] | None = None,
    enforced_extras: frozenset[str] | None = None,
    root: Path | None = None,
    primary_runner: str | None = None,
) -> bool:
    """Whether *pkg* targets this CI leg exclusively via ``[[ci.test-routes]]``."""
    if not pkg.test_routes:
        return False
    active_runner = _active_ci_runner(root_ci, run=run, leg=leg)
    if not active_runner:
        return False
    _validate_route_runners(pkg, root_ci, enforced_extras=enforced_extras)
    return _runner_matches(
        active_runner, package_test_route_runners(pkg), runner_mapping
    ) and not package_runs_on_leg(
        pkg,
        root_ci,
        run=run,
        leg=leg,
        runner_mapping=runner_mapping,
        subtrees=subtrees,
        enforced_extras=enforced_extras,
        root=root,
        primary_runner=primary_runner,
    )


@_not_a_test
def test_file_runs_on_leg(
    pkg: Package,
    rel_path: str,
    root_ci: Mapping[str, Any],
    *,
    run: RunContext | None,
    leg: str = "",
    local_os: str | None = None,
    local_runner: str | None = None,
    runner_mapping: Mapping[str, tuple[str, ...]] | None = None,
    subtrees: Mapping[str, SubtreeConfig] | None = None,
    enforced_extras: frozenset[str] | None = None,
    root: Path | None = None,
    primary_runner: str | None = None,
) -> bool:
    """Whether test file *rel_path* in *pkg* runs on this CI leg or local host.

    - In CI (or when *leg* names a runner leg): returns True iff the leg's
      logical runner appears in ``test_file_runners(pkg, rel_path, root_ci)``
      (scoping unrouted files of ``platform-neutral = true`` packages to the
      primary CI runner outside full-audit ``suite`` runs).
    - Outside CI:
      - If *local_runner* (or ``FM_RUNNER``) is set, returns True iff that
        logical runner appears in the file's effective runners.
      - Else if *rel_path* matched a ``[[ci.test-routes]]`` entry whose runners
        are all in root ``[ci] optional-runners``, returns False (skips
        optional-runner routes locally by default).
      - Else returns True iff the host OS family matches the OS families of the
        file's effective runners (failing open for unrecognized runner OSes).
    """
    from livery.workshop._proved import Platform, current_platform

    route = test_file_route(pkg, rel_path)
    if route is not None:
        _validate_route_runners(pkg, root_ci, enforced_extras=enforced_extras)
        file_runners = route.runners
        explicit_pkg_runners = True
    else:
        file_runners, explicit_pkg_runners = _resolve_package_runners(
            pkg, root_ci, subtrees=subtrees, enforced_extras=enforced_extras
        )
    active_leg = leg or (run.leg if run is not None else "")
    if active_leg or run is not None:
        active_runner = _active_ci_runner(root_ci, run=run, leg=leg)
        if not active_runner:
            return True
        if (
            route is None
            and not explicit_pkg_runners
            and not _is_full_audit_leg(active_leg, run, explicit_leg=bool(leg))
            and is_platform_neutral(pkg, ignore_test_routes=True)
        ):
            primary = (
                primary_runner
                if primary_runner is not None
                else _primary_runner_from_ci(
                    root if root is not None else _pkg_workspace_root(pkg),
                    root_ci,
                    run=run,
                )
            )
            if primary:
                file_runners = (primary,)
        return _runner_matches(active_runner, file_runners, runner_mapping)

    eff_runner = (
        local_runner
        if local_runner is not None
        else os.environ.get(LOCAL_RUNNER_VARIABLE, "")
    ).strip()
    if eff_runner:
        return eff_runner in file_runners

    if route is not None:
        opt = set(optional_runners(root_ci))
        if all(runner in opt for runner in route.runners):
            return False
    elif not explicit_pkg_runners:
        return True

    families = frozenset(
        runner_os_family(runner, runner_mapping) for runner in file_runners
    )
    if not families or "" in families:
        return True
    host_raw = local_os if local_os is not None else current_platform().os_family
    host_family = Platform(os=host_raw, image="", python="").os_family
    return host_family in families


def filter_test_files_for_leg(
    root: Path,
    pkg: Package,
    files: Sequence[str],
    *,
    run: RunContext | None = None,
    leg: str = "",
    local_os: str | None = None,
    local_runner: str | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split *files* of *pkg* into ``(kept, skipped)`` for this CI leg or host."""
    from livery.workshop._packages import load_subtrees

    items = tuple(files)
    if not pkg.test_routes or not items:
        return items, ()
    with contract_eval_cache():
        contract_path = root / "workshop.toml"
        contract = load_contract(contract_path) if contract_path.is_file() else {}
        ci = contract.get("ci") or {}
        mapping = platform_runners(contract)
        subtrees = load_subtrees(root, contract=contract) if contract else {}
        enforced_extras = _workspace_enforced_extra_runners(root, ci)
        active_leg = leg or (run.leg if run is not None else "")
        primary = (
            _primary_runner_from_ci(root, ci, run=run)
            if (active_leg or run is not None)
            else ""
        )
        kept: list[str] = []
        skipped: list[str] = []
        for path in items:
            if test_file_runs_on_leg(
                pkg,
                path,
                ci,
                run=run,
                leg=leg,
                local_os=local_os,
                local_runner=local_runner,
                runner_mapping=mapping,
                subtrees=subtrees,
                enforced_extras=enforced_extras,
                root=root,
                primary_runner=primary,
            ):
                kept.append(path)
            else:
                skipped.append(path)
    return tuple(kept), tuple(skipped)


def runner_of_leg(leg: str, known_runners: Sequence[str] = ()) -> str:
    """Extract the logical runner name from a CI leg label, or ``""``.

    Handles hyphenated logical runner names (such as ``linux-gpu`` or
    ``ubuntu-latest``) and sharded suffixes (``check-linux-gpu-3.14-1of2`` ->
    ``linux-gpu``).
    """
    if not leg:
        return ""
    base = platform_leg(leg)
    for prefix in ("check-", "test-", "suite-"):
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
    subtrees: Mapping[str, SubtreeConfig] | None = None,
    enforced_extras: frozenset[str] | None = None,
) -> frozenset[str]:
    """Normalized OS families derived from *pkg*'s effective runner set."""
    effective = effective_package_runners(
        pkg, root_ci, subtrees=subtrees, enforced_extras=enforced_extras
    )
    return frozenset(runner_os_family(runner, runner_mapping) for runner in effective)


def package_runs_on_leg(
    pkg: Package,
    root_ci: Mapping[str, Any],
    *,
    run: RunContext | None,
    leg: str = "",
    local_os: str | None = None,
    runner_mapping: Mapping[str, tuple[str, ...]] | None = None,
    subtrees: Mapping[str, SubtreeConfig] | None = None,
    enforced_extras: frozenset[str] | None = None,
    root: Path | None = None,
    primary_runner: str | None = None,
) -> bool:
    """Whether *pkg* should run on this CI leg (or on the local host OS).

    - In CI (or when *leg* names a runner leg): returns True iff the leg's
      logical runner appears in ``effective_package_runners(pkg, root_ci)``.
      Packages with effective ``[ci] platform-neutral = true`` (and no explicit
      ``[ci] runners`` or subtree ``runners``) route exclusively to the primary
      CI runner on PR/queue/check/test legs, while running across all root
      runners in ``suite``/``audit``/``scheduled`` full-audit runs.
    - Outside CI: when *pkg* declares ``[ci] runners``, derives the allowed OS
      families from its runners and returns True iff the local host's OS family
      is among them (failing open if any declared runner has an unrecognized OS
      family). Packages without ``[ci] runners`` (including ``platform-neutral``
      packages) always run locally on every host OS.
    """
    from livery.workshop._proved import Platform, current_platform

    effective, explicit = _resolve_package_runners(
        pkg, root_ci, subtrees=subtrees, enforced_extras=enforced_extras
    )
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
        if (
            not explicit
            and not _is_full_audit_leg(active_leg, run, explicit_leg=bool(leg))
            and is_platform_neutral(pkg, ignore_test_routes=True)
        ):
            primary = (
                primary_runner
                if primary_runner is not None
                else _primary_runner_from_ci(
                    root if root is not None else _pkg_workspace_root(pkg),
                    root_ci,
                    run=run,
                )
            )
            if primary:
                effective = (primary,)
        return _runner_matches(active_runner, effective, runner_mapping)

    if not explicit:
        return True
    families = frozenset(
        runner_os_family(runner, runner_mapping) for runner in effective
    )
    if not families or "" in families:
        return True
    host_raw = local_os if local_os is not None else current_platform().os_family
    host_family = Platform(os=host_raw, image="", python="").os_family
    return host_family in families


_FILTER_LEG_CACHE_MAX = 64
_FILTER_LEG_CACHE: dict[tuple[Any, ...], tuple[tuple[bool, ...], tuple[str, ...]]] = {}


def clear_runner_caches() -> None:
    """Clear in-process leg-filtering caches."""
    _FILTER_LEG_CACHE.clear()


def _contract_stat(path: Path) -> tuple[int, int, int, int] | None:
    """Return ``(st_dev, st_ino, st_mtime_ns, st_size)`` for *path*, or None."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def filter_packages_for_leg(
    root: Path,
    packages: tuple[Package, ...],
    *,
    run: RunContext | None = None,
    leg: str = "",
    local_os: str | None = None,
    announce: bool = False,
    include_test_routes: bool = False,
) -> tuple[Package, ...]:
    """Filter *packages* to those targeting the active CI leg or local host OS.

    When *announce* is True outside CI, prints a one-line skip notice for each
    package skipped due to host OS family mismatch. When *include_test_routes*
    is True inside CI, also includes packages that target this leg solely via
    ``[[ci.test-routes]]``.
    """
    contract_path = root / "workshop.toml"
    contract_stamp = _contract_stat(contract_path)
    if contract_stamp is None:
        return packages
    from livery.workshop._forge_config import forge_config_stamp
    from livery.workshop._packages import load_subtrees
    from livery.workshop._proved import Platform, current_platform

    active_leg = leg or (run.leg if run is not None else "")
    in_ci = bool(active_leg or run is not None)
    full_audit = (
        _is_full_audit_leg(active_leg, run, explicit_leg=bool(leg)) if in_ci else False
    )
    env_runner = (
        os.environ.get(RUNNER_VARIABLE, "").strip()
        if (run is not None and not leg)
        else ""
    )
    skip_runners_env = os.environ.get("LIVERY_SKIP_RUNNERS", "") if in_ci else ""
    eff_run_key: tuple[Any, ...] | None = None
    if in_ci:
        eff_run = run
        if eff_run is None:
            from livery.workshop._ci_context import run_context

            eff_run = run_context()
        if eff_run is not None:
            eff_run_key = (
                eff_run.event,
                eff_run.ref,
                eff_run.labels,
                eff_run.run_id,
                eff_run.is_fork_pr,
                getattr(eff_run, "job", ""),
                getattr(eff_run, "trigger", ""),
            )
    host_family = ""
    if not in_ci:
        host_raw = local_os if local_os is not None else current_platform().os_family
        host_family = Platform(os=host_raw, image="", python="").os_family
    cache_key = (
        os.path.abspath(str(root)),
        contract_stamp,
        forge_config_stamp(root),
        in_ci,
        full_audit,
        active_leg,
        env_runner,
        skip_runners_env,
        eff_run_key,
        host_family,
        include_test_routes,
        tuple(
            (
                pkg.path,
                pkg.runners,
                pkg.test_routes,
                pkg.platform_neutral,
                pkg.extensions,
            )
            for pkg in packages
        ),
    )
    cached = _FILTER_LEG_CACHE.get(cache_key)
    if cached is not None:
        keep_mask, skip_lines = cached
        if announce and not in_ci:
            for line in skip_lines:
                print(line)
        return tuple(pkg for pkg, keep in zip(packages, keep_mask, strict=True) if keep)

    with contract_eval_cache():
        contract = load_contract(contract_path)
        ci = contract.get("ci") or {}
        mapping = platform_runners(contract)
        subtrees = load_subtrees(root, contract=contract)
        enforced_extras = _workspace_enforced_extra_runners(root, ci)
        primary = _primary_runner_from_ci(root, ci, run=run) if in_ci else ""
        kept: list[Package] = []
        keep_flags: list[bool] = []
        skip_notices: list[str] = []
        for pkg in packages:
            runs = package_runs_on_leg(
                pkg,
                ci,
                run=run,
                leg=leg,
                local_os=host_family or local_os,
                runner_mapping=mapping,
                subtrees=subtrees,
                enforced_extras=enforced_extras,
                root=root,
                primary_runner=primary,
            ) or (
                include_test_routes
                and package_runs_test_routes_only_on_leg(
                    pkg,
                    ci,
                    run=run,
                    leg=leg,
                    runner_mapping=mapping,
                    subtrees=subtrees,
                    enforced_extras=enforced_extras,
                    root=root,
                    primary_runner=primary,
                )
            )
            keep_flags.append(runs)
            if runs:
                kept.append(pkg)
            elif not in_ci:
                families = sorted(
                    f
                    for f in package_os_families(
                        pkg,
                        ci,
                        runner_mapping=mapping,
                        subtrees=subtrees,
                        enforced_extras=enforced_extras,
                    )
                    if f
                )
                needed = ", ".join(families) or ", ".join(
                    effective_package_runners(
                        pkg,
                        ci,
                        subtrees=subtrees,
                        enforced_extras=enforced_extras,
                    )
                )
                notice = (
                    f"  skip: {pkg.path} (requires {needed}; host is {host_family})"
                )
                skip_notices.append(notice)
                if announce:
                    print(notice)
    if len(_FILTER_LEG_CACHE) >= _FILTER_LEG_CACHE_MAX and (
        cache_key not in _FILTER_LEG_CACHE
    ):
        _FILTER_LEG_CACHE.pop(next(iter(_FILTER_LEG_CACHE)))
    _FILTER_LEG_CACHE[cache_key] = (tuple(keep_flags), tuple(skip_notices))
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
    from livery.workshop._packages import load_subtrees

    with contract_eval_cache():
        contract_path = root / "workshop.toml"
        contract: Mapping[str, Any] | None = None
        if ci is None:
            if not contract_path.is_file():
                return ()
            contract = load_contract(contract_path)
            raw_ci = contract.get("ci")
            effective_ci: Mapping[str, Any] = (
                raw_ci if isinstance(raw_ci, Mapping) else {}
            )
        else:
            effective_ci = ci
        opt = optional_runners(effective_ci)
        if not opt:
            return ()
        subtrees = (
            load_subtrees(root, contract=contract)
            if contract is not None
            else (load_subtrees(root) if contract_path.is_file() else {})
        )
        enforced_extras = _workspace_enforced_extra_runners(root, effective_ci)
        targeted: set[str] = set()
        for pkg in packages:
            for runner in package_all_runners(
                pkg,
                effective_ci,
                subtrees=subtrees,
                enforced_extras=enforced_extras,
            ):
                if runner in opt:
                    targeted.add(runner)
        return tuple(runner for runner in opt if runner in targeted)


def primary_ci_runner(
    root: Path,
    *,
    run: RunContext | None,
) -> str:
    """The primary active logical runner for *run* (first non-degraded runner).

    Returns ``""`` outside CI or when no ``workshop.toml`` exists at *root*.
    Honours active ``LIVERY_SKIP_RUNNERS`` (and degraded runners recorded on
    ``plan/<run_id>`` when already readable) on degradable runs so that if
    ``runners[0]`` is outaged, the next active runner owns
    ``platform-independent`` steps automatically.
    """
    if run is None:
        return ""
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return ""
    ci = load_contract(contract_path).get("ci") or {}
    return _primary_runner_from_ci(root, ci, run=run, use_env_run=False)


def runs_platform_independent_on_leg(
    root: Path,
    *,
    run: RunContext | None,
    leg: str = "",
) -> tuple[bool, str]:
    """Whether ``platform-independent`` steps run on this leg, plus primary runner.

    Returns ``(True, "")`` outside CI, on the primary CI runner, or whenever
    the active runner cannot be identified (failing closed). Returns
    ``(False, primary)`` on non-primary CI runners.
    """
    if run is None and not leg:
        return True, ""
    contract_path = root / "workshop.toml"
    if not contract_path.is_file():
        return True, ""
    ci = load_contract(contract_path).get("ci") or {}
    active = _active_ci_runner(ci, run=run, leg=leg)
    if not active:
        return True, ""
    primary = (
        primary_ci_runner(root, run=run)
        if run is not None
        else (root_runners(ci)[0] if root_runners(ci) else "")
    )
    if not primary or active == primary:
        return True, primary
    return False, primary
