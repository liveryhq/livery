"""Unit tests for wheel ABI planning, abi3audit, and multi-interpreter tests."""

from __future__ import annotations

import shutil
import sys
import sysconfig
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import livery.footman as footman
import livery.tools as tools
from extensions_python_host import (
    _bind_python_sdk_host as _bind_python_sdk_host,
)
from livery.extensions.python import _backend, _wheels
from livery.footman import Failed
from livery.workshop_sdk import (
    Package,
)


def _pkg(
    directory: Path,
    name: str = "acme-ext",
    *,
    contract_text: str | None = None,
    pyproject_text: str | None = None,
) -> Package:
    directory.mkdir(parents=True, exist_ok=True)
    if contract_text is not None:
        (directory / "workshop.toml").write_text(contract_text, encoding="utf-8")
    if pyproject_text is not None:
        (directory / "pyproject.toml").write_text(pyproject_text, encoding="utf-8")
    return Package(
        directory=directory,
        path=f"packages/{directory.name}",
        name=name,
        depends=(),
        extensions=("python",),
    )


def test_parse_helpers_and_declared_wheel_abi(tmp_path: Path) -> None:
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n', encoding="utf-8"
    )
    with pytest.raises(Failed, match="invalid Python version string 'bad'"):
        _wheels._parse_python_version("bad")

    assert _wheels.cibw_build_set(["3.12", "3.14t"]) == "cp312-* cp314t-*"
    assert _wheels.parse_cibw_pythons(
        "cp3*-* cp312-manylinux_x86_64 cp312-macosx_arm64 cp314t-win_amd64"
    ) == ["3.12", "3.14t"]

    # No workshop.toml -> default "mixed".
    bare = _pkg(tmp_path / "packages" / "bare")
    assert _wheels.declared_wheel_abi(bare) == "mixed"

    # No [wheels] table -> default "mixed".
    no_table = _pkg(tmp_path / "packages" / "no_table", contract_text="")
    assert _wheels.declared_wheel_abi(no_table) == "mixed"

    # Explicit valid mode and invalid mode refusal.
    stable = _pkg(
        tmp_path / "packages" / "stable",
        contract_text='[wheels]\nabi = "stable"\n',
    )
    assert _wheels.declared_wheel_abi(stable) == "stable"

    invalid = _pkg(
        tmp_path / "packages" / "invalid",
        contract_text='[wheels]\nabi = "bogus"\n',
    )
    with pytest.raises(Failed, match="takes one of per-interpreter, stable, mixed"):
        _wheels.declared_wheel_abi(invalid)


