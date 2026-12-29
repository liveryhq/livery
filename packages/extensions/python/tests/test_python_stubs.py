"""Python stub generation under `typings/`: refusals, writing, hooks, isolation."""

from __future__ import annotations

import json
import platform
from pathlib import Path
from typing import Any

import pytest

from livery.extensions.python import _stubs
from livery.footman import Failed
from livery.strongroom import Entry, MissingObject, Store, Tree, cbor
from livery.toolroom import (
    LOCK_FILE,
    Artifact,
    Catalogue,
    CatalogueError,
    Layout,
    Lock,
    Locked,
    Record,
    RecordDelta,
    Surface,
    host_key,
)
from livery.workshop import _env_tasks, _sync, _tool_tasks, _tools

GATED = ("linux-x64", "macos-arm64", "windows-x64")
HERE = host_key(platform.system(), platform.machine())
THREE = GATED if HERE in GATED else (*GATED, HERE)


@pytest.fixture(autouse=True)
def _lock_for_this_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_tools, "DEFAULT_HOSTS", THREE)
    monkeypatch.setattr(
        _tools,
        "resolve_graph",
        lambda *args, **kwargs: (None, "the suite writes no graphs"),
    )


def _read(*versions: str) -> tuple[RecordDelta, ...]:
    first = Surface(
        ("Linux",),
        1,
        "A tool.",
        {
            "": {
                "help": "",
                "wraps": False,
                "positional": "any",
                "lead": "",
                "options": {},
            }
        },
    )
    return tuple(
        RecordDelta(n, v, "", surface=first if n == 1 else Surface(("Linux",), 1))
        for n, v in enumerate(versions, start=1)
    )


def _runtime_record(name: str, version: str = "1.0.0") -> Record:
    return Record(
        name,
        kind="download",
        hosts=THREE,
        layout=Layout(entry_points=(name,), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                version,
                "",
                {
                    h: Artifact(f"https://x.test/{name}/{h}.tgz", "0" * 64)
                    for h in THREE
                },
                surface=_read(version)[0].surface,
            ),
        ),
    )


def _save_runtimes(records_dir: Path) -> None:
    for name in ("python", "uv"):
        _runtime_record(name).save(records_dir)


def _index(
    root: Path, tools: dict[str, tuple[str, ...]], read: dict[str, tuple[str, ...]]
) -> Path:
    """An index directory listing *tools* with their versions."""
    index = root / "index"
    store = Store.create(index)
    pointer: dict[str, dict[str, Any]] = {}

    def blob(name: str, value: cbor.Value) -> Entry:
        data = cbor.encode(value)
        return Entry(name, "blob", store.put(data), len(data))

    for name in ("python", "uv"):
        if name not in tools:
            from livery.toolroom import resolve

            rt = _runtime_record(name)
            core_doc = {
                "tool": rt.to_json(),
                "versions": [
                    {
                        "version": "1.0.0",
                        "date": "",
                        "hosts": {h: resolve(rt, "1.0.0", h).to_json() for h in THREE},
                    }
                ],
            }
            parts = [
                blob(
                    "observation",
                    {
                        "date": "",
                        "help": "A tool.",
                        "platforms": ["Linux"],
                        "extractor": 1,
                        "absent": {},
                    },
                ),
                blob(
                    "surface",
                    {
                        "": {
                            "help": "",
                            "wraps": False,
                            "positional": "any",
                            "lead": "",
                            "options": {},
                        }
                    },
                ),
            ]
            data = Tree.of(parts).encode()
            sdata = Tree.of(
                [Entry("1.0.0", "tree", store.put(data), len(data))]
            ).encode()
            pointer[name] = {
                "core": str(store.put(cbor.encode(core_doc))),
                "record": "x",
                "surface": str(store.put(sdata)),
            }

    for name, versions in tools.items():
        record = Record(name, kind="pypi", deltas=_read(*versions))
        core_doc = {
            "tool": record.to_json(),
            "versions": [{"version": v, "date": ""} for v in versions],
        }
        entry: dict[str, str] = {
            "core": str(store.put(cbor.encode(core_doc))),
            "record": "x",
        }
        surface_entries: list[Entry] = []
        for version in versions:
            if version in read.get(name, ()):
                parts = [
                    blob(
                        "observation",
                        {
                            "date": "",
                            "help": "A tool.",
                            "platforms": ["Linux"],
                            "extractor": 1,
                            "absent": {},
                        },
                    ),
                    blob(
                        "surface",
                        {
                            "": {
                                "help": "",
                                "wraps": False,
                                "positional": "any",
                                "lead": "",
                                "options": {},
                            }
                        },
                    ),
                ]
                data = Tree.of(parts).encode()
                surface_entries.append(
                    Entry(version, "tree", store.put(data), len(data))
                )
        if surface_entries:
            sdata = Tree.of(surface_entries).encode()
            entry["surface"] = str(store.put(sdata))
        pointer[name] = entry
    from livery.toolroom import encode_envelope, encode_pointer_payload

    (index / "pointer.cbor").write_bytes(
        encode_envelope(
            encode_pointer_payload(
                tools={
                    name: {**entry, "record": b"\x00" * 32}
                    for name, entry in pointer.items()
                },
                version=1,
            )
        )
    )
    return index


