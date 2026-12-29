"""Ingest verification: structural checks on a version's deployments, from any machine.

A new version is checked against the deployment already known before
its pull request merges. The checks need no execution, so every host
of the version is checked from whichever machine runs the refresh:
each host's artifact is staged through the store, unpacked and
looked at, and compared with the version before it.

The nine checks, in the order `CHECKS` lists them:

- `root`: the declared root is in the archive (a stage refuses it
  otherwise, and the refusal is the finding).
- `entry-points`: every declared entry point is a file in the tree.
- `paths`: every declared path directory is in the tree.
- `shims`: every shim's target is a file in the tree.
- `env`: every env value naming a path under the install points at
  something in the tree.
- `entry-points-kept`: no entry point the previous version declared
  for the host is gone.
- `hosts-kept`: no host the previous version had lost its build.
- `exclusions`: every exclusion pattern matches something in the
  unpacked tree.
- `stray-executables`: no executable sits in a declared path
  directory without being a declared entry point or shim.

A finding names the check, the host and what was found. The
structural diff of the paths added and removed since the previous
version, per host, is the reviewer's summary. The executable checks,
the entry point runs and the surface extracts, need a matching host
and are the six-host point's business.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from livery.toolroom import Deployment, Record, Store, Surface
    from livery.toolroom_registry._verify import Fetcher, VerifierRunner

import fnmatch
import hashlib
import json
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass, field, replace
from datetime import UTC
from datetime import datetime as _datetime
from pathlib import Path

CHECKS = (
    "root",
    "entry-points",
    "paths",
    "shims",
    "env",
    "entry-points-kept",
    "hosts-kept",
    "exclusions",
    "stray-executables",
    "abi",
)
"""The structural checks, by name, in the order they run."""

_WINDOWS_EXECUTABLE = (".exe", ".cmd", ".bat", ".com")


@dataclass(frozen=True)
class Finding:
    """One check that did not pass, on one host.

    Attributes:
        check: The check's name, from `CHECKS`.
        host: The host key checked; empty for a finding about the
            version as a whole.
        detail: What was found, in the words a reviewer acts on.
    """

    check: str
    host: str
    detail: str

    def __str__(self) -> str:
        where = f" on {self.host}" if self.host else ""
        return f"{self.check}{where}: {self.detail}"


@dataclass(frozen=True)
class HostDiff:
    """The paths one host's tree gained and lost since the previous version."""

    host: str
    added: tuple[str, ...]
    removed: tuple[str, ...]


@dataclass(frozen=True)
class Report:
    """What the checks found for one version of one tool.

    Attributes:
        name: The tool.
        version: The version checked.
        previous: The version it was compared with; empty for the
            first version with a host.
        hosts: The hosts checked, in the record's order.
        findings: Every check that did not pass; empty means every
            check passed on every host.
        diffs: Per host, the structural diff against the previous
            version; a host the previous version lacked diffs against
            nothing, so every path is added.
    """

    name: str
    version: str
    previous: str
    hosts: tuple[str, ...]
    findings: tuple[Finding, ...] = ()
    diffs: tuple[HostDiff, ...] = field(default_factory=tuple)

    @property
    def passed(self) -> bool:
        """Whether every check passed on every host."""
        return not self.findings


def previous_with_hosts(record: Record, version: str) -> str:
    """The nearest earlier version that has a host, or empty when there is none."""
    before = ""
    for delta in record.deltas:
        if delta.version == version:
            return before
        if delta.hosts:
            before = delta.version
    return before


