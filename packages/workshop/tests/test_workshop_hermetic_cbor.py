"""Phase 2 & 3 tests: hermetic verdict env, CBOR UnitRow, and 100-entry ring."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from livery import git
from livery.footman import Failed
from livery.git import _objects
from livery.git.testing import seeded
from livery.strongroom import cbor
from livery.workshop import (
    PhaseContext,
    _env_tasks,
    _narrowing_report,
    _proved,
    _store_tasks,
    discover_packages,
)
from livery.workshop._ci_context import RunContext
from livery.workshop._env_tasks import hermetic_step_env
from livery.workshop._env_tasks import test_item_env as build_test_item_env
from livery.workshop._footprint import decode_footprint_cbor, encode_footprint_cbor
from livery.workshop._local_strongroom import ProofStore
from livery.workshop._proved import (
    HERMETIC_RING_LIMIT,
    HermeticDescriptor,
    HermeticToolInfo,
    diff_hermetic_descriptors,
    explain_item_hermetic_diffs,
    hermetic_blob_name,
    hermetic_matches,
)
from livery.workshop._steps import PACKAGE, StepRecord
from livery.workshop._words import Words
from livery.workshop_sdk import Footprint


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _build_repo_with_origin(base: Path) -> None:
    origin = base / "origin.git"
    origin.mkdir(parents=True)
    _git(origin, "init", "--bare", "-q", "--initial-branch=main")
    work = base / "work"
    _git(base, "clone", "-q", str(origin), str(work))
    _git(work, "config", "user.name", "Tester")
    _git(work, "config", "user.email", "tester@example.invalid")
    (work / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n',
        encoding="utf-8",
    )
    (work / "packages" / "alpha" / "src" / "alpha").mkdir(parents=True)
    (work / "packages" / "alpha" / "tests").mkdir(parents=True)
    (work / "packages" / "alpha" / "workshop.toml").write_text(
        'name = "alpha"\n', encoding="utf-8"
    )
    (work / "packages" / "alpha" / "src" / "alpha" / "mod.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    (work / "packages" / "alpha" / "tests" / "test_a.py").write_text(
        "def test_a(): pass\n", encoding="utf-8"
    )
    (work / "packages" / "alpha" / "tests" / "test_b.py").write_text(
        "def test_b(): pass\n", encoding="utf-8"
    )
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "init")
    _git(work, "push", "-q", "-u", "origin", "main")


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, git.StateStore]:
    seeded(_build_repo_with_origin, tmp_path)
    work = tmp_path / "work"
    store = git.StateStore(
        work,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )
    return work, store


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- Phase 2: hermetic_step_env, test_item_env, env.emit --isolated, fingerprints ---


def test_hermetic_step_env_test_item_env_and_isolated_emit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hermetic_step_env scrubs overrides, isolates PATH, and pins locale/TZ/git."""
    root = tmp_path / "ws"
    root.mkdir()
    (root / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n',
        encoding="utf-8",
    )
    (root / ".repo.env").write_text("COMMITTED_KEY=committed\n", encoding="utf-8")
    (root / ".repo.env.local").write_text(
        "LOCAL_SECRET=secret-1\nALLOWED_KEY=local-val\n",
        encoding="utf-8",
    )
    shared_file = tmp_path / "shared.env"
    shared_file.write_text("SHARED_SECRET=secret-2\n", encoding="utf-8")

    base_env = {
        "PATH": os.pathsep.join(["/opt/homebrew/bin", "/custom/user/bin", "/usr/bin"]),
        "PYTHONPATH": "/rogue/py",
        "PYTHONSTARTUP": "/rogue/startup.py",
        "PYTHONWARNINGS": "error",
        "MYPYPATH": "/rogue/mypy",
        "RUFF_CACHE_DIR": "/rogue/ruff",
        "CARGO_BUILD_JOBS": "99",
        "CMAKE_GENERATOR": "Ninja",
        "NPM_CONFIG_REGISTRY": "https://rogue.invalid",
        "NODE_OPTIONS": "--max-old-space-size=16",
        "RUSTFLAGS": "-C debuginfo=2",
        "CFLAGS": "-O0",
        "CXXFLAGS": "-O0",
        "LDFLAGS": "-L/rogue",
        "TZ": "America/New_York",
        "LC_ALL": "fr_FR.UTF-8",
        "LOCAL_SECRET": "secret-1",
        "SHARED_SECRET": "secret-2",
        "WORKSHOP_SHARED_ENV_FILE": str(shared_file),
    }
    rec = StepRecord(
        "ruff",
        "lint",
        lambda _c: None,
        scope=PACKAGE,
        words=Words(judge=("ruff", "check"), env=(("STEP_CUSTOM_FLAG", "yes"),)),
    )
    step_env = hermetic_step_env(root, base_env, record=rec)
    path_parts = step_env["PATH"].split(os.pathsep)
    assert "/opt/homebrew/bin" not in path_parts
    assert "/custom/user/bin" not in path_parts
    assert path_parts[0] == str(_env_tasks.venv_bin(root))
    for scrubbed in (
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONWARNINGS",
        "MYPYPATH",
        "RUFF_CACHE_DIR",
        "CARGO_BUILD_JOBS",
        "CMAKE_GENERATOR",
        "NPM_CONFIG_REGISTRY",
        "NODE_OPTIONS",
        "RUSTFLAGS",
        "CFLAGS",
        "CXXFLAGS",
        "LDFLAGS",
    ):
        assert scrubbed not in step_env
    assert step_env["LC_ALL"] == "C.UTF-8"
    assert step_env["LANG"] == "C.UTF-8"
    assert step_env["TZ"] == "UTC"
    assert step_env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert step_env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert step_env["STEP_CUSTOM_FLAG"] == "yes"

    # test_item_env drops .repo.env.local, .repo.shared.env, and GIT_CONFIG_GLOBAL.
    item_default = build_test_item_env(root, base_env)
    assert "GIT_CONFIG_GLOBAL" not in item_default
    assert "LOCAL_SECRET" not in item_default
    assert "SHARED_SECRET" not in item_default
    assert "ALLOWED_KEY" not in item_default

    item_opted = build_test_item_env(root, base_env, declared_env=("ALLOWED_KEY",))
    assert "LOCAL_SECRET" not in item_opted
    assert "SHARED_SECRET" not in item_opted
    assert item_opted["ALLOWED_KEY"] == "local-val"

    # fm env.emit --isolated vs bare fm env.emit.
    monkeypatch.setattr(_env_tasks, "_workspace", lambda: (root, root))
    monkeypatch.setenv("PYTHONPATH", "/rogue/py")
    monkeypatch.setenv("RUFF_CACHE_DIR", "/rogue/ruff")
    posix_iso = _env_tasks.env_emit("posix", isolated=True)
    assert "unset PYTHONPATH" in posix_iso
    assert "unset RUFF_CACHE_DIR" in posix_iso
    assert "export TZ='UTC'" in posix_iso
    assert ':"$PATH"' not in posix_iso

    pwsh_iso = _env_tasks.env_emit("pwsh", isolated=True)
    assert "Remove-Item Env:PYTHONPATH" in pwsh_iso
    assert "+ $env:PATH" not in pwsh_iso

    posix_bare = _env_tasks.env_emit("posix", isolated=False)
    assert ':"$PATH"' in posix_bare

    with pytest.raises(Failed, match="--isolated cannot be combined"):
        _env_tasks.env_emit("posix", agent=True, isolated=True)


def test_a_step_outside_any_workspace_keeps_the_stores_tools_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without receipts here or beside the venv, PATH keeps the store's entries."""
    root = tmp_path / "ws"
    root.mkdir()
    home = tmp_path / "toolroom"
    monkeypatch.setenv("TOOLROOM_HOME", str(home))
    monkeypatch.setattr("sys.prefix", str(tmp_path / "alone" / "venv"))
    uv = str(home.resolve() / "tools" / "uv@1.0-abc")
    beside = str(home.resolve()) + "-other"
    base_env = {"PATH": os.pathsep.join(["/custom/user/bin", uv, beside])}
    parts = hermetic_step_env(root, base_env)["PATH"].split(os.pathsep)
    assert uv in parts
    assert "/custom/user/bin" not in parts
    assert beside not in parts


def test_step_fingerprint_includes_words_env_and_excludes_repo_env(
    tmp_path: Path,
) -> None:
    """step_fingerprint hashes words.env and ignores .repo.env mutations."""
    work, _store = _init_repo_with_origin(tmp_path)
    (work / ".repo.env").write_text(
        "DEPLOY_URL=https://one.invalid\n", encoding="utf-8"
    )
    _git(work, "add", ".repo.env")
    _git(work, "commit", "-q", "-m", "add repo env")

    pkgs = discover_packages(work)
    ctx = PhaseContext(root=work, packages=pkgs)
    fp_ctx = _proved.FingerprintContext.for_root(work, pkgs)
    assert ".repo.env" not in fp_ctx.root_config_files()

    rec_a = StepRecord(
        "ruff",
        "lint",
        lambda _c: None,
        scope=PACKAGE,
        words=Words(judge=("ruff", "check"), env=(("RUFF_FLAG", "1"),)),
    )
    rec_b = StepRecord(
        "ruff",
        "lint",
        lambda _c: None,
        scope=PACKAGE,
        words=Words(judge=("ruff", "check"), env=(("RUFF_FLAG", "2"),)),
    )
    fp_1 = _proved.step_fingerprint(rec_a, ctx, "packages/alpha")
    fp_2 = _proved.step_fingerprint(rec_b, ctx, "packages/alpha")
    assert fp_1 != fp_2

    # Mutating .repo.env does not invalidate verdict step fingerprints.
    (work / ".repo.env").write_text(
        "DEPLOY_URL=https://two.invalid\n", encoding="utf-8"
    )
    assert _proved.step_fingerprint(rec_a, ctx, "packages/alpha") == fp_1


# --- Phase 3: CBOR UnitRow <= 250B, Footprint v2, HermeticDescriptor, 100-ring ---