def _workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    contract: str,
    *,
    python_member: bool = True,
) -> Path:
    root = tmp_path / "ws"
    (root / "packages" / "member").mkdir(parents=True)
    member_contract = "" if python_member else 'name = "acme-member"\n'
    if member_contract:
        (root / "packages" / "member" / "workshop.toml").write_text(member_contract)
    (root / "packages" / "member" / "pyproject.toml").write_text(
        '[project]\nname = "acme-member"\n'
    )
    (root / "workshop.toml").write_text(
        contract.replace("[workspace]\n", '[workspace]\nextensions = ["python"]\n', 1)
        if python_member and "extensions =" not in contract
        else contract
    )
    monkeypatch.setattr("livery.workshop._tools.base_requirements", tuple)
    monkeypatch.setattr(
        "livery.workshop._extensions.workspace_root", lambda start=None: root
    )
    monkeypatch.setattr("livery.footman._context.data_dir", lambda: tmp_path / "data")
    return root


def test_a_records_source_renders_and_a_version_never_read_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The authoring site's own records render like an index."""
    root = _workspace(
        tmp_path,
        monkeypatch,
        '[workspace]\n\n[toolroom]\nindex = "records"\nrequires = ["ruff"]\n',
    )
    _save_runtimes(root / "records")
    Record("ruff", kind="pypi", deltas=_read("1.0.0")).save(root / "records")
    _tools.write_lock(root)
    made = _stubs.write_stubs(root)
    assert made.written == ("python", "ruff", "uv") and made.skipped == {}
    text = (_stubs.stubs_dir(root) / "ruff.pyi").read_text()
    assert "# Read from ruff 1.0.0 on Linux." in text
    assert "class Ruff(ToolBase[_R]):" in text
    Lock(THREE, {"ruff": Locked("9.9.9", {})}).save(_tools.lock_path(root))
    made = _stubs.write_stubs(root)
    assert made.written == () and made.removed == (
        "typings/livery/tools_stubs/stubs/python.pyi",
        "typings/livery/tools_stubs/stubs/ruff.pyi",
        "typings/livery/tools_stubs/stubs/uv.pyi",
    )
    assert made.skipped == {
        "ruff": "ruff 9.9.9: never read; the versions read are 1.0.0"
    }