def verify(
    record: Record,
    version: str,
    *,
    store: Store,
    hosts: tuple[str, ...] = (),
    previous: str | None = None,
) -> Report:
    """Run the nine checks on *version* of *record* for its hosts; the report.

    Each host's artifact is staged through *store* into a scratch
    directory, which goes when the host's checks are done. *hosts*
    narrows to some of the version's hosts; *previous* names the
    version to compare with, the nearest earlier version with a host
    otherwise. A version with no host has nothing to check and passes
    with no diff.

    Raises:
        RecordError: when the record does not track *version*.
    """
    from livery.toolroom import DOWNLOAD_KINDS, StoreError, resolve

    delta = record.delta_for(version)
    before = previous_with_hosts(record, version) if previous is None else previous
    wanted = tuple(host for host in delta.hosts if not hosts or host in hosts)
    findings: list[Finding] = []
    diffs: list[HostDiff] = []
    if before:
        for host in record.hosts_of(before):
            if host not in delta.hosts:
                findings.append(
                    Finding(
                        "hosts-kept",
                        host,
                        f"{before} had a build and {version} has none",
                    )
                )
    if record.kind in DOWNLOAD_KINDS and not delta.hosts and not findings:
        findings.append(
            Finding(
                "hosts-kept",
                "",
                f"download version {version} has no host artifacts recorded",
            )
        )
    for host in wanted:
        deployment = resolve(record, version, host)
        earlier = (
            resolve(record, before, host)
            if before and host in record.hosts_of(before)
            else None
        )
        with tempfile.TemporaryDirectory(prefix=f"ingest-{record.name}-") as scratch:
            into = Path(scratch) / "tree"
            into.mkdir()
            try:
                members = store.stage(
                    record.name, record.kind, version, deployment, into
                )
            except StoreError as error:
                findings.append(Finding("root", host, str(error)))
                continue
            for src_rel, dst_rel in deployment.rename.items():
                src_path = into / src_rel
                dst_path = into / dst_rel
                if src_path.exists():
                    dst_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src_path), str(dst_path))
            findings.extend(_check_tree(host, deployment, earlier, members, into))
            current = _paths_in(into)
        if earlier is not None:
            with tempfile.TemporaryDirectory(
                prefix=f"ingest-{record.name}-"
            ) as scratch:
                into = Path(scratch) / "tree"
                into.mkdir()
                try:
                    store.stage(record.name, record.kind, before, earlier, into)
                except StoreError:
                    older: set[str] = set()
                else:
                    older = _paths_in(into)
        else:
            older = set()
        diffs.append(
            HostDiff(
                host,
                tuple(sorted(current - older)),
                tuple(sorted(older - current)),
            )
        )
    return Report(record.name, version, before, wanted, tuple(findings), tuple(diffs))


def _paths_in(into: Path) -> set[str]:
    return {p.relative_to(into).as_posix() for p in into.rglob("*")}


def _check_tree(
    host: str,
    deployment: Deployment,
    earlier: Deployment | None,
    members: tuple[str, ...],
    into: Path,
) -> list[Finding]:
    """The checks over one host's unpacked tree, exclusions applied."""
    from livery.toolroom import PACKAGE_VAR

    found: list[Finding] = []
    windows = host.startswith("windows")
    for entry in deployment.entry_points:
        if not (into / entry).is_file():
            found.append(
                Finding(
                    "entry-points",
                    host,
                    f"entry point {entry!r} is not a file in the tree",
                )
            )
    for exe in deployment.executables:
        if not (into / exe).is_file():
            found.append(
                Finding(
                    "entry-points",
                    host,
                    f"executable {exe!r} is not a file in the tree",
                )
            )
    for directory in deployment.paths:
        if not (into / directory).is_dir():
            found.append(
                Finding(
                    "paths", host, f"path directory {directory!r} is not in the tree"
                )
            )
    for link_name, target in deployment.shims.items():
        target_path = (
            into / f"{target}.exe" if windows else (into / link_name).parent / target
        )
        if not target_path.is_file():
            found.append(
                Finding(
                    "shims",
                    host,
                    f"shim {link_name!r} names {target!r}, which is not a file in"
                    " the tree",
                )
            )
    for key, value in deployment.env.items():
        if PACKAGE_VAR not in value:
            continue
        relative = value.replace(PACKAGE_VAR, "").lstrip("/\\")
        if relative and not (into / relative).exists():
            found.append(
                Finding(
                    "env", host, f"{key} names {relative!r}, which is not in the tree"
                )
            )
    if earlier is not None:
        gone = [
            entry
            for entry in earlier.entry_points
            if entry not in deployment.entry_points
        ]
        if gone:
            found.append(
                Finding(
                    "entry-points-kept",
                    host,
                    "entry point(s) the previous version declared are gone: "
                    + ", ".join(gone),
                )
            )
    for pattern in deployment.exclude:
        if not any(fnmatch.fnmatch(member, pattern) for member in members):
            found.append(
                Finding(
                    "exclusions",
                    host,
                    f"exclusion {pattern!r} matches nothing in the tree",
                )
            )
    declared = (
        set(deployment.entry_points)
        | set(deployment.executables)
        | set(deployment.shims)
    )
    for directory in deployment.paths:
        base = into / directory
        if not base.is_dir():
            continue
        for path in sorted(base.iterdir()):
            relative = path.relative_to(into).as_posix()
            if relative in declared or path.is_dir():
                continue
            if _looks_executable(path, windows=windows):
                found.append(
                    Finding(
                        "stray-executables",
                        host,
                        f"{relative!r} is executable in path directory {directory!r}"
                        " and no annotation names it",
                    )
                )
    if host.startswith("linux-"):
        found.extend(inspect_linux_tree_abi(host, deployment, into)[2])
    return found