def test_three_entry_cbor_unit_row_under_250_bytes_and_lossless_roundtrip() -> None:
    """A 3-entry CBOR UnitRow encodes in <= 250 bytes without Platform or versions."""
    hfp = hashlib.sha256(b"hermetic-env-1").digest()
    sha = bytes.fromhex("a1b2c3d4e5f60718293a4b5c6d7e8f9012345678")
    entries = tuple(
        _proved.ReadSetEntry(
            input_fp=hashlib.sha256(f"input-{i}".encode()).digest(),
            hermetic_fp=hfp,
            verdict=_proved.GREEN,
            counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
            sha=sha,
            run="10482",
            branch="main",
            trigger="gate",
            when=f"2026-12-30T12:0{2 - i}:00Z",
            since=f"2026-12-30T12:0{2 - i}:00Z",
            read_set=hashlib.sha256(f"input-{i}".encode()).hexdigest(),
        )
        for i in range(3)
    )
    row = _proved.UnitRow(
        unit="test.pytest@packages/workshop/tests/test_workshop_proved.py",
        step="test.pytest",
        target="packages/workshop/tests/test_workshop_proved.py",
        entries=entries,
    )
    encoded = row.encode_cbor()
    assert len(encoded) == 245
    assert len(encoded) <= 250, f"expected <= 250 bytes, got {len(encoded)}"

    raw_map = cbor.decode(encoded)
    assert isinstance(raw_map, dict)
    assert "platform" not in raw_map
    assert raw_map["schema"] == _proved.SCHEMA
    assert raw_map["hfp"] == hfp

    decoded = _proved.UnitRow.decode_cbor(encoded)
    assert decoded.unit == row.unit
    assert decoded.step == row.step
    assert decoded.target == row.target
    assert decoded.entries == row.entries


def test_footprint_v2_cbor_and_hermetic_descriptor_cbor_roundtrip() -> None:
    """Footprint v2 CBOR stores raw bstr(32) digests and version-free dist names."""
    d1 = "11" * 32
    d2 = "22" * 32
    d3 = "33" * 32
    fp = Footprint(
        files={"packages/alpha/src/alpha/mod.py": d1},
        absent=("packages/alpha/src/alpha/optional.toml",),
        dirs={"packages/alpha/src/alpha": d2, "packages/alpha/gone": "missing"},
        pieces={("workshop.toml", "workspace.package-roots"): d3},
        dists={"httpx": "0.28.0", "pytest": "9.0.0"},
        native_tools=("git", "ruff"),
        native_tool_versions={"ruff": "0.15.0"},
        env_keys=("OPTED_FLAG",),
    )
    raw = encode_footprint_cbor(fp)
    raw_doc = cbor.decode(raw)
    assert isinstance(raw_doc, dict)
    assert raw_doc["dists"] == ["httpx", "pytest"]
    assert raw_doc["native_tools"] == ["git", "ruff"]
    assert raw_doc["env_keys"] == ["OPTED_FLAG"]
    assert "native_tool_versions" not in raw_doc
    assert bytes.fromhex(d1) in raw_doc["digests"]

    back = decode_footprint_cbor(raw)
    assert back.files == fp.files
    assert back.absent == fp.absent
    assert back.dirs == fp.dirs
    assert back.pieces == fp.pieces
    assert set(back.dists) == {"httpx", "pytest"}
    assert all(v == "" for v in back.dists.values())
    assert back.native_tools == ("git", "ruff")
    assert back.native_tool_versions == {}
    assert back.env_keys == ("OPTED_FLAG",)
    assert back.fingerprint() == fp.fingerprint()

    desc_a = HermeticDescriptor(
        platform=_proved.Platform("ubuntu-latest", "ubuntu24:20261201.1", "3.14.6"),
        libc="glibc 2.39",
        min_glibc="2.35",
        toolroom_fp=hashlib.sha256(b"toolroom-1").digest(),
        tools={
            "ruff": HermeticToolInfo(
                version="0.15.0", answered="/store/ruff", digest="sha256:aaa"
            )
        },
        dists={"httpx": "0.27.0", "Unused_Pkg": "1.0.0"},
        env={"LC_ALL": "C.UTF-8", "OPTED_FLAG": "one"},
    )
    desc_bytes = desc_a.encode_cbor()
    assert len(desc_a.hermetic_fp) == 32
    desc_round = HermeticDescriptor.decode_cbor(desc_bytes)
    assert desc_round == desc_a
    assert desc_round.hermetic_fp == desc_a.hermetic_fp

    desc_b = HermeticDescriptor(
        platform=_proved.Platform("ubuntu-latest", "ubuntu24:20261215.1", "3.14.1"),
        libc="glibc 2.39",
        min_glibc="2.35",
        toolroom_fp=hashlib.sha256(b"toolroom-2").digest(),
        tools={
            "ruff": HermeticToolInfo(
                version="0.16.0", answered="/store/ruff2", digest="sha256:bbb"
            )
        },
        dists={"httpx": "0.28.0", "unused-pkg": "1.0.0"},
        env={"LC_ALL": "C.UTF-8", "OPTED_FLAG": "two"},
    )
    relaxed_diffs = diff_hermetic_descriptors(
        desc_a,
        desc_b,
        touched_dists=("httpx",),
        touched_tools=("ruff",),
        touched_env_keys=("OPTED_FLAG",),
        exact_image=False,
    )
    assert any(d.startswith("tool:ruff:") for d in relaxed_diffs)
    assert any(d == "dist:httpx: 0.27.0 -> 0.28.0" for d in relaxed_diffs)
    assert any(d == "env:OPTED_FLAG: 'one' -> 'two'" for d in relaxed_diffs)
    assert not any("platform." in d for d in relaxed_diffs)

    strict_diffs = diff_hermetic_descriptors(desc_a, desc_b, exact_image=True)
    assert any(d.startswith("platform.image:") for d in strict_diffs)
    assert any(d.startswith("platform.runtime.python:") for d in strict_diffs)


