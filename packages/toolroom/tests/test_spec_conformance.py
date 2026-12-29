"""Conformance harness driven by `packages/toolroom/spec/conformance/*.json`."""

from __future__ import annotations

import io
import json
import os
import platform
import shutil
import stat
import sys
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import FolderSource, Grant, ObjectMeta, TierCapabilities, cbor
from livery.strongroom import PolicyDenied as StrongroomPolicyDenied
from livery.strongroom import Store as ObjectStore
from livery.toolroom import (
    LOCK_FILE,
    Artifact,
    Catalogue,
    Env,
    EnvError,
    Home,
    Layout,
    Lock,
    Record,
    RecordDelta,
    Requirement,
    Store,
    StoreError,
    ToolroomError,
    _engine,
    host_key,
    resolve_lock,
)

CONFORMANCE = Path(__file__).resolve().parents[1] / "spec" / "conformance"
HERE = host_key(platform.system(), platform.machine())


def _scenarios(name: str) -> list[Any]:
    data = json.loads((CONFORMANCE / name).read_text(encoding="utf-8"))
    return [pytest.param(s, id=s["id"]) for s in data["scenarios"]]


def _zip_tool(name: str, version: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        if sys.platform == "win32":
            zf.writestr(f"bin/{name}.cmd", f"@echo {name} {version}\r\n".encode())
        else:
            info = zipfile.ZipInfo(f"bin/{name}")
            info.external_attr = (stat.S_IFREG | 0o755) << 16
            zf.writestr(info, f"#!/bin/sh\necho '{name} {version}'\n".encode())
    return buf.getvalue()


def _entry_name(name: str) -> str:
    return f"bin/{name}.cmd" if sys.platform == "win32" else f"bin/{name}"


class _PolicyDeniedSource:
    """Minimal strongroom TierBackend double that fails closed with PolicyDenied."""

    capabilities = TierCapabilities(
        random_read=False,
        conditional_put=False,
        list_prefix=False,
    )

    def describe(self) -> str:
        return "policy-denied://mirror.test"

    def get(self, key: str, *, grant: Grant | None = None) -> bytes:
        _ = (key, grant)
        raise StrongroomPolicyDenied("HTTP 403 Forbidden", status=403)

    def get_range(
        self,
        key: str,
        offset: int,
        length: int,
        *,
        grant: Grant | None = None,
    ) -> bytes:
        _ = (key, offset, length, grant)
        raise StrongroomPolicyDenied("HTTP 403 Forbidden", status=403)

    def get_ranges(
        self,
        key: str,
        ranges: Sequence[tuple[int, int]],
        *,
        grant: Grant | None = None,
    ) -> list[bytes]:
        _ = (key, ranges, grant)
        raise StrongroomPolicyDenied("HTTP 403 Forbidden", status=403)

    def head(self, key: str, *, grant: Grant | None = None) -> ObjectMeta:
        _ = (key, grant)
        raise StrongroomPolicyDenied("HTTP 403 Forbidden", status=403)

    def list(self, prefix: str = "", *, grant: Grant | None = None) -> list[ObjectMeta]:
        _ = (prefix, grant)
        raise StrongroomPolicyDenied("HTTP 403 Forbidden", status=403)

    def put(
        self,
        key: str,
        data: bytes,
        *,
        if_none_match: bool = False,
        grant: Grant | None = None,
    ) -> bool:
        _ = (key, data, if_none_match, grant)
        raise StrongroomPolicyDenied("HTTP 403 Forbidden", status=403)

    def delete(self, key: str, *, grant: Grant | None = None) -> None:
        _ = (key, grant)
        raise StrongroomPolicyDenied("HTTP 403 Forbidden", status=403)

    def path(self, key: str) -> Path | None:
        _ = key
        return None


def _target_env(project: Path, home: Home, step: dict[str, Any]) -> Env:
    if step.get("named"):
        return Env.named(home, step["named"])
    if step.get("env"):
        return Env(project / step["env"])
    return Env.for_project(project)


def _step_sources(
    step: dict[str, Any], default_sources: tuple[Any, ...], tmp_path: Path
) -> tuple[Any, ...]:
    kind = step.get("sources", "mirror")
    if kind == "mirror":
        return default_sources
    if kind == "none":
        return ()
    if kind == "empty_folder":
        empty_dir = tmp_path / "empty-mirror"
        empty_dir.mkdir(exist_ok=True)
        if not (empty_dir / "strongroom.cbor").is_file():
            ObjectStore.create(empty_dir)
        return (FolderSource(empty_dir),)
    if kind == "policy_denied":
        return (_PolicyDeniedSource(),)
    raise AssertionError(f"unknown conformance sources mode: {kind!r}")


@pytest.mark.parametrize("scenario", _scenarios("lifecycle.json"))
def test_env_lifecycle_conformance(
    scenario: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interpret each lifecycle conformance scenario against `Env`."""
    records_dir = tmp_path / "records"
    mirror_dir = tmp_path / "mirror"
    home = Home(tmp_path / "home")
    project = tmp_path / "project"
    project.mkdir()

    store = ObjectStore.create(mirror_dir)
    for spec in scenario["records"]:
        deltas: list[RecordDelta] = []
        for seq, ver in enumerate(spec["versions"], start=1):
            payload = _zip_tool(spec["name"], ver)
            digest = store.put(payload)
            deltas.append(
                RecordDelta(
                    seq,
                    ver,
                    "2026-01-01",
                    {
                        HERE: Artifact(
                            f"https://origin.test/{spec['name']}-{ver}.zip",
                            digest.encoded,
                        )
                    },
                )
            )
        Record(
            spec["name"],
            kind=spec["kind"],
            mode=spec.get("mode", ""),
            min_version=spec.get("min_version", ""),
            hosts=(HERE,),
            layout=Layout(entry_points=(_entry_name(spec["name"]),), paths=("bin",)),
            deltas=tuple(deltas),
        ).save(records_dir)

    catalogue = Catalogue.of_records(records_dir, source="records")
    sources = (FolderSource(mirror_dir),)
    host_binaries: dict[str, tuple[Path, str]] = {}

    def fake_which(name: str, path: str | None = None) -> str | None:
        _ = path
        found = host_binaries.get(name)
        return str(found[0]) if found is not None else None

    def fake_read_version(argv: list[str]) -> str:
        exe = Path(argv[0])
        for tool_name, (path, ver) in host_binaries.items():
            if path == exe:
                return f"{tool_name} {ver}"
        return ""

    for step in scenario["steps"]:
        op = step["op"]
        if op == "lock":
            reqs = [Requirement.parse(r) for r in step["requires"]]
            lock = resolve_lock(
                catalogue,
                reqs,
                hosts=tuple(step.get("hosts", (HERE,))),
                host_allowed=tuple(step.get("host_allowed", ())),
            )
            lock.save(project / step.get("as", LOCK_FILE))
        elif op in ("create", "refresh"):
            env = _target_env(project, home, step)
            lock = Lock.load(project / step.get("lock", LOCK_FILE))
            step_sources = _step_sources(step, sources, tmp_path)
            if step.get("forbid_origin"):

                def _forbid_download(url: str) -> bytes:
                    raise AssertionError(f"origin must not be contacted: {url}")

                monkeypatch.setattr(_engine, "download", _forbid_download)
            action = env.create if op == "create" else env.refresh
            if "expect_error_code" in step:
                with pytest.raises((EnvError, StoreError)) as raised:
                    action(
                        lock,
                        catalogue,
                        home=home,
                        sources=step_sources,
                        modes=step.get("modes", {}),
                        offline=bool(step.get("offline", False)),
                        strict_sources=bool(step.get("strict_sources", False)),
                    )
                assert isinstance(raised.value, ToolroomError)
                assert raised.value.code == step["expect_error_code"]
                if "expect_error_contains" in step:
                    assert step["expect_error_contains"] in str(raised.value)
                continue
            done = action(
                lock,
                catalogue,
                home=home,
                sources=step_sources,
                modes=step.get("modes", {}),
                offline=bool(step.get("offline", False)),
                strict_sources=bool(step.get("strict_sources", False)),
            )
            if "expect_installed" in step:
                installed = sorted(
                    m.receipt.tool
                    for m in done
                    if m.receipt is not None and m.installed
                )
                assert installed == sorted(step["expect_installed"])
            if "expect_source" in step:
                sources_by_tool = {
                    m.receipt.tool: m.receipt.source
                    for m in done
                    if m.receipt is not None
                }
                for tool_name, expected_src in step["expect_source"].items():
                    assert sources_by_tool[tool_name] == expected_src
        elif op == "check_state":
            env = _target_env(project, home, step)
            assert env.state_path.is_file()
            raw_state = env.state_path.read_bytes()
            decoded = cbor.decode(raw_state)
            assert isinstance(decoded, dict)
            assert decoded["schema"] == 1
            assert isinstance(decoded["fp"], bytes) and len(decoded["fp"]) == 32
            assert (
                isinstance(decoded["lock_sha"], bytes)
                and len(decoded["lock_sha"]) == 32
            )
            if "expect_tools" in step:
                assert sorted(decoded["receipts"]) == sorted(step["expect_tools"])
            if step.get("expect_tree"):
                for rec_map in decoded["receipts"].values():
                    assert (
                        isinstance(rec_map["tree"], bytes)
                        and len(rec_map["tree"]) == 32
                    )
            if step.get("expect_no_legacy", True):
                for legacy in ("toolroom.json", "stubs.json", "receipts"):
                    assert not (env.directory / legacy).exists()
                assert not (env.bin_dir / ".links.json").exists()
        elif op == "gc":
            report = home.gc(
                dry_run=bool(step.get("dry_run", False)),
                max_age_days=step.get("max_age_days"),
            )
            for field_name in (
                "pruned_leases",
                "kept_leases",
                "removed_views",
                "removed_delegated",
            ):
                key = f"expect_{field_name}"
                if key in step:
                    assert getattr(report, field_name) == step[key]
        elif op == "wipe_env":
            env = _target_env(project, home, step)
            if env.directory.exists():
                for entry in (env.directory, *env.directory.rglob("*")):
                    if not entry.is_symlink():
                        os.chmod(entry, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
                shutil.rmtree(env.directory)
        elif op == "check":
            env = _target_env(project, home, step)
            lock = Lock.load(project / step.get("lock", LOCK_FILE))
            results = env.check(lock)
            for tool_name, expected in step["expect"].items():
                if expected == "":
                    assert results[tool_name] == ""
                else:
                    assert expected in results[tool_name]
        elif op == "remove":
            env = _target_env(project, home, step)
            removed = env.remove()
            assert removed is step["expect_removed"]
            if "expect_store_view" in step:
                name, ver = step["expect_store_view"].split("@", 1)
                assert Store(home, offline=True).audit(name, ver) == ()
        elif op == "set_host_binary":
            tool_name = step["tool"]
            if step.get("present", True):
                host_bin_dir = tmp_path / "host-bin"
                host_bin_dir.mkdir(exist_ok=True)
                exe_name = f"{tool_name}.exe" if sys.platform == "win32" else tool_name
                exe = host_bin_dir / exe_name
                exe.write_text(f"{tool_name} {step['version']}\n", encoding="utf-8")
                host_binaries[tool_name] = (exe, step["version"])
            else:
                dropped = host_binaries.pop(tool_name, None)
                if dropped is not None and dropped[0].exists():
                    dropped[0].unlink()
            monkeypatch.setattr("shutil.which", fake_which)
            monkeypatch.setattr(_engine, "read_version", fake_read_version)
        elif op == "wipe_home":
            if home.root.exists():
                for entry in (home.root, *home.root.rglob("*")):
                    if not entry.is_symlink():
                        os.chmod(entry, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
                shutil.rmtree(home.root)
        else:
            raise AssertionError(f"unknown conformance op: {op!r}")