def test_requires_python_floor_and_target_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = []\n\n'
        '[ci]\npython-versions = ["3.11", "3.12", "3.14", "3.14t"]\n',
        encoding="utf-8",
    )

    no_py = _pkg(tmp_path / "packages" / "no_py")
    assert _wheels.requires_python_floor(no_py) is None

    bad_proj = _pkg(
        tmp_path / "packages" / "bad_proj", pyproject_text='project = "not-a-table"\n'
    )
    assert _wheels.requires_python_floor(bad_proj) is None

    no_req = _pkg(
        tmp_path / "packages" / "no_req", pyproject_text='[project]\nname = "x"\n'
    )
    assert _wheels.requires_python_floor(no_req) is None

    unmatched_req = _pkg(
        tmp_path / "packages" / "unmatched_req",
        pyproject_text='[project]\nname = "x"\nrequires-python = "<4"\n',
    )
    assert _wheels.requires_python_floor(unmatched_req) is None

    pkg = _pkg(
        root / "packages" / "ext",
        pyproject_text='[project]\nname = "ext"\nrequires-python = ">=3.12"\n',
    )
    assert _wheels.requires_python_floor(pkg) == (3, 12)
    assert _wheels._matrix_for_package(no_req, root) == [
        "3.11",
        "3.12",
        "3.14",
        "3.14t",
    ]
    assert _wheels._matrix_for_package(pkg, root) == ["3.12", "3.14", "3.14t"]

    high_floor = _pkg(
        root / "packages" / "high",
        pyproject_text='[project]\nname = "high"\nrequires-python = ">=3.99"\n',
    )
    assert _wheels._matrix_for_package(high_floor, root) == [
        _wheels.running_interpreter()
    ]

    # Target order: explicit pythons, CIBW_BUILD, wildcard CIBW_BUILD, fallback.
    monkeypatch.delenv("CIBW_BUILD", raising=False)
    assert _wheels._resolve_target_pythons(pkg, root, ["3.13"]) == ["3.13"]

    monkeypatch.setenv("CIBW_BUILD", "cp312-* cp314t-*")
    assert _wheels._resolve_target_pythons(pkg, root, None) == ["3.12", "3.14t"]

    monkeypatch.setenv("CIBW_BUILD", "cp3*-*")
    assert _wheels._resolve_target_pythons(pkg, root, None) == ["3.12", "3.14", "3.14t"]

    bare_root = tmp_path / "bare_root"
    bare_root.mkdir()
    assert _wheels._resolve_target_pythons(pkg, bare_root, None) == [
        _wheels.running_interpreter()
    ]
    monkeypatch.delenv("CIBW_BUILD", raising=False)
    assert _wheels._resolve_target_pythons(pkg, root, None) == ["3.12", "3.14", "3.14t"]
    assert _wheels._resolve_target_pythons(pkg, bare_root, None) == [
        _wheels.running_interpreter()
    ]


def test_plan_wheel_passes_all_modes_and_stable_refusals(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = ["python"]\n', encoding="utf-8"
    )

    # per-interpreter mode emits one pass over all targets.
    per_interp = _pkg(
        root / "packages" / "per",
        contract_text='[wheels]\nabi = "per-interpreter"\n',
        pyproject_text='[project]\nname = "per"\nrequires-python = ">=3.11"\n',
    )
    assert _wheels.plan_wheel_passes(
        per_interp, root, abi3_min=(3, 12), pythons=["3.11", "3.12", "3.14t"]
    ) == (
        _wheels.WheelPass(
            kind="per-interpreter",
            pythons=("3.11", "3.12", "3.14t"),
            build_python="3.11",
        ),
    )

    # stable refusals: low/missing requires-python, 3.14t target, <abi3_min target.
    stable_low_floor = _pkg(
        root / "packages" / "low",
        contract_text='[wheels]\nabi = "stable"\n',
        pyproject_text='[project]\nname = "low"\nrequires-python = ">=3.11"\n',
    )
    with pytest.raises(Failed, match=r'\[wheels\] abi = "mixed"'):
        _wheels.plan_wheel_passes(
            stable_low_floor, root, abi3_min=(3, 12), pythons=["3.12"]
        )

    stable_ok_floor = _pkg(
        root / "packages" / "ok",
        contract_text='[wheels]\nabi = "stable"\n',
        pyproject_text='[project]\nname = "ok"\nrequires-python = ">=3.12"\n',
    )
    with pytest.raises(Failed, match=r'free-threaded Python 3\.14t.*abi = "mixed"'):
        _wheels.plan_wheel_passes(
            stable_ok_floor, root, abi3_min=(3, 12), pythons=["3.12", "3.14t"]
        )
    with pytest.raises(Failed, match=r'Python 3\.11 as stable ABI.*abi = "mixed"'):
        _wheels.plan_wheel_passes(
            stable_ok_floor, root, abi3_min=(3, 12), pythons=["3.11", "3.12"]
        )

    # stable mode with 3.12+ GIL AND 3.15t+ free-threaded produces abi3 + abi3t passes.
    stable_passes = _wheels.plan_wheel_passes(
        stable_ok_floor,
        root,
        abi3_min=(3, 12),
        abi3t_min=(3, 15),
        pythons=["3.14", "3.12", "3.15t", "3.16t"],
    )
    assert stable_passes == (
        _wheels.WheelPass(
            kind="abi3",
            pythons=("3.12", "3.14"),
            build_python="3.12",
            py_api="cp312",
        ),
        _wheels.WheelPass(
            kind="abi3t",
            pythons=("3.15t", "3.16t"),
            build_python="3.15t",
            py_api="cp315t",
        ),
    )

    # mixed mode: empty gil_stable -> per-interpreter; mixed full -> all 3 kinds.
    mixed = _pkg(
        root / "packages" / "mixed",
        contract_text='[wheels]\nabi = "mixed"\n',
        pyproject_text='[project]\nname = "mixed"\nrequires-python = ">=3.11"\n',
    )
    assert _wheels.plan_wheel_passes(
        mixed, root, abi3_min=(3, 12), pythons=["3.11"]
    ) == (
        _wheels.WheelPass(
            kind="per-interpreter", pythons=("3.11",), build_python="3.11"
        ),
    )
    assert _wheels.plan_wheel_passes(
        mixed,
        root,
        abi3_min=(3, 12),
        abi3t_min=(3, 15),
        pythons=["3.11", "3.13", "3.12", "3.14t", "3.15t"],
    ) == (
        _wheels.WheelPass(
            kind="abi3", pythons=("3.12", "3.13"), build_python="3.12", py_api="cp312"
        ),
        _wheels.WheelPass(
            kind="abi3t", pythons=("3.15t",), build_python="3.15t", py_api="cp315t"
        ),
        _wheels.WheelPass(
            kind="per-interpreter",
            pythons=("3.11", "3.14t"),
            build_python="3.11",
        ),
    )


