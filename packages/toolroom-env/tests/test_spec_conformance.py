"""Conformance harness driven by `packages/toolroom-env/spec/conformance/*.json`."""

from __future__ import annotations

import io
import json
import os
import platform
import shutil
import stat
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import FolderSource
from livery.strongroom import Store as ObjectStore
from livery.toolroom.env import (
    LOCK_FILE,
    Artifact,
    Catalogue,
    Home,
    Layout,
    Lock,
    Record,
    RecordDelta,
    Requirement,
    Store,
    Toolenv,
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


def _target_env(project: Path, home: Home, step: dict[str, Any]) -> Toolenv:
    if step.get("named"):
        return Toolenv.named(home, step["named"])
    if step.get("env"):
        return Toolenv(project / step["env"])
    return Toolenv.for_project(project)


@pytest.mark.parametrize("scenario", _scenarios("lifecycle.json"))
def test_toolenv_lifecycle_conformance(
    scenario: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interpret each lifecycle conformance scenario against `Toolenv`."""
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
            done = (env.create if op == "create" else env.refresh)(
                lock,
                catalogue,
                home=home,
                sources=sources,
                modes=step.get("modes", {}),
                offline=bool(step.get("offline", False)),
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