def _safe_resolve_in_tree(candidate: Path, root: Path) -> Path | None:
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return None
    return resolved


def inspect_linux_tree_abi(
    host: str, deployment: Deployment, into: Path
) -> tuple[str, str, list[Finding]]:
    """Inspect ELF ABI across a Linux unpacked tree and report any mismatches.

    Follows symlinks that stay inside *into*, skips non-ELF ``#!`` script
    wrappers (falling back to scanning inner ELF binaries when a declared
    executable is a script wrapper), classifies static-PIE ELFs with no
    ``PT_INTERP`` and zero ``DT_NEEDED`` as ``"static"``, and refuses
    ``glibc`` on ``linux-*-musl`` or ``musl`` on ``linux-x64``/``linux-arm64``.
    """
    from livery.toolroom import inspect_elf

    if not host.startswith("linux-"):
        return "", "", []
    root = into.resolve()
    inspected: dict[Path, Any] = {}
    saw_wrapper = False

    def probe(path: Path) -> None:
        resolved = _safe_resolve_in_tree(path, root)
        if resolved is None or resolved in inspected:
            return
        abi = inspect_elf(resolved)
        if abi is None:
            return
        inspected[resolved] = abi

    declared_paths = [
        into / rel for rel in (*deployment.entry_points, *deployment.executables)
    ]
    for path in declared_paths:
        resolved = _safe_resolve_in_tree(path, root)
        if resolved is None:
            continue
        abi = inspect_elf(resolved)
        if abi is None:
            saw_wrapper = True
            continue
        inspected[resolved] = abi

    if saw_wrapper or not inspected:
        for candidate in sorted(into.rglob("*"), key=lambda p: p.as_posix()):
            if candidate.is_dir() and not candidate.is_symlink():
                continue
            probe(candidate)

    if not inspected:
        return "", "", []

    findings: list[Finding] = []
    libcs = {abi.libc for abi in inspected.values()}
    if "glibc" in libcs:
        detected_libc = "glibc"
        glibc_vers = [str(abi.min_glibc) for abi in inspected.values() if abi.min_glibc]
        detected_min = ""
        best_key: tuple[int, ...] = ()
        for ver in glibc_vers:
            key = tuple(int(part) for part in ver.split(".") if part.isdigit())
            width = max(len(key), len(best_key))
            if not detected_min or (*key, *(0,) * (width - len(key))) > (
                *best_key,
                *(0,) * (width - len(best_key)),
            ):
                detected_min = ver
                best_key = key
    elif "musl" in libcs:
        detected_libc = "musl"
        detected_min = ""
    else:
        detected_libc = "static"
        detected_min = ""

    if host.endswith("-musl") and detected_libc == "glibc":
        findings.append(
            Finding(
                "abi",
                host,
                "musl host contains glibc ELF binary"
                f" (min_glibc={detected_min or 'unknown'})",
            )
        )
    elif not host.endswith("-musl") and detected_libc == "musl":
        findings.append(
            Finding(
                "abi",
                host,
                "glibc host contains dynamically linked musl ELF binary",
            )
        )

    if deployment.libc and deployment.libc != detected_libc:
        findings.append(
            Finding(
                "abi",
                host,
                f"record declares libc={deployment.libc!r}, but ELF inspection"
                f" found {detected_libc!r}",
            )
        )
    elif deployment.min_glibc and deployment.min_glibc != detected_min:
        findings.append(
            Finding(
                "abi",
                host,
                f"record declares min_glibc={deployment.min_glibc!r}, but ELF"
                f" inspection found {detected_min!r}",
            )
        )
    return detected_libc, detected_min, findings


