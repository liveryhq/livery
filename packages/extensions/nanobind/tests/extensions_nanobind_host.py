"""Shared pytest SDK host fixture for ``livery-extensions-nanobind`` tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

import livery.footman as footman
import livery.tools as tools
from livery.workshop._sdk_host import WorkshopSdkHost, bind_workshop_host
from livery.workshop_sdk import ExecRequest, ExecResult, SdkError

_ORIG_EXEC_TOOL = WorkshopSdkHost.exec_tool
_ORIG_FOOTMAN_RUN = footman.run


@pytest.fixture(autouse=True)
def _bind_nanobind_sdk_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[WorkshopSdkHost]:
    """Bind ``WorkshopSdkHost`` and bridge ``tools.uv`` / ``tools.conan`` fakes."""

    def _bridged_exec_tool(self: WorkshopSdkHost, request: ExecRequest) -> ExecResult:
        prog = request.argv[0]
        if prog == "uv" and not isinstance(tools.uv, tools.Tool):
            cwd_path = self.root if request.cwd == "." else self.root / request.cwd
            merged_env = {**os.environ, **dict(request.env)}
            try:
                fake_res = tools.uv.opts(
                    cwd=cwd_path,
                    env=merged_env,
                    nofail=True,
                    recorded=False,
                )(*request.argv[1:])
            except OSError as exc:
                raise SdkError(str(exc), code="exec_failed") from exc
            out = getattr(fake_res, "stdout", "") or ""
            err = getattr(fake_res, "stderr", "") or ""
            return ExecResult(
                exit_code=int(getattr(fake_res, "code", 0)),
                stdout=out.encode("utf-8") if isinstance(out, str) else out,
                stderr=err.encode("utf-8") if isinstance(err, str) else err,
            )
        if prog == "conan" and not isinstance(tools.conan, tools.Tool):
            cwd_path = self.root if request.cwd == "." else self.root / request.cwd
            merged_env = {**os.environ, **dict(request.env)}
            try:
                fake_res = tools.conan.opts(
                    cwd=cwd_path,
                    env=merged_env,
                    nofail=True,
                    recorded=False,
                )(*request.argv[1:])
            except OSError as exc:
                raise SdkError(str(exc), code="exec_failed") from exc
            out = getattr(fake_res, "stdout", "") or ""
            err = getattr(fake_res, "stderr", "") or ""
            return ExecResult(
                exit_code=int(getattr(fake_res, "code", 0)),
                stdout=out.encode("utf-8") if isinstance(out, str) else out,
                stderr=err.encode("utf-8") if isinstance(err, str) else err,
            )
        if footman.run is not _ORIG_FOOTMAN_RUN:
            try:
                fm_res = footman.run(list(request.argv), nofail=True)
            except OSError as exc:
                raise SdkError(str(exc), code="exec_failed") from exc
            out = getattr(fm_res, "stdout", "") or ""
            err = getattr(fm_res, "stderr", "") or ""
            return ExecResult(
                exit_code=int(getattr(fm_res, "code", 0)),
                stdout=out.encode("utf-8") if isinstance(out, str) else out,
                stderr=err.encode("utf-8") if isinstance(err, str) else err,
            )
        return _ORIG_EXEC_TOOL(self, request)

    monkeypatch.setattr(WorkshopSdkHost, "exec_tool", _bridged_exec_tool)
    with bind_workshop_host(tmp_path, extension="nanobind") as host:
        yield host
