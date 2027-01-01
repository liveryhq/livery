"""Telemetry snapshot collector and rolling state-store index writer for Observatory."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from livery.extensions.observatory._contract import (
    ObservatoryConfig,
    ObservatoryRates,
    read_contract,
    read_observatory_config,
)
from livery.footman import Failed
from livery.workshop_sdk import (
    ExecRequest,
    SdkError,
    TOMLDecodeError,
    answer,
    is_host_bound,
    parse_toml_text,
    read_series,
    read_text,
    write_series,
)
from livery.workshop_sdk import (
    exec as sdk_exec,
)

_TRACE_NAMESPACE = "refs/workshop-trace/"
_MANIFEST_MARKERS = (
    "workshop.toml",
    "pyproject.toml",
    "Cargo.toml",
    "CMakeLists.txt",
    "conanfile.py",
    "package.json",
)


@dataclass(frozen=True)
class SeriesDescriptor:
    """Declarative state-store series descriptor exported by Observatory."""

    name: str
    window: int = 200
    ci_only: bool = True


@dataclass(frozen=True)
class _PkgRef:
    path: str
    directory: Path


@dataclass(frozen=True)
class _DestRef:
    name: str
    mode: str
    effective_provider: str


#: Rolling single-file state-store series serving ``index.json`` over raw git refs.
OBSERVATORY_INDEX = SeriesDescriptor("observatory/index", window=1, ci_only=False)

#: Row filename written inside ``refs/workshop/observatory/index``.
INDEX_FILENAME = "index.json"

#: Queue slot state series mirrored from ``livery-extensions-queue`` when present.
_QUEUE_STATE = SeriesDescriptor("queue/state", window=50, ci_only=False)

_PR_REF_RE = re.compile(r"^refs/pull/(\d+)/")
_RUNNER_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SKIP_RUNNERS_ENV = "LIVERY_SKIP_RUNNERS"
_ORIGIN_SLUG_RE = re.compile(
    r"^(?:https?://[^/]+/|[^@/\s]+@[^:/\s]+:)([^/:]+/[^/:]+?)(?:\.git)?/?$"
)
_ORIGIN_HOST_RE = re.compile(r"^(?:(https?)://([^/]+)/|[^@/\s]+@([^:/\s]+):)")

_SCHEDULE_LABELS: dict[str, tuple[str, str]] = {
    "audit": (
        "Full-Matrix & Oldest-Python Audit",
        "Runs every package across configured OSes and oldest Python when main moves",
    ),
    "maintenance": (
        "Self-Healing Maintenance",
        "Recovers dropped schedules, large push diffs, and interrupted release waves",
    ),
    "balance": (
        "Automatic Shard Rebalancer",
        "Computes balanced per-OS shard counts from timings and opens an auto-merge PR",
    ),
    "toolroom-refresh": (
        "Upstream Tool Discovery",
        "Checks upstream tool releases and opens verified bump pull requests",
    ),
    "e2e": (
        "Live Cross-Forge E2E",
        "Exercises end-to-end verification and release scenarios from main",
    ),
    "release-rehearse": (
        "Dry-Run Release Rehearsal",
        "Builds and verifies every releasable wheel in a clean isolated environment",
    ),
    "tool-hosts": (
        "Toolroom Host Matrix",
        "Verifies pinned native tool binaries unpack and run across target hosts",
    ),
}


def store_series(_root: Path | None = None) -> tuple[SeriesDescriptor, ...]:
    """Answer ``store.series`` so the state-store janitor bounds Observatory."""
    return (OBSERVATORY_INDEX,)


def _bound_matches(root: Path) -> bool:
    if not is_host_bound():
        return False
    return Path(str(answer("workshop.workspace-dir"))).resolve() == root.resolve()


def _remote_url(root: Path) -> str:
    """Return ``remote.origin.url`` for *root*, or empty when unconfigured."""
    if _bound_matches(root):
        try:
            res = sdk_exec(ExecRequest(("git", "config", "--get", "remote.origin.url")))
        except SdkError:
            return ""
        return (
            res.stdout.decode("utf-8", errors="replace").strip()
            if res.exit_code == 0
            else ""
        )
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _has_origin_remote(root: Path) -> bool:
    return bool(_remote_url(root))


def forge_repository(root: Path) -> str:
    """Resolve ``<owner>/<repo>`` slug via the bound SDK host or contract."""
    if _bound_matches(root):
        info: Mapping[str, Any] = answer("workshop.forge-info")
        return str(info.get("repository") or "").strip()
    contract = read_contract(root)
    forge = contract.get("forge")
    ws = contract.get("workspace")
    owner = (
        str(forge.get("owner") or "").strip("/") if isinstance(forge, Mapping) else ""
    )
    name = str(ws.get("name") or "").strip("/") if isinstance(ws, Mapping) else ""
    return f"{owner}/{name}" if owner and name else ""


def main_check_policy(root: Path) -> str:
    """Resolve ``main-check`` policy via the bound SDK host or contract."""
    if _bound_matches(root):
        ci_ctx: Mapping[str, Any] = answer("workshop.ci-context")
        return str(ci_ctx.get("main_check_policy") or "if-unproved")
    contract = read_contract(root)
    ci_tbl = contract.get("ci")
    mc_val = ci_tbl.get("main-check") if isinstance(ci_tbl, Mapping) else None
    if isinstance(mc_val, str):
        return mc_val.strip()
    ws = contract.get("workspace")
    exts = ws.get("extensions") if isinstance(ws, Mapping) else None
    if isinstance(exts, list) and any(
        (x == "queue" or (isinstance(x, Mapping) and x.get("name") == "queue"))
        for x in exts
    ):
        return "never"
    return "if-unproved"


def discover_packages(root: Path) -> list[_PkgRef]:
    """Discover workspace packages via the bound SDK host or standalone scan."""
    if _bound_matches(root):
        raw_pkgs = answer("workshop.packages")
        if isinstance(raw_pkgs, list):
            return [
                _PkgRef(
                    path=str(item["path"]),
                    directory=(
                        root
                        if str(item["path"]) in ("", ".")
                        else root / str(item["path"])
                    ),
                )
                for item in raw_pkgs
                if isinstance(item, Mapping) and item.get("path")
            ]
    contract = read_contract(root)
    ws = contract.get("workspace")
    pkg_roots = ws.get("package-roots") if isinstance(ws, Mapping) else None
    raw_roots: list[Any] = pkg_roots if isinstance(pkg_roots, list) else ["packages"]
    found: list[_PkgRef] = []
    for rel_root in raw_roots:
        base = root / str(rel_root)
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if child.is_dir() and any(
                (child / marker).is_file() for marker in _MANIFEST_MARKERS
            ):
                rel = child.relative_to(root).as_posix()
                found.append(_PkgRef(path=rel, directory=child))
    return found


def resolve_destinations(root: Path) -> list[_DestRef]:
    """Resolve deployment destinations via the bound SDK host or contract."""
    if _bound_matches(root):
        raw_dests = answer("workshop.destinations")
        if isinstance(raw_dests, list):
            return [
                _DestRef(
                    name=str(item.get("name") or ""),
                    mode=str(item.get("mode") or "normal"),
                    effective_provider=str(item.get("effective_provider") or ""),
                )
                for item in raw_dests
                if isinstance(item, Mapping)
            ]
    contract = read_contract(root)
    deploy_tbl = contract.get("deploy")
    d_map = deploy_tbl if isinstance(deploy_tbl, Mapping) else {}
    mode_raw = str(d_map.get("mode") or "normal").strip()
    providers = (
        d_map.get("providers") if isinstance(d_map.get("providers"), Mapping) else {}
    )
    dest_tbl = contract.get("destinations")
    if not isinstance(dest_tbl, Mapping):
        return []
    out: list[_DestRef] = []
    for kind, entries in dest_tbl.items():
        if not isinstance(entries, list):
            continue
        override = (
            str(providers.get(kind) or "").strip()
            if isinstance(providers, Mapping)
            else ""
        )
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            name = str(entry.get("name") or kind).strip()
            enabled = entry.get("enabled", True) is not False and mode_raw != "off"
            declared = override or str(entry.get("provider") or "").strip()
            eff_mode = (
                "skipped"
                if not enabled
                else ("local" if mode_raw == "local" else "normal")
            )
            eff_prov = "local-folder" if eff_mode == "local" else declared
            out.append(_DestRef(name=name, mode=eff_mode, effective_provider=eff_prov))
    return out


def ceil_minutes(duration_ms: int | float) -> int:
    """Round *duration_ms* up to whole billed Actions minutes (min 1 if > 0)."""
    if duration_ms <= 0:
        return 0
    return max(1, math.ceil((float(duration_ms) / 1000.0) / 60.0))


def _resolve_repo_slug(root: Path, explicit: str) -> str:
    if explicit.strip():
        return explicit.strip()
    url = _remote_url(root)
    match = _ORIGIN_SLUG_RE.match(url)
    if match is not None:
        return match.group(1)
    found = forge_repository(root).strip()
    if found:
        return found
    contract = read_contract(root)
    ws = contract.get("workspace")
    if isinstance(ws, Mapping):
        name = str(ws.get("name") or "").strip()
        if name:
            return name
    return root.name


def _resolve_forge_info(
    root: Path, contract: Mapping[str, Any]
) -> tuple[str, str, bool]:
    """Return ``(forge_kind, forge_url, self_hosted)`` for *root*."""
    forge_tbl = contract.get("forge")
    f_map = forge_tbl if isinstance(forge_tbl, Mapping) else {}
    explicit_kind = str(f_map.get("kind") or "").strip().lower()
    explicit_url = str(f_map.get("url") or "").strip().rstrip("/")

    raw_remote = _remote_url(root)

    scheme = "https"
    host = ""
    m_host = _ORIGIN_HOST_RE.match(raw_remote)
    if m_host is not None:
        scheme = m_host.group(1) or "https"
        host = (m_host.group(2) or m_host.group(3) or "").lower()

    if explicit_kind in ("github", "gitea", "gitlab"):
        kind = explicit_kind
    elif "gitlab" in host:
        kind = "gitlab"
    elif (
        "gitea" in host
        or "forgejo" in host
        or host.startswith(("127.0.0.1", "localhost"))
    ):
        kind = "gitea"
    else:
        kind = "github"

    base_url = explicit_url or (f"{scheme}://{host}" if host else "https://github.com")
    cloud_hosts = {"github.com", "gitlab.com", ""}
    self_hosted = kind == "gitea" or (
        host not in cloud_hosts and explicit_url != "https://github.com"
    )
    return kind, base_url, self_hosted


def _fetch_pr_titles(
    forge_kind: str,
    forge_url: str,
    slug: str,
) -> dict[int, str]:
    """Fetch recent pull/merge request titles from *forge_url* (fail-open)."""
    if "/" not in slug:
        return {}
    headers: dict[str, str] = {"User-Agent": "livery-observatory/0.1"}
    if forge_kind == "gitlab":
        enc = urllib.parse.quote(slug, safe="")
        url = f"{forge_url}/api/v4/projects/{enc}/merge_requests?state=all&per_page=100"
        tok = (
            os.environ.get("FORGE_TOKEN") or os.environ.get("GITLAB_TOKEN") or ""
        ).strip()
        if tok:
            headers["PRIVATE-TOKEN"] = tok
        num_key = "iid"
    elif forge_kind == "gitea":
        url = f"{forge_url}/api/v1/repos/{slug}/pulls?state=all&limit=50"
        tok = (os.environ.get("FORGE_TOKEN") or "").strip()
        if tok:
            headers["Authorization"] = f"token {tok}"
        num_key = "number"
    else:
        api_base = (
            "https://api.github.com"
            if forge_url == "https://github.com"
            else f"{forge_url}/api/v3"
        )
        url = f"{api_base}/repos/{slug}/pulls?state=all&per_page=100"
        headers["Accept"] = "application/vnd.github+json"
        tok = (
            os.environ.get("FORGE_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        ).strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        num_key = "number"

    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {}

    if not isinstance(payload, list):
        return {}
    titles: dict[int, str] = {}
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        num = item.get(num_key)
        title = str(item.get("title") or "").strip()
        if isinstance(num, int) and not isinstance(num, bool) and num > 0 and title:
            titles[num] = title
    return titles


def _raw_package_contract(root: Path, pkg: Any) -> dict[str, Any]:
    """Read *pkg*'s optional ``workshop.toml`` unjudged (sparse-safe)."""
    text: str | None = None
    if _bound_matches(root) and (root / pkg.path).resolve() == pkg.directory.resolve():
        rel = f"{pkg.path}/workshop.toml" if pkg.path else "workshop.toml"
        text = read_text(rel)
    elif (pkg.directory / "workshop.toml").is_file():
        text = (pkg.directory / "workshop.toml").read_text(encoding="utf-8")
    if not text:
        return {}
    try:
        return parse_toml_text(text)
    except TOMLDecodeError:
        return {}


