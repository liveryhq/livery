"""Per-item pytest process runner with read-set recording (Phase C2).

Runs each test file in its own pytest process, starting files with no
recorded duration first and then the longest files first so the tail
stays short. Each process runs under the ``.pth`` observer hook
([livery.extensions.pytest._observer][]), and collected items write their
verdicts and recorded read-sets to the workshop's proved record. An item
that collects no tests (pytest exit code 5) writes no row and is not a
failure.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from livery.extensions.pytest._coverage import (
    DATA_FILE,
    ITEM_MARKER,
    METER,
    item_coverage_dir,
)
from livery.extensions.pytest._guard import FLAG as GUARD_FLAG
from livery.extensions.pytest._guard import VARIABLE as GUARD_VARIABLE
from livery.extensions.pytest._observer import (
    OBSERVER_VARIABLE,
    RawReads,
    _is_ignored_relative,
    _normalize_relpath,
    collect_raw_reads,
    ensure_pth,
)
from livery.footman import fail
from livery.workshop import (
    HIDDEN_DISTS_VARIABLE,
    PART_CONFIG,
    PART_SOURCE,
    PART_TEST_HARNESS,
    PART_TESTS,
    TRIGGER_VARIABLE,
    WORKSPACE_TESTS,
    ItemReadSet,
    ItemSelection,
    Package,
    PieceDigester,
    Query,
    RepositoryGraph,
    RunContext,
    active_escaped_packages,
    answer,
    build_repository_graph,
    checkout_time,
    ci_run,
    detect_item_escapes,
    digest_piece,
    dir_listing_digest,
    discover_packages,
    effective_package_contract,
    head_tree_id,
    inside,
    item_selection_disabled,
    native_tool_versions_for,
    node_id,
    package_directories,
    package_roots,
    platform_leg,
    read_durations,
    read_run_plan,
    record_escapes,
    record_item_observations,
    record_ran_items,
    record_selection_measure,
    record_target_verdicts,
    shadow_select_items,
    tracked_repo_paths,
    unit_test_reach,
    unrecorded_fallback_fingerprint,
    unrecorded_fallback_mode,
    workspace_piece_digesters,
    workspace_suite,
)

if TYPE_CHECKING:
    from livery import git

#: Pytest exit code when no tests were collected for the file at this trigger.
EXIT_NO_TESTS = 5

#: Number of concurrent repeats for a newly added or changed test item (C5).
CHANGED_ITEM_REPEATS = 5

#: Distinct deterministic PYTHONHASHSEED values for item repeats.
_REPEAT_SEEDS: tuple[str, ...] = ("1001", "2017", "3037", "4057", "5077")

#: Footman profile drop-directory environment variable.
PROFILE_DIR_VARIABLE = "FM_PROFILE_DIR"

#: Environment variable capping parallel test workers (both per-item and xdist).
WORKERS_VARIABLE = "LIVERY_TEST_WORKERS"

#: Environment variable overriding per-item pytest subprocess timeout in seconds.
ITEM_TIMEOUT_VARIABLE = "WORKSHOP_PYTEST_ITEM_TIMEOUT"

#: Default per-item pytest subprocess timeout in seconds (5 minutes).
DEFAULT_ITEM_TIMEOUT = 300

#: Exit code assigned when an isolated pytest item subprocess exceeds its timeout.
EXIT_ITEM_TIMEOUT = 124

#: BLAS / OpenMP thread-count environment variables pinned to ``1`` in test
#: subprocesses unless the caller explicitly set a value, preventing
#: ``workers * cores`` oversubscription on self-hosted runners.
BLAS_THREAD_VARIABLES: tuple[str, ...] = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)

#: Pytest flags that take a following argument token when filtering xdist options.
_XDIST_VALUE_FLAGS: frozenset[str] = frozenset({"-n", "--numprocesses", "--dist"})

#: Matches pytest's summary count whenever any test in an item was deselected.
_DESELECTED_RE = re.compile(r"\b[1-9]\d*\s+deselected\b")

#: Standard non-release trigger marker expressions injected by the python runner.
_STANDARD_TRIGGER_MARKERS: frozenset[str] = frozenset(
    {
        "not merge and not scheduled and not release",
        "(not scheduled and not release) or merge",
        "not release or scheduled",
    }
)

#: Pytest flags that filter or dry-run tests and therefore must never write
#: proved-green rows (PP1).
_RECORD_DISABLING_FLAGS: frozenset[str] = frozenset(
    {
        "-k",
        "--lf",
        "--last-failed",
        "--ff",
        "--failed-first",
        "--co",
        "--collect-only",
        "--deselect",
        "--setup-plan",
        "--setup-only",
        "--sw",
        "--stepwise",
        "--stepwise-skip",
        "--sw-skip",
        "--sw-reset",
    }
)


def _args_disable_recording(args: Sequence[str], env: Mapping[str, str]) -> bool:
    """Whether *args* or *env* filters/dry-runs tests and must skip proved writes."""
    if env.get(TRIGGER_VARIABLE, "") == "release":
        return True
    idx = 0
    while idx < len(args):
        word = args[idx]
        if (
            word in _RECORD_DISABLING_FLAGS
            or word.startswith("--deselect=")
            or (not word.startswith("--") and word.startswith("-k"))
        ):
            return True
        if word == "-m":
            expr = args[idx + 1] if idx + 1 < len(args) else ""
            if expr not in _STANDARD_TRIGGER_MARKERS:
                return True
            idx += 2
            continue
        if word.startswith("-m") and not word.startswith("--") and len(word) > 2:
            expr = word[3:] if word.startswith("-m=") else word[2:]
            if expr not in _STANDARD_TRIGGER_MARKERS:
                return True
        idx += 1
    return False


def _cgroup_cpu_quota(cgroup_root: Path = Path("/sys/fs/cgroup")) -> int | None:
    """Whole-CPU quota from Linux cgroup v2 or v1, or ``None`` when unbounded."""
    v2 = cgroup_root / "cpu.max"
    if v2.is_file():
        try:
            parts = v2.read_text(encoding="utf-8").split()
            if len(parts) >= 2 and parts[0] != "max":
                quota = int(parts[0])
                period = int(parts[1])
                if quota > 0 and period > 0:
                    return max(1, quota // period)
        except (OSError, ValueError):
            pass
    v1_quota = cgroup_root / "cpu" / "cpu.cfs_quota_us"
    v1_period = cgroup_root / "cpu" / "cpu.cfs_period_us"
    if v1_quota.is_file() and v1_period.is_file():
        try:
            quota = int(v1_quota.read_text(encoding="utf-8").strip())
            period = int(v1_period.read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                return max(1, quota // period)
        except (OSError, ValueError):
            pass
    return None


def _parse_worker_env(env: Mapping[str, str]) -> int | None:
    """Parse positive integer ``LIVERY_TEST_WORKERS`` from *env*, or ``None``."""
    raw = env.get(WORKERS_VARIABLE)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        fail(f"{WORKERS_VARIABLE} must be a positive integer, got {raw!r}")
    if value < 1:
        fail(f"{WORKERS_VARIABLE} must be a positive integer, got {raw!r}")
    return value


def effective_worker_limit(
    env: Mapping[str, str] | None = None,
    *,
    cgroup_root: Path | None = None,
    cpu_count: int | None = None,
) -> int:
    """Effective parallel worker cap: ``LIVERY_TEST_WORKERS`` -> cgroup -> CPUs."""
    source = os.environ if env is None else env
    explicit = _parse_worker_env(source)
    if explicit is not None:
        return explicit
    host_cpus = max(1, cpu_count if cpu_count is not None else (os.cpu_count() or 4))
    if cgroup_root is not None or sys.platform == "linux":
        quota = _cgroup_cpu_quota(cgroup_root or Path("/sys/fs/cgroup"))
        if quota is not None:
            return max(1, min(quota, host_cpus))
    return host_cpus


def explicit_worker_cap(
    env: Mapping[str, str] | None = None,
    *,
    cgroup_root: Path | None = None,
    cpu_count: int | None = None,
) -> int | None:
    """Worker cap when env or cgroup restricts below host CPUs; ``None`` otherwise."""
    source = os.environ if env is None else env
    explicit = _parse_worker_env(source)
    if explicit is not None:
        return explicit
    host_cpus = max(1, cpu_count if cpu_count is not None else (os.cpu_count() or 4))
    if cgroup_root is not None or sys.platform == "linux":
        quota = _cgroup_cpu_quota(cgroup_root or Path("/sys/fs/cgroup"))
        if quota is not None and quota < host_cpus:
            return max(1, quota)
    return None


def pin_blas_threads(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of *env* pinning unset BLAS/OpenMP thread vars to ``1``."""
    pinned = dict(env)
    for name in BLAS_THREAD_VARIABLES:
        if not pinned.get(name):
            pinned[name] = "1"
    return pinned