def test_warm_hermetic_fp_performs_zero_descriptor_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warm hits (entry.hermetic_fp == current_hermetic_fp) read zero descriptors."""
    work, store = _init_repo_with_origin(tmp_path)
    plat = _proved.Platform("ubuntu-latest", "ubuntu24:1", "3.14.6")
    item_path = "packages/alpha/tests/test_a.py"
    mod_path = "packages/alpha/src/alpha/mod.py"
    rs = Footprint(
        files={
            item_path: _file_sha256(work / item_path),
            mod_path: _file_sha256(work / mod_path),
        },
        dists={"pytest": ""},
    )
    cur_desc = HermeticDescriptor.capture(work, platform=plat)
    obs = _proved.Observation(
        step="test.pytest",
        target=item_path,
        verdict=_proved.GREEN,
        fingerprint=rs.fingerprint(),
        platform=plat,
        run="101",
        sha=git.head_sha(work),
        branch="main",
        read_set=rs,
        hermetic_descriptor=cur_desc,
    )
    # 1. Remote CI ref warm hit: zero hermetic/*.cbor blobs decompressed.
    assert (
        _proved.write_observations(
            work, [obs], base="main", leg="test-ubuntu-latest-3.14", store=store
        )
        == ""
    )
    run = RunContext(
        forge="github",
        run_id="102",
        event="push",
        ref="refs/heads/main",
        head_sha=git.head_sha(work),
        leg="test-ubuntu-latest-3.14",
    )
    decompressed: list[str] = []
    real_tree_files = _objects.tree_files

    def _spy_tree_files(repo: Any, sha: bytes, wanted: Any = None) -> Any:
        files, names = real_tree_files(repo, sha, wanted)
        decompressed.extend(files)
        return files, names

    monkeypatch.setattr(_objects, "tree_files", _spy_tree_files)
    sel, why = _proved.shadow_select_items(
        work,
        [item_path],
        step="test.pytest",
        run=run,
        store=store,
        platform=plat,
    )
    monkeypatch.setattr(_objects, "tree_files", real_tree_files)
    assert why == ""
    assert sel.skipped == (item_path,)
    assert sel.selected == ()
    assert not any(p.startswith(_proved.HERMETIC_PREFIX) for p in decompressed)

    # 2. Local ProofStore warm hit: get_hermetic_descriptor is never called.
    assert _proved.write_observations(work, [obs], local=True) == ""
    ps_check = ProofStore.for_checkout(work)
    assert len(ps_check.read_unit_rows(warm_seed=False)) == 1
    assert (
        len(
            ps_check.lookup_item_rows(
                frozenset({_proved.unit_id("test.pytest", item_path)})
            )
        )
        == 1
    )

    def _forbid_get_desc(
        self: ProofStore, _hfp: bytes | str
    ) -> HermeticDescriptor | None:
        raise AssertionError("get_hermetic_descriptor must not be called on warm hit")

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITLAB_CI", raising=False)
    monkeypatch.setattr(ProofStore, "get_hermetic_descriptor", _forbid_get_desc)
    monkeypatch.setattr(type(_proved.FAMILY), "listed", lambda _self, _s, *_a: [])
    sel_local, why_local = _proved.shadow_select_items(
        work,
        [item_path],
        step="test.pytest",
        run=None,
        platform=plat,
    )
    assert why_local == ""
    assert sel_local.skipped == (item_path,)


def test_cross_tier_ci_to_desk_matching_and_untouched_dist_isolation(
    tmp_path: Path,
) -> None:
    """Desk matches CI across image/patch/untouched-dist bumps; touched bumps re-run."""
    work, store = _init_repo_with_origin(tmp_path)
    ci_plat = _proved.Platform("ubuntu-latest", "ubuntu24:20261201.1", "3.14.6")
    desk_plat = _proved.Platform("linux", "arch-rolling", "3.14.1")

    item_a = "packages/alpha/tests/test_a.py"
    item_b = "packages/alpha/tests/test_b.py"
    rs_a = Footprint(
        files={item_a: _file_sha256(work / item_a)},
        dists={"httpx": ""},
        native_tools=("ruff",),
        env_keys=("OPT_FLAG",),
    )
    rs_b = Footprint(
        files={item_b: _file_sha256(work / item_b)},
    )
    ci_desc = HermeticDescriptor(
        platform=ci_plat,
        toolroom_fp=hashlib.sha256(b"ci-tools").digest(),
        tools={
            "ruff": HermeticToolInfo(version="0.15.0"),
            "shellcheck": HermeticToolInfo(version="0.10.0"),
        },
        dists={"httpx": "0.27.0", "unrelated-pkg": "1.0.0"},
        env={"LC_ALL": "C.UTF-8", "OPT_FLAG": "v1"},
    )
    obs = [
        _proved.Observation(
            step="test.pytest",
            target=item_a,
            verdict=_proved.GREEN,
            fingerprint=rs_a.fingerprint(),
            platform=ci_plat,
            run="200",
            sha=git.head_sha(work),
            branch="main",
            read_set=rs_a,
            hermetic_descriptor=ci_desc,
        ),
        _proved.Observation(
            step="test.pytest",
            target=item_b,
            verdict=_proved.GREEN,
            fingerprint=rs_b.fingerprint(),
            platform=ci_plat,
            run="200",
            sha=git.head_sha(work),
            branch="main",
            read_set=rs_b,
            hermetic_descriptor=ci_desc,
        ),
    ]
    assert (
        _proved.write_observations(
            work, obs, base="main", leg="test-ubuntu-latest-3.14", store=store
        )
        == ""
    )
    run = RunContext(
        forge="github",
        run_id="201",
        event="pull_request",
        ref="refs/pull/1/merge",
        head_ref="feat/x",
        head_sha=git.head_sha(work),
        leg="test-ubuntu-latest-3.14",
    )
    grouped, why = _proved.lookup_proved_item_rows(
        work,
        frozenset(
            {
                _proved.unit_id("test.pytest", item_a),
                _proved.unit_id("test.pytest", item_b),
            }
        ),
        run=run,
        platform=desk_plat,
        store=store,
    )
    assert why == ""

    # Desk differs in runner image, Python patch (3.14.1 vs 3.14.6), AND bumps
    # untouched `unrelated-pkg` (1.0 -> 2.0) and untouched `shellcheck` (0.10 -> 0.11).
    desk_desc_ok = HermeticDescriptor(
        platform=desk_plat,
        toolroom_fp=hashlib.sha256(b"desk-tools-1").digest(),
        tools={
            "ruff": HermeticToolInfo(version="0.15.0"),
            "shellcheck": HermeticToolInfo(version="0.11.0"),
        },
        dists={"httpx": "0.27.0", "unrelated-pkg": "2.0.0"},
        env={"LC_ALL": "C.UTF-8", "OPT_FLAG": "v1"},
    )
    assert desk_desc_ok.hermetic_fp != ci_desc.hermetic_fp
    desc_memo: dict[bytes, HermeticDescriptor | None] = {}
    pair_memo: dict[Any, tuple[bool, str]] = {}
    for target in (item_a, item_b):
        ok, reason, _fp = _proved._check_item_proved(
            grouped[_proved.unit_id("test.pytest", target)],
            work,
            desk_plat,
            exact_image=False,
            item=target,
            current_descriptor=desk_desc_ok,
            descriptor_memo=desc_memo,
            pair_memo=pair_memo,
        )
        assert (ok, reason) == (True, "proved")
    assert len(desc_memo) == 1

    # Bumping TOUCHED `httpx` invalidates item_a ("dist:httpx"); item_b stays proved!
    desk_bumped_dist = HermeticDescriptor(
        platform=desk_plat,
        toolroom_fp=desk_desc_ok.toolroom_fp,
        tools=desk_desc_ok.tools,
        dists={"httpx": "0.28.0", "unrelated-pkg": "2.0.0"},
        env=desk_desc_ok.env,
    )
    ok_a, reason_a, _ = _proved._check_item_proved(
        grouped[_proved.unit_id("test.pytest", item_a)],
        work,
        desk_plat,
        exact_image=False,
        item=item_a,
        current_descriptor=desk_bumped_dist,
    )
    ok_b, reason_b, _ = _proved._check_item_proved(
        grouped[_proved.unit_id("test.pytest", item_b)],
        work,
        desk_plat,
        exact_image=False,
        item=item_b,
        current_descriptor=desk_bumped_dist,
    )
    assert (ok_a, reason_a) == (False, "dist:httpx")
    assert (ok_b, reason_b) == (True, "proved")

    # Bumping TOUCHED `ruff` invalidates item_a ("tool:ruff") while item_b stays proved!
    desk_bumped_tool = HermeticDescriptor(
        platform=desk_plat,
        toolroom_fp=hashlib.sha256(b"desk-tools-2").digest(),
        tools={"ruff": HermeticToolInfo(version="0.16.0")},
        dists={"httpx": "0.27.0"},
        env=desk_desc_ok.env,
    )
    ok_at, reason_at, _ = _proved._check_item_proved(
        grouped[_proved.unit_id("test.pytest", item_a)],
        work,
        desk_plat,
        exact_image=False,
        item=item_a,
        current_descriptor=desk_bumped_tool,
    )
    assert (ok_at, reason_at) == (False, "tool:ruff")

    # Changing TOUCHED `OPT_FLAG` invalidates item_a ("env:OPT_FLAG")!
    desk_bumped_env = HermeticDescriptor(
        platform=desk_plat,
        toolroom_fp=desk_desc_ok.toolroom_fp,
        tools=desk_desc_ok.tools,
        dists=desk_desc_ok.dists,
        env={"LC_ALL": "C.UTF-8", "OPT_FLAG": "v2"},
    )
    ok_ae, reason_ae, _ = _proved._check_item_proved(
        grouped[_proved.unit_id("test.pytest", item_a)],
        work,
        desk_plat,
        exact_image=False,
        item=item_a,
        current_descriptor=desk_bumped_env,
    )
    assert (ok_ae, reason_ae) == (False, "env:OPT_FLAG")


def test_hermetic_descriptor_100_entry_ring_evicts_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pushing >100 HermeticDescriptors evicts oldest and fails closed on miss."""
    work, store = _init_repo_with_origin(tmp_path)
    plat = _proved.Platform("ubuntu-latest", "ubuntu24:1", "3.14.6")
    leg = "test-ubuntu-latest-3.14"
    item_old = "packages/alpha/tests/test_a.py"
    item_churn = "packages/alpha/tests/test_b.py"
    rs_old = Footprint(files={item_old: _file_sha256(work / item_old)})
    rs_churn = Footprint(files={item_churn: _file_sha256(work / item_churn)})

    descriptors = [
        HermeticDescriptor(
            platform=plat,
            dists={"churn-pkg": f"0.0.{gen}"},
        )
        for gen in range(HERMETIC_RING_LIMIT + 5)
    ]

    # Write item_old at generation 0 to both git proved ref and local ProofStore.
    obs_0 = _proved.Observation(
        step="test.pytest",
        target=item_old,
        verdict=_proved.GREEN,
        fingerprint=rs_old.fingerprint(),
        platform=plat,
        run="1",
        sha=git.head_sha(work),
        branch="main",
        read_set=rs_old,
        hermetic_descriptor=descriptors[0],
    )
    assert (
        _proved.write_observations(work, [obs_0], base="main", leg=leg, store=store)
        == ""
    )
    ps = ProofStore.for_checkout(work)
    assert ps.write_observations([obs_0]) == ""
    assert ps.get_hermetic_descriptor(descriptors[0].hermetic_fp) == descriptors[0]

    # Push 104 newer descriptor generations on item_churn to exercise MRU cap.
    churn_obs = [
        _proved.Observation(
            step="test.pytest",
            target=item_churn,
            verdict=_proved.GREEN,
            fingerprint=rs_churn.fingerprint(),
            platform=plat,
            run=str(gen + 1),
            sha=git.head_sha(work),
            branch="main",
            when=f"2026-12-30T14:{gen // 60:02d}:{gen % 60:02d}Z",
            read_set=rs_churn,
            hermetic_descriptor=descriptors[gen],
        )
        for gen in range(1, HERMETIC_RING_LIMIT + 5)
    ]
    assert (
        _proved.write_observations(work, churn_obs, base="main", leg=leg, store=store)
        == ""
    )
    assert ps.write_observations(churn_obs) == ""

    # Both git ref and ProofStore hold at most HERMETIC_RING_LIMIT (100) descriptors,
    # and generation 0 has been evicted while the newest generation is retained.
    ref = _proved.FAMILY.series("main", leg).ref
    ref_tree = git.read_bytes(store, ref)
    assert ref_tree.files is not None
    h_blobs = [
        name
        for name in ref_tree.files
        if name.startswith(_proved.HERMETIC_PREFIX)
        and name != _proved.HERMETIC_RING_BLOB
    ]
    assert len(h_blobs) == HERMETIC_RING_LIMIT
    assert hermetic_blob_name(descriptors[0].hermetic_fp) not in ref_tree.files
    assert hermetic_blob_name(descriptors[-1].hermetic_fp) in ref_tree.files

    assert ps.get_hermetic_descriptor(descriptors[0].hermetic_fp) is None
    assert ps.get_hermetic_descriptor(descriptors[-1].hermetic_fp) == descriptors[-1]

    # Evaluating item_old under current environment (descriptors[-1]) fails closed!
    monkeypatch.setattr(
        HermeticDescriptor,
        "capture",
        classmethod(lambda _cls, *_a, **_kw: descriptors[-1]),
    )
    run = RunContext(
        forge="github",
        run_id="999",
        event="push",
        ref="refs/heads/main",
        head_sha=git.head_sha(work),
        leg=leg,
    )
    sel_git, why_git = _proved.shadow_select_items(
        work,
        [item_old, item_churn],
        step="test.pytest",
        run=run,
        store=store,
        platform=plat,
    )
    assert why_git == ""
    assert sel_git.selected == (item_old,)
    assert sel_git.skipped == (item_churn,)
    assert sel_git.reasons[item_old] == "hermetic descriptor evicted"

    # Unit-level hermetic_matches also fails closed when descriptor is evicted.
    ok_h, reason_h = hermetic_matches(
        descriptors[0].hermetic_fp,
        descriptors[-1],
        descriptor_loader=ps.get_hermetic_descriptor,
        exact_image=False,
    )
    assert (ok_h, reason_h) == (False, "hermetic descriptor evicted")