def test_the_stubs_are_written_for_the_locked_tools_at_their_locked_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(
        tmp_path,
        monkeypatch,
        '[workspace]\n\n[toolroom]\nindex = "index"\nrequires = ["ruff", "bare"]\n',
    )
    _index(
        root,
        {"ruff": ("1.0.0", "1.1.0"), "ty": ("0.1.0",), "bare": ("2.0.0",)},
        {"ruff": ("1.0.0", "1.1.0"), "ty": ("0.1.0",)},
    )
    stubs = _stubs.stubs_dir(root)
    stubs.mkdir(parents=True)
    (stubs / "gone.pyi").write_text("class Gone: ...\n")
    inside = _stubs.typings_dir(root) / "livery" / "toolroom" / "tools"
    inside.mkdir(parents=True)
    (inside / "stale.pyi").write_text("")
    Lock(THREE, {"ruff": Locked("1.0.0", {})}).save(_tools.lock_path(root))
    assert _tools.write_lock(root).tools["ruff"].version == "1.0.0"
    made = _stubs.write_stubs(root)
    assert made.written == ("python", "ruff", "uv") and made.kept == ()
    assert made.removed == ("typings/livery/tools_stubs/stubs/gone.pyi",)
    assert made.skipped["bare"].endswith("bare 2.0.0: the version was never read")
    text = (stubs / "ruff.pyi").read_text()
    assert "# Read from ruff 1.0.0 on Linux." in text
    assert "class Ruff(ToolBase[_R]):" in text
    assert not (stubs / "ty.pyi").exists()
    assert (stubs / "__init__.pyi").read_text() == ""
    assert _stubs.handles_path(root).read_text() == (
        "# Rendered by `fm toolroom.restub`: the handles this workspace\n"
        "# locks. Do not edit by hand.\n"
        "from livery.tools import Result\n"
        "from livery.tools_stubs.stubs.python import Python as Python\n"
        "from livery.tools_stubs.stubs.ruff import Ruff as Ruff\n"
        "from livery.tools_stubs.stubs.uv import Uv as Uv\n"
        "\n"
        "python: Python[Result]\n"
        "ruff: Ruff[Result]\n"
        "uv: Uv[Result]\n"
    )
    assert sorted(p.name for p in _stubs.typings_dir(root).rglob("*.pyi")) == [
        "__init__.pyi",
        "handles.pyi",
        "python.pyi",
        "ruff.pyi",
        "uv.pyi",
    ]
    assert not _stubs.typings_dir(root).joinpath("livery", "toolroom").exists()
    assert _stubs.stubs_present(root) == 3
    again = _stubs.write_stubs(root)
    assert again.written == () and again.kept == ("python", "ruff", "uv")
    assert _stubs.stub_lines(root) == [
        "  stubs: 3 in typings/",
        "  stubs: bare: " + made.skipped["bare"],
    ]

    # A locked tool with no stub is named on every write: the receipt never
    # answers for this lock, so the catalogue is read again.
    receipt_path = root / ".toolroom" / "stubs.json"
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["schema"] == 1
    assert receipt["targets"]["python"]["out"] == "typings"
    reads: list[Path] = []
    real_from_table = Catalogue.from_table

    @classmethod  # type: ignore[misc]
    def counted(cls: type[Catalogue], r: Path, *args: Any, **kwargs: Any) -> Catalogue:
        reads.append(r)
        return real_from_table(r, *args, **kwargs)

    monkeypatch.setattr(Catalogue, "from_table", counted)
    assert _stubs.write_stubs(root).kept == ("python", "ruff", "uv") and reads
    # Without a lock nothing is written, and the stale stub goes.
    _tools.lock_path(root).unlink()
    none = _stubs.write_stubs(root)
    assert none.written == () and none.removed == (
        "typings/livery/tools_stubs/stubs/python.pyi",
        "typings/livery/tools_stubs/stubs/ruff.pyi",
        "typings/livery/tools_stubs/stubs/uv.pyi",
    )
    assert _stubs.handles_path(root).read_text().endswith("import Result\n\n")