def test_run_wheel_passes_per_interpreter_cibw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CIBW_BUILD", raising=False)
    pkg = _pkg(tmp_path / "packages" / "ext")
    calls: list[tuple[dict[str, str], tuple[str, ...]]] = []

    class _Uv:
        def opts(self, **kwargs: Any) -> Any:
            env = dict(kwargs.get("env") or {})

            def _run(*args: str) -> SimpleNamespace:
                calls.append((env, args))
                return SimpleNamespace(code=0, stdout="", stderr="")

            return _run

    monkeypatch.setattr(tools, "uv", _Uv())
    passes = (
        _wheels.WheelPass(
            kind="per-interpreter", pythons=("3.12", "3.14t"), build_python="3.12"
        ),
    )
    last_env = _wheels.run_wheel_passes(
        pkg,
        passes,
        tmp_path / "dist",
        env={"CMAKE_ARGS": "-DEXISTING=1"},
        builder="cibuildwheel",
    )
    assert last_env["CIBW_BUILD"] == "cp312-* cp314t-*"
    assert last_env["CMAKE_ARGS"] == "-DEXISTING=1 -DLIVERY_STABLE_ABI=OFF"
    assert last_env["CIBW_MANYLINUX_X86_64_IMAGE"] == "manylinux_2_28"
    assert last_env["CIBW_MANYLINUX_AARCH64_IMAGE"] == "manylinux_2_28"
    assert last_env["CIBW_MUSLLINUX_X86_64_IMAGE"] == "musllinux_1_2"
    assert last_env["CIBW_MUSLLINUX_AARCH64_IMAGE"] == "musllinux_1_2"
    assert calls[0][1][:2] == ("tool", "run")

    # Preserve wildcard CIBW_BUILD and explicit image overrides.
    monkeypatch.setenv("CIBW_BUILD", "cp3*-*")
    wildcard_env = _wheels.run_wheel_passes(
        pkg,
        passes,
        tmp_path / "dist2",
        env={"CIBW_MANYLINUX_X86_64_IMAGE": "manylinux_2_34"},
        builder="cibuildwheel",
    )
    assert wildcard_env["CIBW_BUILD"] == "cp3*-*"
    assert wildcard_env["CIBW_MANYLINUX_X86_64_IMAGE"] == "manylinux_2_34"
    assert wildcard_env["CIBW_MANYLINUX_AARCH64_IMAGE"] == "manylinux_2_28"

    # one_host_wheel targets wheel_pass.build_python (not the running interpreter).
    monkeypatch.delenv("CIBW_BUILD", raising=False)
    one_pass = (
        _wheels.WheelPass(
            kind="per-interpreter", pythons=("3.14",), build_python="3.14"
        ),
    )
    one_env = _wheels.run_wheel_passes(
        pkg,
        one_pass,
        tmp_path / "dist3",
        env={},
        builder="cibuildwheel",
        one_host_wheel=True,
    )
    assert one_env["CIBW_BUILD"] == "cp314-*"