def test_dual_read_legacy_json_migration_and_hermetic_diff_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy .json rows dual-read and migrate to .cbor; diagnostics explain diffs."""
    work, store = _init_repo_with_origin(tmp_path)
    leg = "test-ubuntu-latest-3.14"
    plat = _proved.Platform("ubuntu-latest", "ubuntu24:1", "3.14.6")
    item_path = "packages/alpha/tests/test_a.py"
    rs = Footprint(
        files={item_path: _file_sha256(work / item_path)},
        dists={"httpx": "0.27.0"},
    )
    fp_hex = rs.fingerprint()
    ref = _proved.FAMILY.series("main", leg).ref
    cbor_rname = _proved.row_name("test.pytest", item_path)
    legacy_rname = f"{cbor_rname.removesuffix('.cbor')}.json"
    legacy_row_json = json.dumps(
        {
            "schema": 1,
            "when": "2026-12-20T10:00:00Z",
            "unit": f"test.pytest@{item_path}",
            "step": "test.pytest",
            "target": item_path,
            "platform": plat.to_dict(),
            "entries": [
                {
                    "fingerprint": fp_hex,
                    "verdict": "green",
                    "counts": {"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
                    "run": "50",
                    "sha": "1" * 40,
                    "branch": "main",
                    "when": "2026-12-20T10:00:00Z",
                    "read_set": fp_hex,
                }
            ],
        }
    )
    assert (
        git.put(
            store,
            ref,
            {
                legacy_rname: legacy_row_json,
                f"reads/{fp_hex}.json": json.dumps(rs.to_dict()),
            },
            message="seed legacy v1 json",
        )
        == ""
    )

    # Dual-read succeeds before migration.
    run = RunContext(
        forge="github",
        run_id="51",
        event="push",
        ref="refs/heads/main",
        head_sha=git.head_sha(work),
        leg=leg,
    )
    sel_legacy, why_l = _proved.shadow_select_items(
        work,
        [item_path],
        step="test.pytest",
        run=run,
        store=store,
        platform=plat,
        installed_dists={"httpx": "0.27.0"},
    )
    assert why_l == ""
    assert sel_legacy.skipped == (item_path,)

    # Writing a new observation migrates the legacy .json row to .cbor.
    old_desc = HermeticDescriptor(
        platform=plat,
        dists={"httpx": "0.27.0"},
    )
    new_obs = _proved.Observation(
        step="test.pytest",
        target=item_path,
        verdict=_proved.GREEN,
        fingerprint=fp_hex,
        platform=plat,
        run="52",
        sha=git.head_sha(work),
        branch="main",
        read_set=Footprint(
            files={item_path: _file_sha256(work / item_path)},
            dists={"httpx": ""},
        ),
        hermetic_descriptor=old_desc,
    )
    assert (
        _proved.write_observations(work, [new_obs], base="main", leg=leg, store=store)
        == ""
    )
    migrated = git.read_bytes(store, ref)
    assert migrated.files is not None
    assert cbor_rname in migrated.files
    assert legacy_rname not in migrated.files

    # store.show proved --item and explain_diff surface exact HermeticDescriptor diffs.
    cur_desc = HermeticDescriptor(
        platform=plat,
        dists={"httpx": "0.28.1"},
    )
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    monkeypatch.setattr(
        HermeticDescriptor,
        "capture",
        classmethod(lambda _cls, *_a, **_kw: cur_desc),
    )
    lines, payload = _store_tasks._show_proved_item_data(work, item_path, limit=5)
    rendered = "\n".join(lines)
    assert "dist:httpx: 0.27.0 -> 0.28.1" in rendered
    assert "httpx==0.27.0" in rendered
    assert isinstance(payload, list) and payload[0]["hermetic_diffs"] == [
        "dist:httpx: 0.27.0 -> 0.28.1"
    ]

    details, d_why = _proved.item_read_details(work, item_path, store=store)
    assert d_why == "" and len(details) >= 1
    _b, _l, d_row, d_entry, d_rs = details[0]
    assert explain_item_hermetic_diffs(
        work, d_row, d_entry, d_rs, current_descriptor=cur_desc
    ) == ("dist:httpx: 0.27.0 -> 0.28.1",)

    found_rows = _proved.FAMILY.series("main", leg).rows(store)
    rec_items = _narrowing_report._extract_recorded_items(
        found_rows, packages=discover_packages(work), durations={}, root=work
    )
    diff_rep = _narrowing_report.explain_diff(
        rec_items,
        leg=leg,
        base="main",
        changed_paths=(),
        changed_dirs={},
        root=work,
        current_descriptor=cur_desc,
    )
    assert len(diff_rep.selected) == 1
    assert "dist:httpx: 0.27.0 -> 0.28.1" in diff_rep.selected[0].triggers
    diff_rendered = "\n".join(_narrowing_report.render_diff_report(diff_rep))
    assert "dist:httpx: 0.27.0 -> 0.28.1" in diff_rendered


def test_hermetic_cbor_and_local_strongroom_edge_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise CBOR, Footprint v2, HermeticDescriptor, and ProofStore edges."""
    from datetime import UTC, datetime

    from livery.workshop import _footprint, _local_strongroom

    # 1. Footprint v2 CBOR edge branches & error validation.
    fp_seq = Footprint(
        files={"a.py": "aa" * 32},
        dirs={"gone": "missing", "unr": "unreadable", "tag": "custom-tag"},
        dists=["pkg-b", "pkg-a"],  # type: ignore[arg-type]
        writes=("tmp/out.txt",),
        unrecorded=True,
        fallback_fingerprint="bb" * 32,
    )
    assert list(fp_seq.dists) == ["pkg-a", "pkg-b"]
    assert len(fp_seq.input_fp_bytes()) == 32
    fp_cbor = encode_footprint_cbor(fp_seq)
    assert _footprint.decode_footprint_blob(fp_cbor) == fp_seq
    assert _footprint._decode_digest_bstr(b"missing") == "missing"
    assert _footprint._decode_digest_bstr(b"unreadable") == "unreadable"
    with pytest.raises(ValueError, match="bstr or tstr"):
        _footprint._decode_digest_bstr(123)
    with pytest.raises(ValueError, match="32 bytes"):
        _footprint._decode_digest_bstr(b"short")
    with pytest.raises(ValueError, match="root must be a map"):
        decode_footprint_cbor(cbor.encode([1, 2]))
    with pytest.raises(ValueError, match="unsupported footprint CBOR schema"):
        decode_footprint_cbor(cbor.encode({"schema": 99}))
    with pytest.raises(ValueError, match="paths/digests must be lists"):
        decode_footprint_cbor(cbor.encode({"schema": 2, "paths": "bad"}))

    # 2. HermeticDescriptor.capture with [tests].env and [subtrees.*.tests].env.
    ws = tmp_path / "env-ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[workspace]\nname = "demo"\nextensions = []\n'
        '[tests]\nenv = ["FROM_OS_ENV", "FROM_REPO_ENV"]\n'
        '[subtrees.sub.tests]\nenv = ["FROM_LOCAL_ENV"]\n',
        encoding="utf-8",
    )
    (ws / ".repo.env").write_text("FROM_REPO_ENV=repo-val\n", encoding="utf-8")
    (ws / ".repo.env.local").write_text("FROM_LOCAL_ENV=local-val\n", encoding="utf-8")
    monkeypatch.setenv("FROM_OS_ENV", "os-val")
    monkeypatch.delenv("FROM_REPO_ENV", raising=False)
    monkeypatch.delenv("FROM_LOCAL_ENV", raising=False)
    captured = HermeticDescriptor.capture(ws)
    assert captured.env["FROM_OS_ENV"] == "os-val"
    assert captured.env["FROM_REPO_ENV"] == "repo-val"
    assert captured.env["FROM_LOCAL_ENV"] == "local-val"

    ws_plain = tmp_path / "plain-ws"
    ws_plain.mkdir()
    explicit_env_desc = HermeticDescriptor.capture(ws_plain, env={"EXPLICIT_K": "v"})
    assert explicit_env_desc.env["EXPLICIT_K"] == "v"

    with pytest.raises(ValueError, match="root must be a map"):
        HermeticDescriptor.decode_cbor(cbor.encode([1]))
    with pytest.raises(ValueError, match="unsupported HermeticDescriptor schema"):
        HermeticDescriptor.decode_cbor(cbor.encode({"schema": 99}))
    with pytest.raises(ValueError, match="platform must be a map"):
        HermeticDescriptor.decode_cbor(cbor.encode({"schema": 1, "platform": "bad"}))
    with pytest.raises(ValueError, match="toolroom_fp must be bstr"):
        HermeticDescriptor.decode_cbor(
            cbor.encode({"schema": 1, "platform": {}, "toolroom_fp": b"short"})
        )

    # 3. UnitRow CBOR multi-hfp, multi-ctx, non-green counts, and unit shapes.
    h1 = hashlib.sha256(b"h1").digest()
    h2 = hashlib.sha256(b"h2").digest()
    e1 = _proved.ReadSetEntry(
        input_fp=hashlib.sha256(b"i1").digest(),
        hermetic_fp=h1,
        verdict=_proved.RED,
        counts={"green": 1, "red": 2, "skipped": 0, "unfinished": 0},
        sha="a" * 40,
        run="run-alpha",
        branch="feat/x",
        attempt="2",
        trigger="custom-trig",
        when="2026-12-30T12:05:00Z",
        since="2026-12-30T12:00:00Z",
        read_set="",
    )
    e2 = _proved.ReadSetEntry(
        input_fp=hashlib.sha256(b"i2").digest(),
        hermetic_fp=h2,
        verdict="custom-v",
        counts={"green": 0, "red": 0, "skipped": 1, "unfinished": 0},
        sha="b" * 40,
        run="202",
        branch="",
        trigger="gate",
        when="2026-12-30T12:01:00Z",
        read_set="cc" * 32,
    )
    for step_s, target_s, uid_s in (
        ("check.pkg", "packages/alpha", "check.pkg@packages/alpha"),
        ("check.ws", ".", "check.ws@."),
        (
            "check.other",
            "packages/alpha/tests/test_custom.py",
            "check.other@packages/alpha/tests/test_custom.py",
        ),
        ("", "", "standalone-unit"),
    ):
        ur = _proved.UnitRow(unit=uid_s, step=step_s, target=target_s, entries=(e1, e2))
        dec_ur = _proved.UnitRow.decode_cbor(ur.encode_cbor())
        assert dec_ur.unit == ur.unit
        assert dec_ur.entries == ur.entries

    with pytest.raises(ValueError, match="root must be a map"):
        _proved.UnitRow.decode_cbor(cbor.encode([1]))
    with pytest.raises(ValueError, match="unsupported UnitRow schema"):
        _proved.UnitRow.decode_cbor(cbor.encode({"schema": 99}))
    with pytest.raises(ValueError, match="input_fp must be bstr"):
        _proved.UnitRow.decode_cbor(
            cbor.encode({"schema": _proved.SCHEMA, "u": "s@t", "rows": [[b"short"]]})
        )

    # 4. ProofStore warm_seed_from_git, lookup_item_rows bound, and >100 ring sweep.
    work, store = _init_repo_with_origin(tmp_path / "ring-sweep")
    plat = _proved.Platform("ubuntu-latest", "ubuntu24:1", "3.14.6")
    leg = "test-ubuntu-latest-3.14"
    item_p = "packages/alpha/tests/test_a.py"
    rs_p = Footprint(files={item_p: _file_sha256(work / item_p)})
    many_descs = [
        HermeticDescriptor(platform=plat, dists={"p": f"1.0.{i}"})
        for i in range(HERMETIC_RING_LIMIT + 3)
    ]
    ref = _proved.FAMILY.series("main", leg).ref
    # Seed >100 hermetic blobs onto remote proved/main/<leg> for sweep & warm_seed.
    extra_blobs: dict[str, str | bytes] = {
        hermetic_blob_name(d.hermetic_fp): d.encode_cbor() for d in many_descs
    }
    extra_blobs[f"{_proved.HERMETIC_PREFIX}corrupt.cbor"] = b"\xff\xff"
    assert (
        _proved.write_observations(
            work,
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item_p,
                    verdict=_proved.GREEN,
                    fingerprint=rs_p.fingerprint(),
                    platform=plat,
                    when="2026-12-30T10:00:00Z",
                    read_set=rs_p,
                    hermetic_descriptor=many_descs[-1],
                )
            ],
            base="main",
            leg=leg,
            store=store,
        )
        == ""
    )
    assert git.put(store, ref, extra_blobs, message="add >100 hermetic blobs") == ""

    ps = ProofStore.for_checkout(work)
    assert ps.get_hermetic_descriptor("bad-hex") is None
    assert ps.lookup_item_rows(()) == {}
    assert ps.warm_seed_from_git(store) == 1
    assert ps.lookup_item_rows(frozenset({"no.such@unit"})) == {}
    assert ps.prune() == (0, 0)

    # Remote sweep prunes >100 hermetic blobs + corrupt non-ring hermetic blob.
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda _r: store)
    sweep_lines = _proved.sweep_proved_store(
        work, remote=True, dry_run=False, store=store
    )
    assert any("hermetic" in ln or "proved" in ln for ln in sweep_lines)
    after_tree = git.read_bytes(store, ref)
    assert after_tree.files is not None
    kept_h = [
        k
        for k in after_tree.files
        if k.startswith(_proved.HERMETIC_PREFIX) and k != _proved.HERMETIC_RING_BLOB
    ]
    assert len(kept_h) <= HERMETIC_RING_LIMIT

    # ProofStore lookup_item_rows with `before` bound & legacy inline Mapping decoders.
    assert (
        ps.write_observations(
            [
                _proved.Observation(
                    step="test.pytest",
                    target=item_p,
                    verdict=_proved.GREEN,
                    fingerprint=rs_p.fingerprint(),
                    platform=plat,
                    when="2026-12-30T10:00:00Z",
                    read_set=rs_p,
                    hermetic_descriptor=many_descs[-1],
                )
            ]
        )
        == ""
    )
    uid = _proved.unit_id("test.pytest", item_p)
    assert (
        ps.lookup_item_rows(
            frozenset({uid}),
            before=datetime(2026, 12, 30, 9, 0, 0, tzinfo=UTC),
        )
        == {}
    )
    assert (
        len(
            ps.lookup_item_rows(
                frozenset({uid}),
                before=datetime(2026, 12, 30, 11, 0, 0, tzinfo=UTC),
            )
        )
        == 1
    )
    assert _local_strongroom._decode_stored_unit_row(ps._store.engine, 123) is None
    assert (
        _local_strongroom._decode_stored_unit_row(
            ps._store.engine, {"unit": "s@t", "entries": []}
        )
        is not None
    )
    assert _local_strongroom._decode_stored_footprint(ps._store.engine, 123) is None
    assert (
        _local_strongroom._decode_stored_footprint(ps._store.engine, rs_p.to_dict())
        == rs_p
    )


