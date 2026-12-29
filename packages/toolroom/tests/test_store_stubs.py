"""Tests for multi-target CLI stub orchestration, receipts, patching, and CLI."""

from __future__ import annotations

import io
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from livery.strongroom import Store as ObjectStore
from livery.strongroom import digest_of
from livery.toolroom import (
    LOCK_FILE,
    STUBS_SCHEMA,
    Artifact,
    Catalogue,
    CatalogueError,
    Env,
    Home,
    Layout,
    Lock,
    Locked,
    Record,
    RecordDelta,
    Stubbed,
    Surface,
    TableError,
    _cli,
    _stubs,
    check_stubs,
    check_target_stubs,
    host_key,
    patch_stub_targets_toml,
    remove_target_stubs,
    stubs_current,
    target_stubs_current,
    write_stubs,
    write_target_stubs,
)

HERE = host_key(platform.system(), platform.machine())
REPO_ROOT = Path(__file__).resolve().parents[3]


def _ruff_surface(help_text: str = "An extremely fast Python linter.") -> Surface:
    return Surface(
        ("Linux", "macOS"),
        1,
        help_text,
        {
            "check": {
                "help": "Run Ruff on the given files or directories.",
                "wraps": False,
                "positional": "any",
                "lead": "",
                "options": {
                    "fix": {
                        "flags": ["--fix"],
                        "negation": "",
                        "type": "bool",
                        "default": False,
                        "choices": [],
                        "help": "Apply fixes to resolve lint violations.",
                    }
                },
            }
        },
    )


def _zip_tool(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        entry = f"bin/{name}.cmd" if sys.platform == "win32" else f"bin/{name}"
        info = zipfile.ZipInfo(entry, date_time=(2026, 1, 1, 0, 0, 0))
        if sys.platform == "win32":
            zf.writestr(info, f"@echo {name}\r\n".encode())
        else:
            info.external_attr = (stat.S_IFREG | 0o755) << 16
            zf.writestr(info, f"#!/bin/sh\necho {name}\n".encode())
    return buf.getvalue()


def _make_ruff_project(
    tmp_path: Path,
    *,
    stubs_toml: str = "",
    extra_records: list[Record] | None = None,
    lock_tools: dict[str, Locked] | None = None,
) -> tuple[Path, Path, Path]:
    records_dir = tmp_path / "records"
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "0.16.0",
                "2026-01-01",
                surface=_ruff_surface(),
            ),
        ),
    ).save(records_dir)
    for rec in extra_records or ():
        rec.save(records_dir)

    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    cfg = (
        "[toolroom]\n"
        f'index = "{records_dir.as_posix()}"\n'
        f'hosts = ["{HERE}"]\n'
        'requires = ["ruff"]\n'
        f"{stubs_toml}"
    )
    (proj / "toolroom.toml").write_text(cfg, encoding="utf-8")
    tools = lock_tools if lock_tools is not None else {"ruff": Locked("0.16.0")}
    Lock((HERE,), tools).save(proj / LOCK_FILE)
    home_dir = tmp_path / "home"
    return proj, records_dir, home_dir


def test_receipt_preserves_sibling_target_and_unlinks_legacy_receipt(
    tmp_path: Path,
) -> None:
    proj, _, home_dir = _make_ruff_project(
        tmp_path, stubs_toml='[toolroom.stubs]\npython = "typings"\n'
    )
    home = Home(home_dir)

    # Seed legacy receipt + sibling target in .toolroom/stubs.json.
    legacy = proj / ".workshop" / "state" / "stubs.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"schema": 1}\n', encoding="utf-8")

    sibling = {
        "out": "gen/rs",
        "source": "sha256:aaaa",
        "lock": "sha256:bbbb",
        "locked": ["ruff"],
        "tools": ["ruff"],
        "written": ["gen/rs/ruff.rs"],
    }
    meta = Env.for_project(proj).stubs_meta_path
    meta.parent.mkdir(parents=True)
    meta.write_text(
        json.dumps({"schema": STUBS_SCHEMA, "targets": {"rust": sibling}}, indent=2)
        + "\n",
        encoding="utf-8",
    )

    res = write_target_stubs(proj, "python", home=home)
    assert res.target == "python"
    assert res.out_dir == "typings"
    assert res.written == ("ruff",)
    assert not legacy.exists()
    assert legacy.parent.is_dir()

    doc = json.loads(meta.read_text(encoding="utf-8"))
    assert doc["targets"]["rust"] == sibling
    assert doc["targets"]["python"]["tools"] == ["ruff"]

    # CLI restub also preserves sibling target and hits standing cache.
    assert _cli.main(["--home", str(home_dir), "stubs", str(proj), "--restub"]) == 0
    doc2 = json.loads(meta.read_text(encoding="utf-8"))
    assert doc2["targets"]["rust"] == sibling

    # Removing python leaves sibling target intact and keeps stubs.json.
    removed = remove_target_stubs(proj, "python")
    assert "typings/livery/tools_stubs/stubs/ruff.pyi" in removed
    doc3 = json.loads(meta.read_text(encoding="utf-8"))
    assert list(doc3["targets"]) == ["rust"]

    # Removing last target deletes stubs.json cleanly.
    remove_target_stubs(proj, "rust")
    assert not meta.exists()