def _looks_executable(path: Path, *, windows: bool) -> bool:
    """Whether a file reads as executable for the host.

    The suffix decides for a Windows host and the mode bit elsewhere.
    A POSIX host's tree unpacked on Windows carries no bit, so a stray
    executable in it is not seen there; the refresh runs on a POSIX
    runner, where every host's tree is judged.

    A Windows artifact inspected on another platform carries its
    suffixes; a POSIX artifact inspected on Windows carries no bit, so
    the bit is read where it exists and the suffix stands in for it.
    """
    if windows:
        return path.suffix.lower() in _WINDOWS_EXECUTABLE
    if sys.platform == "win32":
        return path.suffix.lower() in _WINDOWS_EXECUTABLE
    return bool(path.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))


def summary(report: Report) -> list[str]:
    """The report as lines: the verdict, each finding, and each host's diff."""
    lines = [
        f"  {report.name} {report.version}: "
        + (
            f"every check passed on {len(report.hosts)} host(s)"
            if report.passed
            else f"{len(report.findings)} finding(s)"
        )
        + (
            f", against {report.previous}"
            if report.previous
            else ", the first version with a host"
        )
    ]
    lines.extend(f"    {finding}" for finding in report.findings)
    for diff in report.diffs:
        if not diff.added and not diff.removed:
            lines.append(f"    {diff.host}: no path added or removed")
            continue
        lines.append(
            f"    {diff.host}: +{len(diff.added)} -{len(diff.removed)} path(s)"
        )
        lines.extend(f"      + {path}" for path in diff.added[:20])
        if len(diff.added) > 20:
            lines.append(f"      + ... {len(diff.added) - 20} more")
        lines.extend(f"      - {path}" for path in diff.removed[:20])
        if len(diff.removed) > 20:
            lines.append(f"      - ... {len(diff.removed) - 20} more")
    return lines


# --- Upstream admission, polling, and extensible surface parsers --------------

MAX_UPSTREAM_RECORD_BYTES = 512 * 1024
"""Maximum byte size accepted when polling an untrusted upstream `.jsonl` record."""

MAX_UPSTREAM_LINES = 5000
"""Maximum non-empty lines accepted in an untrusted upstream `.jsonl` record."""

MAX_UPSTREAM_VERSIONS_PER_POLL = 50
"""Maximum new versions admitted from a single upstream poll."""

SurfaceParser = "Callable[[str, str, str], Surface]"


class UpstreamRecordError(ValueError):
    """An untrusted upstream record breached size, line, or schema limits."""


@dataclass(frozen=True)
class RejectedVersion:
    """One candidate version refused during ingestion or upstream polling."""

    version: str
    reason: str