def test_one_host_wheel_respects_requires_python_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = ["python"]\n', encoding="utf-8"
    )
    pkg_314 = _pkg(
        root / "packages" / "ext314",
        pyproject_text='[project]\nname = "ext314"\nrequires-python = ">=3.14"\n',
    )
    monkeypatch.setattr(_wheels, "running_interpreter", lambda: "3.11")
    assert _wheels.plan_wheel_passes(
        pkg_314,
        root,
        abi3_min=(3, 12),
        pythons=["3.11", "3.14"],
        one_host_wheel=True,
    ) == (
        _wheels.WheelPass(
            kind="per-interpreter", pythons=("3.14",), build_python="3.14"
        ),
    )
    assert _wheels.plan_wheel_passes(
        pkg_314,
        root,
        abi3_min=(3, 12),
        pythons=["3.11"],
        one_host_wheel=True,
    ) == (
        _wheels.WheelPass(
            kind="per-interpreter", pythons=("3.14",), build_python="3.14"
        ),
    )

    per_314 = tmp_path / "ext314-0.1.0-cp314-cp314-linux_x86_64.whl"
    per_314.write_bytes(b"")
    assert _wheels.match_wheel_interpreters(
        pkg_314, root, [per_314], wheels_dir=tmp_path
    ) == (("3.14", per_314),)