def test_create_skips_stubs_when_unconfigured_and_writes_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mirror_dir = tmp_path / "mirror"
    store = ObjectStore.create(mirror_dir)
    payload = _zip_tool("tea")
    digest = store.put(payload)

    records_dir = tmp_path / "records"
    entry = "bin/tea.cmd" if sys.platform == "win32" else "bin/tea"
    Record(
        "tea",
        kind="download",
        mode="link",
        hosts=(HERE,),
        layout=Layout(entry_points=(entry,), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {HERE: Artifact("https://example.invalid/tea.zip", digest.encoded)},
                surface=Surface(("Linux",), 1, "Tea CLI.", {}),
            ),
        ),
    ).save(records_dir)

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "toolroom.toml").write_text(
        "[toolroom]\n"
        f'index = "{records_dir.as_posix()}"\n'
        f'sources = ["{mirror_dir.as_posix()}"]\n'
        f'hosts = ["{HERE}"]\n'
        'requires = ["tea"]\n',
        encoding="utf-8",
    )
    home_dir = tmp_path / "home"
    monkeypatch.chdir(proj)

    assert _cli.main(["--home", str(home_dir), "lock", "--no-graphs"]) == 0
    capsys.readouterr()
    assert _cli.main(["--home", str(home_dir), "create", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "stubs python" not in out
    assert not (proj / "typings").exists()

    # Enable [toolroom.stubs] python = "typings": create now writes stubs.
    (proj / "toolroom.toml").write_text(
        (proj / "toolroom.toml").read_text(encoding="utf-8")
        + '\n[toolroom.stubs]\npython = "typings"\n',
        encoding="utf-8",
    )
    assert _cli.main(["--home", str(home_dir), "create", "--offline"]) == 0
    out2 = capsys.readouterr().out
    assert "stubs python (typings/):" in out2
    assert (proj / "typings" / "livery" / "tools_stubs" / "stubs" / "tea.pyi").is_file()


def test_write_stubs_never_defaults_implicitly_and_cleans_disabled_targets(
    tmp_path: Path,
) -> None:
    proj, _, home_dir = _make_ruff_project(tmp_path)
    home = Home(home_dir)
    assert write_stubs(proj, home=home) == ()
    assert not (proj / "typings").exists()

    # First generate via write_target_stubs (extension default).
    made = write_target_stubs(proj, "python", home=home, default_dir="typings")
    assert made.written == ("ruff",)
    assert (proj / "typings" / "livery" / "tools_stubs" / "handles.pyi").is_file()

    # Explicitly disable via "" in [toolroom.stubs].
    (proj / "toolroom.toml").write_text(
        (proj / "toolroom.toml").read_text(encoding="utf-8")
        + '\n[toolroom.stubs]\npython = ""\n',
        encoding="utf-8",
    )
    assert write_stubs(proj, home=home) == ()
    assert not (proj / "typings").exists()

    # write_target_stubs also honours explicit "".
    disabled = write_target_stubs(proj, "python", home=home, default_dir="typings")
    assert disabled == Stubbed("python", "", (), (), {}, ())

    # Unknown target raises TableError.
    with pytest.raises(TableError) as caught:
        write_target_stubs(proj, "rust", home=home)
    assert caught.value.code == "unknown_stub_target"
    assert "rust" in str(caught.value)


def test_relocation_stale_cleanup_commandless_collision_and_env_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Commandless download tool should be silently skipped.
    data_rec = Record(
        "tzdata",
        kind="download",
        hosts=(HERE,),
        layout=Layout(env={"TZDATA": "$package/tz"}),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {
                    HERE: Artifact(
                        "https://example.invalid/tz.zip", digest_of(b"x").encoded
                    )
                },
            ),
        ),
    )
    # Tool whose verb name collides with reserved import `Flag`.
    bad_rec = Record(
        "bad",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                surface=Surface(
                    ("Linux",),
                    1,
                    "Bad.",
                    {
                        "flag": {
                            "help": "Clash.",
                            "wraps": False,
                            "positional": "any",
                            "lead": "",
                            "options": {},
                        }
                    },
                ),
            ),
        ),
    )
    # env=true tool with observation only on 0.9.0 and 1.2.0 (missing on 1.0.0).
    env_rec = Record(
        "envtool",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "0.9.0",
                "2026-01-01",
                surface=Surface(("Linux",), 1, "Env 0.9.", {}),
            ),
            RecordDelta(
                2,
                "1.2.0",
                "2026-01-03",
                surface=Surface(("Linux",), 1, "Env 1.2.", {}),
            ),
        ),
    )
    # Missing observation (no env fallback) -> skipped with reason.
    no_obs_rec = Record(
        "blind",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("blind",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {
                    HERE: Artifact(
                        "https://example.invalid/blind.zip", digest_of(b"b").encoded
                    )
                },
            ),
        ),
    )
    proj, records_dir, home_dir = _make_ruff_project(
        tmp_path,
        stubs_toml='[toolroom.stubs]\npython = "typings"\n',
        extra_records=[data_rec, bad_rec, env_rec, no_obs_rec],
        lock_tools={
            "ruff": Locked("0.16.0"),
            "tzdata": Locked("1.0.0"),
            "bad": Locked("1.0.0"),
            "envtool": Locked("1.0.0", env=True),
            "blind": Locked("1.0.0"),
        },
    )
    home = Home(home_dir)

    # Seed legacy dirs under typings/ and a stale tool stub.
    legacy_dir = proj / "typings" / "livery" / "toolroom"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "old.pyi").write_text("", encoding="utf-8")
    stale = proj / "typings" / "livery" / "tools_stubs" / "stubs" / "gone.pyi"
    stale.parent.mkdir(parents=True)
    stale.write_text("# old\n", encoding="utf-8")

    # Add local records dir so combined source_mark branch runs.
    local_dir = proj / "local_records"
    Record(
        "extra",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                surface=Surface(("Linux",), 1, "Extra.", {}),
            ),
        ),
    ).save(local_dir)
    (proj / "toolroom.toml").write_text(
        "[toolroom]\n"
        f'index = "{records_dir.as_posix()}"\n'
        'records = "local_records"\n'
        f'hosts = ["{HERE}"]\n'
        'requires = ["ruff"]\n'
        '[toolroom.stubs]\npython = "typings"\n',
        encoding="utf-8",
    )

    (res,) = write_stubs(proj, home=home)
    assert not legacy_dir.exists()
    assert not stale.exists()
    assert "typings/livery/tools_stubs/stubs/gone.pyi" in res.removed
    assert set(res.written) == {"ruff", "envtool"}
    assert "bad" in res.skipped
    assert "blind" in res.skipped
    assert "tzdata" not in res.skipped
    assert "0.9.0" in (
        proj / "typings" / "livery" / "tools_stubs" / "stubs" / "envtool.pyi"
    ).read_text(encoding="utf-8")

    # Second call re-reads because skipped tools mean tools != locked, keeping files unchanged.
    (res2,) = write_stubs(proj, home=home)
    assert res2.written == ()
    assert set(res2.kept) == {"ruff", "envtool"}
    assert "bad" in res2.skipped

    # Relocate output dir from typings/ to custom/stubs/ and verify old files deleted & pruned.
    (proj / "toolroom.toml").write_text(
        "[toolroom]\n"
        f'index = "{records_dir.as_posix()}"\n'
        'records = "local_records"\n'
        f'hosts = ["{HERE}"]\n'
        'requires = ["ruff"]\n'
        '[toolroom.stubs]\npython = "custom/stubs"\n',
        encoding="utf-8",
    )
    (res3,) = write_stubs(proj, home=home)
    assert res3.out_dir == "custom/stubs"
    assert not (proj / "typings").exists()
    assert "typings/livery/tools_stubs/stubs/ruff.pyi" in res3.removed
    assert (
        proj / "custom" / "stubs" / "livery" / "tools_stubs" / "stubs" / "ruff.pyi"
    ).is_file()

    # In-memory Lock without lock file on disk works cleanly.
    mem_lock = Lock((HERE,), {"ruff": Locked("0.16.0")})
    (mem_res,) = write_stubs(
        proj,
        home=home,
        lock=mem_lock,
        lock_path=proj / "nonexistent.lock",
    )
    assert mem_res.kept == ("ruff",)

    # env=true falls back to newer version when no <= version has an observation.
    cat = Catalogue.of_records(records_dir)
    obs = _stubs._observation_for(cat, "envtool", "1.0.0", allow_nearest=True)
    assert obs.version == "0.9.0"

    newer_only = tmp_path / "newer_records"
    Record(
        "onlynew",
        kind="pypi",
        deltas=(
            RecordDelta(
                1, "2.0.0", "2026-01-03", surface=Surface(("Linux",), 1, "New.", {})
            ),
        ),
    ).save(newer_only)
    cat_new = Catalogue.of_records(newer_only)
    assert (
        _stubs._observation_for(cat_new, "onlynew", "1.0.0", allow_nearest=True).version
        == "2.0.0"
    )

    # env=true raises original error if no version has an observation.
    none_obs = tmp_path / "none_records"
    Record(
        "noneobs",
        kind="download",
        hosts=(HERE,),
        layout=Layout(entry_points=("noneobs",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {
                    HERE: Artifact(
                        "https://example.invalid/n.zip", digest_of(b"n").encoded
                    )
                },
            ),
        ),
    ).save(none_obs)
    cat_none = Catalogue.of_records(none_obs)
    with pytest.raises(CatalogueError):
        _stubs._observation_for(cat_none, "noneobs", "1.0.0", allow_nearest=True)

    # _no_command handles CatalogueError from deployment and empty hosts gracefully.
    def boom_deployment(self: Catalogue, name: str, ver: str, host: str) -> object:
        raise CatalogueError("boom", code="missing_deployment")

    monkeypatch.setattr(Catalogue, "deployment", boom_deployment)
    assert _stubs._no_command(cat, "tzdata", "1.0.0") is False
    assert _stubs._no_command(cat, "tzdata", "9.9.9") is False