def test_the_lock_verbs_and_sync_write_the_stubs_and_env_check_counts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _workspace(
        tmp_path,
        monkeypatch,
        '[workspace]\n\n[toolroom]\nindex = "index"\nrequires = ["ruff"]\n',
    )
    _index(root, {"ruff": ("1.0.0",)}, {"ruff": ("1.0.0",)})
    monkeypatch.setattr(
        "livery.workshop._env_tasks.shutil.which", lambda tool: "/x/" + tool
    )
    monkeypatch.setattr("livery.workshop._env_tasks._uv_drift", lambda root: "")
    monkeypatch.setattr(_tools, "materialise", lambda root, names=(), **kw: ())
    assert _env_tasks.env_check() == 1
    out = capsys.readouterr().out
    assert "ruff: MISSING (no receipt" in out
    assert "not locked; run `fm toolroom.lock`" in out
    assert "stubs:" not in out
    _tool_tasks.tools_lock()
    assert "  stubs: 3 in typings/, wrote 3" in capsys.readouterr().out
    _tool_tasks.tools_restub()
    assert capsys.readouterr().out.strip() == "stubs: 3 in typings/"

    # Receipt gate: when lock, mark, and files stand, no catalogue read runs.
    real_from_table = Catalogue.from_table

    @classmethod  # type: ignore[misc]
    def unread(cls: type[Catalogue], *args: object, **kwargs: object) -> Catalogue:
        raise AssertionError("the catalogue was read while nothing had moved")

    monkeypatch.setattr(Catalogue, "from_table", unread)
    again = _stubs.write_stubs(root)
    assert again.written == () and again.kept == ("python", "ruff", "uv")
    # A stub gone from disk is written again through the catalogue.
    monkeypatch.setattr(Catalogue, "from_table", real_from_table)
    (_stubs.stubs_dir(root) / "ruff.pyi").unlink()
    assert _stubs.write_stubs(root).written == ("ruff",)
    _tool_tasks.tools_lock(upgrade_tool=["ruff"])
    assert "  stubs: 3 in typings/" in capsys.readouterr().out
    assert _sync.materialise_tools(root)[-1] == "  stubs: 3 in typings/"
    assert _env_tasks.env_check() == 1
    assert "  stubs: 3 in typings/" in capsys.readouterr().out
    # Removing stubs triggers the env_check missing-stubs message and reconcile check.
    for stub_name in ("python.pyi", "ruff.pyi", "uv.pyi"):
        (_stubs.stubs_dir(root) / stub_name).unlink()
    assert _env_tasks.env_check() == 1
    assert "stubs: MISSING; run `fm toolroom.restub`" in capsys.readouterr().out
    assert _stubs.stubs_current(root) == ""
    import shutil

    shutil.rmtree(_stubs.typings_dir(root))
    assert _stubs.stubs_current(root) == "no stubs in typings/"
    assert _tools.tool_artifacts_current(root) == "no stubs in typings/"


def test_a_non_python_workspace_writes_no_stubs_and_never_asks_for_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A workspace without the python extension generates no Python stubs."""
    root = _workspace(
        tmp_path,
        monkeypatch,
        '[workspace]\n\n[toolroom]\nindex = "index"\nrequires = ["ruff"]\n',
        python_member=False,
    )
    _index(root, {"ruff": ("1.0.0",)}, {"ruff": ("1.0.0",)})
    monkeypatch.setattr(
        "livery.workshop._env_tasks.shutil.which", lambda tool: "/x/" + tool
    )
    monkeypatch.setattr("livery.workshop._env_tasks._uv_drift", lambda root: "")
    monkeypatch.setattr(_tools, "materialise", lambda root, names=(), **kw: ())
    _tool_tasks.tools_lock()
    assert "stubs:" not in capsys.readouterr().out
    assert not (root / "typings").exists()
    assert _sync.materialise_tools(root) == ["  tools: up to date"]
    assert not (root / "typings").exists()
    assert _tools.tool_artifacts_current(root) == ""
    assert _env_tasks.env_check() == 1
    assert "stubs:" not in capsys.readouterr().out


def test_write_stubs_refuses_when_an_index_object_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable index object fails closed instead of leaving a bare stub."""
    root = _workspace(
        tmp_path,
        monkeypatch,
        '[workspace]\n\n[toolroom]\nindex = "index"\nrequires = ["ruff"]\n',
    )
    _index(root, {"ruff": ("1.0.0",)}, {"ruff": ("1.0.0",)})
    _tools.write_lock(root)

    def broken_obs(self: object, name: str, version: str) -> object:
        raise CatalogueError(
            f"{name} {version}: the surface cannot be read",
            code="missing_surface",
        ) from MissingObject("sha256:00")

    monkeypatch.setattr(Catalogue, "observation", broken_obs)
    with pytest.raises(Failed, match="the surface cannot be read"):
        _stubs.write_stubs(root)
    assert not (_stubs.stubs_dir(root) / "ruff.pyi").exists()
    assert not (root / ".toolroom" / "stubs.json").exists()