def _merge_package_contract(
    root_contract: Mapping[str, Any],
    pkg_path: str,
    package_contract: Mapping[str, Any],
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    subtrees = root_contract.get("subtrees")
    if isinstance(subtrees, Mapping):
        matches = [
            (str(prefix).strip("/"), tbl)
            for prefix, tbl in subtrees.items()
            if isinstance(tbl, Mapping)
            and (
                pkg_path == str(prefix).strip("/")
                or pkg_path.startswith(f"{str(prefix).strip('/')}/")
            )
        ]
        matches.sort(key=lambda pair: len(pair[0]))
        for _pref, tbl in matches:
            for k, v in tbl.items():
                if isinstance(v, Mapping) and isinstance(merged.get(k), dict):
                    merged[k].update(v)
                elif isinstance(v, Mapping):
                    merged[k] = dict(v)
                else:
                    merged[k] = v
    for k, v in package_contract.items():
        if isinstance(v, Mapping) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        elif isinstance(v, Mapping):
            merged[k] = dict(v)
        else:
            merged[k] = v
    return merged


def _package_health(
    root: Path, latest_cov: Mapping[str, float]
) -> tuple[list[dict[str, Any]], int, int]:
    rows: list[dict[str, Any]] = []
    at_100 = 0
    neutral_count = 0
    root_contract = read_contract(root)
    root_cov = root_contract.get("coverage")
    default_floor: float | str = (
        root_cov.get("floor", 100)
        if isinstance(root_cov, Mapping) and "floor" in root_cov
        else 100
    )

    for pkg in discover_packages(root):
        if not (pkg.directory / "tests").is_dir():
            continue
        p_raw = _raw_package_contract(root, pkg)
        p_eff = _merge_package_contract(root_contract, pkg.path, p_raw)
        cov_tbl = p_eff.get("coverage")
        floor = (
            cov_tbl.get("floor", default_floor)
            if isinstance(cov_tbl, Mapping)
            else default_floor
        )
        ci_tbl = p_eff.get("ci")
        neutral = (
            bool(ci_tbl.get("platform-neutral", False))
            if isinstance(ci_tbl, Mapping)
            else False
        )
        is_100 = (
            isinstance(floor, int | float)
            and not isinstance(floor, bool)
            and float(floor) >= 100.0
        )
        if is_100:
            at_100 += 1
        if neutral:
            neutral_count += 1
        measured = latest_cov.get(pkg.path)
        rows.append(
            {
                "path": pkg.path.removeprefix("packages/"),
                "floor": floor,
                "measured": round(float(measured), 2) if measured is not None else None,
                "neutral": neutral,
            }
        )
    rows.sort(
        key=lambda item: (not item["neutral"], item["floor"] != 100, item["path"])
    )
    return rows, at_100, neutral_count


def _discover_main_workflows(root: Path) -> list[dict[str, Any]]:
    """Return plain-language main-branch workflow descriptors for *root*."""
    contract = read_contract(root)
    items: list[dict[str, Any]] = [
        {
            "file": "govern.yml",
            "title": "Sync Repo Settings",
            "two_stage": False,
            "publish_label": "",
        },
        {
            "file": "warm-cache.yml",
            "title": "Refresh Dependency Cache",
            "two_stage": False,
            "publish_label": "",
        },
        {
            "file": "release.yml",
            "title": "Package Release",
            "two_stage": True,
            "publish_label": "Publish to PyPI",
        },
    ]
    if isinstance(contract.get("toolroom-publish"), Mapping):
        items.append(
            {
                "file": "tools-publish.yml",
                "title": "Tool Binary Index",
                "two_stage": True,
                "publish_label": "Publish to R2",
            }
        )
    for dest in resolve_destinations(root):
        if dest.mode == "skipped":
            continue
        is_pages = dest.mode == "normal" and dest.effective_provider == "pages"
        if is_pages:
            items.append(
                {
                    "file": "pages.yml",
                    "title": "Documentation Site",
                    "two_stage": False,
                    "publish_label": "",
                }
            )
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", dest.name.lower()).strip("-") or "target"
            nice = dest.name.replace("-", " ").title()
            items.append(
                {
                    "file": f"deploy-{slug}.yml",
                    "title": nice,
                    "two_stage": dest.mode == "normal",
                    "publish_label": f"Deploy {dest.name}",
                }
            )
    return items


def _discover_schedules(root: Path) -> list[dict[str, Any]]:
    """Return plain-language periodic safety-net workflow descriptors for *root*."""
    contract = read_contract(root)
    ci_tbl = contract.get("ci")
    ci_map = ci_tbl if isinstance(ci_tbl, Mapping) else {}
    schedules: list[dict[str, Any]] = []

    audit_cad = str(ci_map.get("audit-every") or "1d").strip()
    if audit_cad != "off":
        title, desc = _SCHEDULE_LABELS["audit"]
        schedules.append(
            {
                "file": "audit.yml",
                "title": title,
                "desc": desc,
                "cadence": f"Every {audit_cad}",
                "two_stage": True,
                "status": "Active",
            }
        )

    maint_cad = str(ci_map.get("maintenance-every") or "1d").strip()
    if maint_cad != "off":
        title, desc = _SCHEDULE_LABELS["maintenance"]
        schedules.append(
            {
                "file": "maintenance.yml",
                "title": title,
                "desc": desc,
                "cadence": f"Every {maint_cad}",
                "two_stage": False,
                "status": "Active",
            }
        )

    raw_tasks = ci_map.get("tasks")
    if isinstance(raw_tasks, list):
        seen_names: set[str] = set()
        for entry in raw_tasks:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("trigger") or "").strip():
                continue
            every = str(entry.get("every") or "").strip()
            if not every:
                continue
            slug = str(entry.get("name") or entry.get("task") or "").strip()
            if not slug or slug in seen_names:
                continue
            seen_names.add(slug)
            known = _SCHEDULE_LABELS.get(slug)
            title = known[0] if known else slug.replace("-", " ").title()
            desc = (
                known[1]
                if known
                else f"Runs `{entry.get('task') or slug}` on a {every} schedule"
            )
            schedules.append(
                {
                    "file": f"{slug}.yml",
                    "title": title,
                    "desc": desc,
                    "cadence": f"Every {every}",
                    "two_stage": False,
                    "status": "Active",
                }
            )

    for pkg in discover_packages(root):
        p_raw = _raw_package_contract(root, pkg)
        p_ci = p_raw.get("ci")
        if not isinstance(p_ci, Mapping):
            continue
        trigs = p_ci.get("trigger")
        if not isinstance(trigs, list):
            continue
        for trig in trigs:
            if not isinstance(trig, Mapping):
                continue
            slug = str(trig.get("name") or "").strip()
            every = str(trig.get("every") or "1w").strip()
            if not slug:
                continue
            known = _SCHEDULE_LABELS.get(slug)
            schedules.append(
                {
                    "file": f"{slug}.yml",
                    "title": known[0] if known else slug.replace("-", " ").title(),
                    "desc": known[1]
                    if known
                    else f"Package trigger `{slug}` from {pkg.path}",
                    "cadence": f"Every {every}",
                    "two_stage": False,
                    "status": "Active",
                }
            )

    return schedules