def test_audit_stable_wheels_and_abi3audit_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    pkg = _pkg(root / "packages" / "ext")
    dist = tmp_path / "dist"
    dist.mkdir()

    with pytest.raises(Failed, match="invalid PEP 427 wheel filename"):
        _wheels._wheel_tags(dist / "bad-name.whl")

    # Per-interpreter wheel only skips abi3audit.
    per = dist / "acme_ext-0.1.0-cp314-cp314-macosx_14_0_arm64.whl"
    per.write_bytes(b"")
    _wheels.audit_stable_wheels(pkg, root, dist)

    # Now add a stable wheel.
    abi3 = dist / "acme_ext-0.1.0-cp312-abi3-macosx_14_0_arm64.whl"
    abi3.write_bytes(b"")

    # Receipt variants + strict refusal (no ambient PATH fallback).
    from livery.workshop._tools import ToolReceipt

    exe = "abi3audit.exe" if sys.platform == "win32" else "abi3audit"
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    # Missing everywhere -> fail naming sync.
    with pytest.raises(Failed, match="abi3audit is not available"):
        _wheels._resolve_abi3audit(root)

    # Receipt with paths (first missing, second present).
    receipts_dir = root / ".workshop" / ".cache" / "tools"
    receipts_dir.mkdir(parents=True)
    tool_bin = tmp_path / "tool_paths"
    tool_bin.mkdir()
    (tool_bin / exe).write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _root: {
            "abi3audit": ToolReceipt(
                tool="abi3audit",
                version="0.0.26",
                host="linux-x64",
                kind="pypi",
                mode="path",
                paths=(str(tmp_path / "absent"), str(tool_bin)),
            )
        },
    )
    assert _wheels._resolve_abi3audit(root) == str(tool_bin / exe)

    # Receipt with tool_dir.
    tool_dir = tmp_path / "tool_dir"
    tool_dir.mkdir()
    (tool_dir / exe).write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _root: {
            "abi3audit": ToolReceipt(
                tool="abi3audit",
                version="0.0.26",
                host="linux-x64",
                kind="pypi",
                mode="path",
                tool_dir=str(tool_dir),
            )
        },
    )
    assert _wheels._resolve_abi3audit(root) == str(tool_dir / exe)

    # Receipt with mode == "link" -> .toolroom/bin/abi3audit.
    link_dir = root / ".toolroom" / "bin"
    link_dir.mkdir(parents=True)
    (link_dir / exe).write_text("", encoding="utf-8")
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _root: {
            "abi3audit": ToolReceipt(
                tool="abi3audit",
                version="0.0.26",
                host="linux-x64",
                kind="pypi",
                mode="link",
            )
        },
    )
    assert _wheels._resolve_abi3audit(root) == str(link_dir / exe)

    # Receipt with missing link file and empty tool_dir refuses (no PATH fallback).
    (link_dir / exe).unlink()
    empty_tool_dir = tmp_path / "empty_tool_dir"
    empty_tool_dir.mkdir()
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _root: {
            "abi3audit": ToolReceipt(
                tool="abi3audit",
                version="0.0.26",
                host="linux-x64",
                kind="pypi",
                mode="link",
                tool_dir=str(empty_tool_dir),
            )
        },
    )
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/local/bin/abi3audit")
    with pytest.raises(Failed, match="abi3audit is not available"):
        _wheels._resolve_abi3audit(root)
    # Non-link receipt with no paths/tool_dir also refuses (no PATH fallback).
    monkeypatch.setattr(
        "livery.workshop._tools.tool_receipts",
        lambda _root: {
            "abi3audit": ToolReceipt(
                tool="abi3audit",
                version="0.0.26",
                host="linux-x64",
                kind="pypi",
                mode="path",
            )
        },
    )
    with pytest.raises(Failed, match="abi3audit is not available"):
        _wheels._resolve_abi3audit(root)

    # audit_stable_wheels invokes footman.run and surfaces non-zero exit / passes on 0.
    monkeypatch.setattr(_wheels, "_resolve_abi3audit", lambda _root: "/bin/abi3audit")
    monkeypatch.setattr(
        footman,
        "run",
        lambda argv, **_kw: SimpleNamespace(code=1, stdout="non-abi3 sym", stderr=""),
    )
    with pytest.raises(Failed, match="abi3audit --strict failed"):
        _wheels.audit_stable_wheels(pkg, root, dist)

    seen: list[list[str]] = []

    def _ok_run(argv: list[str], **_kw: Any) -> SimpleNamespace:
        seen.append(argv)
        return SimpleNamespace(code=0, stdout="", stderr="")

    monkeypatch.setattr(footman, "run", _ok_run)
    _wheels.audit_stable_wheels(pkg, root, dist)
    assert seen == [["/bin/abi3audit", "--strict", str(abi3)]]