@dataclass(frozen=True)
class AdmissionReport:
    """Result of admitting candidate releases into a pinned registry record."""

    name: str
    admitted: tuple[str, ...]
    rejected: tuple[RejectedVersion, ...]
    record: Record

    @property
    def passed(self) -> bool:
        """Whether no candidate version was rejected."""
        return not self.rejected


def _utc_stamp(now: datetime | None = None) -> str:
    instant = (now or _datetime.now(tz=UTC)).astimezone(UTC)
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def _origin_ok(url: str, allowed_origins: tuple[str, ...]) -> bool:
    from livery.toolroom import origin_matches

    return not allowed_origins or any(
        origin_matches(url, origin) for origin in allowed_origins
    )


def parse_upstream_record(raw: bytes, *, name: str) -> Record:
    """Parse an untrusted upstream `.jsonl` record under strict size/schema limits.

    Raises:
        UpstreamRecordError: when *raw* exceeds byte or line limits, is
            not valid UTF-8, violates the record schema, or names a
            different tool than *name*.
    """
    from livery.toolroom import Record, RecordError

    if len(raw) > MAX_UPSTREAM_RECORD_BYTES:
        raise UpstreamRecordError(
            f"{name}: upstream record is {len(raw)} bytes, exceeding limit"
            f" {MAX_UPSTREAM_RECORD_BYTES}"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise UpstreamRecordError(
            f"{name}: upstream record is not UTF-8: {error}"
        ) from None
    non_empty = [line for line in text.splitlines() if line.strip()]
    if len(non_empty) > MAX_UPSTREAM_LINES:
        raise UpstreamRecordError(
            f"{name}: upstream record has {len(non_empty)} lines, exceeding limit"
            f" {MAX_UPSTREAM_LINES}"
        )
    try:
        parsed = Record.parse(text, where=f"{name}.jsonl")
    except RecordError as error:
        raise UpstreamRecordError(str(error)) from None
    if parsed.name != name:
        raise UpstreamRecordError(
            f"{name}: upstream record declares name {parsed.name!r}, expected {name!r}"
        )
    return parsed


def _resequence(deltas: Sequence[Any]) -> tuple[Any, ...]:
    from livery.toolroom import version_key

    ordered = sorted(deltas, key=lambda d: version_key(d.version, d.date))
    return tuple(replace(d, sequence=idx) for idx, d in enumerate(ordered, start=1))


def ingest_release(
    pinned: Record,
    version: str,
    host_assets: Mapping[str, tuple[str, str]],
    *,
    date: str = "",
    release_assets: Sequence[tuple[str, str]] = (),
    surface: Surface | None = None,
    store: Store | None = None,
    fetch: Fetcher | None = None,
    runner: VerifierRunner | None = None,
    now: datetime | None = None,
) -> AdmissionReport:
    """Discover, verify, and admit one release into *pinned* (or omit on failure).

    *host_assets* maps ``host_key -> (asset_name, download_url)``. Every
    URL is checked against ``pinned.allowed_origins`` before downloading
    a byte, then downloaded, hashed, and verified against
    ``pinned.verify``. If any host fails, the release is omitted and
    named in ``AdmissionReport.rejected``. Download-only records leave
    *surface* as `None`.
    """
    from livery.toolroom import (
        HOSTS,
        Artifact,
        RecordDelta,
        RecordError,
        fetch_bytes,
    )
    from livery.toolroom_registry import _verify

    do_fetch = fetch or (
        lambda u: fetch_bytes(u, connect_timeout=10.0, transfer_timeout=600.0)
    )
    if version in pinned.versions:
        return AdmissionReport(
            pinned.name,
            (),
            (RejectedVersion(version, "version already published"),),
            pinned,
        )
    if not host_assets:
        return AdmissionReport(
            pinned.name,
            (),
            (RejectedVersion(version, "release provides no host assets"),),
            pinned,
        )
    artifacts: dict[str, Artifact] = {}
    per_host_prov: dict[str, dict[str, Any]] = {}
    method = str(pinned.verify.get("method") or "pin-on-first-sight")
    stamp = _utc_stamp(now)
    for host in HOSTS:
        if host not in host_assets:
            continue
        asset_name, url = host_assets[host]
        if not _origin_ok(url, pinned.allowed_origins):
            return AdmissionReport(
                pinned.name,
                (),
                (
                    RejectedVersion(
                        version,
                        f"{host}: url {url!r} is outside pinned allowed_origins"
                        f" ({', '.join(pinned.allowed_origins)})",
                    ),
                ),
                pinned,
            )
        try:
            data = do_fetch(url)
        except Exception as error:
            return AdmissionReport(
                pinned.name,
                (),
                (
                    RejectedVersion(
                        version, f"{host}: download failed for {url}: {error}"
                    ),
                ),
                pinned,
            )
        result = _verify.verify_artifact(
            data,
            url=url,
            asset_name=asset_name,
            rule=pinned.verify,
            release_assets=release_assets,
            fetch=do_fetch,
            runner=runner,
            now=now,
            version=version,
        )
        if not result.passed:
            return AdmissionReport(
                pinned.name,
                (),
                (
                    RejectedVersion(
                        version,
                        f"{host}: verification ({result.method}) failed:"
                        f" {result.detail}",
                    ),
                ),
                pinned,
            )
        sha = hashlib.sha256(data).hexdigest()
        if store is not None:
            store.objects.put(data)
        artifacts[host] = Artifact(url, sha)
        per_host_prov[host] = result.provenance
    provenance: dict[str, Any] = {
        "method": method,
        "verified-at": stamp,
        "hosts": per_host_prov,
    }
    new_delta = RecordDelta(
        sequence=len(pinned.deltas) + 1,
        version=version,
        date=date or stamp[:10],
        artifacts=artifacts,
        surface=surface,
        published_at=stamp,
        provenance=provenance,
    )
    hosts = tuple(h for h in HOSTS if h in pinned.hosts or h in artifacts)
    try:
        updated = replace(
            pinned,
            hosts=hosts,
            deltas=_resequence((*pinned.deltas, new_delta)),
        )
    except RecordError as error:
        return AdmissionReport(
            pinned.name,
            (),
            (RejectedVersion(version, f"record validation failed: {error}"),),
            pinned,
        )
    return AdmissionReport(pinned.name, (version,), (), updated)


def poll_upstream(
    pinned: Record,
    raw_record: bytes,
    *,
    release_assets_by_version: Mapping[str, Sequence[tuple[str, str]]] = {},
    store: Store | None = None,
    fetch: Fetcher | None = None,
    runner: VerifierRunner | None = None,
    now: datetime | None = None,
) -> AdmissionReport:
    """Poll an upstream-maintained record while enforcing *pinned* trust anchors.

    Parses *raw_record* under strict size and schema limits before
    downloading any artifact. Refuses any mutation of an
    already-published version's artifact digest, enforces
    ``pinned.allowed_origins`` and ``pinned.verify`` (ignoring any
    attempt by the upstream record to weaken them), checks downloaded
    bytes against the upstream record's claimed SHA-256, and admits only
    passing new versions.
    """
    from livery.toolroom import HOSTS, Artifact, RecordError, fetch_bytes
    from livery.toolroom_registry import _verify

    candidate = parse_upstream_record(raw_record, name=pinned.name)
    do_fetch = fetch or (
        lambda u: fetch_bytes(u, connect_timeout=10.0, transfer_timeout=600.0)
    )
    existing_by_ver = {delta.version: delta for delta in pinned.deltas}
    admitted: list[str] = []
    rejected: list[RejectedVersion] = []
    current = pinned
    new_count = 0
    stamp = _utc_stamp(now)
    method = str(pinned.verify.get("method") or "pin-on-first-sight")

    for delta in candidate.deltas:
        if delta.version in existing_by_ver:
            prior = existing_by_ver[delta.version]
            for host, art in delta.artifacts.items():
                old = prior.artifacts.get(host)
                if old is not None and old.sha256 != art.sha256:
                    rejected.append(
                        RejectedVersion(
                            delta.version,
                            f"{host}: published digest mutation refused"
                            f" (was {old.sha256}, upstream offered {art.sha256})",
                        )
                    )
            continue
        new_count += 1
        if new_count > MAX_UPSTREAM_VERSIONS_PER_POLL:
            rejected.append(
                RejectedVersion(
                    delta.version,
                    f"exceeds per-poll version limit"
                    f" ({MAX_UPSTREAM_VERSIONS_PER_POLL})",
                )
            )
            continue
        if not delta.artifacts:
            rejected.append(
                RejectedVersion(delta.version, "upstream version carries no artifacts")
            )
            continue
        release_assets = release_assets_by_version.get(delta.version, ())
        verified_artifacts: dict[str, Artifact] = {}
        per_host_prov: dict[str, dict[str, Any]] = {}
        failure = ""
        for host in HOSTS:
            if host not in delta.artifacts:
                continue
            claimed = delta.artifacts[host]
            if not _origin_ok(claimed.url, pinned.allowed_origins):
                failure = (
                    f"{host}: url {claimed.url!r} is outside pinned allowed_origins"
                    f" ({', '.join(pinned.allowed_origins)})"
                )
                break
            try:
                data = do_fetch(claimed.url)
            except Exception as error:
                failure = f"{host}: download failed for {claimed.url}: {error}"
                break
            actual_sha = hashlib.sha256(data).hexdigest()
            if actual_sha != claimed.sha256:
                failure = (
                    f"{host}: downloaded bytes digest {actual_sha} does not match"
                    f" upstream record sha256 {claimed.sha256}"
                )
                break
            asset_name = claimed.url.rsplit("/", 1)[-1]
            result = _verify.verify_artifact(
                data,
                url=claimed.url,
                asset_name=asset_name,
                rule=pinned.verify,
                release_assets=release_assets,
                fetch=do_fetch,
                runner=runner,
                now=now,
                version=delta.version,
            )
            if not result.passed:
                failure = (
                    f"{host}: verification ({result.method}) failed: {result.detail}"
                )
                break
            if store is not None:
                store.objects.put(data)
            verified_artifacts[host] = Artifact(claimed.url, actual_sha)
            per_host_prov[host] = result.provenance
        if failure:
            rejected.append(RejectedVersion(delta.version, failure))
            continue
        admitted_delta = replace(
            delta,
            sequence=len(current.deltas) + 1,
            artifacts=verified_artifacts,
            published_at=delta.published_at or stamp,
            provenance={
                "method": method,
                "verified-at": stamp,
                "source": "upstream-record",
                "hosts": per_host_prov,
            },
        )
        hosts = tuple(h for h in HOSTS if h in current.hosts or h in verified_artifacts)
        try:
            current = replace(
                current,
                hosts=hosts,
                deltas=_resequence((*current.deltas, admitted_delta)),
            )
        except RecordError as error:
            rejected.append(
                RejectedVersion(delta.version, f"record validation failed: {error}")
            )
            continue
        admitted.append(delta.version)

    return AdmissionReport(pinned.name, tuple(admitted), tuple(rejected), current)


# --- Extensible registry-side surface parsers & declarative escape hatch ------


def _standard_surface_parser(tool: str, version: str, help_text: str) -> Surface:
    """Default parser reading standard GNU/clap/cobra/commander `--help` text."""
    from livery.toolroom import Surface
    from livery.toolroom_registry import _surfaces, _toolhelp

    verb = _toolhelp.parse_help(help_text)
    description = ""
    for line in help_text.splitlines():
        stripped = line.strip()
        if stripped:
            description = stripped
            break
    verb_options = {opt.name: _surfaces._option_payload(opt) for opt in verb.options}
    verbs = {
        "": {
            "help": verb.help,
            "wraps": verb.wraps,
            "positional": verb.positional,
            "lead": verb.lead,
            "options": verb_options,
        }
    }
    _ = (tool, version)
    return Surface(
        platforms=("Linux",),
        extractor=_surfaces.EXTRACTOR,
        help=description,
        verbs=verbs,
    )


_SURFACE_PARSERS: dict[str, Callable[[str, str, str], Surface]] = {
    "standard": _standard_surface_parser,
}


def register_surface_parser(
    name: str, parser: Callable[[str, str, str], Surface]
) -> None:
    """Register a registry-side CLI surface parser for non-standard option grammars."""
    if not name or not name.strip():
        raise ValueError("surface parser name must be non-empty")
    _SURFACE_PARSERS[name] = parser


def get_surface_parser(name: str) -> Callable[[str, str, str], Surface]:
    """Return the registered registry-side surface parser named *name*."""
    found = _SURFACE_PARSERS.get(name)
    if found is None:
        known = ", ".join(sorted(_SURFACE_PARSERS))
        raise KeyError(f"unknown surface parser {name!r}; registered: {known}")
    return found


def registered_surface_parsers() -> tuple[str, ...]:
    """Names of all registered registry-side CLI surface parsers."""
    return tuple(sorted(_SURFACE_PARSERS))


def load_declarative_surface(source: Path | Mapping[str, Any]) -> Surface:
    """Load a hand-authored declarative surface JSON document (escape hatch).

    Uses the exact schema produced by extracted surfaces:

    ```json
    {
      "platforms": ["Linux", "macOS", "Windows"],
      "extractor": 1,
      "help": "One-line tool description.",
      "verbs": {
        "": {
          "help": "", "wraps": false, "positional": "any", "lead": "", "options": {}
        }
      },
      "absent": {}
    }
    ```
    """
    from livery.toolroom import RecordError, Surface

    if isinstance(source, Path):
        try:
            raw = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise RecordError(
                f"{source}: invalid declarative surface ({error})",
                code="invalid_surface",
            ) from None
        where = str(source)
    else:
        raw = source
        where = "declarative surface"
    if not isinstance(raw, Mapping):
        raise RecordError(f"{where}: must be a JSON object", code="invalid_surface")
    platforms_raw = raw.get("platforms", ("Linux", "macOS", "Windows"))
    if not isinstance(platforms_raw, list | tuple) or not all(
        isinstance(p, str) for p in platforms_raw
    ):
        raise RecordError(
            f"{where}: platforms must be a list of strings", code="invalid_surface"
        )
    extractor = raw.get("extractor", 1)
    if not isinstance(extractor, int) or isinstance(extractor, bool) or extractor < 1:
        raise RecordError(
            f"{where}: extractor must be a positive integer", code="invalid_surface"
        )
    help_text = raw.get("help")
    if help_text is not None and not isinstance(help_text, str):
        raise RecordError(f"{where}: help must be a string", code="invalid_surface")
    verbs = raw.get("verbs", {})
    if not isinstance(verbs, Mapping):
        raise RecordError(
            f"{where}: verbs must be a JSON object", code="invalid_surface"
        )
    absent_raw = raw.get("absent", {})
    if not isinstance(absent_raw, Mapping):
        raise RecordError(
            f"{where}: absent must be a JSON object", code="invalid_surface"
        )
    absent = {
        str(verb): {str(opt): tuple(str(p) for p in who) for opt, who in opts.items()}
        for verb, opts in absent_raw.items()
        if isinstance(opts, Mapping)
    }
    return Surface(
        platforms=tuple(platforms_raw),
        extractor=extractor,
        help=help_text,
        verbs=dict(verbs),
        absent=absent,
    )


def attach_declarative_surface(
    record: Record, version: str, surface: Surface
) -> Record:
    """Attach a declarative *surface* to *version* in *record* and validate."""
    record.delta_for(version)
    deltas = tuple(
        replace(d, surface=surface) if d.version == version else d
        for d in record.deltas
    )
    return replace(record, deltas=deltas)