def test_fail_closed_when_observation_has_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj, _, home_dir = _make_ruff_project(
        tmp_path, stubs_toml='[toolroom.stubs]\npython = "typings"\n'
    )
    home = Home(home_dir)
    err = CatalogueError("corrupt blob", code="invalid_surface")
    err.__cause__ = RuntimeError("io failure")

    def bad_obs(self: Catalogue, name: str, version: str) -> object:
        raise err

    monkeypatch.setattr(Catalogue, "observation", bad_obs)
    with pytest.raises(CatalogueError) as raised:
        write_stubs(proj, home=home)
    assert raised.value.code == "invalid_surface"
    assert not (proj / "typings").exists()
    assert not Env.for_project(proj).stubs_meta_path.exists()


def test_check_stubs_check_target_stubs_and_current_helpers(
    tmp_path: Path,
) -> None:
    proj, _, home_dir = _make_ruff_project(tmp_path)
    home = Home(home_dir)

    # Unconfigured.
    assert check_stubs(proj, home=home) == {}
    assert stubs_current(proj) == ""
    assert target_stubs_current(proj, "rust") == ""
    assert check_target_stubs(proj, "rust") == (0, "", "")

    # Configure python target.
    cfg = (proj / "toolroom.toml").read_text(encoding="utf-8")
    (proj / "toolroom.toml").write_text(
        cfg + '\n[toolroom.stubs]\npython = "typings"\n', encoding="utf-8"
    )
    assert stubs_current(proj) == "no stubs in typings/"
    assert target_stubs_current(proj, "python") == "no stubs in typings/"
    count, out_rel, problem = check_target_stubs(proj, "python")
    assert count == 0 and out_rel == "typings" and "MISSING" in problem

    # Missing lock file.
    missing_lock = proj / "missing.lock"
    assert "not found" in check_stubs(proj, home=home, lock_path=missing_lock)["python"]
    assert stubs_current(proj, lock_path=missing_lock) == ""

    # Before generating: check_stubs reports missing files.
    missing_msg = check_stubs(proj, home=home)["python"]
    assert "missing typings/livery/tools_stubs/handles.pyi" in missing_msg

    # Generate and verify healthy standing fast-path.
    write_stubs(proj, home=home)
    assert check_stubs(proj, home=home) == {"python": ""}
    assert stubs_current(proj) == ""
    assert target_stubs_current(proj, "python") == ""
    assert check_target_stubs(proj, "python") == (1, "typings", "")

    # Drift a stub file and add an unexpected file.
    ruff_stub = proj / "typings" / "livery" / "tools_stubs" / "stubs" / "ruff.pyi"
    ruff_stub.write_text("# drifted\n", encoding="utf-8")
    extra_stub = proj / "typings" / "livery" / "tools_stubs" / "stubs" / "extra.pyi"
    extra_stub.write_text("# extra\n", encoding="utf-8")
    drifted = check_stubs(proj, home=home)["python"]
    assert "drifted" in drifted and "unexpected" in drifted

    # Restore valid state, then break standing check via deleted written file.
    extra_stub.unlink()
    write_stubs(proj, home=home)
    handles = proj / "typings" / "livery" / "tools_stubs" / "handles.pyi"
    handles.unlink()
    assert "missing" in check_stubs(proj, home=home)["python"]
    write_stubs(proj, home=home)

    # Check lock with no tools on this host returns "".
    Lock(("windows-arm64",), {"ruff": Locked("0.16.0", on=("windows-arm64",))}).save(
        proj / "other.lock"
    )
    assert stubs_current(proj, lock_path=proj / "other.lock") == ""
    assert target_stubs_current(proj, "python", default_dir="..") == ""

    # Empty lock returns healthy empty handles check.
    Lock((HERE,), {}).save(proj / "empty.lock")
    assert write_stubs(proj, home=home, lock_path=proj / "empty.lock")[0].written == ()
    assert check_stubs(proj, home=home, lock_path=proj / "empty.lock") == {"python": ""}
    assert target_stubs_current(proj, "python") == ""

    # Disabled via "" and index="" and unreadable table/lock.
    (proj / "toolroom.toml").write_text(
        '[toolroom]\nindex = ""\n[toolroom.stubs]\npython = "typings"\n',
        encoding="utf-8",
    )
    assert check_target_stubs(proj, "python") == (0, "", "")
    (proj / "toolroom.toml").write_text(
        '[toolroom]\n[toolroom.stubs]\npython = ""\n', encoding="utf-8"
    )
    assert check_target_stubs(proj, "python") == (0, "", "")
    assert target_stubs_current(proj, "python") == ""
    (proj / "toolroom.toml").write_text("[broken\n", encoding="utf-8")
    assert check_target_stubs(proj, "python") == (0, "", "")
    assert stubs_current(proj) == ""
    assert target_stubs_current(proj, "python") == ""

    # Default_dir fallback and bad default_dir / missing or corrupt lock.
    (proj / "toolroom.toml").write_text("[toolroom]\n", encoding="utf-8")
    assert check_target_stubs(proj, "python", default_dir="..") == (0, "", "")
    assert target_stubs_current(proj, "python", default_dir="..") == ""
    (proj / LOCK_FILE).unlink()
    assert check_target_stubs(proj, "python") == (0, "", "")
    assert target_stubs_current(proj, "python") == ""
    (proj / LOCK_FILE).write_text("[bad\n", encoding="utf-8")
    assert check_target_stubs(proj, "python") == (0, "", "")
    assert target_stubs_current(proj, "python") == ""


