"""Read a workshop contract; its keys are kebab-case, and the read enforces it.

``workshop.toml`` is the workspace contract at the root and a
package's contract in its directory. Every reader parses one through
[livery.workshop._contract.load_contract][], or
[livery.workshop._contract.parse_contract][] for text already in
hand, and a key spelled with an underscore refuses at any depth,
naming the key, its kebab-case spelling, and the file to fix. There
is no rewrite: a wrong spelling is one edit where the refusal points.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from livery.footman import fail
from livery.workshop_sdk import (
    TOMLDecodeError,
    TomlView,
    clear_toml_cache,
    open_toml,
    parse_toml_text,
)

if TYPE_CHECKING:
    from livery.workshop._packages import Package


def toml_string(value: str) -> str:
    """*value* as a TOML basic string, quotes and escapes included.

    A Windows path carries backslashes, which a basic string must
    escape; JSON's string syntax is the subset of TOML's that a
    path or a URL needs, so the JSON encoder is the writer.
    """
    return json.dumps(value)


#: The contract file's name, at the root and in each package directory.
CONTRACT = "workshop.toml"


def kebab(key: str) -> str:
    """*key* with every underscore replaced by a hyphen."""
    return key.replace("_", "-")


#: Contract tables whose child keys are external names (runner labels and
#: environment variable names) rather than workshop keywords, so underscores
#: inside them are valid.
_RAW_KEY_TABLES: frozenset[str] = frozenset({"ci.runner-env", "ci.variants"})


def underscore_keys(table: dict[str, Any], *, prefix: str = "") -> list[str]:
    """The dotted paths of every key under *table* spelled with an underscore.

    Walks nested tables and arrays of tables, so ``[[depends]]``
    entries and inline tables are judged like the top level. Tables
    listed in ``_RAW_KEY_TABLES`` hold external identifiers (such as
    runner labels and environment variable names) and are not walked.
    """
    found: list[str] = []
    for key, value in table.items():
        path = f"{prefix}{key}"
        if "_" in key:
            found.append(path)
        if path in _RAW_KEY_TABLES:
            continue
        if isinstance(value, dict):
            found += underscore_keys(value, prefix=f"{path}.")
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    found += underscore_keys(item, prefix=f"{path}.")
    return found


def parse_contract(text: str, *, where: str) -> dict[str, Any]:
    """Parse contract *text*; refuse a key spelled with an underscore.

    Args:
        text: The contract's TOML.
        where: How a refusal names the contract: its path, or the git
            ref it was read at.

    Returns:
        The parsed tables.

    Raises:
        Failed: when *text* is not TOML, or a key is spelled with an
            underscore, naming *where*.
    """
    try:
        data = parse_toml_text(text)
    except TOMLDecodeError as error:
        fail(f"{where}: not valid TOML: {error}")
    wrong = underscore_keys(data)
    if wrong:
        listed = ", ".join(
            f"{key} (spell it {kebab(key.split('.')[-1])})" for key in wrong
        )
        fail(
            f"{where}: contract keys are kebab-case; found {listed}."
            f" Rename each key in {where}."
        )
    return data


def spelled_list(names: tuple[str, ...] | list[str]) -> str:
    """*names* as a contract spells a list of them: ``["cmake", "conan"]``."""
    return "[" + ", ".join(toml_string(name) for name in names) + "]"


#: The contracts this process loaded and judged, by path and the stamps
#: of every file the judgement read: one parse serves the process, and a
#: contract edited since is parsed and judged again. Package discovery
#: loads every member's contract on each call, and a sync discovers
#: many times.
_CONTRACTS: dict[tuple[Any, ...], dict[str, Any]] = {}

#: Parsed TOML contract dicts keyed by ``(path, st_dev, st_ino, st_mtime_ns, st_size)``.
_PARSED_TOML: dict[tuple[str, int, int, int, int], dict[str, Any]] = {}

#: Raw unjudged root TOML tables keyed by path and stat.
_ROOT_TABLES: dict[tuple[str, int, int, int, int], dict[str, Any]] = {}

#: Discovered contract path strings keyed by root directory, with directory stamps.
_DirStamp = tuple[str, tuple[int, int] | None]
_CONTRACT_LISTING: dict[
    str,
    tuple[
        tuple[int, int] | None,
        tuple[_DirStamp, ...],
        tuple[object, ...],
        tuple[str, ...],
    ],
] = {}

#: Resolved workspace root per package contract path, validated by contract stamps.
_WORKSPACE_CACHE: dict[str, tuple[tuple[_DirStamp, ...], Path | None]] = {}

#: Active read-only evaluation scope memoizing root `_contract_key` values.
_EVAL_CONTRACT_KEYS: (
    dict[tuple[str, tuple[int, int, int, int], bool], tuple[Any, ...]] | None
) = None
_EVAL_DEPTH = 0


@contextmanager
def contract_eval_cache() -> Generator[None]:
    """Memoize root `_contract_key` calculations within one read-only walk.

    Read-only passes such as `filter_packages_for_leg`, `outputs`,
    `drift_check`, and `graph_problems` load the root contract many times
    without mutating files on disk. Within this block a root contract's
    expensive member/sparse/forge key is computed once per
    ``(path, own_stamp, live)`` and discarded as soon as the block exits, so
    any edit between calls invalidates immediately. The extensions'
    declaration files are asked for once as well
    (`livery.workshop._declaration.held_declarations`).
    """
    from livery.workshop._declaration import held_declarations

    global _EVAL_CONTRACT_KEYS, _EVAL_DEPTH
    if _EVAL_DEPTH == 0:
        _EVAL_CONTRACT_KEYS = {}
    _EVAL_DEPTH += 1
    try:
        with held_declarations():
            yield
    finally:
        _EVAL_DEPTH -= 1
        if _EVAL_DEPTH == 0:
            _EVAL_CONTRACT_KEYS = None


def _clone_toml(value: Any) -> Any:
    """Deep-copy parsed TOML data (dicts and lists; all TOML scalars are immutable)."""
    if isinstance(value, dict):
        return {k: _clone_toml(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_toml(v) for v in value]
    return value


def _clone_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy a parsed TOML contract mapping."""
    return {key: _clone_toml(value) for key, value in data.items()}