def test_local_records_layer_over_index_for_lock_stubs_and_refuse_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Configured [toolroom] records layers over index and honours overrides."""
    root = _workspace(
        tmp_path,
        monkeypatch,
        '[workspace]\n\n[toolroom]\nindex = "index"\nrecords = "tools/recs"\n'
        'requires = ["ruff", "acme"]\n',
    )
    _index(root, {"ruff": ("1.0.0",)}, {"ruff": ("1.0.0",)})
    Record("acme", kind="pypi", deltas=_read("2.0.0")).save(root / "tools" / "recs")

    _tools.write_lock(root)
    lock = _tools.current_lock(root)
    assert lock is not None
    assert lock.tools["ruff"].source == "index"
    assert lock.tools["acme"].source == "tools/recs"

    stubbed = _stubs.write_stubs(root)
    assert set(stubbed.written) >= {"ruff", "acme"}
    assert "class Acme" in (_stubs.stubs_dir(root) / "acme.pyi").read_text("utf-8")

    # A collision between the index and [toolroom] records refuses naming both sources.
    Record("ruff", kind="pypi", deltas=_read("9.0.0")).save(root / "tools" / "recs")
    _tools.forget_catalogues()
    with pytest.raises(
        Failed,
        match=(
            r"tool catalogue collision for ruff: present in both index and tools/recs"
        ),
    ):
        _tools.catalogue(root)

    # Listing the tool in [toolroom] overrides lets the local record win.
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n[toolroom]\nindex = "index"\n'
        'records = "tools/recs"\noverrides = ["ruff"]\nrequires = ["ruff", "acme"]\n'
    )
    _tools.forget_catalogues()
    overridden = _tools.catalogue(root)
    assert overridden.listed("ruff").versions == ("9.0.0",)
    assert overridden.source_of("ruff") == "tools/recs"


def test_stubs_helper_edge_cases_and_error_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover every guard branch in `_stubs` for the 100% floor."""
    root = _workspace(
        tmp_path,
        monkeypatch,
        '[workspace]\n\n[toolroom]\nindex = "records"\nrequires = ["ruff"]\n',
    )
    # No stubs dir yet -> 0.
    assert _stubs.stubs_present(root) == 0
    # No lock yet -> stubs_current returns "" and check_stubs returns ([], []).
    assert _stubs.stubs_current(root) == ""
    assert _stubs.check_stubs(root) == ([], [])

    # Unreadable workshop.toml table -> write_stubs fails, check_stubs returns ([], []),
    # typings_dir falls back to root / "typings".
    (root / "workshop.toml").write_text("[toolroom]\nunknown = 1\n")
    with pytest.raises(Failed):
        _stubs.write_stubs(root)
    assert _stubs.check_stubs(root) == ([], [])
    assert _stubs.typings_dir(root) == root / "typings"

    # Empty index -> check_stubs returns ([], []); with no lock write_stubs succeeds.
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n[toolroom]\nindex = ""\n'
    )
    assert _stubs.check_stubs(root) == ([], [])
    assert _stubs.write_stubs(root).written == ()

    # Restore valid config with a data-only download tool (no entry_points) and ruff.
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n[toolroom]\nindex = "records"\n'
        'requires = ["ruff", "data"]\n'
    )
    _save_runtimes(root / "records")
    Record("ruff", kind="pypi", deltas=_read("1.0.0")).save(root / "records")
    Record(
        "data",
        kind="download",
        mode="none",
        hosts=THREE,
        layout=Layout(env={"DATA_DIR": "$package"}),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "",
                {h: Artifact(f"https://x.test/{h}.tgz", "0" * 64) for h in THREE},
            ),
        ),
    ).save(root / "records")
    _tools.write_lock(root)

    # Corrupt lock -> write_stubs fails, check_stubs returns ([], []), stubs_current "".
    (root / LOCK_FILE).write_text("schema = 99\n")
    with pytest.raises(Failed):
        _stubs.write_stubs(root)
    assert _stubs.check_stubs(root) == ([], [])
    assert _stubs.stubs_current(root) == ""

    # Valid lock with data-only download tool skipped cleanly.
    (root / LOCK_FILE).unlink()
    _tools.write_lock(root)
    made = _stubs.write_stubs(root)
    assert made.written == ("python", "ruff", "uv") and "data" not in made.skipped

    # Non-strict stub_lines catches Failed.
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n[toolroom]\nindex = "missing-index"\n'
        'requires = ["ruff"]\n'
    )
    assert _stubs.stub_lines(root, strict=False)[0].startswith("  stubs: not written:")
    with pytest.raises(Failed):
        _stubs.write_stubs(root)

    # stub_lines formats removed tools when lock drops them.
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n[toolroom]\nindex = "records"\n'
        'requires = ["ruff"]\n'
    )
    (root / LOCK_FILE).unlink()
    lines = _stubs.stub_lines(root)
    assert lines == [
        "  stubs: 0 in typings/, removed typings/livery/tools_stubs/stubs/python.pyi, "
        "typings/livery/tools_stubs/stubs/ruff.pyi, "
        "typings/livery/tools_stubs/stubs/uv.pyi"
    ]