def test_proved_pep508_uv_lock_module_reach_and_test_env_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise PEP 508 markers, uv.lock, lazy module reach, and ProofStore helpers."""
    from types import SimpleNamespace

    from livery.strongroom import PROLLY_MISSING, prolly_apply_mutations
    from livery.toolroom import Home, ToolReceipt
    from livery.workshop import _local_strongroom, _tools
    from livery.workshop.testing import _env as testing_env

    # 1. _version_tuple, _eval_pep508_marker, _marker_env_for_platform, uv_lock.
    assert _proved._version_tuple("") is None
    assert _proved._version_tuple("1.2.a") is None
    assert _proved._version_tuple("3.14.0.0") == (3, 14)

    menv = _proved._marker_env_for_platform(
        _proved.Platform("windows-arm64", "win2025", "3.14")
    )
    assert menv["sys_platform"] == "win32" and menv["platform_machine"] == "ARM64"
    mac_env = _proved._marker_env_for_platform(
        _proved.Platform("macos-15", "macos15", "3.14.2")
    )
    assert mac_env["sys_platform"] == "darwin"
    lin_arm = _proved._marker_env_for_platform(
        _proved.Platform("linux-aarch64", "ubuntu", "3.14.2")
    )
    assert lin_arm["platform_machine"] == "aarch64"

    for expr, expected in (
        ("   ", True),
        ("invalid === syntax", True),
        ("'win' in sys_platform", True),
        ("'linux' not in sys_platform", True),
        ("python_version == '3.14'", True),
        ("python_version != '3.13'", True),
        ("python_version < '3.15'", True),
        ("python_version <= '3.14'", True),
        ("python_version > '3.13'", True),
        ("python_version >= '3.14'", True),
        ("sys_platform == 'win32'", True),
        ("sys_platform != 'linux'", True),
        ("sys_platform < 'z'", True),
        ("sys_platform <= 'win32'", True),
        ("sys_platform > 'a'", True),
        ("sys_platform >= 'win32'", True),
        ("sys_platform == 'win32' and python_version >= '3.14'", True),
        ("sys_platform == 'linux' or python_version == '3.14'", True),
        ("not (sys_platform == 'linux')", True),
        ("sys_platform == 'linux' and python_version == '3.14'", False),
        ("123 == '123'", True),
        ("sys_platform is 'win32'", True),
        ("bool_call()", True),
    ):
        assert _proved._eval_pep508_marker(expr, menv) is expected

    lock_ws = tmp_path / "lock-ws"
    lock_ws.mkdir()
    assert (
        _proved.uv_lock_distributions_for_platform(
            lock_ws, _proved.Platform("linux", "img", "3.14.1")
        )
        is None
    )
    (lock_ws / "uv.lock").write_text("= bad toml\n", encoding="utf-8")
    assert (
        _proved.uv_lock_distributions_for_platform(
            lock_ws, _proved.Platform("linux", "img", "3.14.1")
        )
        is None
    )
    (lock_ws / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    assert (
        _proved.uv_lock_distributions_for_platform(
            lock_ws, _proved.Platform("linux", "img", "3.14.1")
        )
        is None
    )
    for idx in range(9):
        w_i = tmp_path / f"lcache-{idx}"
        w_i.mkdir()
        (w_i / "uv.lock").write_text(
            "[[package]]\n"
            'name = "root-pkg"\nversion = "0.1.0"\n'
            'dependencies = [{ name = "dep-a" }, '
            '{ name = "win-only", marker = "sys_platform == \'win32\'" }, '
            '{ name = "" }]\n'
            "[package.optional-dependencies]\n"
            'ext = [{ name = "dep-b" }]\n'
            "[[package]]\n"
            'name = "dep-a"\nversion = "1.2.3"\n'
            "[[package]]\n"
            'name = "dep-b"\nversion = "2.0.0"\n'
            "[[package]]\n"
            'name = "win-only"\nversion = "9.0.0"\n'
            "marker = \"sys_platform == 'win32'\"\n"
            "[[package]]\n"
            'version = "0.0.0"\n',
            encoding="utf-8",
        )
        got = _proved.uv_lock_distributions_for_platform(
            w_i, _proved.Platform("linux", "img", "3.14.1")
        )
        assert got == {"root-pkg": "0.1.0", "dep-a": "1.2.3", "dep-b": "2.0.0"}

    # 2. Stamp/digest normalizers, min-glibc, hermetic tools, aliases, spool, ring.
    assert _proved._normalize_utc_stamp("not-a-date") == "not-a-date"
    assert _proved._normalize_utc_stamp("2026-12-30T12:00:00") == "2026-12-30T12:00:00Z"
    assert _proved._stamp_epoch_seconds("") == 0
    assert _proved._stamp_epoch_seconds("bad") == 0
    assert _proved._stamp_epoch_seconds("2026-12-30T12:00:00") > 0

    assert _proved._normalize_fp_bytes(b"", allow_empty=False) == b"\x00" * 32
    assert len(_proved._normalize_fp_bytes(b"short")) == 32
    assert _proved._normalize_fp_bytes("", allow_empty=False) == b"\x00" * 32
    assert len(_proved._normalize_fp_bytes("z" * 64)) == 32
    assert len(_proved._normalize_fp_bytes("plain-id")) == 32

    assert _proved._normalize_sha_bytes(b"") == b""
    assert len(_proved._normalize_sha_bytes(b"short")) == 20
    assert len(_proved._normalize_sha_bytes("z" * 40)) == 20
    assert len(_proved._normalize_sha_bytes("short-sha")) == 20

    assert _proved._read_min_glibc(None) == ""
    assert _proved._read_min_glibc(tmp_path / "no-such") == ""
    glibc_ws = tmp_path / "glibc-ws"
    glibc_ws.mkdir()
    (glibc_ws / "workshop.toml").write_text(
        '[toolchain.python]\nmin-glibc = "2.35"\n', encoding="utf-8"
    )
    assert _proved._read_min_glibc(glibc_ws) == "2.35"

    fp_ov, tools_ov = _proved._read_hermetic_tools(
        None, tool_versions={"ruff": "0.15.0"}
    )
    assert len(fp_ov) == 32 and tools_ov["ruff"].version == "0.15.0"
    assert _proved._read_hermetic_tools(None) == (b"\x00" * 32, {})

    (glibc_ws / "toolroom.lock").write_text("= invalid\n", encoding="utf-8")
    assert _proved._read_hermetic_tools(glibc_ws)[1] == {}
    (glibc_ws / "toolroom.lock").write_text(
        '[tools]\nbad = "str"\n'
        '[tools.jq]\nversion = "1.7"\n[tools.jq.graph]\ndigest = "sha256:17"\n',
        encoding="utf-8",
    )
    tfp, tmap = _proved._read_hermetic_tools(glibc_ws)
    assert len(tfp) == 32 and tmap["jq"].digest == "sha256:17"

    bin_alias_dir = tmp_path / "alias-bins"
    bin_alias_dir.mkdir()
    (bin_alias_dir / "rg.exe").write_text("", encoding="utf-8")
    fake_tenv = SimpleNamespace(
        fingerprint=lambda: "abcd",
        receipts=lambda: {
            "empty": SimpleNamespace(tool="", entry_points=(), paths=()),
            "ripgrep": SimpleNamespace(
                tool="ripgrep",
                entry_points=("rg",),
                paths=(str(bin_alias_dir), str(tmp_path / "missing-bin")),
                version="14.1.0",
                digest="sha256:rg",
                answered=str(bin_alias_dir),
            ),
        },
    )
    monkeypatch.setattr("livery.toolroom.Env.for_project", lambda _r: fake_tenv)
    aliases = _proved._receipt_tool_aliases(glibc_ws)
    assert aliases["rg"] == "ripgrep"
    tfp2, tmap2 = _proved._read_hermetic_tools(glibc_ws)
    assert len(tfp2) == 32 and "ripgrep" in tmap2
    monkeypatch.undo()

    # diff_hermetic_descriptors libc/min_glibc, hermetic_matches platform mismatch,
    # _decode_hermetic_ring_cbor invalid bytes, spool_proved_observations merge.
    d_l1 = HermeticDescriptor(
        platform=_proved.Platform("linux", "img1", "3.14.1"),
        libc="glibc 2.38",
        min_glibc="2.31",
    )
    d_l2 = HermeticDescriptor(
        platform=_proved.Platform("macos", "img2", "3.14.1"),
        libc="glibc 2.39",
        min_glibc="2.35",
    )
    full_diffs = diff_hermetic_descriptors(d_l1, d_l2, exact_image=True)
    assert any("platform.libc:" in x for x in full_diffs)
    assert any("platform.min_glibc:" in x for x in full_diffs)

    pm: dict[Any, tuple[bool, str]] = {}
    assert hermetic_matches(
        d_l1.hermetic_fp,
        d_l2,
        descriptor_loader=lambda _fp: d_l1,
        exact_image=False,
        pair_memo=pm,
    ) == (False, "platform differs")
    assert hermetic_matches(
        d_l1.hermetic_fp,
        d_l2,
        descriptor_loader=lambda _fp: d_l1,
        exact_image=False,
        pair_memo=pm,
    ) == (False, "platform differs")

    assert _proved._decode_hermetic_ring_cbor(b"\xff\xff") == []
    assert _proved._decode_hermetic_ring_cbor(cbor.encode({"not": "list"})) == []
    ordered_r, _ = _proved._update_hermetic_ring(
        None,
        [hashlib.sha256(b"new").digest()],
        existing_blob_names=[f"hermetic/{'aa' * 32}.cbor", "hermetic/bad.cbor"],
    )
    assert len(ordered_r) == 2

    spool_ws = tmp_path / "spool-ws"
    spool_ws.mkdir()
    _proved.spool_proved_observations(spool_ws, (), base="main", leg="leg1")
    obs_s = _proved.Observation(
        step="test.pytest",
        target="packages/alpha/tests/test_a.py",
        verdict=_proved.GREEN,
        fingerprint="11" * 32,
        platform=d_l1.platform,
    )
    _proved.spool_proved_observations(
        spool_ws,
        [obs_s],
        base="main",
        leg="leg1",
        matched_branches=("b1",),
        platform=d_l1.platform,
    )
    _proved.spool_proved_observations(
        spool_ws,
        [obs_s],
        base="main",
        leg="leg1",
        matched_branches=("b2",),
        platform=None,
    )

    # 3. Unrecorded lock / pyproject / ini digest fallbacks.
    unrec_ws = tmp_path / "unrec-ws"
    unrec_ws.mkdir()
    assert _proved._unrecorded_lock_digest(unrec_ws, frozenset()) == "missing"
    (unrec_ws / "uv.lock").write_bytes(b"\xff\xfe")
    assert len(_proved._unrecorded_lock_digest(unrec_ws, frozenset())) == 64

    assert (
        _proved._unrecorded_pyproject_digest(
            unrec_ws,
            closure_paths=frozenset(),
            closure_names=frozenset(),
            all_member_names=frozenset(),
        )
        == "missing"
    )
    (unrec_ws / "pyproject.toml").write_text("= invalid\n", encoding="utf-8")
    assert (
        len(
            _proved._unrecorded_pyproject_digest(
                unrec_ws,
                closure_paths=frozenset(),
                closure_names=frozenset(),
                all_member_names=frozenset(),
            )
        )
        == 64
    )

    assert (
        _proved._unrecorded_ini_digest(
            unrec_ws,
            "pytest.ini",
            closure_paths=frozenset(),
            all_package_paths=frozenset(),
        )
        == "missing"
    )
    (unrec_ws / "pytest.ini").write_bytes(b"\xff\xfe")
    assert (
        len(
            _proved._unrecorded_ini_digest(
                unrec_ws,
                "pytest.ini",
                closure_paths=frozenset(),
                all_package_paths=frozenset(),
            )
        )
        == 64
    )
    (unrec_ws / "pytest.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
    for _ in range(2):
        assert (
            len(
                _proved._unrecorded_ini_digest(
                    unrec_ws,
                    "pytest.ini",
                    closure_paths=frozenset({"packages/a"}),
                    all_package_paths=frozenset({"packages/a"}),
                )
            )
            == 64
        )

    # 4. FingerprintContext lazy _EXPORTS module reach & provider_code_digest.
    reach_ws = tmp_path / "reach-ws"
    pkg_src = reach_ws / "packages" / "p" / "src" / "livery" / "p"
    pkg_src.mkdir(parents=True)
    (reach_ws / "workshop.toml").write_text(
        '[workspace]\nname = "r"\nextensions = []\n', encoding="utf-8"
    )
    (reach_ws / "packages" / "p" / "workshop.toml").write_text(
        'name = "p"\n', encoding="utf-8"
    )
    (reach_ws / "packages" / "p" / "pyproject.toml").write_text(
        '[project]\nname = "livery-p"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (pkg_src / "__init__.py").write_text(
        '_EXPORTS = {"helper": "livery.p._helper"}\n', encoding="utf-8"
    )
    (pkg_src / "_helper.py").write_text("X = 1\n", encoding="utf-8")
    (pkg_src / "_sub.py").write_text("Y = 2\n", encoding="utf-8")
    (pkg_src / "_bad.py").write_text("def broken(:\n", encoding="utf-8")
    (pkg_src / "data.txt").write_text("asset\n", encoding="utf-8")
    (pkg_src / "user.py").write_text(
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    import livery.p._bad\n"
        "else:\n"
        "    import livery.p as lp\n"
        "try:\n"
        "    from . import *\n"
        "    from . import helper, _sub\n"
        "    from livery import p as lp2\n"
        "except Exception:\n"
        "    import livery.p._sub\n"
        "VAL = (lp.helper, lp._sub, lp2.helper)\n",
        encoding="utf-8",
    )
    _git(reach_ws, "init", "-q")
    _git(reach_ws, "add", ".")
    r_pkgs = discover_packages(reach_ws)
    fp_c = _proved.FingerprintContext.for_root(reach_ws, r_pkgs)
    fp_c._ensure_module_index()
    assert fp_c._direct_module_imports("no.such.mod") == ()
    assert fp_c._direct_module_imports("livery.p._bad") == ()
    direct = fp_c._direct_module_imports("livery.p.user")
    assert "livery.p._helper" in direct and "livery.p._sub" in direct
    assert fp_c._direct_module_imports("livery.p.user") == direct
    d_seeded = fp_c.provider_code_digest("packages/p", seed_modules=("livery.p.user",))
    d_unmatched = fp_c.provider_code_digest("packages/p", seed_modules=("other.mod",))
    assert len(d_seeded) == 64 and len(d_unmatched) == 64

    # 5. ProofStore prune >100 hermetic entries + drop_units + read_rows_with_blobs.
    ps_p = ProofStore.for_checkout(reach_ws)
    assert ps_p.get_hermetic_descriptor(hashlib.sha256(b"absent").digest()) is None
    assert ps_p.get_footprint("00" * 32) is None
    assert ps_p.get_read_set("00" * 32) is None
    fp_r = Footprint(files={"packages/p/src/livery/p/_helper.py": "11" * 32})
    assert (
        ps_p.write_observations(
            [
                _proved.Observation(
                    step="test.pytest",
                    target="packages/p/tests/test_1.py",
                    verdict=_proved.GREEN,
                    fingerprint=fp_r.fingerprint(),
                    platform=d_l1.platform,
                    read_set=fp_r,
                    hermetic_descriptor=d_l1,
                )
            ]
        )
        == ""
    )
    assert ps_p.get_read_set(fp_r.fingerprint()) is not None
    rows_b, blobs_b = ps_p.read_rows_with_blobs(warm_seed=False)
    assert len(rows_b) == 1 and len(blobs_b) == 1

    # Inject >100 hermetic descriptors directly into _HERMETIC_REF to hit prune >100.
    h_muts: dict[bytes, Any] = {}
    for idx in range(HERMETIC_RING_LIMIT + 3):
        hd = HermeticDescriptor(platform=d_l1.platform, dists={"x": str(idx)})
        h_muts[hd.hermetic_fp] = ps_p._store.engine.put(hd.encode_cbor())
    new_h_root = prolly_apply_mutations(
        ps_p._blocks, ps_p._map_root(_local_strongroom._HERMETIC_REF), h_muts
    )
    ps_p._store.ref_engine.set_refs(
        ps_p.namespace,
        {_local_strongroom._HERMETIC_REF: new_h_root},
        base_version=ps_p._store.ref_engine.head_version_digest(ps_p.namespace),
    )
    dropped_u, dropped_r = ps_p.prune(
        drop_units=("test.pytest@packages/p/tests/test_1.py",)
    )
    assert (dropped_u, dropped_r) == (1, 1)
    _ = PROLLY_MISSING

    # 6. workshop.testing._env._link_matching_bins, _real_store_home, fast-path link.
    src_b = tmp_path / "src-bin"
    dst_b = tmp_path / "dst-bin"
    testing_env._link_matching_bins(src_b, dst_b, ("uv",))
    src_b.mkdir()
    (src_b / "uv").write_text("#!/bin/sh\n", encoding="utf-8")
    (src_b / "other").write_text("#!/bin/sh\n", encoding="utf-8")
    testing_env._link_matching_bins(src_b, dst_b, ("uv",))
    testing_env._link_matching_bins(src_b, dst_b, ("uv",))
    assert (dst_b / "uv").exists() and not (dst_b / "other").exists()

    fake_store_root = tmp_path / "fake-home"
    t_dir = fake_store_root / "tools" / "uv" / "0.5"
    t_dir.mkdir(parents=True)
    rec_link = ToolReceipt(
        tool="uv",
        version="0.5",
        host="macos-arm64",
        kind="archive",
        mode="link",
        source="store",
        digest=f"sha256:{'11' * 32}",
        tool_dir=str(t_dir),
        entry_points=("uv",),
    )
    rec_none = ToolReceipt(
        tool="sdk",
        version="1.0",
        host="macos-arm64",
        kind="archive",
        mode="none",
        source="store",
        digest=f"sha256:{'22' * 32}",
        tool_dir=str(t_dir),
        env={"SDK_DIR": str(t_dir)},
    )
    found_home = testing_env._real_store_home({"uv": rec_link})
    assert isinstance(found_home, Home)

    m_src = tmp_path / "m-src"
    m_dst = tmp_path / "m-dst"
    m_src.mkdir()
    m_dst.mkdir()
    with pytest.raises(Failed, match=r"missing toolroom\.lock"):
        testing_env.materialise_test_env(m_dst, m_src, ("uv",))
    (m_src / "toolroom.lock").write_text("schema = 1\n", encoding="utf-8")
    monkeypatch.setattr(_tools, "current_lock", lambda _r: None)
    with pytest.raises(Failed, match="could not load"):
        testing_env.materialise_test_env(m_dst, m_src, ("uv",))
    monkeypatch.setattr(
        _tools,
        "current_lock",
        lambda _r: SimpleNamespace(
            tools={"uv": 1, "sdk": 1}, on_host=lambda _h: {"uv", "sdk"}
        ),
    )
    monkeypatch.setattr(
        _tools, "tool_receipts", lambda _r: {"uv": rec_link, "sdk": rec_none}
    )
    monkeypatch.setattr(
        _tools, "try_deployed_tool", lambda _r, name: t_dir if name == "uv" else None
    )
    (m_src / ".toolroom" / "bin").mkdir(parents=True)
    (m_src / ".toolroom" / "bin" / "uv").write_text("#!/bin/sh\n", encoding="utf-8")
    sat = testing_env.materialise_test_env(m_dst, m_src)
    assert set(sat) == {"uv", "sdk"}


def test_cbor_promotion_merger_store_tasks_and_narrowing_report_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover Phase 3 CBOR promotion merger, store diagnostics, and narrowing."""
    from datetime import UTC, datetime

    # 1. _merge_unit_entries_for_promotion with CBOR rows, legacy JSON rows, and ring.
    plat = _proved.Platform("ubuntu-latest", "ubuntu24:1", "3.14.6")
    desc_old = HermeticDescriptor(platform=plat, dists={"a": "1.0"})
    desc_new = HermeticDescriptor(platform=plat, dists={"a": "2.0"})
    e_old = _proved.ReadSetEntry(
        input_fp=hashlib.sha256(b"in1").digest(),
        hermetic_fp=desc_old.hermetic_fp,
        verdict=_proved.GREEN,
        counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
        when="2026-12-30T10:00:00Z",
        read_set="11" * 32,
    )
    e_new = _proved.ReadSetEntry(
        input_fp=hashlib.sha256(b"in2").digest(),
        hermetic_fp=desc_new.hermetic_fp,
        verdict=_proved.GREEN,
        counts={"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
        when="2026-12-30T11:00:00Z",
        read_set="22" * 32,
    )
    row_a_old = _proved.UnitRow(
        unit="test.pytest@packages/alpha/tests/test_a.py",
        step="test.pytest",
        target="packages/alpha/tests/test_a.py",
        entries=(e_old,),
    )
    row_a_new = _proved.UnitRow(
        unit="test.pytest@packages/alpha/tests/test_a.py",
        step="test.pytest",
        target="packages/alpha/tests/test_a.py",
        entries=(e_new,),
    )
    row_b = _proved.UnitRow(
        unit="test.pytest@packages/alpha/tests/test_b.py",
        step="test.pytest",
        target="packages/alpha/tests/test_b.py",
        entries=(e_new,),
    )
    row_c_legacy = json.dumps(
        {
            "schema": 1,
            "unit": "test.pytest@packages/alpha/tests/test_c.py",
            "step": "test.pytest",
            "target": "packages/alpha/tests/test_c.py",
            "platform": plat.to_dict(),
            "entries": [
                {
                    "fingerprint": "33" * 32,
                    "verdict": "green",
                    "counts": {"green": 1, "red": 0, "skipped": 0, "unfinished": 0},
                    "when": "2026-12-30T09:00:00Z",
                }
            ],
        }
    ).encode("utf-8")

    blobs_by_oid: dict[bytes, bytes] = {
        b"oid_a_old": row_a_old.encode_cbor(),
        b"oid_a_new": row_a_new.encode_cbor(),
        b"oid_b": row_b.encode_cbor(),
        b"oid_c_leg": row_c_legacy,
        b"oid_h_old": desc_old.encode_cbor(),
        b"oid_h_new": desc_new.encode_cbor(),
        b"oid_ring_ex": cbor.encode([desc_old.hermetic_fp]),
    }
    rn_a = _proved.row_name("test.pytest", "packages/alpha/tests/test_a.py")
    rn_a_leg = f"{rn_a.removesuffix('.cbor')}.json"
    rn_b = _proved.row_name("test.pytest", "packages/alpha/tests/test_b.py")
    rn_c = _proved.row_name("test.pytest", "packages/alpha/tests/test_c.py")
    rn_c_leg = f"{rn_c.removesuffix('.cbor')}.json"

    existing_map = {
        rn_a_leg: b"oid_a_old",
        rn_b: b"oid_b",
        hermetic_blob_name(desc_old.hermetic_fp): b"oid_h_old",
        f"{_proved.HERMETIC_PREFIX}{'ff' * 32}.cbor": b"oid_evict",
        _proved.HERMETIC_RING_BLOB: b"oid_ring_ex",
    }
    incoming_map = {
        rn_a: b"oid_a_new",
        rn_b: b"oid_b",
        rn_c_leg: b"oid_c_leg",
        "reads/new.cbor": b"oid_read",
        hermetic_blob_name(desc_new.hermetic_fp): b"oid_h_new",
        _proved.HERMETIC_RING_BLOB: b"oid_ring_in_missing",
    }
    blobs_by_oid[b"oid_ring_in_missing"] = b""
    kept_p, new_p = _proved._merge_unit_entries_for_promotion(
        existing_map, incoming_map, lambda oid: blobs_by_oid[oid]
    )
    assert rn_a in new_p and rn_a_leg not in kept_p
    assert rn_b in kept_p and rn_c in new_p
    assert "reads/new.cbor" in kept_p
    assert hermetic_blob_name(desc_new.hermetic_fp) in kept_p
    assert _proved.HERMETIC_RING_BLOB in new_p

    # 2. Kept proved-parts pruning, orphan blob detection, and ratchet series.
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
    assert _proved._parse_kept_part_name("not-json.txt") is None
    assert _proved._parse_kept_part_name("bad.json") is None
    assert _proved._parse_kept_part_name("badstamp.c1.u1.json") is None
    assert _proved._is_expired_kept_part("blobs/a.bin", now) is False
    assert _proved._is_expired_kept_part("corrupt.a.b.json", now) is True
    assert _proved._is_expired_kept_part("20261229T000000Z.c1.u1.json", now) is True

    part_names = [
        "blobs/keep.bin",
        "corrupt.x.y.json",
        "20261229T000000Z.old.u1.json",
        "20261231T113000Z.c_young.u1.json",
        "20261231T112000Z.c_young.u1.json",
        *[f"20261231T0{i}0000Z.c{i}.u1.json" for i in range(1, 8)],
        "20261231T075000Z.c7.u1.json",
    ]
    pruned = _proved._prunable_kept_parts(part_names, now)
    assert "corrupt.x.y.json" in pruned
    assert "20261229T000000Z.old.u1.json" in pruned
    assert "20261231T112000Z.c_young.u1.json" in pruned
    assert "20261231T070000Z.c7.u1.json" in pruned
    assert "20261231T113000Z.c_young.u1.json" not in pruned

    assert _proved._find_orphan_part_blobs((), []) == frozenset()
    assert _proved._find_orphan_part_blobs(["blobs/a.bin"], [None]) == frozenset()
    assert _proved._find_orphan_part_blobs(["blobs/a.bin"], []) == frozenset(
        {"blobs/a.bin"}
    )
    assert (
        _proved._find_orphan_part_blobs(
            ["blobs/a.bin", "blobs/b.bin"],
            [{"parts": [{"file": "a"}], "nested": ["blobs/b.bin"]}],
        )
        == frozenset()
    )
    assert _proved._find_orphan_part_blobs(
        ["blobs/a.bin", "blobs/orphan.bin"],
        [{"parts": ["a"]}],
    ) == frozenset({"blobs/orphan.bin"})
    assert (
        _proved._find_orphan_part_blobs(
            ["blobs/opaque.bin"],
            [{"unrelated": 1}],
            [None, {"unrelated": 2}],
        )
        == frozenset()
    )
    assert _proved._unreferenced_part_blobs(
        ["blobs/drop_me.bin"],
        [{"unrelated": 1}],
        [{"old_ref": "drop_me"}],
    ) == frozenset({"blobs/drop_me.bin"})
    assert _proved._numeric_run(None) is None
    assert _proved._numeric_run({"run": "42"}) == 42
    assert _proved._numeric_run({"run": "abc"}) is None

    work, store = _init_repo_with_origin(tmp_path / "ratchet-ws")
    assert (
        _proved._apply_ratchet_series(
            store,
            {
                "": {},
                "bench-hwm": {
                    "skip-bool": {"value": True},
                    "metric-a": {"value": 10.0, "epsilon": 0.5, "kind": "ratchet"},
                },
            },
            tree_id="a" * 40,
        )
        == ""
    )
    assert (
        _proved._apply_ratchet_series(
            store,
            {
                "bench-hwm": {
                    "metric-a": {"value": 10.2, "epsilon": 0.5, "kind": "first"},
                    "metric-b": {"value": 5.0, "epsilon": False, "kind": "first"},
                }
            },
            tree_id="b" * 40,
        )
        == ""
    )
    assert (
        _proved._apply_ratchet_series(
            store,
            {"bench-hwm": {"metric-a": {"value": 12.0, "kind": "first"}}},
            tree_id="c" * 40,
        )
        == ""
    )

    # 3. _store_tasks formatting & _narrowing_report analytics + structural dirs.
    (work / "packages" / "beta" / "tests").mkdir(parents=True)
    (work / "packages" / "beta" / "workshop.toml").write_text(
        'name = "beta"\n', encoding="utf-8"
    )
    (work / "packages" / "beta" / "mod.py").write_text("B = 1\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "add beta")
    (work / "packages" / "beta" / "added.py").write_text("NEW = 1\n", encoding="utf-8")
    (work / "packages" / "beta" / "mod.py").unlink()
    s_dirs = _narrowing_report.structural_changed_dirs(
        work,
        [
            ".",
            "packages/beta/added.py",
            "packages/beta/mod.py",
            "packages/alpha/tests/test_a.py",
        ],
        base="HEAD",
    )
    assert "packages/beta" in s_dirs
    assert _narrowing_report.structural_changed_dirs(work, (), base="HEAD") == {}

    pkgs = discover_packages(work)
    rec_1 = _narrowing_report.RecordedItem(
        item="packages/alpha/tests/test_a.py",
        unit="test.pytest@packages/alpha/tests/test_a.py",
        step="test.pytest",
        owner="packages/alpha",
        read_set=Footprint(
            files={
                "packages/alpha/tests/test_a.py": "11" * 32,
                "packages/beta/added.py": "22" * 32,
            },
            pieces={("workshop.toml", "workspace.name"): "33" * 32},
            absent=("packages/alpha/missing.toml",),
            dirs={"packages/beta": "44" * 32},
            dists={"httpx": ""},
            native_tools=("git",),
            env_keys=("K",),
        ),
        duration=1.5,
        tests=2,
        hermetic_fp=desc_old.hermetic_fp,
        hermetic_descriptor=None,
    )
    rec_2 = _narrowing_report.RecordedItem(
        item="packages/alpha/tests/test_b.py",
        unit="test.pytest@packages/alpha/tests/test_b.py",
        step="test.pytest",
        owner="packages/alpha",
        read_set=Footprint(unrecorded=True, fallback_fingerprint="55" * 32),
        duration=0.5,
        tests=1,
    )
    rep_all = _narrowing_report.analyze_narrowing(
        [rec_1, rec_2],
        pkgs,
        leg="leg1",
        undeclared_only=True,
        durations_available=False,
    )
    assert rep_all.summary.undeclared_reads >= 2
    diff_out = _narrowing_report.explain_diff(
        [rec_1, rec_2],
        leg="leg1",
        base="main",
        changed_paths=[
            "packages/beta/added.py",
            "workshop.toml",
            "packages/alpha/missing.toml",
        ],
        changed_dirs={"packages/beta": ["a", "b", "c", "d"]},
        root=work,
        current_descriptor=desc_new,
    )
    assert len(diff_out.selected) == 2

    # _store_tasks._show_proved_item_data (rich fields & empty), _show_measures_data,
    # _show_proved_differences_data, and _show_proved_run_data.
    monkeypatch.setattr(
        "livery.workshop._proved.item_read_details",
        lambda *_a, **_kw: ([], ""),
    )
    no_lines, _ = _store_tasks._show_proved_item_data(work, "none.py", limit=5)
    assert "no rows for item" in no_lines[0]

    rich_fp = Footprint(
        files={"a.py": "11" * 32},
        pieces={("workshop.toml", "workspace"): "22" * 32},
        absent=("gone.toml",),
        dirs={"packages/alpha": "33" * 32},
        dists={"httpx": ""},
        native_tools=("git",),
        env_keys=("OPT_K",),
        unrecorded=True,
    )
    rich_row = _proved.UnitRow(
        unit="test.pytest@a.py",
        step="test.pytest",
        target="a.py",
        entries=(e_old,),
        descriptors={desc_old.hermetic_fp: desc_old},
    )
    monkeypatch.setattr(
        "livery.workshop._proved.item_read_details",
        lambda *_a, **_kw: (
            [
                ("main", "leg1", rich_row, e_old, rich_fp),
                ("main", "leg1", rich_row, e_old, None),
            ],
            "",
        ),
    )
    rich_lines, _ = _store_tasks._show_proved_item_data(work, "a.py", limit=5)
    joined_rich = "\n".join(rich_lines)
    assert "pieces (1):" in joined_rich and "absent (1):" in joined_rich
    assert "native-tools: git" in joined_rich and "env-keys: OPT_K" in joined_rich
    assert "reads: (none recorded)" in joined_rich

    monkeypatch.setattr(
        "livery.workshop._proved.read_measures",
        lambda *_a, **_kw: (
            [
                {
                    "measure": "selected",
                    "run": "10",
                    "leg": "leg1",
                    "branch": "main",
                    "when": "2026-12-30T10:00:00Z",
                    "items-selected": 2,
                    "items-total": 10,
                    "items-ratio": 0.2,
                    "seconds-selected": 1.0,
                    "seconds-total": 5.0,
                    "seconds-ratio": 0.2,
                },
                {"measure": "other", "run": "10", "leg": "leg1"},
            ],
            "",
        ),
    )
    m_lines, _ = _store_tasks._show_measures_data(work, limit=5)
    assert "selected mean:" in m_lines[0]

    monkeypatch.setattr(
        "livery.workshop._proved.read_shadow_differences",
        lambda *_a, **_kw: (
            2,
            [
                {
                    "run": "11",
                    "leg": "leg1",
                    "branch": "feat/x",
                    "differences": [
                        "skip",
                        {"unit": "u1", "today": "run", "proved": "skip", "reason": "r"},
                    ],
                }
            ],
            "",
        ),
    )
    sd_lines, _ = _store_tasks._show_proved_differences_data(work, limit=5)
    assert "1 difference" in "\n".join(sd_lines) or "2 difference" in "\n".join(
        sd_lines
    )

    monkeypatch.setattr(
        "livery.workshop._proved.rows_for_run",
        lambda *_a, **_kw: ([("main", "leg1", rich_row, e_old)], ""),
    )
    run_lines, _ = _store_tasks._show_proved_run_data(work, "11", limit=1)
    assert "proved (run 11):" in run_lines[0]

    _, parts_new_texts = _proved._merge_parts_entries_for_promotion(
        {},
        {"pkg.json": b"inc1"},
        lambda _oid: '{"closure": "c1", "parts": [1, 2, 3]}',
        stamp="20261231T120000Z",
        now=now,
        stamp_since=True,
    )
    assert "\n" not in parts_new_texts["pkg.json"]
    assert json.loads(parts_new_texts["pkg.json"])["parts"] == [1, 2, 3]