def _has_xdist_numprocesses(args: Sequence[str]) -> bool:
    """Whether *args* already sets ``-n`` or ``--numprocesses``."""
    for word in args:
        if word in ("-n", "--numprocesses"):
            return True
        if word.startswith(("-n=", "--numprocesses=")):
            return True
        if word.startswith("-n") and len(word) > 2:
            return True
    return False


def configure_pytest_session(
    env: Mapping[str, str], pytest_args: tuple[str, ...]
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Apply BLAS thread pinning and worker caps to a single-session pytest run."""
    pinned = pin_blas_threads(env)
    cap = explicit_worker_cap(pinned)
    if cap is not None and not _has_xdist_numprocesses(pytest_args):
        pytest_args = (*pytest_args, "-n", str(cap))
    return pinned, pytest_args


def session_config(
    root: Path,
) -> Callable[
    [Mapping[str, str], tuple[str, ...]], tuple[dict[str, str], tuple[str, ...]]
]:
    """Answer ``python.test.session-config`` with `configure_pytest_session`."""
    del root
    return configure_pytest_session


@dataclass(frozen=True)
class ItemOutcome:
    """Result of executing one test item in its own pytest process.

    Attributes:
        item: Repository-relative POSIX path of the test file.
        code: Raw pytest exit code.
        collected: ``False`` when pytest exited with code 5 (0 tests collected).
        verdict: ``"green"``, ``"red"``, or ``"skipped"`` (when not collected).
        stdout: Captured standard output.
        stderr: Captured standard error.
        read_set: Recorded `ItemReadSet`, or ``None`` when no tests collected.
        duration: Wall-clock duration in seconds for this item's process.
        repeats: How many repeat processes ran for this item.
        repeat_verdicts: Verdict of each repeat process in execution order.
        escaped: ``True`` when this item was proved green by its row yet
            failed on a scheduled audit run.
        escape_changed: Files changed since the proving row when ``escaped``.
        deselected: ``True`` when pytest deselected one or more tests in
            this item, so the file was not proved whole.
    """

    item: str
    code: int
    collected: bool
    verdict: str
    stdout: str
    stderr: str
    read_set: ItemReadSet | None
    duration: float
    repeats: int = 1
    repeat_verdicts: tuple[str, ...] = ()
    escaped: bool = False
    escape_changed: tuple[str, ...] = ()
    deselected: bool = False

    @property
    def flaky(self) -> bool:
        """Whether repeats produced both green and red verdicts for this item."""
        return "green" in self.repeat_verdicts and "red" in self.repeat_verdicts


def _hash_seed(repeat_index: int) -> str:
    """Deterministic non-zero ``PYTHONHASHSEED`` for *repeat_index*."""
    if repeat_index < len(_REPEAT_SEEDS):
        return _REPEAT_SEEDS[repeat_index]
    return str(1001 + repeat_index * 1009)


def _changed_test_items(
    root: Path, items: Sequence[str], run: RunContext | None
) -> frozenset[str]:
    """Test items in *items* added or edited on a pull request branch."""
    if run is None or run.event != "pull_request" or not run.base_ref:
        return frozenset()
    completed = subprocess.run(
        ["git", "diff", "--name-only", f"origin/{run.base_ref}...HEAD"],
        cwd=root,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return frozenset()
    changed = {
        _normalize_relpath(line.strip())
        for line in completed.stdout.splitlines()
        if line.strip()
    }
    normalized = {_normalize_relpath(item) for item in items}
    return frozenset(normalized & changed)


def _union_read_sets(read_sets: Sequence[ItemReadSet]) -> ItemReadSet:
    """Merge read-sets from repeats of the same item on the same tree."""
    files: dict[str, str] = {}
    absent: set[str] = set()
    dirs: dict[str, str] = {}
    dists: dict[str, str] = {}
    tools: set[str] = set()
    tool_versions: dict[str, str] = {}
    pieces: dict[tuple[str, str], str] = {}
    writes: set[str] = set()
    unrecorded = False
    fallback_fp = ""
    for rs in read_sets:
        files.update(rs.files)
        absent.update(rs.absent)
        dirs.update(rs.dirs)
        dists.update(rs.dists)
        tools.update(rs.native_tools)
        tool_versions.update(rs.native_tool_versions)
        pieces.update(rs.pieces)
        writes.update(rs.writes)
        unrecorded = unrecorded or rs.unrecorded
        if rs.fallback_fingerprint and not fallback_fp:
            fallback_fp = rs.fallback_fingerprint
    return ItemReadSet(
        files=files,
        absent=tuple(sorted(absent - set(files))),
        dirs=dirs,
        dists=dists,
        native_tools=tuple(sorted(tools)),
        native_tool_versions=tool_versions,
        unrecorded=unrecorded,
        fallback_fingerprint=fallback_fp if unrecorded else "",
        pieces=pieces,
        writes=tuple(sorted(writes)),
    )


def _aggregate_repeats(runs: Sequence[ItemOutcome]) -> ItemOutcome:
    """Collapse repeat outcomes for one item into one `ItemOutcome`."""
    if len(runs) == 1:
        only = runs[0]
        return ItemOutcome(
            item=only.item,
            code=only.code,
            collected=only.collected,
            verdict=only.verdict,
            stdout=only.stdout,
            stderr=only.stderr,
            read_set=only.read_set,
            duration=only.duration,
            repeats=1,
            repeat_verdicts=(only.verdict,),
            deselected=only.deselected,
        )
    collected = any(r.collected for r in runs)
    verdicts = tuple(r.verdict for r in runs)
    failed = next((r for r in runs if r.verdict == "red"), None)
    chosen = failed if failed is not None else runs[0]
    verdict = "red" if failed is not None else ("green" if collected else "skipped")
    return ItemOutcome(
        item=chosen.item,
        code=chosen.code,
        collected=collected,
        verdict=verdict,
        stdout=chosen.stdout,
        stderr=chosen.stderr,
        read_set=chosen.read_set,
        duration=runs[0].duration,
        repeats=len(runs),
        repeat_verdicts=verdicts,
        deselected=any(r.deselected for r in runs),
    )


def order_items(
    items: Sequence[str], durations: Mapping[str, float]
) -> tuple[str, ...]:
    """Order *items* for scheduling: unmeasured first, then longest first.

    A test file with no entry in *durations* starts before every measured
    file (sorted alphabetically among unmeasured files). Measured files
    follow in descending duration order, tie-broken alphabetically.
    """
    normalized = tuple(dict.fromkeys(_normalize_relpath(item) for item in items))
    unknown = sorted(item for item in normalized if item not in durations)
    known = sorted(
        (item for item in normalized if item in durations),
        key=lambda item: (-float(durations[item]), item),
    )
    return (*unknown, *known)


def _strip_xdist_args(args: Sequence[str]) -> tuple[str, ...]:
    """Drop outer xdist flags so each per-item process runs without xdist."""
    out: list[str] = []
    skip_next = False
    for word in args:
        if skip_next:
            skip_next = False
            continue
        if word in _XDIST_VALUE_FLAGS:
            skip_next = True
            continue
        if word.startswith(("-n=", "--numprocesses=", "--dist=")):
            continue
        if word.startswith("-n") and len(word) > 2 and word[2:].isdigit():
            continue
        out.append(word)
    return tuple(out)


#: Coverage.py core env var set for isolated per-item subprocesses.
COVERAGE_CORE_VARIABLE = "COVERAGE_CORE"

#: Plugins unconditionally unused in single-file item-mode pytest subprocesses.
_ITEM_DISABLED_PLUGINS: tuple[str, ...] = (
    "no:xdist",
    "no:xdist.looponfail",
    "no:cacheprovider",
    "no:livery-extensions-pytest-contexts",
)


def _item_coverage_core(version_info: tuple[int, ...] | None = None) -> str:
    """Coverage.py core for per-item subprocesses: ``sysmon`` on Python 3.14+."""
    info = sys.version_info if version_info is None else version_info
    return "sysmon" if info >= (3, 14) else "ctrace"


def _read_pytest_config_table(root: Path) -> Mapping[str, Any]:
    """Read the root pytest TOML configuration table, or empty when absent."""
    pytest_toml = root / "pytest.toml"
    if pytest_toml.is_file():
        try:
            loaded = tomllib.loads(pytest_toml.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return {}
        table = loaded.get("pytest")
        return table if isinstance(table, Mapping) else {}
    return {}


def _item_pytest_args(root: Path, pytest_args: Sequence[str]) -> tuple[str, ...]:
    """Build per-item pytest args with unused plugins disabled and xdist stripped."""
    cleaned = _strip_xdist_args(pytest_args)
    if GUARD_FLAG not in cleaned:
        cleaned = (GUARD_FLAG, *cleaned)
    cfg = _read_pytest_config_table(root)
    prefix: list[str] = []
    for plugin in _ITEM_DISABLED_PLUGINS:
        prefix.extend(("-p", plugin))
    if not any(arg.startswith(("--cov", "--no-cov")) for arg in cleaned):
        prefix.extend(("-p", "no:pytest_cov"))
    if not any(arg.startswith("--doctest") for arg in cleaned) and not any(
        key.startswith("doctest_") for key in cfg
    ):
        prefix.extend(("-p", "no:doctest"))
    if not any(arg.startswith("--pastebin") for arg in cleaned):
        prefix.extend(("-p", "no:pastebin"))
    if not any(arg.startswith("--junit") for arg in cleaned) and not any(
        key.startswith("junit_") for key in cfg
    ):
        prefix.extend(("-p", "no:junitxml"))
    raw_addopts = cfg.get("addopts")
    tokens: tuple[str, ...] = ()
    if isinstance(raw_addopts, list):
        tokens = tuple(str(word) for word in raw_addopts)
    elif isinstance(raw_addopts, str) and raw_addopts.strip():
        tokens = tuple(shlex.split(raw_addopts))
    if tokens:
        stripped = _strip_xdist_args(tokens)
        if stripped != tokens:
            prefix.extend(("-o", f"addopts={shlex.join(stripped)}"))
    return (*prefix, *cleaned)


def _unlock_readonly_tree(root: Path) -> None:
    """Restore owner write/traverse bits on non-symlink entries before rmtree."""
    if not root.is_symlink():
        with contextlib.suppress(OSError):
            root.chmod(stat.S_IRWXU)
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        parent = Path(dirpath)
        for name in dirnames:
            entry = parent / name
            if not entry.is_symlink():
                with contextlib.suppress(OSError):
                    entry.chmod(stat.S_IRWXU)
        for name in filenames:
            entry = parent / name
            if not entry.is_symlink():
                with contextlib.suppress(OSError):
                    entry.chmod(stat.S_IRUSR | stat.S_IWUSR)


def _merge_profile_fragments(
    slot_dirs: Sequence[tuple[int, Path]], target_dir: Path
) -> Path | None:
    """Merge per-item pytest profile fragments into one process track per worker slot.

    Without merging, each per-item pytest subprocess drops its own
    ``pytest-<pid>.json`` fragment and explodes Perfetto into hundreds of
    one-thread process rows. Rewriting every item's test spans onto a
    single ``pytest`` process with one thread per pool worker slot
    restores the compact horizontal timeline xdist produced.
    """
    runner_pid = os.getpid()
    events: list[dict[str, Any]] = []
    active_slots: set[int] = set()
    for slot, frag_dir in slot_dirs:
        if not frag_dir.is_dir():
            continue
        for frag in sorted(frag_dir.glob("pytest-*.json")):
            try:
                loaded = json.loads(frag.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            raw_events = loaded.get("traceEvents") if isinstance(loaded, dict) else None
            if not isinstance(raw_events, list):
                continue
            for entry in raw_events:
                if not isinstance(entry, dict) or entry.get("ph") == "M":
                    continue
                rewritten = dict(entry)
                rewritten["pid"] = runner_pid
                rewritten["tid"] = slot + 1
                events.append(rewritten)
                active_slots.add(slot)
    if not events:
        return None
    metadata: list[dict[str, Any]] = [
        {
            "ph": "M",
            "name": "process_name",
            "pid": runner_pid,
            "args": {"name": "pytest"},
        }
    ]
    for slot in sorted(active_slots):
        metadata.append(
            {
                "ph": "M",
                "name": "thread_name",
                "pid": runner_pid,
                "tid": slot + 1,
                "args": {"name": f"worker-{slot}"},
            }
        )
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"pytest-{runner_pid}-{id(slot_dirs)}.json"
    tmp = target_dir / f".pytest-{runner_pid}-{id(slot_dirs)}.tmp"
    tmp.write_text(json.dumps({"traceEvents": metadata + events}), encoding="utf-8")
    os.replace(tmp, target)
    return target


#: Workspace-root configuration files owned by the pytest runner.
RUNNER_CONFIG_FILES: tuple[str, ...] = ("pytest.toml", ".coveragerc")


def _file_sha256(path: Path) -> str:
    """SHA-256 hex digest of *path*."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runner_config_reads(
    root: Path, item: str, *, package: Package | None = None
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Runner configuration files that govern *item*: existing hashes and absent paths.

    Includes root ``pytest.toml`` and ``.coveragerc`` and every ancestor
    ``conftest.py`` from *item*'s directory up to *root*. Manifests
    (``workshop.toml`` and ``pyproject.toml``) are recorded at piece
    granularity by `runner_config_pieces`, so only absent manifest paths are
    emitted here.
    """
    norm_item = _normalize_relpath(item)
    candidates: list[str] = list(RUNNER_CONFIG_FILES)
    parent = PurePosixPath(norm_item).parent
    while True:
        conftest = (
            "conftest.py" if str(parent) in ("", ".") else f"{parent}/conftest.py"
        )
        candidates.append(conftest)
        if str(parent) in ("", "."):
            break
        parent = parent.parent

    present: dict[str, str] = {}
    absent: list[str] = []
    for rel in dict.fromkeys(candidates):
        target = root / rel
        if target.is_file():
            present[rel] = _file_sha256(target)
        else:
            absent.append(rel)
    if package is not None and package.path != WORKSPACE_TESTS:
        for manifest_rel in (
            f"{package.path}/workshop.toml",
            f"{package.path}/pyproject.toml",
        ):
            if not (root / manifest_rel).is_file():
                absent.append(manifest_rel)
    return present, tuple(sorted(set(absent)))


#: Pieces tracked on the owning package's ``workshop.toml`` and ``pyproject.toml``.
_OWNER_WORKSHOP_PIECES: tuple[str, ...] = (
    "depends",
    "tests",
    "phases.test",
    "ci.test-routes",
)
_OWNER_PYPROJECT_PIECES: tuple[str, ...] = (
    "tool.pytest",
    "project.entry-points.pytest11",
    "project.entry-points.footman.test_guards",
    "dependency-names",
)
_DEP_PYPROJECT_PIECES: tuple[str, ...] = (
    "dependency-names",
    "project.entry-points.pytest11",
    "project.entry-points.footman.test_guards",
)


def runner_config_pieces(
    root: Path,
    *,
    package: Package | None = None,
    reached_packages: Sequence[Package] = (),
    digesters: Mapping[str, PieceDigester] = {},
) -> tuple[dict[tuple[str, str], str], tuple[str, ...]]:
    """Piece-scoped manifest digests governing a test item and its graph reach."""
    pieces: dict[tuple[str, str], str] = {}
    absent: list[str] = []
    root_wt = root / "workshop.toml"
    if root_wt.is_file():
        pieces[("workshop.toml", "workspace.package-roots")] = digest_piece(
            root, "workshop.toml", "workspace.package-roots", digesters=digesters
        )
    else:
        absent.append("workshop.toml")

    owner_path = package.path if package is not None else ""
    if package is not None and owner_path != WORKSPACE_TESTS:
        wt_rel = f"{owner_path}/workshop.toml"
        if (root / wt_rel).is_file():
            for piece_name in _OWNER_WORKSHOP_PIECES:
                pieces[(wt_rel, piece_name)] = digest_piece(
                    root, wt_rel, piece_name, digesters=digesters
                )
        else:
            absent.append(wt_rel)
        py_rel = f"{owner_path}/pyproject.toml"
        if (root / py_rel).is_file():
            for piece_name in _OWNER_PYPROJECT_PIECES:
                pieces[(py_rel, piece_name)] = digest_piece(
                    root, py_rel, piece_name, digesters=digesters
                )
        else:
            absent.append(py_rel)

    for dep in reached_packages:
        if dep.path in (owner_path, WORKSPACE_TESTS):
            continue
        dep_wt = f"{dep.path}/workshop.toml"
        if (root / dep_wt).is_file():
            pieces[(dep_wt, "depends")] = digest_piece(
                root, dep_wt, "depends", digesters=digesters
            )
        dep_py = f"{dep.path}/pyproject.toml"
        if (root / dep_py).is_file():
            for piece_name in _DEP_PYPROJECT_PIECES:
                pieces[(dep_py, piece_name)] = digest_piece(
                    root, dep_py, piece_name, digesters=digesters
                )
    return pieces, tuple(sorted(set(absent)))


def declared_test_reads(
    root: Path, package_path: str, patterns: Sequence[str]
) -> tuple[dict[str, str], tuple[str, ...], dict[str, str]]:
    """Expand a package's ``[tests] reads`` *patterns* into files, absent, and dirs."""
    present: dict[str, str] = {}
    absent: set[str] = set()
    dirs: dict[str, str] = {}
    pkg_dir = root if package_path in ("", ".") else root / package_path
    tracked_files, tracked_dirs = tracked_repo_paths(root)

    for raw in patterns:
        if raw.startswith("//"):
            base_dir = root
            sub = raw[2:]
        else:
            base_dir = pkg_dir
            sub = raw
        if any(ch in sub for ch in "*?["):
            parts = PurePosixPath(sub).parts
            first_glob = next(
                i for i, part in enumerate(parts) if any(ch in part for ch in "*?[")
            )
            static_parts = parts[:first_glob]
            parent_dir = base_dir.joinpath(*static_parts) if static_parts else base_dir
            parent_rel = (
                "." if parent_dir == root else parent_dir.relative_to(root).as_posix()
            )
            if not parent_dir.is_dir():
                absent.add(parent_rel)
                continue
            dirs[parent_rel] = dir_listing_digest(
                root, parent_rel, tracked=tracked_files
            )
            glob_matches = set(base_dir.glob(sub))
            if parts[-1] == "**":
                # Python 3.11 and 3.12 Path.glob("dir/**") yield directories
                # alone (CPython gh-70303); "dir/**/*" includes nested files on
                # every supported Python version.
                glob_matches.update(base_dir.glob(f"{sub}/*"))
            for matched in sorted(glob_matches, key=lambda p: p.as_posix()):
                m_rel = matched.relative_to(root).as_posix()
                if (
                    m_rel not in tracked_files
                    and m_rel not in tracked_dirs
                    and _is_ignored_relative(m_rel)
                ):
                    continue
                if matched.is_file():
                    present[m_rel] = _file_sha256(matched)
                else:
                    dirs[m_rel] = dir_listing_digest(root, m_rel, tracked=tracked_files)
            continue

        target = base_dir / sub
        rel = target.relative_to(root).as_posix()
        if target.is_file():
            present[rel] = _file_sha256(target)
        elif target.is_dir():
            dirs[rel] = dir_listing_digest(root, rel, tracked=tracked_files)
            for child in sorted(target.rglob("*"), key=lambda p: p.as_posix()):
                if child.is_file():
                    c_rel = child.relative_to(root).as_posix()
                    if c_rel in tracked_files or not _is_ignored_relative(c_rel):
                        present[c_rel] = _file_sha256(child)
        else:
            absent.add(rel)

    return present, tuple(sorted(absent - set(present))), dirs


#: Query for extension-contributed per-package extra test read-set patterns.
EXTRA_TEST_READS: Query[tuple[Callable[[Path, Package], tuple[str, ...]], ...]] = Query(
    "python.test.extra-reads", owner="pytest"
)


def _extension_test_reads(root: Path, package: Package) -> tuple[str, ...]:
    """Extra read-set patterns listed extensions contribute for *package*."""
    if not (root / "workshop.toml").is_file():
        return ()
    providers = answer(root, EXTRA_TEST_READS)
    if not providers:
        return ()
    patterns: list[str] = []
    for provider in providers:
        for pattern in provider(root, package):
            if pattern not in patterns:
                patterns.append(pattern)
    return tuple(patterns)


def _merge_extra_reads(
    raw: RawReads,
    root: Path,
    item: str,
    *,
    package: Package | None = None,
    packages: Sequence[Package] | None = None,
    reached_packages: Sequence[Package] = (),
    digesters: Mapping[str, PieceDigester] | None = None,
    fallback_mode: str = "closure",
    fallback_cache: dict[str, str] | None = None,
) -> ItemReadSet:
    """Combine hook-observed *raw* reads with runner configs and ``[tests] reads``."""
    cfg_files, cfg_absent = runner_config_reads(root, item, package=package)
    resolved_digesters = (
        digesters if digesters is not None else workspace_piece_digesters(root)
    )
    cfg_pieces, cfg_piece_absent = runner_config_pieces(
        root,
        package=package,
        reached_packages=reached_packages,
        digesters=resolved_digesters,
    )
    patterns: tuple[str, ...] = ()
    if package is not None:
        patterns = (*package.test_reads, *_extension_test_reads(root, package))
    if package is not None and patterns:
        decl_files, decl_absent, decl_dirs = declared_test_reads(
            root, package.path, patterns
        )
    else:
        decl_files, decl_absent, decl_dirs = {}, (), {}
    files = {**raw.files, **cfg_files, **decl_files}
    absent = tuple(
        sorted(
            (
                set(raw.absent)
                | set(cfg_absent)
                | set(cfg_piece_absent)
                | set(decl_absent)
            )
            - set(files)
        )
    )
    dirs = {**raw.dirs, **decl_dirs}
    fallback_fp = (
        unrecorded_fallback_fingerprint(
            root,
            item,
            mode=fallback_mode,
            packages=packages,
            fallback_cache=fallback_cache,
        )
        if raw.unrecorded
        else ""
    )
    return ItemReadSet(
        files=files,
        absent=absent,
        dirs=dirs,
        dists=raw.dists,
        native_tools=raw.native_tools,
        native_tool_versions=native_tool_versions_for(root, raw.native_tools),
        unrecorded=raw.unrecorded,
        fallback_fingerprint=fallback_fp,
        pieces=cfg_pieces,
        writes=raw.writes,
    )


def _resolve_item_timeout(
    root: Path,
    package: Package | None,
    environ: Mapping[str, str],
) -> int:
    """Resolve the per-item subprocess timeout in seconds for *package* under *root*."""
    raw_env = environ.get(ITEM_TIMEOUT_VARIABLE, "").strip()
    if raw_env:
        try:
            parsed = int(raw_env)
        except ValueError:
            fail(
                f"{ITEM_TIMEOUT_VARIABLE}={raw_env!r}; use a positive integer (seconds)"
            )
        if parsed < 1:
            fail(
                f"{ITEM_TIMEOUT_VARIABLE}={raw_env!r}; use a positive integer (seconds)"
            )
        return parsed
    if (root / "workshop.toml").is_file():
        if package is not None and package.path != WORKSPACE_TESTS:
            pkg_cfg = effective_package_contract(root, package)
            pkg_tests = pkg_cfg.get("tests") or {}
            raw_pkg = pkg_tests.get("item-timeout")
            if raw_pkg is not None:
                if (
                    isinstance(raw_pkg, bool)
                    or not isinstance(raw_pkg, int)
                    or raw_pkg < 1
                ):
                    fail(
                        f"{package.path}: [tests] item-timeout is {raw_pkg!r};"
                        " use a positive integer (seconds)"
                    )
                return raw_pkg
        try:
            root_cfg = tomllib.loads((root / "workshop.toml").read_text("utf-8"))
        except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
            root_cfg = {}
        raw_root = (root_cfg.get("tests") or {}).get("item-timeout")
        if raw_root is not None:
            if (
                isinstance(raw_root, bool)
                or not isinstance(raw_root, int)
                or raw_root < 1
            ):
                fail(
                    f"[tests] item-timeout is {raw_root!r};"
                    " use a positive integer (seconds)"
                )
            return raw_root
    return DEFAULT_ITEM_TIMEOUT


def _package_for_item(item: str, packages: Sequence[Package]) -> Package | None:
    """The owning package for *item*, by longest matching package path prefix."""
    norm = _normalize_relpath(item)
    best: Package | None = None
    for pkg in packages:
        if norm.startswith(pkg.path + "/") and (
            best is None or len(pkg.path) > len(best.path)
        ):
            best = pkg
    return best


def _run_one_item(
    root: Path,
    item: str,
    item_scratch: Path,
    *,
    base_args: tuple[str, ...],
    base_env: Mapping[str, str],
    python_exe: str,
    on_start: Callable[[str], None] | None,
    profile_dir: Path | None = None,
    package: Package | None = None,
    packages: Sequence[Package] | None = None,
    reached_packages: Sequence[Package] = (),
    digesters: Mapping[str, PieceDigester] | None = None,
    precomputed_roots: tuple[str, ...] | None = None,
    precomputed_sys_paths: tuple[str, ...] | None = None,
    allowed_repo_prefixes: tuple[str, ...] | None = None,
    hidden_dists: str = "",
    reach_graph: RepositoryGraph | None = None,
    unit_reach: frozenset[str] | None = None,
    fallback_mode: str = "closure",
    fallback_cache: dict[str, str] | None = None,
    hash_seed: str | None = None,
    coverage_file: Path | None = None,
    resolved_root: str = "",
    item_timeout: int | None = None,
) -> ItemOutcome:
    """Execute one *item* in an isolated pytest subprocess with observer armed."""
    item_scratch.mkdir(parents=True, exist_ok=True)
    obs_out = item_scratch / "obs"
    obs_out.mkdir(parents=True, exist_ok=True)
    config_file = item_scratch / "observer.json"
    obs_payload: dict[str, Any] = {
        "item": item,
        "out": str(obs_out),
        "root": resolved_root or str(root.resolve()),
    }
    if precomputed_roots is not None:
        obs_payload["package_roots"] = list(precomputed_roots)
    if precomputed_sys_paths is not None:
        obs_payload["test_sys_paths"] = list(precomputed_sys_paths)
    if allowed_repo_prefixes is not None:
        obs_payload["allowed_repo_prefixes"] = list(allowed_repo_prefixes)
    config_file.write_text(
        json.dumps(obs_payload),
        encoding="utf-8",
    )

    env = dict(base_env)
    env[OBSERVER_VARIABLE] = str(config_file)
    env[GUARD_VARIABLE] = "1"
    if hidden_dists:
        env[HIDDEN_DISTS_VARIABLE] = hidden_dists
    if hash_seed is not None:
        env["PYTHONHASHSEED"] = hash_seed
    if profile_dir is not None:
        profile_dir.mkdir(parents=True, exist_ok=True)
        env[PROFILE_DIR_VARIABLE] = str(profile_dir)
    if coverage_file is not None:
        env["COVERAGE_FILE"] = str(coverage_file)
        env[COVERAGE_CORE_VARIABLE] = _item_coverage_core()
        if env.get("LLVM_PROFILE_FILE") not in (
            None,
            "",
            os.devnull,
            "/dev/null",
            "NUL",
        ):
            env["LLVM_PROFILE_FILE"] = str(coverage_file.parent / "rust-%p-%m.profraw")

    basetemp = item_scratch / "basetemp"
    cmd = [
        python_exe,
        "-m",
        "pytest",
        *base_args,
        f"--basetemp={basetemp}",
        item,
    ]
    if on_start is not None:
        on_start(item)
    timeout_secs = (
        item_timeout
        if item_timeout is not None
        else _resolve_item_timeout(root, package, base_env)
    )
    started = time.monotonic()
    timed_out = False
    try:
        completed = subprocess.run(
            cmd,
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_secs,
        )
        retcode = completed.returncode
        out_text = completed.stdout
        err_text = completed.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        retcode = EXIT_ITEM_TIMEOUT
        out_text = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        raw_err = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        prefix = "\n" if raw_err and not raw_err.endswith("\n") else ""
        err_text = (
            f"{raw_err}{prefix}pytest item timed out after {timeout_secs}s: {item}\n"
        )
    elapsed = time.monotonic() - started

    if not timed_out and retcode == EXIT_NO_TESTS:
        return ItemOutcome(
            item=item,
            code=retcode,
            collected=False,
            verdict="skipped",
            stdout=out_text,
            stderr=err_text,
            read_set=None,
            duration=elapsed,
        )

    raw = collect_raw_reads(obs_out, root, item)
    read_set = _merge_extra_reads(
        raw,
        root,
        item,
        package=package,
        packages=packages,
        reached_packages=reached_packages,
        digesters=digesters,
        fallback_mode=fallback_mode,
        fallback_cache=fallback_cache,
    )
    verdict = "green" if (not timed_out and retcode == 0) else "red"
    code = retcode
    stderr = err_text
    diagnostics: list[str] = []
    if read_set.writes:
        listed = "\n".join(f"  - {path}" for path in read_set.writes)
        diagnostics.append(
            f"hermeticity violation in {item}: test wrote to the checkout root:\n"
            f"{listed}\n"
            "Tests must never create, modify, or delete tracked, ignored, or "
            "untracked paths in the checkout; write under pytest's `tmp_path` "
            "fixture instead."
        )
    if reach_graph is not None and unit_reach is not None:
        ok, violations = inside(read_set, unit_reach, reach_graph.locate)
        if not ok:
            listed = "\n".join(
                f"  - {path} (owner:"
                f" {reach_graph.locate(path) or '<outside package graph>'})"
                for path in violations
            )
            owner_label = (
                package.path
                if package is not None and package.path != WORKSPACE_TESTS
                else WORKSPACE_TESTS
            )
            fix_hint = (
                f"Declare the missing dependency in `{owner_label}/pyproject.toml` "
                f"(or `workshop.toml` `[[depends]]` for cross-ecosystem/tool edges), "
                f"or commit self-contained fixture data under `{owner_label}/tests/`."
                if owner_label != WORKSPACE_TESTS
                else "Remove reads of forbidden paths (such as `.vscode/**`)."
            )
            diagnostics.append(
                f"hermeticity violation in {item}: out-of-reach read(s) for "
                f"`{owner_label}`:\n{listed}\n{fix_hint}"
            )
    if diagnostics:
        verdict = "red"
        code = code or 1
        prefix = "\n" if stderr and not stderr.endswith("\n") else ""
        stderr = f"{stderr}{prefix}" + "\n".join(diagnostics) + "\n"
    deselected = bool(_DESELECTED_RE.search(out_text))
    return ItemOutcome(
        item=item,
        code=code,
        collected=True,
        verdict=verdict,
        stdout=out_text,
        stderr=stderr,
        read_set=read_set,
        duration=elapsed,
        deselected=deselected,
    )


def _is_active_observed_root(resolved_root: str) -> bool:
    """Whether *resolved_root* is the active outer workspace under observation."""
    cfg_raw = os.environ.get(OBSERVER_VARIABLE, "").strip()
    if not cfg_raw:
        return False
    try:
        payload = json.loads(Path(cfg_raw).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, Mapping):
        return False
    outer_root = payload.get("root")
    if not isinstance(outer_root, str) or not outer_root.strip():
        return False
    return str(Path(outer_root).resolve()) == resolved_root


def _filter_selected_items(
    ordered: Sequence[str],
    *,
    packages: Sequence[Package],
    selection: ItemSelection,
    escaped_pkgs: frozenset[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split *ordered* into ``(to_run, skipped_live)`` by ``[tests] selection``."""
    skipped_set = set(selection.skipped)
    to_run: list[str] = []
    skipped_live: list[str] = []
    announced_escaped: set[str] = set()
    for item in ordered:
        pkg = _package_for_item(item, packages)
        if pkg is not None and pkg.test_selection == "on":
            if pkg.path in escaped_pkgs:
                if pkg.path not in announced_escaped:
                    announced_escaped.add(pkg.path)
                    print(
                        f"  proved (selection): {pkg.path} running whole due to"
                        " recorded escape"
                    )
                to_run.append(item)
            elif item in skipped_set:
                skipped_live.append(item)
            else:
                reason = selection.reasons.get(item, "changed")
                print(f"  proved (select): {item} ({reason})")
                to_run.append(item)
        else:
            to_run.append(item)
    if skipped_live:
        print(
            f"  proved (selection): running {len(to_run)}/{len(ordered)} item(s),"
            f" skipping {len(skipped_live)} proved item(s)"
        )
    return tuple(to_run), tuple(skipped_live)


def run_items(
    root: Path,
    items: Sequence[str],
    *,
    pytest_args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    durations: Mapping[str, float] | None = None,
    max_workers: int | None = None,
    record: bool = False,
    shadow: bool = False,
    select: bool = False,
    audit: bool = False,
    local: bool = False,
    step: str = "test.pytest",
    store: git.StateStore | None = None,
    python_exe: str = "",
    on_start: Callable[[str], None] | None = None,
    repeat_items: frozenset[str] = frozenset(),
    repeat_count: int = CHANGED_ITEM_REPEATS,
) -> tuple[ItemOutcome, ...]:
    """Run every test file in *items* in its own observed pytest process.

    Starts unmeasured files first, then longest files first. Items in
    *repeat_items* run *repeat_count* times concurrently with distinct
    ``PYTHONHASHSEED`` values so flaky tests are caught immediately.
    When *select* is true (and *audit* is false), packages with
    ``[tests] selection = "on"`` skip proved items unless an active escape
    put the package back to whole runs. When *audit* is true (scheduled
    runs), every item executes and any red item that its row had proved
    green is recorded as an escape. Records collected items' verdicts and
    read-sets when *record* is true; an item that collected no tests
    (exit code 5) writes no row.
    """
    ordered = order_items(items, durations or {})
    if not ordered:
        return ()
    packages = _discover_suites(root)

    fallback_mode = unrecorded_fallback_mode(root)
    selection: ItemSelection | None = None
    planned_escaped: frozenset[str] | None = None
    if shadow or select or audit:
        active_run = ci_run()
        used_plan = False
        if not audit and active_run is not None and active_run.leg:
            run_plan, _plan_why = read_run_plan(
                root, active_run.run_id, expected_tree=head_tree_id(root)
            )
            if run_plan is not None:
                lp = run_plan.legs.get(platform_leg(active_run.leg))
                if lp is not None and step in lp.selected_items:
                    sel_set = set(lp.selected_items[step])
                    sel_items = tuple(item for item in ordered if item in sel_set)
                    skip_items = tuple(item for item in ordered if item not in sel_set)
                    fps = dict(lp.skipped_fingerprints.get(step, {}))
                    reasons = {
                        item: ("proved" if item in skip_items else "planned")
                        for item in ordered
                    }
                    selection = ItemSelection(
                        selected=sel_items,
                        skipped=skip_items,
                        reasons=reasons,
                        fingerprints=fps,
                    )
                    planned_escaped = frozenset(run_plan.escaped_packages)
                    used_plan = True
        if not used_plan:
            bound = None
            if active_run is not None and active_run.shard.count > 1:
                from livery import git as _git

                try:
                    bound = checkout_time(root)
                except _git.GitError:
                    bound = None
            selection, shadow_why = shadow_select_items(
                root,
                ordered,
                step=step,
                run=active_run,
                store=store,
                before=bound,
                unrecorded_fallback=fallback_mode,
                packages=packages,
            )
            if shadow_why:
                print(f"  proved (shadow items): {shadow_why}")
                selection = None
        if selection is not None and shadow:
            print(
                f"  proved (shadow items): would run"
                f" {len(selection.selected)}/{len(ordered)} item(s),"
                f" skipping {len(selection.skipped)}"
            )

    to_run: tuple[str, ...] = ordered
    skipped_live: tuple[str, ...] = ()
    skipped_fps: dict[str, str] = {}
    if select and not audit and selection is not None:
        if planned_escaped is not None:
            escaped_pkgs = planned_escaped
        else:
            escaped_pkgs, _esc_why = active_escaped_packages(root, store=store)
        to_run, skipped_live = _filter_selected_items(
            ordered,
            packages=packages,
            selection=selection,
            escaped_pkgs=escaped_pkgs,
        )
        skipped_fps = {
            item: selection.fingerprints[item]
            for item in skipped_live
            if item in selection.fingerprints
        }
        if not to_run:
            record_ran_items(root, skipped=skipped_fps, narrowed=bool(skipped_live))
            if shadow and (active_run := ci_run()) is not None:
                measure_why = record_selection_measure(
                    root,
                    run=active_run,
                    selection=selection,
                    durations={},
                    step=step,
                    store=store,
                )
                if measure_why:
                    print(f"  measures: {measure_why}")
            return ()

    ensure_pth()
    cleaned_args = _strip_xdist_args(pytest_args)
    item_args = _item_pytest_args(root, pytest_args)
    resolved_root = str(root.resolve())
    nested_on_active_root = _is_active_observed_root(resolved_root)
    if nested_on_active_root and record:
        raise RuntimeError(
            "run_items(..., record=True) refused on active outer observed workspace"
        )
    raw_env: Mapping[str, str] = os.environ if env is None else env
    if nested_on_active_root:
        raw_env = {
            **{
                k: v
                for k, v in raw_env.items()
                if k not in (METER, PROFILE_DIR_VARIABLE, "LLVM_PROFILE_FILE")
                and not k.startswith(("COVERAGE_", "COV_CORE_"))
            },
            "LLVM_PROFILE_FILE": os.devnull,
        }
    base_env = pin_blas_threads(raw_env)
    exe = python_exe or sys.executable

    item_cov_files: dict[str, Path] = {}
    if base_env.get(METER):
        for item in to_run:
            cov_dir = item_coverage_dir(root, item)
            cov_dir.mkdir(parents=True, exist_ok=True)
            for stale in cov_dir.glob(f"{DATA_FILE}*"):
                stale.unlink(missing_ok=True)
            (cov_dir / ITEM_MARKER).write_text(item, encoding="utf-8")
            item_cov_files[item] = cov_dir / DATA_FILE

    norm_repeats = frozenset(_normalize_relpath(item) for item in repeat_items)
    jobs: list[tuple[int, str, int, str | None]] = []
    for idx, item in enumerate(to_run):
        count = repeat_count if (item in norm_repeats and repeat_count > 1) else 1
        if count == 1:
            jobs.append((idx, item, 0, None))
        else:
            for rep in range(count):
                jobs.append((idx, item, rep, _hash_seed(rep)))

    workers = (
        max(1, max_workers)
        if max_workers is not None
        else max(1, min(len(jobs), effective_worker_limit(base_env)))
    )

    fallback_cache: dict[str, str] = {}
    digesters = workspace_piece_digesters(root)
    member_pkgs = tuple(pkg for pkg in packages if pkg.path != WORKSPACE_TESTS)
    pkg_roots: tuple[str, ...] | None = None
    all_sys_paths: tuple[str, ...] | None = None
    reached_by_owner: dict[str, tuple[Package, ...]] = {}
    sys_paths_by_owner: dict[str, tuple[str, ...]] = {}
    allowed_prefixes_by_owner: dict[str, tuple[str, ...]] = {}
    hidden_dists_by_owner: dict[str, str] = {}
    unit_reach_by_owner: dict[str, frozenset[str]] = {}
    full_graph: RepositoryGraph | None = None
    workspace_reach: frozenset[str] | None = None
    if (root / "workshop.toml").is_file():
        try:
            pkg_roots = package_roots(root)
        except (ValueError, OSError):
            pkg_roots = None
    try:
        all_sys_paths = tuple(
            str((pkg_dir / "tests").resolve())
            for pkg_dir in package_directories(root)
            if (pkg_dir / "tests").is_dir()
        )
    except (ValueError, OSError):
        all_sys_paths = None
    if (root / "workshop.toml").is_file() and member_pkgs:
        by_path = {pkg.path: pkg for pkg in member_pkgs}
        full_graph = build_repository_graph(root, member_pkgs)
        workspace_reach = full_graph.nodes
        harness_suffix = f":{PART_TEST_HARNESS}"
        harness_owner_paths = {
            edge.target[: -len(harness_suffix)]
            for edge in full_graph.edges
            if edge.target.endswith(harness_suffix)
        }
        harness_dirs = tuple(
            str(p.directory.resolve())
            for p in member_pkgs
            if p.path in harness_owner_paths
        )
        graph = build_repository_graph(root, member_pkgs, harness_map={})
        allowed_parts = (PART_TESTS, PART_SOURCE, PART_CONFIG)
        for pkg in member_pkgs:
            reached_nodes = graph.reach(node_id(pkg.path, PART_TESTS), purpose="test")
            reached_owners = {pkg.path}
            for nid in reached_nodes:
                owner, sep, part = nid.rpartition(":")
                if not sep or owner == "." or part not in allowed_parts:
                    continue
                pkg_owner = owner
                if pkg_owner not in by_path:
                    while "/" in pkg_owner:
                        pkg_owner = pkg_owner.rsplit("/", 1)[0]
                        if pkg_owner in by_path:
                            break
                if pkg_owner in by_path:
                    reached_owners.add(pkg_owner)
            ordered_reached = tuple(p for p in member_pkgs if p.path in reached_owners)
            reached_by_owner[pkg.path] = ordered_reached
            sys_paths_by_owner[pkg.path] = tuple(
                str((p.directory / "tests").resolve())
                for p in ordered_reached
                if (p.directory / "tests").is_dir()
            )
            allowed_prefixes_by_owner[pkg.path] = tuple(
                dict.fromkeys(
                    (
                        *(str(p.directory.resolve()) for p in ordered_reached),
                        *harness_dirs,
                    )
                )
            )
            hidden_names = sorted(
                {
                    p.name.lower().replace("_", "-").replace(".", "-")
                    for p in member_pkgs
                    if p.path not in reached_owners and p.name
                }
            )
            hidden_dists_by_owner[pkg.path] = ",".join(hidden_names)
            unit_reach_by_owner[pkg.path] = unit_test_reach(full_graph, pkg)
    runs_by_index: dict[int, list[tuple[int, ItemOutcome]]] = {}
    outer_profile = base_env.get(PROFILE_DIR_VARIABLE, "").strip()
    profile_fragments: list[tuple[int, Path]] = []
    tmp_root = Path(tempfile.mkdtemp(prefix="livery-items-"))
    try:
        if workers == 1:
            for idx, item, rep, seed in jobs:
                item_scratch = tmp_root / f"item-{idx}-r{rep}"
                item_profile = (item_scratch / "profile") if outer_profile else None
                owner_pkg = _package_for_item(item, packages)
                owner_path = owner_pkg.path if owner_pkg is not None else ""
                outcome = _run_one_item(
                    root,
                    item,
                    item_scratch,
                    base_args=item_args,
                    base_env=base_env,
                    python_exe=exe,
                    on_start=on_start,
                    profile_dir=item_profile,
                    package=owner_pkg,
                    packages=packages,
                    reached_packages=reached_by_owner.get(owner_path, ()),
                    digesters=digesters,
                    precomputed_roots=pkg_roots,
                    precomputed_sys_paths=sys_paths_by_owner.get(
                        owner_path, all_sys_paths
                    ),
                    allowed_repo_prefixes=allowed_prefixes_by_owner.get(owner_path),
                    hidden_dists=hidden_dists_by_owner.get(owner_path, ""),
                    reach_graph=full_graph,
                    unit_reach=unit_reach_by_owner.get(owner_path, workspace_reach),
                    fallback_mode=fallback_mode,
                    fallback_cache=fallback_cache,
                    hash_seed=seed,
                    coverage_file=item_cov_files.get(item),
                    resolved_root=resolved_root,
                )
                runs_by_index.setdefault(idx, []).append((rep, outcome))
                if item_profile is not None:
                    profile_fragments.append((0, item_profile))
        else:
            slots: queue.SimpleQueue[int] = queue.SimpleQueue()
            for slot in range(workers):
                slots.put(slot)

            def _run_slotted(
                idx: int, item: str, rep: int, seed: str | None
            ) -> tuple[int, int, ItemOutcome, Path | None]:
                slot = slots.get()
                try:
                    item_scratch = tmp_root / f"item-{idx}-r{rep}"
                    item_profile = (item_scratch / "profile") if outer_profile else None
                    owner_pkg = _package_for_item(item, packages)
                    owner_path = owner_pkg.path if owner_pkg is not None else ""
                    outcome = _run_one_item(
                        root,
                        item,
                        item_scratch,
                        base_args=item_args,
                        base_env=base_env,
                        python_exe=exe,
                        on_start=on_start,
                        profile_dir=item_profile,
                        package=owner_pkg,
                        packages=packages,
                        reached_packages=reached_by_owner.get(owner_path, ()),
                        digesters=digesters,
                        precomputed_roots=pkg_roots,
                        precomputed_sys_paths=sys_paths_by_owner.get(
                            owner_path, all_sys_paths
                        ),
                        allowed_repo_prefixes=allowed_prefixes_by_owner.get(owner_path),
                        hidden_dists=hidden_dists_by_owner.get(owner_path, ""),
                        reach_graph=full_graph,
                        unit_reach=unit_reach_by_owner.get(owner_path, workspace_reach),
                        fallback_mode=fallback_mode,
                        fallback_cache=fallback_cache,
                        hash_seed=seed,
                        coverage_file=item_cov_files.get(item),
                        resolved_root=resolved_root,
                    )
                    return slot, rep, outcome, item_profile
                finally:
                    slots.put(slot)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_to_idx: dict[
                    Future[tuple[int, int, ItemOutcome, Path | None]], int
                ] = {
                    pool.submit(_run_slotted, idx, item, rep, seed): idx
                    for idx, item, rep, seed in jobs
                }
                for future in as_completed(future_to_idx):
                    idx = future_to_idx[future]
                    slot, rep, outcome, item_profile = future.result()
                    runs_by_index.setdefault(idx, []).append((rep, outcome))
                    if item_profile is not None:
                        profile_fragments.append((slot, item_profile))
        if outer_profile and profile_fragments:
            _merge_profile_fragments(profile_fragments, Path(outer_profile))
    finally:
        # Avoid `TemporaryDirectory(ignore_cleanup_errors=True)` which on
        # Python 3.14 still raises `PermissionError` in `_resetperms` when
        # Docker leaves root-owned files inside `basetemp`.
        _unlock_readonly_tree(tmp_root)
        shutil.rmtree(tmp_root, ignore_errors=True)

    per_item_runs = [
        [out for _, out in sorted(runs_by_index[i], key=lambda pair: pair[0])]
        for i in range(len(to_run))
    ]
    outcomes = tuple(_aggregate_repeats(runs) for runs in per_item_runs)
    if audit and selection is not None:
        red_items = [o.item for o in outcomes if o.verdict == "red"]
        escapes = detect_item_escapes(
            root,
            step=step,
            selection=selection,
            red_items=red_items,
            packages=packages,
            store=store,
        )
        if escapes:
            esc_by_item = {esc.item: esc for esc in escapes}
            esc_why = record_escapes(root, escapes, local=local, store=store)
            for esc in escapes:
                changed = ", ".join(esc.changed_files) or "(unknown)"
                print(
                    f"  ESCAPE: {esc.unit} proved green but failed on scheduled"
                    f" audit (changed: {changed}); putting {esc.package} back to"
                    " whole runs"
                )
            if esc_why:
                print(f"  proved (escapes): {esc_why}")
            outcomes = tuple(
                ItemOutcome(
                    item=o.item,
                    code=o.code,
                    collected=o.collected,
                    verdict=o.verdict,
                    stdout=o.stdout,
                    stderr=o.stderr,
                    read_set=o.read_set,
                    duration=o.duration,
                    repeats=o.repeats,
                    repeat_verdicts=o.repeat_verdicts,
                    escaped=True,
                    escape_changed=esc_by_item[o.item].changed_files,
                    deselected=o.deselected,
                )
                if o.item in esc_by_item
                else o
                for o in outcomes
            )
    effective_record = record and not _args_disable_recording(cleaned_args, base_env)
    ran_fps: dict[str, str] = {}
    to_record: list[tuple[str, str, ItemReadSet]] = []
    for runs in per_item_runs:
        collected_runs = [o for o in runs if o.collected and o.read_set is not None]
        if not collected_runs or any(o.deselected for o in collected_runs):
            ran_fps[runs[0].item] = ""
            continue
        shared_rs = (
            _union_read_sets(
                [o.read_set for o in collected_runs if o.read_set is not None]
            )
            if len(collected_runs) > 1
            else collected_runs[0].read_set
        )
        assert shared_rs is not None
        ran_fps[runs[0].item] = (
            ""
            if shared_rs.unrecorded and not shared_rs.fallback_fingerprint
            else shared_rs.fingerprint()
        )
        if effective_record:
            for o in collected_runs:
                to_record.append((o.item, o.verdict, shared_rs))
    if to_record:
        why = record_item_observations(root, step, to_record, local=local, store=store)
        if why:
            print(f"  proved (items): {why}")
        else:
            unrec = sum(1 for _, _, rs in to_record if rs.unrecorded)
            suffix = f" ({unrec} unrecorded)" if unrec else ""
            print(f"  proved (items): recorded {len(to_record)} item(s){suffix}")
    if not nested_on_active_root:
        record_ran_items(
            root,
            ran=ran_fps,
            skipped=skipped_fps,
            narrowed=bool(skipped_live),
        )
    if shadow and selection is not None and (active_run := ci_run()) is not None:
        item_durations = {o.item: o.duration for o in outcomes}
        measure_why = record_selection_measure(
            root,
            run=active_run,
            selection=selection,
            durations=item_durations,
            step=step,
            store=store,
        )
        if measure_why:
            print(f"  measures: {measure_why}")
    return outcomes


def _expand_targets(root: Path, targets: Sequence[str]) -> tuple[str, ...]:
    """Expand test directories in *targets* to sorted repo-relative test files."""
    found: list[str] = []
    for raw in targets:
        rel = _normalize_relpath(raw)
        candidate = root / rel
        if candidate.is_file():
            found.append(rel)
        elif candidate.is_dir():
            for path in sorted(candidate.rglob("*.py"), key=lambda p: p.as_posix()):
                if path.is_file() and (
                    path.name.startswith("test_") or path.name.endswith("_test.py")
                ):
                    found.append(path.relative_to(root).as_posix())
    return tuple(dict.fromkeys(found))


def _discover_suites(root: Path) -> tuple[Package, ...]:
    """Discover member packages plus workspace suite under *root* (failing open)."""
    packages: tuple[Package, ...] = ()
    if (root / "packages").is_dir():
        try:
            packages = discover_packages(root)
        except (ValueError, OSError):
            packages = ()
    try:
        ws_suite = workspace_suite(root)
    except (ValueError, OSError):
        ws_suite = None
    return (*packages, ws_suite) if ws_suite is not None else packages


def _record_package_verdicts(
    root: Path,
    items: Sequence[str],
    outcomes: Sequence[ItemOutcome],
) -> None:
    """Attribute per-package verdicts from *outcomes* and proved-skipped *items*."""
    packages = _discover_suites(root)
    if not packages:
        return
    outcome_by_item = {_normalize_relpath(o.item): o.verdict for o in outcomes}
    per_pkg: dict[str, set[str]] = {}
    for raw_item in items:
        norm = _normalize_relpath(raw_item)
        pkg = _package_for_item(norm, packages)
        if pkg is None:
            continue
        # An item handed to run_items that did not execute was proved green by
        # live item selection; ran items carry their observed verdict.
        verdict = outcome_by_item.get(norm, "green")
        per_pkg.setdefault(pkg.path, set()).add(verdict)
    verdicts: dict[str, str] = {}
    for pkg_path, seen in per_pkg.items():
        if "red" in seen:
            verdicts[pkg_path] = "red"
        elif "green" in seen:
            verdicts[pkg_path] = "green"
        else:
            verdicts[pkg_path] = "skipped"
    if verdicts:
        record_target_verdicts(verdicts)


def item_runner(root: Path) -> Callable[..., list[str]]:
    """Answer ``python.test.item-runner`` with `ci_item_runner`."""
    del root
    return ci_item_runner


def ci_item_runner(
    *pytest_args: str,
    dirs: tuple[str, ...],
    root: Path,
    env: Mapping[str, str],
    serial: bool = False,
) -> list[str]:
    """Answer ``python.test.item-runner``: run CI test items one process per file.

    Returns a list of failure descriptions (empty when every item passed or
    collected no tests). Prints captured output for every red item so CI
    logs carry the full failure trace.
    """
    items = _expand_targets(root, dirs)
    if not items:
        return []
    run = ci_run()
    durations: dict[str, float] = {}
    if run is not None and run.leg:
        run_plan, _plan_why = read_run_plan(
            root, run.run_id, expected_tree=head_tree_id(root)
        )
        lp = run_plan.legs.get(platform_leg(run.leg)) if run_plan is not None else None
        if lp is not None and lp.durations_loaded:
            durations = dict(lp.durations)
        else:
            loaded, _head, _rows, _why = read_durations(
                root, run.leg, before=checkout_time(root)
            )
            durations = dict(loaded)
    is_scheduled = env.get(TRIGGER_VARIABLE, os.environ.get(TRIGGER_VARIABLE, "")) in (
        "audit",
        "scheduled",
    )
    no_select = item_selection_disabled(env)
    changed_items = _changed_test_items(root, items, run)
    if changed_items:
        print(
            f"  proved (repeats): repeating {len(changed_items)} changed item(s)"
            f" {CHANGED_ITEM_REPEATS}x with distinct PYTHONHASHSEED"
        )
    outcomes = run_items(
        root,
        items,
        pytest_args=pytest_args,
        env=env,
        durations=durations,
        max_workers=1 if serial else None,
        record=True,
        local=run is None,
        shadow=run is not None,
        select=not is_scheduled and not no_select,
        audit=is_scheduled,
        repeat_items=changed_items,
    )
    _record_package_verdicts(root, items, outcomes)
    failures: list[str] = []
    for outcome in outcomes:
        if outcome.verdict == "red":
            if outcome.flaky:
                passed = sum(1 for v in outcome.repeat_verdicts if v == "green")
                failed = sum(1 for v in outcome.repeat_verdicts if v == "red")
                print(
                    f"  flaky: {outcome.item} passed {passed}/{outcome.repeats}"
                    f" repeats, failed {failed}/{outcome.repeats}"
                )
            if outcome.stdout:
                print(outcome.stdout, end="")
            if outcome.stderr:
                print(outcome.stderr, end="")
            if outcome.escaped:
                changed_desc = ", ".join(outcome.escape_changed) or "unknown"
                failures.append(f"{outcome.item} (ESCAPE: changed {changed_desc})")
            elif outcome.flaky:
                passed = sum(1 for v in outcome.repeat_verdicts if v == "green")
                failures.append(
                    f"{outcome.item} (flaky: {passed}/{outcome.repeats} green)"
                )
            else:
                failures.append(f"{outcome.item} (exit {outcome.code})")
    return failures