def test_match_wheel_interpreters_and_platform_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\n\n'
        '[ci]\npython-versions = ["3.12", "3.13", "3.14t"]\n',
        encoding="utf-8",
    )
    pkg = _pkg(
        root / "packages" / "ext",
        pyproject_text='[project]\nname = "ext"\nrequires-python = ">=3.12"\n',
    )

    assert _wheels._min_cp_version("py3") is None
    assert _wheels._min_cp_version("cp312.cp313") == (3, 12)

    abi3 = tmp_path / "ext-0.1.0-cp312-abi3-manylinux_2_28_x86_64.whl"
    abi3t = tmp_path / "ext-0.1.0-cp315t-abi3t-win_amd64.whl"
    ft = tmp_path / "ext-0.1.0-cp314-cp314t-macosx_14_0_arm64.whl"
    py3_abi3 = tmp_path / "ext-0.1.0-py3-abi3-linux_x86_64.whl"
    per312 = tmp_path / "ext-0.1.0-cp312-cp312-musllinux_1_2_x86_64.whl"

    assert _wheels._wheel_matches_interpreter(abi3, "3.11") is False
    assert _wheels._wheel_matches_interpreter(abi3, "3.12") is True
    assert _wheels._wheel_matches_interpreter(abi3, "3.14t") is False
    assert _wheels._wheel_matches_interpreter(abi3t, "3.15t") is True
    assert _wheels._wheel_matches_interpreter(py3_abi3, "3.12") is False
    assert _wheels._wheel_matches_interpreter(per312, "3.12") is True
    assert _wheels._wheel_matches_interpreter(per312, "3.13") is False
    assert _wheels._wheel_matches_interpreter(ft, "3.14") is False
    assert _wheels._wheel_matches_interpreter(ft, "3.14t") is True
    none_abi = tmp_path / "ext-0.1.0-cp312-none-macosx_14_0_arm64.whl"
    assert _wheels._wheel_matches_interpreter(none_abi, "3.12") is True

    # Host platform matching across OS branches.
    monkeypatch.setattr(sys, "platform", "darwin")
    assert _wheels._host_platform_match("macosx_14_0_arm64") is True
    assert _wheels._host_platform_match("win_amd64") is False

    monkeypatch.setattr(sys, "platform", "win32")
    assert _wheels._host_platform_match("win_amd64") is True
    assert _wheels._host_platform_match("linux_x86_64") is False

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sysconfig, "get_config_var", lambda _k: "x86_64-pc-linux-gnu")
    fake_root = tmp_path / "fake_root"
    (fake_root / "lib").mkdir(parents=True)
    monkeypatch.setattr(_wheels, "Path", lambda p: fake_root / p.lstrip("/"))
    assert _wheels._host_platform_match("manylinux_2_28_x86_64") is True
    assert _wheels._host_platform_match("musllinux_1_2_x86_64") is False
    monkeypatch.setattr(
        sysconfig, "get_config_var", lambda _k: "x86_64-alpine-linux-musl"
    )
    assert _wheels._host_platform_match("musllinux_1_2_x86_64") is True
    assert _wheels._host_platform_match("manylinux_2_28_x86_64") is False
    monkeypatch.undo()

    # _pick_wheel prefers host match and falls back cleanly.
    monkeypatch.setattr(_wheels, "_host_platform_match", lambda plat: "macosx" in plat)
    assert _wheels._pick_wheel([abi3, ft]) == ft
    monkeypatch.setattr(_wheels, "_host_platform_match", lambda _plat: False)
    assert _wheels._pick_wheel([abi3, abi3t]) == abi3
    assert _wheels._pick_wheel([abi3]) == abi3

    # _interpreter_from_wheel variants.
    assert _wheels._interpreter_from_wheel(ft) == "3.14t"
    assert _wheels._interpreter_from_wheel(abi3) == "3.12"
    assert _wheels._interpreter_from_wheel(abi3t) == "3.15t"
    assert _wheels._interpreter_from_wheel(py3_abi3) == _wheels.running_interpreter()

    # Matrix matching (multiple interpreters) and zero-match refusal.
    assert _wheels.match_wheel_interpreters(pkg, root, [abi3, ft]) == (
        ("3.12", abi3),
        ("3.13", abi3),
        ("3.14t", ft),
    )
    with pytest.raises(Failed, match="none of the built wheels"):
        _wheels.match_wheel_interpreters(pkg, root, [abi3t])

    # wheels_dir path: matches running interpreter, infers single, fails multi.
    monkeypatch.setattr(_wheels, "running_interpreter", lambda: "3.14")
    assert _wheels.match_wheel_interpreters(pkg, root, [abi3], wheels_dir=tmp_path) == (
        ("3.14", abi3),
    )
    assert _wheels.match_wheel_interpreters(pkg, root, [ft], wheels_dir=tmp_path) == (
        ("3.14t", ft),
    )
    with pytest.raises(Failed, match=r"match the running interpreter \(3\.14\)"):
        _wheels.match_wheel_interpreters(pkg, root, [abi3t, ft], wheels_dir=tmp_path)