def test_python_stubs_custom_directory_and_disabled_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`[toolroom.stubs] python` supports custom paths and disabling via ``""``."""
    root = _workspace(
        tmp_path,
        monkeypatch,
        '[workspace]\n\n[toolroom]\nindex = "records"\nrequires = ["ruff"]\n'
        '\n[toolroom.stubs]\npython = "custom/stubs"\n',
    )
    _save_runtimes(root / "records")
    Record("ruff", kind="pypi", deltas=_read("1.0.0")).save(root / "records")
    _tools.write_lock(root)

    assert _stubs.typings_dir(root) == root / "custom" / "stubs"
    assert _stubs.stub_lines(root) == ["  stubs: 3 in custom/stubs/, wrote 3"]
    assert (_stubs.stubs_dir(root) / "ruff.pyi").is_file()
    assert _stubs.handles_path(root).is_file()
    assert not (root / "typings").exists()
    assert _stubs.stubs_present(root) == 3
    assert _stubs.check_stubs(root) == (["  stubs: 3 in custom/stubs/"], [])
    assert _stubs.stubs_current(root) == ""

    receipt = json.loads((root / ".toolroom" / "stubs.json").read_text("utf-8"))
    assert receipt["schema"] == 1
    assert receipt["targets"]["python"]["out"] == "custom/stubs"

    import shutil

    shutil.rmtree(root / "custom" / "stubs")
    assert _stubs.stubs_current(root) == "no stubs in custom/stubs/"
    ok_lines, problems = _stubs.check_stubs(root)
    assert ok_lines == []
    assert problems == [
        "stubs: MISSING; run `fm toolroom.restub` to write them into custom/stubs/"
    ]

    # Re-write stubs, then disable Python stubs with python = "".
    assert _stubs.write_stubs(root).written == ("python", "ruff", "uv")
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n[toolroom]\nindex = "records"\n'
        'requires = ["ruff"]\n\n[toolroom.stubs]\npython = ""\n'
    )
    assert _stubs.stubs_present(root) == 0
    assert _stubs.typings_dir(root) == root / "typings"
    # First stub_lines removes the stale managed stubs and reports removal.
    removed_lines = _stubs.stub_lines(root)
    assert len(removed_lines) == 1
    assert removed_lines[0].startswith("  stubs: removed ")
    assert "custom/stubs/livery/tools_stubs/stubs/ruff.pyi" in removed_lines[0]
    assert not (root / "custom" / "stubs").exists()
    # Subsequent stub_lines, check_stubs, and stubs_current are quiet.
    assert _stubs.stub_lines(root) == []
    assert _stubs.check_stubs(root) == ([], [])
    assert _stubs.stubs_current(root) == ""


def test_env_tool_stub_falls_back_to_nearest_recorded_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``env = true`` tool ahead of the catalogue uses its nearest read surface."""
    root = tmp_path / "ws"
    root.mkdir()
    _index(
        root,
        tools={"pytest": ("9.1.0", "9.1.1"), "unread_only": ("1.0.0",)},
        read={"pytest": ("9.1.0",), "unread_only": ()},
    )
    (root / "workshop.toml").write_text(
        '[workspace]\nextensions = ["python"]\n\n[toolroom]\nindex = "index"\n'
    )
    monkeypatch.setattr("livery.footman._context.data_dir", lambda: tmp_path / "data")

    # Lock pytest at 9.9.0 (ahead of catalogue, skipping unread 9.1.1 -> 9.1.0)
    # and unread_only at 2.0.0 (no read versions at all -> skipped).
    Lock(
        THREE,
        {
            "pytest": Locked("9.9.0", env=True),
            "unread_only": Locked("2.0.0", env=True),
        },
    ).save(root / LOCK_FILE)
    made = _stubs.write_stubs(root)
    assert made.written == ("pytest",)
    assert "unread_only" in made.skipped
    stub = (_stubs.stubs_dir(root) / "pytest.pyi").read_text(encoding="utf-8")
    assert "Read from pytest 9.1.0" in stub

    # When locked below all recorded versions, nearest-above is used.
    Lock(THREE, {"pytest": Locked("8.0.0", env=True)}).save(root / LOCK_FILE)
    below = _stubs.write_stubs(root)
    assert "pytest" in (*below.written, *below.kept)