def _extract_os_leg(jobs: Mapping[str, Any], os_prefix: str) -> dict[str, Any] | None:
    """Extract a folded OS leg and individual shard timings from a ``jobs`` map."""
    folded_key = ""
    folded_obj: Mapping[str, Any] | None = None
    shard_jobs: dict[str, Mapping[str, Any]] = {}

    for jname, jval in jobs.items():
        if not isinstance(jval, Mapping):
            continue
        if not jname.startswith(f"test ({os_prefix}"):
            continue
        parts = [
            p.strip() for p in jname.removeprefix("test (").removesuffix(")").split(",")
        ]
        if len(parts) >= 3 and "of" in parts[-1]:
            shard_jobs[parts[-1]] = jval
        else:
            folded_key = jname
            folded_obj = jval

    if folded_obj is None and not shard_jobs:
        return None

    base = folded_obj or next(iter(shard_jobs.values()))
    conclusion = str(
        base.get("conclusion") or ("success" if base.get("complete") else "")
    )
    if conclusion == "skipped":
        return {
            "conclusion": "skipped",
            "vms": 0,
            "wall_ms": 0,
            "queued_ms": 0,
            "shards": [],
        }

    shards_out: list[dict[str, Any]] = []
    shard_meta = base.get("shard")
    raw_shards = shard_meta.get("shards") if isinstance(shard_meta, Mapping) else None
    if isinstance(raw_shards, list) and raw_shards:
        for item in raw_shards:
            if not isinstance(item, Mapping):
                continue
            sh_id = str(item.get("shard") or "")
            sj = shard_jobs.get(sh_id, {})
            wall = float(
                sj.get("wall_ms") or item.get("total_ms") or base.get("wall_ms") or 0.0
            )
            sh_conc = str(sj.get("conclusion") or conclusion or "success")
            sh_steps = [
                {
                    "name": str(s.get("name") or ""),
                    "ms": round(float(s.get("ms") or 0.0)),
                }
                for s in (sj.get("steps") or [])
                if isinstance(s, Mapping) and float(s.get("ms") or 0.0) > 0
            ][:6]
            shards_out.append(
                {
                    "shard": sh_id,
                    "items": int(item.get("items") or 0),
                    "wall_ms": round(wall),
                    "conclusion": sh_conc,
                    "steps": sh_steps,
                }
            )
    elif shard_jobs:
        for sh_id in sorted(shard_jobs):
            sj = shard_jobs[sh_id]
            sh_steps = [
                {
                    "name": str(s.get("name") or ""),
                    "ms": round(float(s.get("ms") or 0.0)),
                }
                for s in (sj.get("steps") or [])
                if isinstance(s, Mapping) and float(s.get("ms") or 0.0) > 0
            ][:6]
            shards_out.append(
                {
                    "shard": sh_id,
                    "items": 0,
                    "wall_ms": round(float(sj.get("wall_ms") or 0.0)),
                    "conclusion": str(sj.get("conclusion") or conclusion or "success"),
                    "steps": sh_steps,
                }
            )

    wall_ms = (
        max(s["wall_ms"] for s in shards_out)
        if shards_out
        else round(float(base.get("wall_ms") or base.get("total_ms") or 0.0))
    )
    vms = len(shards_out) if shards_out else (1 if wall_ms > 0 else 0)

    pkg_rows: list[dict[str, Any]] = []
    pkgs_map = base.get("packages")
    if isinstance(pkgs_map, Mapping):
        for p_name, p_info in pkgs_map.items():
            if p_name == "_total" or not isinstance(p_info, Mapping):
                continue
            t_ms = float(p_info.get("tests_ms") or 0.0)
            if t_ms > 0:
                pkg_rows.append(
                    {
                        "pkg": p_name.removeprefix("packages/"),
                        "ms": round(t_ms),
                        "tests": int(p_info.get("tests") or 0),
                    }
                )
        pkg_rows.sort(key=lambda x: -x["ms"])

    steps_out = [
        {"name": str(s.get("name") or ""), "ms": round(float(s.get("ms") or 0.0))}
        for s in (base.get("steps") or [])
        if isinstance(s, Mapping) and float(s.get("ms") or 0.0) > 0
    ]
    task_steps_out = [
        {"name": str(s.get("name") or ""), "ms": round(float(s.get("ms") or 0.0))}
        for s in (base.get("task_steps") or [])
        if isinstance(s, Mapping) and float(s.get("ms") or 0.0) > 0
    ]

    return {
        "job": folded_key or f"test ({os_prefix})",
        "conclusion": conclusion or "success",
        "vms": vms,
        "wall_ms": wall_ms,
        "queued_ms": round(float(base.get("queued_ms") or 0.0)),
        "shards": shards_out,
        "packages": pkg_rows[:6],
        "steps": steps_out[:6],
        "task_steps": task_steps_out[:6],
    }