def test_stubtest_modules_and_verifiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = _pkg(tmp_path / "packages" / "bare")
    assert _wheels.stubtest_modules(bare) == ()

    pkg = _pkg(tmp_path / "packages" / "ext")
    src = pkg.directory / "src"
    (src / "__init__.pyi").parent.mkdir(parents=True)
    (src / "__init__.pyi").write_text("", encoding="utf-8")
    (src / "dir.pyi").mkdir()  # skipped because not a file
    mod_dir = src / "acme" / "ext"
    mod_dir.mkdir(parents=True)
    (mod_dir / "__init__.pyi").write_text("x: int\n", encoding="utf-8")
    (mod_dir / "_native.pyi").write_text("def f() -> int: ...\n", encoding="utf-8")
    assert _wheels.stubtest_modules(pkg) == ("acme.ext", "acme.ext._native")

    # verify_free_threaded_import failure & success paths.
    monkeypatch.setattr(
        footman,
        "run",
        lambda *_a, **_kw: SimpleNamespace(code=1, stdout="GIL enabled", stderr=""),
    )
    with pytest.raises(Failed, match="acme-ext: free-threaded GIL check failed"):
        _wheels.verify_free_threaded_import(
            "python3.14t", ("acme.ext",), dist_name="acme-ext"
        )

    monkeypatch.setattr(
        footman, "run", lambda *_a, **_kw: SimpleNamespace(code=0, stdout="", stderr="")
    )
    _wheels.verify_free_threaded_import("python3.14t", ("acme.ext",))

    # verify_native_stubs: no stubs returns early; probe+uv install+stubtest paths.
    _wheels.verify_native_stubs(bare, tmp_path, python_executable=sys.executable)

    runs: list[list[str]] = []
    probe_code = [0]
    stubtest_code = [0]
    uv_code = [0]

    def _run(argv: list[str], **_kw: Any) -> SimpleNamespace:
        runs.append(argv)
        if "-c" in argv:
            return SimpleNamespace(code=probe_code[0], stdout="", stderr="")
        return SimpleNamespace(code=stubtest_code[0], stdout="stub mismatch", stderr="")

    class _Uv:
        def opts(self, **_kw: Any) -> Any:
            return lambda *_a: SimpleNamespace(
                code=uv_code[0], stdout="uv err", stderr=""
            )

    monkeypatch.setattr(footman, "run", _run)
    monkeypatch.setattr(tools, "uv", _Uv())

    # Probe succeeds, stubtest succeeds (and install_mypy=False skips probing).
    _wheels.verify_native_stubs(pkg, tmp_path, python_executable=sys.executable)
    assert runs[-1][-2:] == ["acme.ext._native", "--concise"]
    _wheels.verify_native_stubs(
        pkg, tmp_path, python_executable=sys.executable, install_mypy=False
    )

    # Probe fails, uv fails -> fails.
    probe_code[0] = 1
    uv_code[0] = 2
    with pytest.raises(Failed, match="installing mypy for stubtest exited 2"):
        _wheels.verify_native_stubs(pkg, tmp_path, python_executable=sys.executable)

    # Probe fails, uv succeeds, stubtest fails -> fails.
    uv_code[0] = 0
    stubtest_code[0] = 1
    with pytest.raises(Failed, match=r"mypy\.stubtest failed"):
        _wheels.verify_native_stubs(pkg, tmp_path, python_executable=sys.executable)