def _stamp(path: Path | str) -> tuple[int, int] | None:
    """A file's modification time and size, or None when it is not there."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return (found.st_mtime_ns, found.st_size)


def _resolved_stamp(path: Path) -> tuple[str, int, int, int, int]:
    """Return ``(abspath, st_dev, st_ino, st_mtime_ns, st_size)`` for *path*."""
    abs_path = os.path.abspath(str(path))
    found = os.stat(abs_path)
    return (abs_path, found.st_dev, found.st_ino, found.st_mtime_ns, found.st_size)


def _load_parsed_toml(
    path: Path, *, stamp_key: tuple[str, int, int, int, int] | None = None
) -> dict[str, Any]:
    """Parse contract TOML at *path* with in-process caching by path and stat."""
    key = stamp_key if stamp_key is not None else _resolved_stamp(path)
    cached = _PARSED_TOML.get(key)
    if cached is not None:
        return _clone_dict(cached)
    data = parse_contract(path.read_text("utf-8"), where=str(path))
    _PARSED_TOML[key] = _clone_dict(data)
    return data


def _contract_path_strings(
    root_str: str,
    *,
    sparse_stamp: tuple[object, ...] | None = None,
) -> tuple[str, ...]:
    """Cached sorted contract path strings under *root_str*, checked on dir mtime."""
    from livery.workshop._packages import (
        is_sparse_checkout,
        sparse_head_snapshot,
        sparse_state_stamp,
    )
    from livery.workshop._roots import SKIP_DIRS, raw_package_roots

    root_path = Path(root_str)
    root_contract = os.path.join(root_str, CONTRACT)
    root_stamp = _stamp(root_contract)
    active_sparse = (
        sparse_stamp if sparse_stamp is not None else sparse_state_stamp(root_path)
    )
    cached = _CONTRACT_LISTING.get(root_str)
    if cached is not None:
        old_root_stamp, old_dir_stamps, old_sparse_stamp, old_paths = cached
        if (
            old_root_stamp == root_stamp
            and old_sparse_stamp == active_sparse
            and all(_stamp(d) == dstamp for d, dstamp in old_dir_stamps)
        ):
            return old_paths

    paths: list[str] = []
    if root_stamp is not None:
        paths.append(root_contract)
    dir_stamps: list[_DirStamp] = []
    found_set: set[str] = set()
    roots = raw_package_roots(root_path)

    def _walk(directory: str) -> None:
        dir_stamps.append((directory, _stamp(directory)))
        try:
            with os.scandir(directory) as entries:
                children = sorted(
                    entry.path
                    for entry in entries
                    if entry.is_dir()
                    and not entry.name.startswith(".")
                    and entry.name not in SKIP_DIRS
                )
        except OSError:
            return
        for child in children:
            direct = os.path.join(child, CONTRACT)
            if os.path.isfile(direct):
                found_set.add(direct)
                continue
            _walk(child)

    for pkg_root in roots:
        base = os.path.join(root_str, *pkg_root.split("/"))
        base_stamp = _stamp(base)
        if base_stamp is None:
            dir_stamps.append((base, None))
            continue
        _walk(base)

    if active_sparse and is_sparse_checkout(root_path):
        sparse_contracts, _manifests, _nested = sparse_head_snapshot(root_path, roots)
        for pkg_path in sparse_contracts:
            found_set.add(os.path.join(root_str, *pkg_path.split("/"), CONTRACT))

    paths.extend(sorted(found_set))
    result = tuple(paths)
    _CONTRACT_LISTING[root_str] = (
        root_stamp,
        tuple(dir_stamps),
        active_sparse,
        result,
    )
    return result


def _contract_key(
    path: Path,
    workspace: Path | None,
    *,
    live: bool = False,
    stamp_key: tuple[str, int, int, int, int] | None = None,
) -> tuple[Any, ...]:
    """What a judgement of *path* depends on: its stamp and its workspace's.

    A package's contract is judged against the root's list, so the
    root's stamp is part of the key; a root's against every package's
    set and any active ``workshop-config`` stamp, so theirs are.
    """
    abs_path, st_dev, st_ino, mtime_ns, size = (
        stamp_key if stamp_key is not None else _resolved_stamp(path)
    )
    own_stamp = (st_dev, st_ino, mtime_ns, size)
    if workspace is not None:
        return (abs_path, own_stamp, _stamp(os.path.join(str(workspace), CONTRACT)))
    eval_cache = _EVAL_CONTRACT_KEYS
    eval_key = (abs_path, own_stamp, live)
    if eval_cache is not None:
        cached_key = eval_cache.get(eval_key)
        if cached_key is not None:
            return cached_key
    from livery.workshop._forge_config import forge_config_stamp
    from livery.workshop._packages import sparse_state_stamp

    root_dir = path.parent
    root_str = str(root_dir)
    sparse_stamp = sparse_state_stamp(root_dir)
    members = _contract_path_strings(root_str, sparse_stamp=sparse_stamp)
    member_stamps: list[tuple[str, tuple[int, int] | None]] = []
    missing_member = False
    for member in members:
        if member == abs_path:
            member_stamps.append((member, (mtime_ns, size)))
            continue
        mstamp = _stamp(member)
        if mstamp is None and not sparse_stamp:
            missing_member = True
            break
        member_stamps.append((member, mstamp))
    if missing_member:
        _CONTRACT_LISTING.pop(root_str, None)
        members = _contract_path_strings(root_str, sparse_stamp=sparse_stamp)
        member_stamps = [
            (member, (mtime_ns, size) if member == abs_path else _stamp(member))
            for member in members
        ]
    result = (
        abs_path,
        own_stamp,
        tuple(member_stamps),
        sparse_stamp,
        forge_config_stamp(root_dir, live=live),
    )
    if eval_cache is not None:
        eval_cache[eval_key] = result
    return result


def forget_contracts() -> None:
    """Drop every contract this process loaded, so the next load parses again."""
    from livery.workshop._roots import (
        _RAW_PACKAGE_ROOTS_CACHE,  # pyright: ignore[reportPrivateUsage]
    )

    _CONTRACTS.clear()
    _PARSED_TOML.clear()
    _ROOT_TABLES.clear()
    _CONTRACT_LISTING.clear()
    _WORKSPACE_CACHE.clear()
    _RAW_PACKAGE_ROOTS_CACHE.clear()
    clear_toml_cache()
    if _EVAL_CONTRACT_KEYS is not None:
        _EVAL_CONTRACT_KEYS.clear()
    runners_mod = sys.modules.get("livery.workshop._runners")
    if runners_mod is not None:
        clear_runners = getattr(runners_mod, "clear_runner_caches", None)
        if callable(clear_runners):
            clear_runners()


#: How many `unjudged` blocks are open in this process; while one is,
#: a load parses and judges no key. Second element tracks live-mode blocks.
_UNJUDGED: list[int] = [0, 0]


def is_unjudged() -> bool:
    """Whether contracts are currently loaded inside an `unjudged` block."""
    return _UNJUDGED[0] > 0


@contextmanager
def unjudged(*, live: bool = False) -> Generator[None]:
    """Load contracts inside the block without judging their keys.

    The sync opens it while it installs the extensions the lists name
    and no installed distribution declares yet: a key of such an
    extension has no declaration to be judged by until the install, and
    the judgement would refuse the very sync that installs it. A load
    inside the block still refuses a file that is not TOML and a key
    spelled with an underscore, merges any active ``workshop-config``
    (at live HEAD when *live* is True), and keeps nothing for a later
    load, which judges as usual.
    """
    _UNJUDGED[0] += 1
    if live:
        _UNJUDGED[1] += 1
    try:
        yield
    finally:
        _UNJUDGED[0] -= 1
        if live:
            _UNJUDGED[1] -= 1


def _sparse_contract_text(path: Path, workspace: Path) -> str | None:
    """Read an unmaterialized package contract from ``HEAD`` when sparse."""
    from livery.workshop._packages import is_sparse_checkout, sparse_file_bytes

    if not is_sparse_checkout(workspace):
        return None
    try:
        rel = path.relative_to(workspace).as_posix()
    except ValueError:
        return None
    raw = sparse_file_bytes(workspace, rel)
    return raw.decode("utf-8") if raw is not None else None


def load_contract_text(
    path: Path,
    text: str,
    *,
    workspace: Path | None = None,
    raw: bool = False,
) -> dict[str, Any]:
    """Parse and judge an in-memory package contract *text* located at *path*."""
    from livery.workshop._composition import closure
    from livery.workshop._contract_keys import BASE, judge, listed_extensions
    from livery.workshop._extensions import (
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
    )

    if raw or _UNJUDGED[0]:
        return parse_contract(text, where=str(path))
    resolved_workspace = (
        workspace if workspace is not None else _package_workspace(path)
    )
    root_stamp = (
        _stamp(os.path.join(str(resolved_workspace), CONTRACT))
        if resolved_workspace is not None
        else None
    )
    cache_key = (os.path.abspath(str(path)), "text", text, root_stamp)
    held = _CONTRACTS.get(cache_key)
    if held is not None:
        return _clone_dict(held)
    data = parse_contract(text, where=str(path))
    listed = None
    if resolved_workspace is not None:
        root = resolved_workspace / CONTRACT
        if root.is_file():
            names = list(listed_extensions(_root_tables(root)))
            listed = frozenset(closure(names, _requires_lookup()))
        else:
            listed = frozenset({BASE})
    problems = judge(data, contract="package", where=str(path), listed=listed)
    if problems:
        fail(f"{path}:\n" + "\n".join(f"  {line}" for line in problems))
    _CONTRACTS[cache_key] = _clone_dict(data)
    return data


def load_contract_unjudged(
    path: Path, *, live: bool = False, refresh: bool = False
) -> dict[str, Any]:
    """Parse *path* and merge active ``workshop-config`` without extension judging.

    Intended for Tier 1 isolated entry points (``govern``, ``publish``,
    ``queue``, deploy providers) that run without workspace extensions
    installed beside ``livery-workshop``. When *refresh* is true and no
    cached ``workshop-config`` exists locally yet, attempts a silent
    ``refresh_forge_config`` so isolated CI jobs still honour org defaults
    and enforcement.
    """
    if not path.is_file():
        workspace = _package_workspace(path)
        if workspace is not None:
            sparse_text = _sparse_contract_text(path, workspace)
            if sparse_text is not None:
                return parse_contract(sparse_text, where=str(path))
            return {}
    data = _load_parsed_toml(path)
    if _package_workspace(path) is None:
        from livery.workshop._forge_config import (
            merge_forge_config,
            refresh_forge_config,
            resolve_forge_config,
        )

        found = resolve_forge_config(path.parent, live=live)
        if found is None and refresh:
            refresh_forge_config(path.parent)
            found = resolve_forge_config(path.parent, live=live)
        if found is not None:
            data, _ = merge_forge_config(data, found, listed=None, judge_keys=False)
    return data


def load_contract(
    path: Path, *, live: bool = False, raw: bool = False
) -> dict[str, Any]:
    """Parse the contract at *path* and judge its keys; a refusal names the file.

    A contract is parsed and judged once per process; a later load
    answers from the first until the file, or one the judgement read,
    changes. The caller gets its own copy.

    For a root contract (when *raw* is False), merges any cached
    ``workshop-config`` repository (``[defaults]`` beneath the repo
    contract, ``[enforced]`` above it). Pass *live* to ignore any pinned
    SHA in ``.workshop-rendered`` and read HEAD of the cache.

    A contract under any configured package root is a package's, judged
    against the root's set, the extensions its workspace's root contract
    lists and those they require, and the package's own set, the
    extensions it lists and those they require. So a package holds the
    keys of what the root lists and of what it lists itself, and no
    other package's. Any other is a root contract, judged against the
    workspace's installed set
    (`livery.workshop._extensions.installed_set`): the root's set and
    every package's. Every problem is listed in one refusal
    (`livery.workshop._contract_keys.judge`). Inside an `unjudged`
    block a load parses (and merges ``workshop-config`` when not *raw*)
    and keeps nothing. When a sparse checkout is active and a package
    contract is unmaterialized on disk, its committed copy in ``HEAD``
    is read and judged instead.
    """
    from livery.workshop._composition import closure
    from livery.workshop._contract_keys import BASE, judge, listed_extensions
    from livery.workshop._extensions import (
        _requires_lookup,  # pyright: ignore[reportPrivateUsage]
        installed_set,
    )

    if not path.is_file():
        workspace = _package_workspace(path)
        if workspace is not None:
            sparse_text = _sparse_contract_text(path, workspace)
            if sparse_text is not None:
                return load_contract_text(
                    path, sparse_text, workspace=workspace, raw=raw
                )
            return {}
    if raw:
        return _load_parsed_toml(path)
    if _UNJUDGED[0]:
        return load_contract_unjudged(path, live=live or bool(_UNJUDGED[1]))
    stamp_key = _resolved_stamp(path)
    workspace = _package_workspace(path)
    key = _contract_key(path, workspace, live=live, stamp_key=stamp_key)
    held = _CONTRACTS.get(key)
    if held is not None:
        return _clone_dict(held)
    data = parse_contract(path.read_text("utf-8"), where=str(path))
    _PARSED_TOML[stamp_key] = _clone_dict(data)
    if workspace is not None:
        root = workspace / CONTRACT
        if root.is_file():
            names = list(listed_extensions(_root_tables(root)))
            listed = frozenset(closure(names, _requires_lookup()))
        else:
            listed = frozenset({BASE})
        problems = judge(data, contract="package", where=str(path), listed=listed)
    else:
        listed = listed_extensions(data) | set(installed_set(path.parent))
        problems = judge(data, contract="root", where=str(path), listed=listed)
        if problems:
            fail(f"{path}:\n" + "\n".join(f"  {line}" for line in problems))
        from livery.workshop._forge_config import (
            merge_forge_config,
            resolve_forge_config,
        )

        found = resolve_forge_config(path.parent, live=live)
        if found is not None:
            data, _ = merge_forge_config(data, found, listed=listed, judge_keys=True)
            problems = judge(data, contract="root", where=str(path), listed=listed)
    if problems:
        fail(f"{path}:\n" + "\n".join(f"  {line}" for line in problems))
    _CONTRACTS[key] = _clone_dict(data)
    return data


def read_contract(directory: Path) -> dict[str, Any]:
    """The contract in *directory*, its keys judged: the workspace's or a package's.

    *directory* is the workspace root or a package's directory, and the
    contract is its ``workshop.toml``. A package's contract is judged
    against the extensions the workspace lists, the root's against its
    own list, so a key of an extension the workspace does not list
    refuses naming the extension.

    Raises:
        Failed: when the contract holds a key no listed extension and
            not the workshop declares, or a value of the wrong type,
            naming the file and every such key.
        FileNotFoundError: when *directory* holds no contract.
    """
    return load_contract(directory / CONTRACT)


def read_package_contract(package: Package) -> dict[str, Any]:
    """Read *package*'s optional ``workshop.toml``, returning ``{}`` when absent.

    Handles sparse checkouts transparently when the contract is unmaterialized
    on disk and returns ``{}`` for synthetic out-of-root `Package` instances
    that carry no ``workshop.toml``. The contract of a package copied out of
    its workspace is parsed and not judged: no root contract beside it says
    which extensions its keys may belong to.
    """
    path = package.directory / CONTRACT
    if _package_workspace(path) is not None:
        return load_contract(path)
    if not path.is_file():
        return {}
    try:
        _ = package.root
    except ValueError:
        return load_contract(path, raw=True)
    return load_contract(path)


#: Subtree-only keys stripped before merging a ``[subtrees."<prefix>"]`` table.
_SUBTREE_ONLY_KEYS: frozenset[str] = frozenset(
    {"forbid-imports-from", "platform-runners"}
)


def _merge_package_layer(base: dict[str, Any], incoming: Mapping[str, Any]) -> None:
    """Merge one policy layer *incoming* onto *base* in place (deep-copying values)."""
    for key, value in incoming.items():
        if key == "owners" and isinstance(value, Mapping):
            inc_owners = dict(value)
            if "users" in inc_owners or "teams" in inc_owners:
                base["owners"] = _clone_toml(inc_owners)
            else:
                merged_owners = (
                    dict(base["owners"]) if isinstance(base.get("owners"), dict) else {}
                )
                merged_owners.update(_clone_toml(inc_owners))
                base["owners"] = merged_owners
            continue
        if key == "coverage" and isinstance(value, Mapping):
            merged_cov = (
                dict(base["coverage"]) if isinstance(base.get("coverage"), dict) else {}
            )
            inc_cov = dict(value)
            if inc_cov.get("required") is False and "floor" not in inc_cov:
                merged_cov.pop("floor", None)
            elif (
                merged_cov.get("required") is False
                and "floor" in inc_cov
                and "required" not in inc_cov
            ):
                merged_cov.pop("required", None)
            _merge_package_layer(merged_cov, inc_cov)
            base["coverage"] = merged_cov
            continue
        if key == "phases" and isinstance(value, Mapping):
            merged_phases = (
                dict(base["phases"]) if isinstance(base.get("phases"), dict) else {}
            )
            for phase, inc_phase in value.items():
                if not isinstance(inc_phase, Mapping):
                    continue
                cur_phase = (
                    dict(merged_phases[phase])
                    if isinstance(merged_phases.get(phase), dict)
                    else {}
                )
                phase_scalars = {
                    opt
                    for opt, val in inc_phase.items()
                    if not isinstance(val, Mapping)
                }
                if phase_scalars:
                    for step_name, step_tbl in list(cur_phase.items()):
                        if isinstance(step_tbl, dict):
                            cleaned = {
                                sk: sv
                                for sk, sv in step_tbl.items()
                                if sk not in phase_scalars
                            }
                            if cleaned:
                                cur_phase[step_name] = cleaned
                            else:
                                cur_phase.pop(step_name, None)
                _merge_package_layer(cur_phase, inc_phase)
                merged_phases[phase] = cur_phase
            base["phases"] = merged_phases
            continue
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            _merge_package_layer(base[key], value)
        else:
            base[key] = _clone_toml(
                dict(value) if isinstance(value, Mapping) else value
            )


def _root_package_defaults(root_data: Mapping[str, Any]) -> dict[str, Any]:
    """Extract package-inheritable defaults from a root contract mapping."""
    defaults: dict[str, Any] = {}
    workspace = root_data.get("workspace")
    if isinstance(workspace, Mapping):
        raw_license = workspace.get("license")
        if isinstance(raw_license, str) and raw_license.strip():
            defaults["license"] = raw_license.strip()
    toolchain = root_data.get("toolchain")
    if isinstance(toolchain, Mapping):
        for ext_name, ext_tbl in toolchain.items():
            if isinstance(ext_tbl, Mapping) and ext_tbl:
                defaults[str(ext_name)] = _clone_toml(dict(ext_tbl))
    cov = root_data.get("coverage")
    if isinstance(cov, Mapping):
        cov_defaults = {
            k: _clone_toml(cov[k]) for k in ("floor", "epsilon") if k in cov
        }
        if cov_defaults:
            defaults["coverage"] = cov_defaults
    release = root_data.get("release")
    if isinstance(release, Mapping) and "prove" in release:
        defaults["release"] = {"prove": _clone_toml(release["prove"])}
    tests = root_data.get("tests")
    if isinstance(tests, Mapping) and "selection" in tests:
        defaults["tests"] = {"selection": _clone_toml(tests["selection"])}
    return defaults


def effective_package_contract(
    root: Path | None,
    package: Package,
    *,
    include_package: bool = True,
    root_contract: Mapping[str, Any] | None = None,
    package_contract: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return *package*'s effective policy contract after inheritance.

    Merges layers in precedence order:
    ``root defaults -> shallowest-to-deepest enclosing [subtrees."<prefix>"]``
    ``-> <package>/workshop.toml``.

    Subtree-only keys (``forbid-imports-from``, ``platform-runners``) are
    stripped before merging. ``owners`` replaces whole when ``users`` or
    ``teams`` is set; ``coverage.required = false`` clears an inherited
    ``floor`` (and vice versa); and phase-level scalar options clear matching
    keys from inherited step sub-tables.
    """
    ws_root: Path | None = root
    if ws_root is None:
        try:
            ws_root = package.root
        except ValueError:
            ws_root = None
    if root_contract is not None:
        root_data: Mapping[str, Any] | None = root_contract
    elif ws_root is not None and (ws_root / CONTRACT).is_file():
        root_data = load_contract(ws_root / CONTRACT)
    else:
        root_data = None

    merged: dict[str, Any] = (
        _root_package_defaults(root_data) if root_data is not None else {}
    )
    raw_subtrees = root_data.get("subtrees") if root_data is not None else None
    if isinstance(raw_subtrees, Mapping):
        matched: list[tuple[tuple[int, int, str], Mapping[str, Any]]] = []
        for raw_prefix, raw_table in raw_subtrees.items():
            if not isinstance(raw_prefix, str) or not isinstance(raw_table, Mapping):
                continue
            norm = raw_prefix.strip().replace("\\", "/").strip("/")
            if not norm:
                continue
            if package.path == norm or package.path.startswith(f"{norm}/"):
                matched.append(((norm.count("/"), len(norm), norm), raw_table))
        matched.sort(key=lambda item: item[0])
        for _sort_key, raw_table in matched:
            layer = {k: v for k, v in raw_table.items() if k not in _SUBTREE_ONLY_KEYS}
            _merge_package_layer(merged, layer)

    if include_package:
        own = (
            package_contract
            if package_contract is not None
            else read_package_contract(package)
        )
        _merge_package_layer(merged, own)
    return merged