def _extract_simple_job(jobs: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    raw = jobs.get(key)
    if not isinstance(raw, Mapping):
        return None
    conc = str(raw.get("conclusion") or "success")
    if conc == "skipped":
        return {
            "conclusion": "skipped",
            "vms": 0,
            "wall_ms": 0,
            "queued_ms": 0,
            "steps": [],
            "task_steps": [],
        }
    wall = round(float(raw.get("wall_ms") or raw.get("total_ms") or 0.0))
    steps_out = [
        {"name": str(s.get("name") or ""), "ms": round(float(s.get("ms") or 0.0))}
        for s in (raw.get("steps") or [])
        if isinstance(s, Mapping) and float(s.get("ms") or 0.0) > 0
    ]
    task_steps_out = [
        {"name": str(s.get("name") or ""), "ms": round(float(s.get("ms") or 0.0))}
        for s in (raw.get("task_steps") or [])
        if isinstance(s, Mapping) and float(s.get("ms") or 0.0) > 0
    ]
    return {
        "conclusion": conc,
        "vms": 1,
        "wall_ms": wall,
        "queued_ms": round(float(raw.get("queued_ms") or 0.0)),
        "steps": steps_out[:6],
        "task_steps": task_steps_out[:6],
    }


def _extract_base_leg(jobs: Mapping[str, Any]) -> dict[str, Any] | None:
    """Sum the legs of the steps whose verdict is the same everywhere.

    The legs run side by side, so the slowest one gives the wall time and
    the steps shown, and one that did not pass gives the conclusion. A row
    the gate job folded stands beside its legs' rows and is left out.
    """
    names = sorted(name for name in jobs if name.startswith("base ("))
    found = [_extract_simple_job(jobs, name) for name in names or ("base",)]
    legs = [leg for leg in found if leg is not None]
    live = [leg for leg in legs if leg["vms"]]
    if not live:
        return legs[0] if legs else None
    slowest = max(live, key=lambda leg: int(leg["wall_ms"]))
    return {
        **slowest,
        "conclusion": next(
            (leg["conclusion"] for leg in live if leg["conclusion"] != "success"),
            "success",
        ),
        "vms": len(live),
        "queued_ms": max(int(leg["queued_ms"]) for leg in live),
    }


def _transform_metrics_row(
    row: Mapping[str, Any],
    *,
    batches_by_branch: Mapping[str, Mapping[str, Any]],
    rates: ObservatoryRates,
    has_queue: bool,
    pr_titles: Mapping[int, str] = {},
) -> dict[str, Any] | None:
    workflow = str(row.get("workflow") or "")
    if workflow and not (workflow.endswith("ci.yml") or workflow == "ci"):
        return None
    jobs = row.get("jobs")
    if not isinstance(jobs, Mapping) or not jobs:
        return None

    run_id = str(row.get("run") or "")
    ref = str(row.get("ref") or "")
    sha = str(row.get("sha") or "")[:12]
    verdict = str(row.get("verdict") or "green")
    is_red = verdict == "red"

    entry_raw = row.get("entry")
    pr_num = (
        entry_raw
        if isinstance(entry_raw, int) and not isinstance(entry_raw, bool)
        else 0
    )
    if pr_num == 0:
        m_pr = _PR_REF_RE.match(ref)
        if m_pr:
            pr_num = int(m_pr.group(1))

    branch_name = ref.removeprefix("refs/heads/")
    batch_hit = batches_by_branch.get(branch_name)
    is_batch = batch_hit is not None or "queue/" in branch_name
    members: list[int] = []
    if batch_hit is not None:
        raw_members = batch_hit.get("members")
        raw_seq = raw_members if isinstance(raw_members, list) else ()
        members = [x for x in raw_seq if isinstance(x, int) and not isinstance(x, bool)]
    if not members and pr_num > 0:
        members = [pr_num]

    plan_leg = _extract_simple_job(jobs, "plan")
    base_leg = _extract_base_leg(jobs)
    gate_leg = _extract_simple_job(jobs, "gate")
    ubu_leg = _extract_os_leg(jobs, "ubuntu")
    mac_leg = _extract_os_leg(jobs, "macos")
    win_leg = _extract_os_leg(jobs, "windows")

    leg_candidates = [
        ("base", base_leg),
        ("ubuntu", ubu_leg),
        ("macos", mac_leg),
        ("windows", win_leg),
    ]
    live_legs = [
        (k, lg["wall_ms"])
        for k, lg in leg_candidates
        if lg is not None and lg.get("vms", 0) > 0 and lg.get("conclusion") != "skipped"
    ]
    critical_leg = max(live_legs, key=lambda item: item[1])[0] if live_legs else "plan"

    pr_vms = sum(
        int(lg.get("vms") or 0)
        for lg in (plan_leg, base_leg, ubu_leg, mac_leg, win_leg, gate_leg)
        if lg is not None
    )
    queue_vms = 1 if (has_queue and not is_red) else 0
    run_wall_ms = round(float(row.get("run_wall_ms") or 0.0))
    if run_wall_ms <= 0:
        run_wall_ms = sum(
            int(lg.get("wall_ms") or 0) for lg in (plan_leg, gate_leg) if lg is not None
        ) + (max((w for _, w in live_legs), default=0))

    queue_ms = 45000 if queue_vms else 0
    total_wall_ms = run_wall_ms + queue_ms

    # Compute whole-minute rounded runner billing & baseline comparison
    l_min = sum(
        ceil_minutes(lg.get("wall_ms", 0))
        for lg in (plan_leg, base_leg, ubu_leg, gate_leg)
        if lg is not None and lg.get("vms", 0) > 0
    ) + (1 if queue_vms else 0)
    m_min = (
        sum(ceil_minutes(s["wall_ms"]) for s in mac_leg["shards"])
        if mac_leg and mac_leg.get("shards")
        else (
            ceil_minutes(mac_leg["wall_ms"])
            if mac_leg and mac_leg.get("vms", 0) > 0
            else 0
        )
    )
    w_min = (
        sum(ceil_minutes(s["wall_ms"]) for s in win_leg["shards"])
        if win_leg and win_leg.get("shards")
        else (
            ceil_minutes(win_leg["wall_ms"])
            if win_leg and win_leg.get("vms", 0) > 0
            else 0
        )
    )

    n_prs = max(1, len(members))
    actual_usd = l_min * rates.linux + w_min * rates.windows + m_min * rates.macos
    base_wave_usd = 24 * rates.linux + 32 * rates.windows + 44 * rates.macos
    baseline_usd = (
        base_wave_usd if is_red else (base_wave_usd * 2 + 5 * rates.linux) * n_prs
    )
    saved_usd = max(0.0, baseline_usd - actual_usd)
    saved_pct = (saved_usd / baseline_usd) * 100.0 if baseline_usd > 0 else 0.0

    # Plain-language run label
    if is_batch and members:
        head_tag = f"Batch PRs #{', #'.join(str(m) for m in members)}"
    elif pr_num > 0:
        head_tag = f"PR #{pr_num}"
    else:
        head_tag = f"Run #{run_id[-6:] or 'main'}"

    if m_min == 0 and w_min == 0:
        profile_desc = (
            "0 test runners"
            if (ubu_leg is None or ubu_leg.get("vms", 0) == 0)
            else "Linux-only checks"
        )
    else:
        profile_desc = f"{pr_vms} PR runners"
    status_word = "Failed" if is_red else "Passed"
    when_str = str(row.get("created_at") or row.get("when") or "")[:16].replace(
        "T", " "
    )
    pr_title = str(row.get("title") or "").strip()
    if not pr_title:
        if is_batch and len(members) > 1:
            parts = [f"#{m} {pr_titles[m]}" for m in members if m in pr_titles]
            pr_title = "; ".join(parts)
        elif pr_num > 0:
            pr_title = pr_titles.get(pr_num, "")
    title = pr_title or f"{head_tag} ({profile_desc})"
    if pr_title:
        short_t = (pr_title[:62] + "…") if len(pr_title) > 63 else pr_title
        label = (
            f"{head_tag}: {short_t} — {status_word} in"
            f" {_fmt_short_ms(total_wall_ms)} ({profile_desc})"
        )
    else:
        label = (
            f"{head_tag} — {status_word} in"
            f" {_fmt_short_ms(total_wall_ms)} ({profile_desc})"
        )

    chain = [
        {
            "wf": "ci.yml (batch)" if is_batch else "ci.yml",
            "id": run_id,
            "ms": run_wall_ms,
            "ok": "failure" if is_red else "success",
        }
    ]
    if queue_vms:
        chain.append({"wf": "queue.yml", "id": run_id, "ms": queue_ms, "ok": "success"})

    rec_id = (
        f"batch-{'-'.join(str(m) for m in members)}"
        if is_batch and len(members) > 1
        else (
            f"pr-{pr_num}{'-red' if is_red else ''}-{run_id[-4:]}"
            if pr_num
            else f"run-{run_id}"
        )
    )

    return {
        "id": rec_id,
        "run_id": run_id,
        "number": pr_num or (members[0] if members else 0),
        "batch_members": members or ([pr_num] if pr_num else []),
        "pr_title": pr_title,
        "label": label,
        "title": title,
        "when": when_str,
        "head_branch": branch_name or f"pr-{pr_num}",
        "head_sha": sha or "HEAD",
        "merged_sha": "" if is_red else (sha[:8] or "main"),
        "is_red": is_red,
        "is_batch": is_batch,
        "security_sensitive": bool(row.get("security_sensitive", False)),
        "poked_on_arm": False,
        "total_wall_ms": total_wall_ms,
        "vms": {"pr": pr_vms, "queue": queue_vms, "post": 0},
        "chain": chain,
        "ci": {
            "run_id": run_id,
            "run_wall_ms": run_wall_ms,
            "pr_vms": pr_vms,
            "critical_leg": critical_leg,
            "trace_count": pr_vms,
            "plan": plan_leg,
            "base": base_leg,
            "ubuntu": ubu_leg,
            "macos": mac_leg,
            "windows": win_leg,
            "gate": gate_leg,
        },
        "queue_run": {
            "wall_ms": queue_ms,
            "vms": 1,
            "jobs": [{"name": "queue", "wall_ms": queue_ms, "steps": []}],
        }
        if queue_vms
        else None,
        "batch_ci": None,
        "dest_runs": {},
        "cost": {
            "linux_min": l_min,
            "win_min": w_min,
            "mac_min": m_min,
            "actual_usd": round(actual_usd, 3),
            "baseline_usd": round(baseline_usd, 3),
            "saved_usd": round(saved_usd, 3),
            "saved_pct": round(saved_pct, 1),
        },
    }


def _fmt_short_ms(ms: int | float) -> str:
    if ms <= 0:
        return "0s"
    sec = round(float(ms) / 1000.0)
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    return f"{m}m" if s == 0 else f"{m}m{s:02d}s"


def _read_store_inputs(
    root: Path, *, window: int, offline: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    del root, offline
    if not is_host_bound():
        return [], [], {}
    limit = max(1, window * 3)
    try:
        m_rows = [dict(r) for r in read_series("metrics")[:limit]]
        b_rows = [dict(r) for r in read_series("proved/batches")[:25]]
        q_rows = [dict(r) for r in read_series("queue/state")[:1]]
        return m_rows, b_rows, (q_rows[0] if q_rows else {})
    except (SdkError, Failed, Exception):
        return [], [], {}


def _list_trace_refs(root: Path, *, offline: bool) -> dict[str, str]:
    """List pushed ``refs/workshop-trace/run/*`` refs without fetching blobs."""
    if offline or not is_host_bound() or not _has_origin_remote(root):
        return {}
    try:
        listed = answer("workshop.trace-refs")
        return (
            {str(k): str(v) for k, v in listed.items()}
            if isinstance(listed, Mapping)
            else {}
        )
    except (SdkError, Failed, Exception):
        return {}


def _trace_leg_sort_key(leg: str) -> tuple[int, str]:
    low = leg.lower()
    if low == "plan":
        return (0, low)
    if low.startswith("base"):
        return (1, low)
    if low.startswith("test"):
        return (2, low)
    if low == "gate":
        return (4, low)
    return (3, low)


def _group_trace_refs(
    trace_refs: Mapping[str, str],
    runs: Sequence[Mapping[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Group ``refs/workshop-trace/run/<run_id>/<leg>`` refs into per-run entries."""
    prefix = f"{_TRACE_NAMESPACE}run/"
    by_run: dict[str, dict[str, str]] = {}
    for ref in trace_refs:
        if not ref.startswith(prefix):
            continue
        rest = ref[len(prefix) :]
        if "/" not in rest:
            continue
        run_id, leg = rest.split("/", 1)
        run_id = run_id.strip()
        leg = leg.strip()
        if not run_id or not leg:
            continue
        by_run.setdefault(run_id, {})[leg] = ref

    run_meta = {str(r.get("id") or ""): r for r in runs if r.get("id")}

    def _run_sort_key(rid: str) -> tuple[int, int, str]:
        return (1, int(rid), rid) if rid.isdigit() else (0, 0, rid)

    out: list[dict[str, Any]] = []
    for run_id in sorted(by_run, key=_run_sort_key, reverse=True)[: max(1, limit)]:
        leg_map = by_run[run_id]
        legs = [
            {"leg": leg, "ref": leg_map[leg]}
            for leg in sorted(leg_map, key=_trace_leg_sort_key)
        ]
        meta = run_meta.get(run_id)
        out.append(
            {
                "run_id": run_id,
                "legs": legs,
                "label": str(meta.get("label") or f"Run #{run_id}")
                if meta is not None
                else f"Run #{run_id}",
                "when": str(meta.get("when") or "") if meta is not None else "",
                "sha": str(meta.get("sha") or "") if meta is not None else "",
                "event": str(meta.get("event") or "") if meta is not None else "",
                "is_red": bool(meta.get("is_red", False))
                if meta is not None
                else False,
            }
        )
    return out


def _read_queue_settings(
    q_tbl: object, *, has_queue: bool
) -> tuple[str, int, int, int]:
    q_map = q_tbl if isinstance(q_tbl, Mapping) else {}
    mode_raw = (
        str(q_map.get("mode") or "serial").strip()
        if q_map
        else ("batched" if has_queue else "disabled")
    )
    raw_batch = q_map.get("max-batch-size")
    max_batch = (
        raw_batch
        if isinstance(raw_batch, int) and not isinstance(raw_batch, bool)
        else 5
    )
    raw_spec = q_map.get("max-speculative")
    max_spec = (
        raw_spec if isinstance(raw_spec, int) and not isinstance(raw_spec, bool) else 2
    )
    raw_win = q_map.get("batch-window-seconds")
    batch_win = (
        raw_win if isinstance(raw_win, int) and not isinstance(raw_win, bool) else 10
    )
    if mode_raw == "batched":
        label = f"Batched Merge Queue (max {max_batch} PRs/batch • {batch_win}s window)"
    elif mode_raw == "speculative":
        label = (
            f"Speculative Merge Queue ({max_spec} parallel batches"
            f" • max {max_batch} PRs/batch)"
        )
    elif mode_raw == "serial":
        label = "Serial Merge Queue (1 PR at a time)"
    else:
        label = "Direct Auto-Merge (No Queue)"
    return label, max_batch, max_spec, batch_win


def _configured_runner_lists(
    contract: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Return ``(configured_runners, optional_runners)`` declared under ``[ci]``."""
    ci_raw = contract.get("ci")
    ci_map = ci_raw if isinstance(ci_raw, Mapping) else {}

    configured: list[str] = []
    seen: set[str] = set()
    raw_runners = ci_map.get("runners")
    if isinstance(raw_runners, list):
        for item in raw_runners:
            label = str(item).strip()
            if label and label not in seen:
                configured.append(label)
                seen.add(label)
    if not configured:
        configured = ["ubuntu-latest"]
        seen.add("ubuntu-latest")

    optional: list[str] = []
    raw_opt = ci_map.get("optional-runners")
    if isinstance(raw_opt, list):
        for item in raw_opt:
            label = str(item).strip()
            if label and label not in seen:
                optional.append(label)
                seen.add(label)
    return configured, optional


def _parse_degraded_snapshot(
    raw: str,
    *,
    configured: Sequence[str],
    optional: Sequence[str],
    now: datetime | None = None,
) -> list[dict[str, str]]:
    """Parse active non-expired ``LIVERY_SKIP_RUNNERS`` entries for snapshot output."""
    if not raw or not raw.strip():
        return []
    current = (
        datetime.now(UTC)
        if now is None
        else (now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC))
    )
    allowed = set(configured) | set(optional)
    by_runner: dict[str, datetime] = {}
    for piece in raw.split(","):
        token = piece.strip()
        if "@" not in token:
            continue
        runner, stamp = token.split("@", 1)
        runner = runner.strip()
        stamp = stamp.strip()
        if runner not in allowed or not _RUNNER_LABEL_RE.match(runner) or not stamp:
            continue
        try:
            expires_at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if expires_at.tzinfo is None:
            continue
        expires_utc = expires_at.astimezone(UTC)
        if expires_utc <= current:
            continue
        existing = by_runner.get(runner)
        if existing is None or expires_utc > existing:
            by_runner[runner] = expires_utc
    if configured and all(r in by_runner for r in configured):
        del by_runner[configured[0]]
    return [
        {"runner": name, "expires_at": dt.strftime("%Y-%m-%dT%H:%M:%SZ")}
        for name, dt in sorted(by_runner.items())
    ]


def collect_observatory_snapshot(
    root: Path,
    *,
    config: ObservatoryConfig | None = None,
    offline: bool = False,
    repo_slug: str = "",
    metrics_rows: Sequence[Mapping[str, Any]] | None = None,
    batches_rows: Sequence[Mapping[str, Any]] | None = None,
    queue_state: Mapping[str, Any] | None = None,
    pr_titles: Mapping[int, str] | None = None,
    skip_runners: str | None = None,
    now: datetime | None = None,
    trace_refs: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compile a plain-language Observatory telemetry & topology snapshot for *root*."""
    cfg = config if config is not None else read_observatory_config(root)
    slug = _resolve_repo_slug(root, repo_slug)
    contract = read_contract(root)
    forge_kind, forge_url, self_hosted = _resolve_forge_info(root, contract)
    eff_rates = (
        ObservatoryRates(linux=0.0, windows=0.0, macos=0.0)
        if (self_hosted and not cfg.rates_explicit)
        else cfg.rates
    )
    q_tbl = contract.get("queue")
    has_queue = isinstance(q_tbl, Mapping) or main_check_policy(root) == "never"
    q_mode_label, q_max_batch, q_max_spec, q_window_sec = _read_queue_settings(
        q_tbl, has_queue=has_queue
    )

    if metrics_rows is None or batches_rows is None or queue_state is None:
        s_metrics, s_batches, s_qstate = _read_store_inputs(
            root, window=cfg.window, offline=offline
        )
        eff_metrics: Sequence[Mapping[str, Any]] = (
            metrics_rows if metrics_rows is not None else s_metrics
        )
        eff_batches: Sequence[Mapping[str, Any]] = (
            batches_rows if batches_rows is not None else s_batches
        )
        eff_qstate: Mapping[str, Any] = (
            queue_state if queue_state is not None else s_qstate
        )
    else:
        eff_metrics = metrics_rows
        eff_batches = batches_rows
        eff_qstate = queue_state

    batches_by_branch: dict[str, Mapping[str, Any]] = {}
    recent_batches: list[dict[str, Any]] = []
    for b in eff_batches:
        br = str(b.get("branch") or "").strip()
        if br:
            batches_by_branch[br] = b
        recent_batches.append(
            {
                "batch_id": str(b.get("batch_id") or "")[:8],
                "branch": br,
                "members": list(b.get("members") or []),
                "member_bases": list(b.get("member_bases") or []),
                "when": str(b.get("when") or "")[:16].replace("T", " "),
            }
        )

    eff_pr_titles: Mapping[int, str] = (
        pr_titles
        if pr_titles is not None
        else ({} if offline else _fetch_pr_titles(forge_kind, forge_url, slug))
    )

    runs: list[dict[str, Any]] = []
    latest_cov: dict[str, float] = {}
    for m_row in eff_metrics:
        if not latest_cov:
            secs = m_row.get("sections")
            cov_sec = secs.get("coverage") if isinstance(secs, Mapping) else None
            cov_pkgs = cov_sec.get("packages") if isinstance(cov_sec, Mapping) else None
            if isinstance(cov_pkgs, Mapping):
                latest_cov = {
                    str(k): float(v)
                    for k, v in cov_pkgs.items()
                    if isinstance(v, int | float) and not isinstance(v, bool)
                }
        transformed = _transform_metrics_row(
            m_row,
            batches_by_branch=batches_by_branch,
            rates=eff_rates,
            has_queue=has_queue,
            pr_titles=eff_pr_titles,
        )
        if transformed is not None:
            runs.append(transformed)
        if len(runs) >= cfg.window:
            break

    # Aggregate cost summary across included runs
    tot_actual = 0.0
    tot_base = 0.0
    mins = {"linux": 0, "windows": 0, "macos": 0}
    levers = {
        "no_postmerge_main": 0.0,
        "platform_neutral_skip": 0.0,
        "test_item_narrowing": 0.0,
        "path_filtered_deploys": 0.0,
    }
    base_wave = 24 * eff_rates.linux + 32 * eff_rates.windows + 44 * eff_rates.macos
    for r in runs:
        c = r["cost"]
        tot_actual += float(c["actual_usd"])
        tot_base += float(c["baseline_usd"])
        mins["linux"] += int(c["linux_min"])
        mins["windows"] += int(c["win_min"])
        mins["macos"] += int(c["mac_min"])

        saved = float(c["saved_usd"])
        n_prs = max(1, len(r.get("batch_members") or [1]))
        if not r["is_red"]:
            s_post = min(saved, base_wave * n_prs)
            s_dep = min(max(0.0, saved - s_post), 5 * eff_rates.linux * n_prs)
        else:
            s_post = 0.0
            s_dep = 0.0
        rem = max(0.0, saved - s_post - s_dep)
        if c["mac_min"] == 0 and c["win_min"] == 0:
            levers["platform_neutral_skip"] += rem
        else:
            levers["test_item_narrowing"] += rem
        levers["no_postmerge_main"] += s_post
        levers["path_filtered_deploys"] += s_dep

    tot_saved = max(0.0, tot_base - tot_actual)
    saved_pct = (tot_saved / tot_base) * 100.0 if tot_base > 0 else 0.0

    # Latest multi-shard run for shard balance display
    mac_shards: list[dict[str, Any]] = []
    win_shards: list[dict[str, Any]] = []
    for r in runs:
        ci_obj = r["ci"]
        if not mac_shards and ci_obj.get("macos") and ci_obj["macos"].get("shards"):
            mac_shards = list(ci_obj["macos"]["shards"])
        if not win_shards and ci_obj.get("windows") and ci_obj["windows"].get("shards"):
            win_shards = list(ci_obj["windows"]["shards"])
        if mac_shards and win_shards:
            break

    pkg_rows, pkg_100, pkg_neutral = _package_health(root, latest_cov)
    main_wfs = _discover_main_workflows(root)
    schedules = _discover_schedules(root)
    configured_runners, optional_runners = _configured_runner_lists(contract)
    eff_skip = (
        os.environ.get(_SKIP_RUNNERS_ENV, "") if skip_runners is None else skip_runners
    )
    degraded_runners = _parse_degraded_snapshot(
        eff_skip,
        configured=configured_runners,
        optional=optional_runners,
        now=now,
    )
    eff_trace_refs = (
        trace_refs
        if trace_refs is not None
        else _list_trace_refs(root, offline=offline)
    )
    traces = _group_trace_refs(eff_trace_refs, runs, limit=max(cfg.window, 25))
    ci_tbl = contract.get("ci")
    profile_enabled = bool(isinstance(ci_tbl, Mapping) and ci_tbl.get("profile", False))

    return {
        "schema": 1,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": slug,
        "forge_kind": forge_kind,
        "forge_url": forge_url,
        "self_hosted": self_hosted,
        "title": cfg.title or slug,
        "oauth_client_id": cfg.oauth_client_id,
        "profile_enabled": profile_enabled,
        "main_workflows": main_wfs,
        "runs": runs,
        "traces": traces,
        "cost_summary": {
            "rates": {
                "linux": eff_rates.linux,
                "windows": eff_rates.windows,
                "macos": eff_rates.macos,
            },
            "total_actual_usd": round(tot_actual, 2),
            "total_baseline_usd": round(tot_base, 2),
            "total_saved_usd": round(tot_saved, 2),
            "saved_pct": round(saved_pct, 1),
            "mins": mins,
            "levers": {k: round(v, 2) for k, v in levers.items()},
        },
        "queue_overview": {
            "enabled": has_queue,
            "mode": q_mode_label,
            "max_batch_size": q_max_batch,
            "max_speculative": q_max_spec,
            "batch_window_seconds": q_window_sec,
            "active_slots": len(eff_qstate.get("slots") or [])
            if isinstance(eff_qstate.get("slots"), list)
            else 0,
            "evictions": list(eff_qstate.get("evictions") or [])[:5]
            if isinstance(eff_qstate.get("evictions"), list)
            else [],
            "recent_batches": recent_batches[:8],
        },
        "health": {
            "tested_packages": len(pkg_rows),
            "packages_at_100": pkg_100,
            "platform_neutral_packages": pkg_neutral,
            "packages": pkg_rows,
            "shards": {"macos": mac_shards, "windows": win_shards},
            "schedules": schedules,
            "configured_runners": configured_runners,
            "optional_runners": optional_runners,
            "degraded": degraded_runners,
        },
    }


def build_observatory_shell(
    root: Path,
    *,
    config: ObservatoryConfig | None = None,
) -> dict[str, Any]:
    """Build a zero-telemetry bootstrap shell for stateless Observatory hosting."""
    cfg = config if config is not None else read_observatory_config(root)
    contract = read_contract(root)
    slug = _resolve_repo_slug(root, "")
    forge_kind, forge_url, self_hosted = _resolve_forge_info(root, contract)
    return {
        "schema": 1,
        "shell_only": True,
        "repo": slug,
        "forge_kind": forge_kind,
        "forge_url": forge_url,
        "self_hosted": self_hosted,
        "title": cfg.title or slug,
        "oauth_client_id": cfg.oauth_client_id,
    }


def update_observatory_index(
    root: Path, *, offline: bool = False
) -> dict[str, Any] | None:
    """Write ``index.json`` onto ``refs/workshop/observatory/index`` (fail-open)."""
    cfg = read_observatory_config(root)
    if not cfg.enabled:
        print("  observatory: disabled in [observatory]; skipping index update")
        return None
    if offline or not is_host_bound() or not _has_origin_remote(root):
        print("  observatory: no live origin remote; skipping remote index push")
        return None
    try:
        m_rows, b_rows, q_state = _read_store_inputs(
            root, window=cfg.window, offline=False
        )
        snap = collect_observatory_snapshot(
            root,
            config=cfg,
            offline=False,
            metrics_rows=m_rows,
            batches_rows=b_rows,
            queue_state=q_state,
        )
        write_series(
            OBSERVATORY_INDEX.name,
            {INDEX_FILENAME: snap},
            message="observatory index",
        )
    except (
        SdkError,
        Failed,
        Exception,
    ) as exc:  # Fail open on read-only fork or unconfigured remote
        print(f"  observatory: skipped index write ({exc})")
        return None
    print(
        f"  observatory: indexed {len(snap['runs'])} runs onto"
        f" refs/workshop/{OBSERVATORY_INDEX.name}/{INDEX_FILENAME}"
    )
    return snap