def test_python_backend_wheels_refusal_and_native_isolated_leg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\nextensions = ["python"]\n\n'
        '[ci]\npython-versions = ["3.14t"]\n',
        encoding="utf-8",
    )
    pure_with_wheels = _pkg(
        root / "packages" / "pure",
        name="acme-pure",
        contract_text='[wheels]\nabi = "stable"\n',
        pyproject_text='[project]\nname = "acme-pure"\nversion = "0.1.0"\n',
    )
    with pytest.raises(
        Failed, match=r"\[wheels\] abi applies only to native extension"
    ):
        _backend.build(pure_with_wheels, root)

    # Non-pure wheel triggers match_wheel_interpreters + ft + stubtest checks.
    native = _pkg(
        root / "packages" / "ext",
        name="acme-ext",
        contract_text="",
        pyproject_text='[project]\nname = "acme-ext"\nversion = "0.1.0"\n',
    )
    src = native.directory / "src" / "acme" / "ext"
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("", encoding="utf-8")
    (src / "_native.pyi").write_text(
        "def native_hello() -> str: ...\n", encoding="utf-8"
    )
    dist = native.directory / "dist"
    dist.mkdir()
    wheel = dist / "acme_ext-0.1.0-cp314-cp314t-macosx_14_0_arm64.whl"
    wheel.write_bytes(b"")

    called: list[str] = []
    monkeypatch.setattr(_backend, "_dev_pins", lambda *_a: None)

    class _FakeUv:
        def opts(self, **_kw: Any) -> Any:
            def _run(*args: str) -> SimpleNamespace:
                if args[:2] == ("pip", "list"):
                    return SimpleNamespace(
                        code=0,
                        stdout='[{"name": "acme-ext", "version": "0.1.0"}]',
                        stderr="",
                    )
                return SimpleNamespace(code=0, stdout="", stderr="")

            return _run

    monkeypatch.setattr(tools, "uv", _FakeUv())
    monkeypatch.setattr(
        _wheels,
        "verify_free_threaded_import",
        lambda *_a, **_kw: called.append("ft"),
    )
    monkeypatch.setattr(
        _wheels,
        "verify_native_stubs",
        lambda *_a, **_kw: called.append("stubtest"),
    )

    resolved = _backend.run_isolated_test(native, root)
    assert resolved == {"acme-ext": "0.1.0"}
    assert called == ["ft", "stubtest"]


def test_cmake_pass_env_abi3_and_extra_test_env_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover default ``_cmake_pass_env`` ``abi3`` branch and ``TEST_ENV_HOOKS``."""
    abi3_env = _wheels._cmake_pass_env(
        _wheels.WheelPass("abi3", ("3.12",), "3.12", "cp312"), {}
    )
    assert abi3_env["SKBUILD_WHEEL_PY_API"] == "cp312"
    assert "-DLIVERY_STABLE_ABI=ON" in abi3_env["CMAKE_ARGS"]

    pkg_dir = tmp_path / "packages" / "demo"
    (pkg_dir / "tests").mkdir(parents=True)
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nname = "ws"\n', encoding="utf-8"
    )
    (pkg_dir / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (pkg_dir / "tests" / "test_demo.py").write_text(
        "def test_ok() -> None:\n    assert True\n", encoding="utf-8"
    )
    pkg = Package(
        directory=pkg_dir,
        path="packages/demo",
        name="demo",
        depends=(),
        extensions=("python",),
        test_selection="off",
    )
    from livery import workshop

    orig_answer = workshop.answer
    seen_env: dict[str, str] = {}
    monkeypatch.setattr(
        "livery.workshop._queries.answer",
        lambda target, query: (
            (lambda _root, _pkgs, _m: {"MATURIN_TEST_HOOK": "armed"},)
            if query == _backend.TEST_ENV_HOOKS
            else orig_answer(target, query)
        ),
    )
    monkeypatch.setattr(
        _backend,
        "pytest",
        SimpleNamespace(
            opts=lambda **kw: (
                lambda *_a: (
                    seen_env.update(kw.get("env") or {}),
                    SimpleNamespace(code=0, stdout="", stderr=""),
                )[1]
            )
        ),
    )
    _backend.run_test(packages=(pkg,), root=tmp_path, measured=True)
    assert seen_env.get("MATURIN_TEST_HOOK") == "armed"