def _has_toml_entries(value: object) -> bool:
    """Whether parsed TOML *value* contains at least one non-empty leaf or list."""
    if isinstance(value, dict):
        return any(_has_toml_entries(entry) for entry in value.values())
    if isinstance(value, list):
        return bool(value)
    return True


def is_empty_contract_toml(text: str) -> bool:
    """Whether TOML *text* holds no keys or non-empty tables/lists."""
    stripped = text.strip()
    if not stripped:
        return True
    try:
        parsed = parse_toml_text(text)
    except TOMLDecodeError:
        return False
    return not _has_toml_entries(parsed)


def write_or_unlink_package_contract(path: Path, text: str) -> bool:
    """Write *text* to package contract *path*, or unlink it when empty.

    Returns ``True`` when the file exists after the operation and ``False``
    when it was unlinked (or left absent) because no keys remain.
    """
    if is_empty_contract_toml(text):
        if path.is_file():
            path.unlink()
            forget_contracts()
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text if text.endswith("\n") else text + "\n"
    path.write_text(normalized, encoding="utf-8", newline="\n")
    forget_contracts()
    return True


def rewrite_package_scalar(
    path: Path,
    section: str,
    key: str,
    value: str | None,
    *,
    comment: str = "",
) -> bool:
    """Set or remove ``[<section>] <key>`` in package contract *path*.

    Creates *path* on demand when setting a value on a contractless package
    and unlinks *path* when removing its last key leaves it empty. Returns
    ``True`` when *path* exists after the write, ``False`` otherwise.
    """
    from livery.workshop._balance import holds_section_key, rewrite_scalar

    if not path.is_file():
        if value is None:
            return False
        updated = rewrite_scalar("", section, key, value, comment=comment)
        return write_or_unlink_package_contract(path, updated)
    text = path.read_text(encoding="utf-8")
    current = load_contract(path).get(section)
    if (
        isinstance(current, dict)
        and current.get(key) is not None
        and not holds_section_key(text, section, key)
    ):
        fail(
            f"[{section}] {key} is not a key of the [{section}] table in {path.name}"
            f" (a dotted key): spell it `{key} = ...` under [{section}] to rewrite it"
        )
    updated = rewrite_scalar(text, section, key, value, comment=comment)
    return write_or_unlink_package_contract(path, updated)


