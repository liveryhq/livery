"""Tier-1 isolated Conan publisher and ``[ecosystem]`` action entrypoint.

Runs through the ``livery.workshop_sdk`` ``ActionRequest -> ActionResult``
protocol without importing ``livery.workshop``, ``livery.tools``, or
``livery.forge``. Remote targets provision ``conan`` from ``toolroom.lock``
into a job-local ``CONAN_HOME`` before probing or uploading saved cache
archives collected in ``dist/``.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from livery.extensions.conan import _package
from livery.footman import fail
from livery.workshop_sdk import (
    ActionRequest,
    ActionResult,
    PackageInfo,
    answer,
)

_CONAN_SETUP_LOCK = threading.Lock()


def _ensure_isolated_conan() -> None:
    """Isolate ``CONAN_HOME`` and ensure locked ``conan`` is materialised."""
    with _CONAN_SETUP_LOCK:
        if "CONAN_HOME" not in os.environ:
            home_dir = tempfile.mkdtemp(prefix="livery-t1-conan-")
            atexit.register(shutil.rmtree, home_dir, True)
            os.environ["CONAN_HOME"] = home_dir
        if answer("workshop.tool-path:conan") is None:
            answer("workshop.materialise-tool:conan")


def _pkg_info_for(relpath: str) -> PackageInfo:
    raw: Mapping[str, Any] = answer("workshop.package", relpath)
    return PackageInfo.from_data(raw)


def ecosystem_action(request: ActionRequest) -> ActionResult:
    """Dispatch Conan ``[ecosystem]`` actions for isolated publishing and probes."""
    ws_root = Path(str(answer("workshop.workspace-dir")))

    if request.action == "publish.is-publishable":
        pkg = _pkg_info_for(request.package)
        has_ref = _package.names_a_reference(pkg)
        pub_flag = bool(pkg.metadata.get("publish", True))
        return ActionResult(
            ok=True,
            data={
                "ecosystem": "conan",
                "has_reference": has_ref,
                "publishable": pub_flag and has_ref,
            },
        )

    if request.action == "registry.versions":
        t_raw = request.payload.get("target")
        t_map = t_raw if isinstance(t_raw, Mapping) else {}
        target = _package.ConanTarget.from_table(t_map)
        if not target.releases and not target.local:
            _ensure_isolated_conan()
        reg = _package.ConanRegistry(target, root=ws_root)
        name = str(request.payload.get("name") or "")
        return ActionResult(
            ok=True,
            data={"versions": list(reg.versions(name))},
        )

    if request.action == "publish.validate-wave":
        raw_pkgs = request.payload.get("packages")
        raw_manifest = request.payload.get("manifest")
        manifest = raw_manifest if isinstance(raw_manifest, Mapping) else {}
        pkgs_list = raw_pkgs if isinstance(raw_pkgs, list) else []
        for item in pkgs_list:
            pkg = PackageInfo.from_data(item)
            version = str(manifest[pkg.name])
            if not _package.collected_caches(pkg, version):
                expected = _package.cache_name(pkg.name, version)
                fail(
                    f"{pkg.name}: dist/ holds no saved conan cache for"
                    f" {version} (expected {expected})"
                )
        return ActionResult(ok=True)

    if request.action == "publish.upload":
        t_raw = request.payload.get("target")
        t_map = t_raw if isinstance(t_raw, Mapping) else {}
        target = _package.ConanTarget.from_table(t_map)
        if target.read_only or target.releases:
            return ActionResult(ok=True, data={"uploaded": False})
        _ensure_isolated_conan()
        pkg = _pkg_info_for(request.package)
        version = str(request.payload["version"])
        effective = replace(target, url=target.publish_url or target.url)
        uploaded = _package.publish_artifact(
            pkg,
            ws_root,
            version=version,
            target=effective,
            prebuilt=True,
        )
        return ActionResult(ok=True, data={"uploaded": uploaded})

    return ActionResult(
        ok=False,
        message=f"unknown conan ecosystem action {request.action!r}",
    )


def isolated_publisher(package: Any) -> dict[str, Any] | None:
    """Return isolated publisher metadata when *package* names a Conan reference."""
    if not _package.names_a_reference(package):
        return None
    return {"ecosystem": "conan"}