def test_stubs_cli_add_check_remove_and_error_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    home_dir = tmp_path / "home"

    # Bare and --check with nothing configured exit 0 with hint.
    assert _cli.main(["--home", str(home_dir), "stubs", str(empty_dir)]) == 0
    assert "--add=python" in capsys.readouterr().out
    assert _cli.main(["--home", str(home_dir), "stubs", str(empty_dir), "--check"]) == 0
    assert "--add=python" in capsys.readouterr().out

    # --remove when no config exists skips TOML creation cleanly.
    assert (
        _cli.main(["--home", str(home_dir), "stubs", str(empty_dir), "--remove=python"])
        == 0
    )
    assert "removed" in capsys.readouterr().out
    assert not (empty_dir / "toolroom.toml").exists()

    # --check combined with --add/--remove/--restub refuses.
    assert (
        _cli.main(
            [
                "--home",
                str(home_dir),
                "stubs",
                str(empty_dir),
                "--check",
                "--add=python",
            ]
        )
        == 1
    )
    assert "cannot be combined" in capsys.readouterr().err

    # Unknown target on --add and --remove refuses.
    assert (
        _cli.main(["--home", str(home_dir), "stubs", str(empty_dir), "--add=rust"]) == 1
    )
    assert "unknown stub target" in capsys.readouterr().err
    assert (
        _cli.main(["--home", str(home_dir), "stubs", str(empty_dir), "--remove=rust"])
        == 1
    )
    assert "unknown stub target" in capsys.readouterr().err

    # --add creates toolroom.toml when none exists.
    assert (
        _cli.main(["--home", str(home_dir), "stubs", str(empty_dir), "--add=python"])
        == 0
    )
    capsys.readouterr()
    assert (empty_dir / "toolroom.toml").is_file()
    assert 'python = "typings"' in (empty_dir / "toolroom.toml").read_text(
        encoding="utf-8"
    )

    # Full project: --add=python:custom/stubs, --check ok, drift -> --check fails, --remove.
    proj, _, home2 = _make_ruff_project(tmp_path / "full")
    assert (
        _cli.main(
            [
                "--home",
                str(home2),
                "stubs",
                str(proj),
                "--add=python:custom/stubs",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "stubs python (custom/stubs/): 1 stub(s), wrote 1" in out
    assert _cli.main(["--home", str(home2), "stubs", str(proj), "--check"]) == 0
    assert "python (custom/stubs/): ok" in capsys.readouterr().out

    (
        proj / "custom" / "stubs" / "livery" / "tools_stubs" / "stubs" / "ruff.pyi"
    ).write_text("# bad\n", encoding="utf-8")
    assert _cli.main(["--home", str(home2), "stubs", str(proj), "--check"]) == 1
    assert "drifted" in capsys.readouterr().out

    # Remove python: removes managed files and receipt; prints removal summary.
    assert _cli.main(["--home", str(home2), "stubs", str(proj), "--remove=python"]) == 0
    assert "removed" in capsys.readouterr().out
    assert not (proj / "custom" / "stubs").exists()
    assert "[toolroom.stubs]" not in (proj / "toolroom.toml").read_text(
        encoding="utf-8"
    )

    # Add then remove when another target was skipped/removed & verify CSV parsing.
    assert _cli._parse_add_targets(["python:gen/py,python:typings"]) == {
        "python": "typings"
    }
    assert _cli._parse_remove_targets(["python,python"]) == ["python"]
    assert _cli._format_stubbed_lines(
        [Stubbed("python", "typings", ("ruff",), (), {"bad": "clash"}, ("old.pyi",))]
    ) == [
        "stubs python (typings/): 1 stub(s), wrote 1, removed 1",
        "  stubs python: bad: clash",
    ]

    # Running --add with the exact same path avoids rewriting, and --remove with
    # another active target prints the removal note beside the active target line.
    assert (
        _cli.main(
            [
                "--home",
                str(home2),
                "stubs",
                str(proj),
                "--add=python:typings",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        _cli.main(
            [
                "--home",
                str(home2),
                "stubs",
                str(proj),
                "--add=python:typings",
            ]
        )
        == 0
    )
    capsys.readouterr()
    orig_parse_remove = _cli._parse_remove_targets
    monkeypatch.setattr(_cli, "_parse_remove_targets", lambda vals: ["rust"])
    orig_patch = patch_stub_targets_toml
    monkeypatch.setattr(
        _cli, "patch_stub_targets_toml", lambda text, *, add=None, remove=(): text
    )
    assert (
        _cli.main(
            [
                "--home",
                str(home2),
                "stubs",
                str(proj),
                "--remove=rust",
            ]
        )
        == 0
    )
    rem_out = capsys.readouterr().out
    assert "stubs rust: removed" in rem_out and "stubs python (typings/):" in rem_out
    monkeypatch.setattr(_cli, "_parse_remove_targets", orig_parse_remove)
    monkeypatch.setattr(_cli, "patch_stub_targets_toml", orig_patch)


def test_patch_toml_and_safe_path_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No-op patch validates and returns unchanged.
    base = '[toolroom]\nrequires = ["ruff"]\n'
    assert patch_stub_targets_toml(base) == base

    # Invalid TOML, unknown targets, overlap.
    with pytest.raises(TableError) as c_toml:
        patch_stub_targets_toml("[broken")
    assert c_toml.value.code == "invalid_toml"
    with pytest.raises(TableError) as c_add:
        patch_stub_targets_toml("", add={"rust": "out"})
    assert c_add.value.code == "unknown_stub_target"
    with pytest.raises(TableError) as c_rm:
        patch_stub_targets_toml("", remove=["rust"])
    assert c_rm.value.code == "unknown_stub_target"
    with pytest.raises(TableError) as c_both:
        patch_stub_targets_toml("", add={"python": "typings"}, remove=["python"])
    assert c_both.value.code == "conflicting_stub_patch"

    # Remove on file without [toolroom] or [toolroom.stubs].
    assert (
        patch_stub_targets_toml("[other]\nk = 1\n", remove=["python"])
        == "[other]\nk = 1\n"
    )
    # Remove inside [toolroom] without stubs key.
    assert patch_stub_targets_toml(base, remove=["python"]) == base

    # Section with comment preserved while removing last key.
    with_comment = (
        '[toolroom.stubs]\n# note\npython = "typings"\n\n\n\n[other]\nk = 1\n'
    )
    patched = patch_stub_targets_toml(with_comment, remove=["python"])
    assert "[toolroom.stubs]" not in patched
    assert "# note" in patched
    assert "\n\n\n" not in patched

    # Preserve unrelated key in [toolroom.stubs] (simulate via monkeypatch or quoted key).
    with pytest.raises(TableError) as c_inline:
        patch_stub_targets_toml(
            '[toolroom]\nstubs = "typings"\n', add={"python": "typings"}
        )
    assert c_inline.value.code == "invalid_toml"

    # Inline table with quoted string and single quotes + escaped quote.
    inline = """[toolroom]\nstubs = { 'python' = "a\\"b,c" } # tail\n"""
    assert """'python' = "typings" """.strip() in patch_stub_targets_toml(
        inline, add={"python": "typings"}
    )
    with pytest.raises(TableError) as c_bad_inline:
        _stubs._patch_inline_stubs("stubs = { broken }", {"python": "typings"}, set())
    assert c_bad_inline.value.code == "invalid_toml"

    # Inline comment inside double/single quotes with backslash escape.
    assert _stubs._split_inline_comment('"a\\"#b" # c') == ('"a\\"#b"', " # c")
    assert _stubs._split_inline_comment("'a#b' # c") == ("'a#b'", " # c")
    assert _stubs._split_inline_comment('"plain"') == ('"plain"', "")

    # Safe path checks.
    assert _stubs._safe_project_path(tmp_path, "") is None
    assert _stubs._safe_project_path(tmp_path, "/etc/passwd") is None
    assert _stubs._safe_project_path(tmp_path, "C:\\win") is None
    assert _stubs._safe_project_path(tmp_path, "../escape") is None
    assert _stubs._safe_project_path(tmp_path, ".") is None
    assert _stubs._safe_project_path(tmp_path, "sub/file.pyi") == (
        tmp_path.resolve() / "sub" / "file.pyi"
    )

    # Corrupt receipt doc falls back to fresh schema=1 doc.
    meta = Env.for_project(tmp_path).stubs_meta_path
    meta.parent.mkdir(parents=True)
    meta.write_text("{corrupt", encoding="utf-8")
    assert _stubs._read_receipt_doc(tmp_path) == {"schema": STUBS_SCHEMA, "targets": {}}
    meta.write_text('{"schema": 99, "targets": {}}', encoding="utf-8")
    assert _stubs._read_receipt_doc(tmp_path) == {"schema": STUBS_SCHEMA, "targets": {}}

    # _remove_managed_files skips non-strings and unsafe/missing paths.
    assert (
        _stubs._remove_managed_files(
            tmp_path, "typings", [123, "../nope", "missing.pyi"], target="python"
        )
        == ()
    )

    # _target_standing edge cases.
    assert (
        _stubs._target_standing(
            {"targets": {}}, tmp_path, "python", "typings", "m", "d", []
        )
        is None
    )
    assert (
        _stubs._target_standing(
            {"targets": {"python": "bad"}},
            tmp_path,
            "python",
            "typings",
            "m",
            "d",
            ["ruff"],
        )
        is None
    )
    assert (
        _stubs._target_standing(
            {"targets": {"python": {"out": "other"}}},
            tmp_path,
            "python",
            "typings",
            "m",
            "d",
            ["ruff"],
        )
        is None
    )
    assert (
        _stubs._target_standing(
            {"targets": {"python": {"out": "typings", "source": "x", "lock": "y"}}},
            tmp_path,
            "python",
            "typings",
            "m",
            "d",
            ["ruff"],
        )
        is None
    )
    assert (
        _stubs._target_standing(
            {
                "targets": {
                    "python": {
                        "out": "typings",
                        "source": "m",
                        "lock": "d",
                        "locked": ["a"],
                        "tools": ["a"],
                    }
                }
            },
            tmp_path,
            "python",
            "typings",
            "m",
            "d",
            ["ruff"],
        )
        is None
    )
    assert (
        _stubs._target_standing(
            {
                "targets": {
                    "python": {
                        "out": "typings",
                        "source": "m",
                        "lock": "d",
                        "locked": ["ruff"],
                        "tools": ["ruff"],
                        "written": [1],
                    }
                }
            },
            tmp_path,
            "python",
            "typings",
            "m",
            "d",
            ["ruff"],
        )
        is None
    )
    # Extra .pyi on disk breaks standing cache.
    stubs_dir = tmp_path / "typings" / "livery" / "tools_stubs" / "stubs"
    stubs_dir.mkdir(parents=True)
    ruff_f = stubs_dir / "ruff.pyi"
    ruff_f.write_text("", encoding="utf-8")
    (stubs_dir / "other.pyi").write_text("", encoding="utf-8")
    assert (
        _stubs._target_standing(
            {
                "targets": {
                    "python": {
                        "out": "typings",
                        "source": "m",
                        "lock": "d",
                        "locked": ["ruff"],
                        "tools": ["ruff"],
                        "written": ["typings/livery/tools_stubs/stubs/ruff.pyi"],
                    }
                }
            },
            tmp_path,
            "python",
            "typings",
            "m",
            "d",
            ["ruff"],
        )
        is None
    )

    # _validate_patched_toml catches invalid TOML and non-table [toolroom].
    with pytest.raises(TableError) as c_pat:
        _stubs._validate_patched_toml("[bad")
    assert c_pat.value.code == "invalid_toml"
    with pytest.raises(TableError) as c_tbl:
        _stubs._validate_patched_toml('toolroom = "nope"\n')
    assert c_tbl.value.code == "invalid_type"

    # Additional branch coverage for helper edge cases:
    # 1. _remove_managed_files with legacy dir left under out_rel.
    legacy_root = tmp_path / "legacy_out"
    (legacy_root / "livery" / "toolroom").mkdir(parents=True)
    (legacy_root / "livery" / "toolroom" / "x.pyi").write_text("", encoding="utf-8")
    (legacy_root / "keep.txt").write_text("stay", encoding="utf-8")
    assert (
        _stubs._remove_managed_files(tmp_path, "legacy_out", [], target="python") == ()
    )
    assert not (legacy_root / "livery").exists()
    assert (legacy_root / "keep.txt").is_file()
    # Non-python target and unsafe old_out skip stop_at pruning cleanly.
    other_file = tmp_path / "other_out" / "a.txt"
    other_file.parent.mkdir(parents=True)
    other_file.write_text("x", encoding="utf-8")
    assert _stubs._remove_managed_files(
        tmp_path, "..", ["other_out/a.txt"], target="rust"
    ) == ("other_out/a.txt",)
    # _prune_empty_dirs stops immediately when start is outside stop_at.
    _stubs._prune_empty_dirs(tmp_path / "unrelated", stop_at=tmp_path / "scoped")
    # _prune_empty_dirs exits cleanly when stop_at itself is missing.
    _stubs._prune_empty_dirs(
        tmp_path / "missing_stop", stop_at=tmp_path / "missing_stop"
    )
    # _target_standing for a non-python target returns Stubbed directly.
    rust_file = tmp_path / "gen" / "ruff.rs"
    rust_file.parent.mkdir(parents=True)
    rust_file.write_text("// ok\n", encoding="utf-8")
    assert _stubs._target_standing(
        {
            "targets": {
                "rust": {
                    "out": "gen",
                    "source": "m",
                    "lock": "d",
                    "locked": ["ruff"],
                    "tools": ["ruff"],
                    "written": ["gen/ruff.rs"],
                }
            }
        },
        tmp_path,
        "rust",
        "gen",
        "m",
        "d",
        ["ruff"],
    ) == Stubbed("rust", "gen", (), ("ruff",), {}, ())
    # _split_inline_items handles multiple items, trailing commas, and empty body.
    assert _stubs._split_inline_items("a = \"1\", , b = '2', ") == [
        'a = "1"',
        "b = '2'",
    ]
    assert _stubs._split_inline_items("   ") == []
    # _patch_inline_stubs preserves unrelated keys and appends new keys.
    assert (
        _stubs._patch_inline_stubs(
            'stubs = { other = "keep" }', {"python": "typings"}, set()
        )
        == 'stubs = { other = "keep", python = "typings" }'
    )
    assert (
        _stubs._patch_inline_stubs(
            'stubs = { python = "old" }', {"python": "new"}, set()
        )
        == 'stubs = { python = "new" }'
    )
    # _collapse_excess_blanks keeps a single blank line and drops further ones.
    assert _stubs._collapse_excess_blanks(["a", "", "", "", "b"]) == ["a", "", "b"]
    # patch_stub_targets_toml: inserting [toolroom.stubs] before non-blank next section,
    # trailing blanks without [toolroom], appending missing key to [toolroom.stubs],
    # and preserving sibling key inside [toolroom.stubs].
    inserted = patch_stub_targets_toml(
        "[toolroom]\nrequires = []\n[other]\nk = 1\n", add={"python": "typings"}
    )
    assert '[toolroom.stubs]\npython = "typings"\n\n[other]\n' in inserted
    trailing = patch_stub_targets_toml(
        '[project]\nname = "x"\n\n\n', add={"python": "typings"}
    )
    assert trailing == '[project]\nname = "x"\n\n[toolroom.stubs]\npython = "typings"\n'
    appended = patch_stub_targets_toml(
        "[toolroom.stubs]\n\n", add={"python": "typings"}
    )
    assert appended == '[toolroom.stubs]\npython = "typings"\n'
    appended_with_comment = patch_stub_targets_toml(
        "[toolroom.stubs]\n# keep\n\n", add={"python": "typings"}
    )
    assert appended_with_comment == '[toolroom.stubs]\n# keep\npython = "typings"\n'
    # Preserve sibling key in [toolroom.stubs] when updating another target.
    monkeypatch.setattr(_stubs, "KNOWN_STUB_TARGETS", ("python", "rust"))
    monkeypatch.setattr(
        _stubs, "validate_table", lambda table, *, where="": dict(table)
    )
    kept_sibling = patch_stub_targets_toml(
        '[toolroom.stubs]\nrust = "gen/rs"\npython = "typings"\n',
        add={"python": "custom"},
    )
    assert kept_sibling == '[toolroom.stubs]\nrust = "gen/rs"\npython = "custom"\n'
    monkeypatch.undo()
    # stubs_current with corrupt lock file returns "".
    bad_lock_dir = tmp_path / "bad_lock_proj"
    bad_lock_dir.mkdir()
    (bad_lock_dir / "toolroom.toml").write_text(
        '[toolroom.stubs]\npython = "typings"\n', encoding="utf-8"
    )
    (bad_lock_dir / LOCK_FILE).write_text("[bad\n", encoding="utf-8")
    assert stubs_current(bad_lock_dir) == ""


def _find_typechecker(name: str) -> str | None:
    found = shutil.which(name)
    if found is not None:
        return found
    for root in (REPO_ROOT, REPO_ROOT.parent.parent.parent):
        for rel in (f".venv/bin/{name}", f".toolroom/bin/{name}"):
            candidate = root / rel
            if candidate.is_file():
                return str(candidate)
    return None


def test_wheel_install_stubs_lifecycle_and_typecheckers(tmp_path: Path) -> None:
    """Install built wheels into a fresh venv and exercise `toolroom stubs`."""
    packages_dir = REPO_ROOT / "packages"
    for pkg in ("strongroom", "toolroom", "tools"):
        if not (packages_dir / pkg / "pyproject.toml").is_file():
            pytest.skip("requires monorepo source tree")
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("requires uv on PATH")

    dist = tmp_path / "dist"
    dist.mkdir()
    for pkg in ("strongroom", "toolroom", "tools"):
        subprocess.run(
            [uv, "build", "--wheel", "--out-dir", str(dist), str(packages_dir / pkg)],
            check=True,
            capture_output=True,
            text=True,
        )

    venv = tmp_path / "venv"
    subprocess.run(
        [uv, "venv", "--python", sys.executable, str(venv)],
        check=True,
        capture_output=True,
        text=True,
    )
    venv_python = (
        venv / "Scripts" / "python.exe"
        if sys.platform == "win32"
        else venv / "bin" / "python"
    )
    wheels = [str(p) for p in sorted(dist.glob("*.whl"), key=lambda p: p.as_posix())]
    installed = subprocess.run(
        [uv, "pip", "install", "--python", str(venv_python), "--offline", *wheels],
        check=False,
        capture_output=True,
        text=True,
    )
    if installed.returncode != 0:
        subprocess.run(
            [uv, "pip", "install", "--python", str(venv_python), *wheels],
            check=True,
            capture_output=True,
            text=True,
        )

    toolroom_bin = (
        venv / "Scripts" / "toolroom.exe"
        if sys.platform == "win32"
        else venv / "bin" / "toolroom"
    )
    proj, _, home_dir = _make_ruff_project(tmp_path / "wheel-proj")

    add_res = subprocess.run(
        [
            str(toolroom_bin),
            "--home",
            str(home_dir),
            "stubs",
            str(proj),
            "--add=python",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "wrote 1" in add_res.stdout
    check_res = subprocess.run(
        [str(toolroom_bin), "--home", str(home_dir), "stubs", str(proj), "--check"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "python (typings/): ok" in check_res.stdout

    # Run all available typecheckers against valid and invalid usage of generated stubs.
    good = proj / "good.py"
    good.write_text(
        "from livery.tools import Tool, ruff\n"
        "t: Tool = ruff\n"
        'r = ruff.check("a.py", fix=True)\n'
        "print(t, r)\n",
        encoding="utf-8",
    )
    bad = proj / "bad.py"
    bad.write_text(
        "from livery.tools import ruff\nruff.check(fix=123)\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["MYPYPATH"] = str(proj / "typings")

    for checker in ("mypy", "basedpyright", "pyrefly", "ty"):
        exe = _find_typechecker(checker)
        if exe is None:
            continue
        if checker == "mypy":
            good_cmd = [exe, "--python-executable", str(venv_python), str(good)]
            bad_cmd = [exe, "--python-executable", str(venv_python), str(bad)]
        elif checker == "basedpyright":
            good_cmd = [
                exe,
                "--pythonpath",
                str(venv_python),
                str(good),
            ]
            bad_cmd = [
                exe,
                "--pythonpath",
                str(venv_python),
                str(bad),
            ]
        elif checker == "pyrefly":
            good_cmd = [
                exe,
                "check",
                "--preset=default",
                "--python-interpreter-path",
                str(venv_python),
                "--search-path",
                str(proj / "typings"),
                str(good),
            ]
            bad_cmd = [
                exe,
                "check",
                "--preset=default",
                "--python-interpreter-path",
                str(venv_python),
                "--search-path",
                str(proj / "typings"),
                str(bad),
            ]
        else:  # ty
            good_cmd = [
                exe,
                "check",
                "--python",
                str(venv_python),
                "--extra-search-path",
                str(proj / "typings"),
                str(good),
            ]
            bad_cmd = [
                exe,
                "check",
                "--python",
                str(venv_python),
                "--extra-search-path",
                str(proj / "typings"),
                str(bad),
            ]
        ok_proc = subprocess.run(
            good_cmd, cwd=proj, env=env, capture_output=True, text=True, check=False
        )
        assert ok_proc.returncode == 0, (
            f"{checker} good failed:\n{ok_proc.stdout}\n{ok_proc.stderr}"
        )
        bad_proc = subprocess.run(
            bad_cmd, cwd=proj, env=env, capture_output=True, text=True, check=False
        )
        assert bad_proc.returncode != 0, (
            f"{checker} bad unexpectedly passed:\n{bad_proc.stdout}"
        )

    remove_res = subprocess.run(
        [
            str(toolroom_bin),
            "--home",
            str(home_dir),
            "stubs",
            str(proj),
            "--remove=python",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "removed" in remove_res.stdout
    assert not (proj / "typings").exists()