def _has_intermediate_contract(base: Path, pkg_dir: Path) -> bool:
    """Whether any directory between *base* and *pkg_dir* holds ``workshop.toml``."""
    cur = pkg_dir.parent
    while cur != base and cur != cur.parent:
        if (cur / CONTRACT).is_file():
            return True
        cur = cur.parent
    return False


def _package_workspace(path: Path) -> Path | None:
    """The workspace root of the package contract at *path*; None for a root's.

    A package sits at any depth beneath one of its workspace's
    configured ``[workspace] package-roots`` directories (defaulting to
    ``packages``), with no enclosing package directory holding a
    ``workshop.toml`` between the package root and *path*.
    """
    from livery.workshop._roots import PACKAGES_DIR, raw_package_roots

    abs_path = os.path.abspath(str(path))
    cached = _WORKSPACE_CACHE.get(abs_path)
    if cached is not None:
        stamps, cached_ws = cached
        if all(_stamp(target) == expected for target, expected in stamps):
            return cached_ws

    pkg_dir = path.parent
    checked: list[_DirStamp] = []
    for ancestor in pkg_dir.parents:
        root_file = os.path.join(str(ancestor), CONTRACT)
        root_stamp = _stamp(root_file)
        checked.append((root_file, root_stamp))
        if root_stamp is None:
            continue
        rel = pkg_dir.relative_to(ancestor).as_posix()
        for pkg_root in raw_package_roots(ancestor):
            if rel.startswith(f"{pkg_root}/") and not _has_intermediate_contract(
                ancestor / pkg_root, pkg_dir
            ):
                base = ancestor / pkg_root
                inter = pkg_dir.parent
                while inter != base and inter != inter.parent:
                    inter_file = os.path.join(str(inter), CONTRACT)
                    checked.append((inter_file, None))
                    inter = inter.parent
                _WORKSPACE_CACHE[abs_path] = (tuple(checked), ancestor)
                return ancestor
    # Fallback for rootless layouts without a root workshop.toml.
    for ancestor in pkg_dir.parents:
        if ancestor.name == PACKAGES_DIR and not _has_intermediate_contract(
            ancestor, pkg_dir
        ):
            inter = pkg_dir.parent
            while inter != ancestor and inter != inter.parent:
                inter_file = os.path.join(str(inter), CONTRACT)
                checked.append((inter_file, None))
                inter = inter.parent
            _WORKSPACE_CACHE[abs_path] = (tuple(checked), ancestor.parent)
            return ancestor.parent
    _WORKSPACE_CACHE[abs_path] = (tuple(checked), None)
    return None


def _root_tables(path: Path) -> TomlView | dict[str, Any]:
    """The root contract's tables, unjudged: a package's read needs its list."""
    try:
        return open_toml(path)
    except (OSError, TOMLDecodeError, UnicodeDecodeError):
        return {}


def contract_paths(root: Path) -> list[Path]:
    """The root contract and every member's, the ones that exist."""
    return [Path(p) for p in _contract_path_strings(str(root))]
