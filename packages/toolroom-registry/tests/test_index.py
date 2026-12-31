"""The published index: the refusals first, then the layout, replay, and reuse."""

from __future__ import annotations

import pathlib
from typing import Any

import pytest

from livery.strongroom import Digest, Entry, ManifestError, Tree, cbor
from livery.toolroom import (
    Artifact,
    Layout,
    Record,
    RecordDelta,
    RecordError,
    resolve,
)
from livery.toolroom_registry import _index, _surfaces
from toolroom_registry_readings import (  # noqa: F401
    history,
    reading,
    repository_records,
    with_flags,
)

SHA = "d8b96221828ad6f97ac7ac0ab7e95872341af763001e8803e8267652c2652620"


def _installable() -> Record:
    """Build a two-version tool: first read and installable, second installable only."""
    read = history("tool", ("1.0.0", "2026-01-01", reading("quiet", "fork"), ["Linux"]))
    return Record(
        "tool",
        description="A tool.",
        kind="download",
        hosts=("linux-x64", "windows-x64"),
        layout=Layout(entry_points=("tool",), paths=(".",)),
        host_layouts={"windows-x64": Layout(entry_points=("tool.exe",))},
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"linux-x64": Artifact("https://x/1/linux.zip", SHA)},
                surface=read.deltas[0].surface,
            ),
            RecordDelta(
                2,
                "1.1.0",
                "2026-02-01",
                {
                    "linux-x64": Artifact("https://x/1.1/linux.zip", SHA),
                    "windows-x64": Artifact("https://x/1.1/win.zip", SHA),
                },
            ),
        ),
    )


def _records(tmp_path: pathlib.Path, *records: Record) -> pathlib.Path:
    root = tmp_path / "records"
    for record in records:
        record.save(root)
    return root


def _tree(store: Any, digest: Digest) -> Tree:
    return Tree.decode(store.read(digest))


def _entry(store: Any, tree: Tree, *path: str) -> Entry:
    """The entry at *path* under *tree*, walking subtrees."""
    found = tree
    for name in path[:-1]:
        entry = next(e for e in found.entries if e.name == name)
        assert isinstance(entry, Entry)
        found = _tree(store, entry.digest)
    last = next(e for e in found.entries if e.name == path[-1])
    assert isinstance(last, Entry)
    return last


def _read(store: Any, tree: Tree, *path: str) -> Any:
    return cbor.decode(store.read(_entry(store, tree, *path).digest))


# --- the refusals ---------------------------------------------------------------


def test_a_record_that_does_not_validate_refuses_the_build(tmp_path):
    root = _records(tmp_path, _installable())
    path = root / "tool.jsonl"
    path.write_text(path.read_text(encoding="utf-8") + "{not json\n", encoding="utf-8")
    with pytest.raises(RecordError, match=r"tool\.jsonl line \d+: not JSON"):
        _index.build(root, tmp_path / "index")
    assert not (tmp_path / "index" / _index.POINTER).exists()


def test_a_pointer_that_is_not_one_is_refused_naming_the_file(tmp_path):
    from livery.strongroom import cbor

    root = _records(tmp_path, _installable())
    into = tmp_path / "index"
    into.mkdir()
    (into / _index.POINTER).write_bytes(b"\xff\x00broken")
    with pytest.raises(ValueError, match=r"pointer\.cbor: malformed CBOR envelope"):
        _index.build(root, into)
    (into / _index.POINTER).write_bytes(
        cbor.encode([cbor.encode({"schema": 99, "role": "pointer", "tools": {}}), []])
    )
    with pytest.raises(ValueError, match=r"expected schema 1"):
        _index.build(root, into)
    (into / _index.POINTER).write_bytes(
        cbor.encode(
            [
                cbor.encode(
                    {
                        "schema": 1,
                        "role": "pointer",
                        "algorithm": "sha256",
                        "tools": [],
                    }
                ),
                [],
            ]
        )
    )
    with pytest.raises(ValueError, match=r"tools must be a CBOR map"):
        _index.build(root, into)
    # ...and from genesis the pointer is not read at all.
    built = _index.build(root, into, from_genesis=True)
    assert built.rebuilt == ("tool",)


def test_a_directory_holding_another_layout_is_refused(tmp_path):
    root = _records(tmp_path, _installable())
    into = tmp_path / "index"
    into.mkdir()
    (into / "strongroom.cbor").write_bytes(b"\xa1flayout\x18\x63")
    with pytest.raises(ManifestError):
        _index.build(root, into)


# --- the layout ------------------------------------------------------------------


def test_a_tool_lands_as_core_blob_and_optional_surface_tree(tmp_path):
    record = _installable()
    root = _records(tmp_path, record)
    built = _index.build(root, tmp_path / "index")
    assert built.rebuilt == ("tool",) and built.reused == () and built.dropped == ()
    store = _index.open_index(tmp_path / "index")

    # Core blob holds the tool axis, versions, and every host deployment.
    core: Any = cbor.decode(store.read(Digest.parse(built.tools["tool"])))
    assert core["tool"] == record.to_json()
    assert [v["version"] for v in core["versions"]] == ["1.0.0", "1.1.0"]
    v1, v2 = core["versions"]
    assert list(v1["hosts"]) == ["linux-x64"]
    resolved = resolve(record, "1.0.0", "linux-x64")
    assert v1["hosts"]["linux-x64"]["url"] == resolved.url
    assert v1["hosts"]["linux-x64"]["entry_points"] == ["tool"]
    assert v1["hosts"]["linux-x64"]["paths"] == ["."]
    assert v2["hosts"]["windows-x64"]["entry_points"] == ["tool.exe"]
    assert store.ref(_index.INDEX, "tool") == Digest.parse(built.tools["tool"])

    # Surface tree holds only observed versions (1.0.0, never 1.1.0).
    assert "tool" in built.surfaces
    surf_tree = _tree(store, Digest.parse(built.surfaces["tool"]))
    assert [e.name for e in surf_tree.entries] == ["1.0.0"]
    assert _read(store, surf_tree, "1.0.0", "observation") == {
        "date": "2026-01-01",
        "help": "A demo tool.",
        "platforms": ["Linux"],
        "extractor": _surfaces.EXTRACTOR,
        "absent": {},
    }
    surface = _read(store, surf_tree, "1.0.0", "surface")
    assert list(surface) == [""]  # the tool's own options, under the root verb
    assert sorted(surface[""]["options"]) == ["fork", "quiet"]
    assert surface == (_surfaces.at(record, "1.0.0") or {})["verbs"]
    assert store.ref(_index.SURFACES, "tool") == Digest.parse(built.surfaces["tool"])
    assert (tmp_path / "index" / _index.LICENSES_FILE).is_file()


def test_the_pointer_names_every_tool_and_the_record_it_was_built_from(tmp_path):
    a, b = _installable(), history("other", ("2.0.0", "2026-03-01", with_flags("x")))
    root = _records(tmp_path, a, b)
    built = _index.build(root, tmp_path / "index")
    pointer = _index.read_pointer(tmp_path / "index")
    assert pointer is not None
    assert pointer["schema"] == _index.SCHEMA and pointer["algorithm"] == "sha256"
    assert list(pointer["tools"]) == ["tool", "other"]
    assert pointer["tools"]["tool"] == {
        "core": built.tools["tool"],
        "surface": built.surfaces["tool"],
        "record": str(_index.record_digest(root / "tool.jsonl")),
    }
    assert _index.read_pointer(tmp_path / "nowhere") is None


# --- replay -------------------------------------------------------------------


def test_two_builds_from_genesis_land_equal_objects_and_equal_pointers(tmp_path):
    root = _records(
        tmp_path,
        _installable(),
        history("other", ("2.0.0", "2026-03-01", with_flags("x", "y"), ["macOS"])),
    )
    first = _index.build(root, tmp_path / "one", from_genesis=True)
    second = _index.build(root, tmp_path / "two", from_genesis=True)
    assert first.tools == second.tools
    assert (tmp_path / "one" / _index.POINTER).read_bytes() == (
        tmp_path / "two" / _index.POINTER
    ).read_bytes()
    one = set(_index.open_index(tmp_path / "one").objects())
    two = set(_index.open_index(tmp_path / "two").objects())
    assert one == two and one


def _content_objects(store) -> set[Digest]:
    return {
        d
        for d in store.objects()
        if not any(tag in store.get(d)[:8] for tag in (b"SRV1", b"SRP1"))
    }


def test_a_new_delta_writes_only_the_objects_it_reaches(tmp_path):
    a = _installable()
    b = history("other", ("2.0.0", "2026-03-01", with_flags("x")))
    root = _records(tmp_path, a, b)
    into = tmp_path / "index"
    before = _index.build(root, into)
    store = _index.open_index(into)
    was = _content_objects(store)

    # One new version of `other`, its verb widened; `tool` did not move.
    grown = _surfaces.place(
        b,
        version="2.1.0",
        date="2026-04-01",
        surface=with_flags("x", "z"),
        platforms=["Linux"],
    )
    assert grown is not None
    grown.save(root)

    after = _index.build(root, into)
    assert after.rebuilt == ("other",) and after.reused == ("tool",)
    assert after.tools["tool"] == before.tools["tool"]
    new_core = Digest.parse(after.tools["other"])
    old_surf = Digest.parse(before.surfaces["other"])
    new_surf = Digest.parse(after.surfaces["other"])
    written = _content_objects(store) - was
    expected_new = {new_core} | (
        set(store.reachable(new_surf)) - set(store.reachable(old_surf))
    )
    assert written == expected_new
    # The unchanged version's surface subtree is shared.
    shared = _entry(store, _tree(store, old_surf), "2.0.0").digest
    assert shared in set(store.reachable(new_surf))
    assert shared == _entry(store, _tree(store, new_surf), "2.0.0").digest
    assert store.ref(_index.INDEX, "other") == new_core
    assert store.ref(_index.SURFACES, "other") == new_surf

    all_after = set(store.objects())
    # From genesis lands the same result, every tool rebuilt.
    again = _index.build(root, into, from_genesis=True)
    assert again.rebuilt == ("other", "tool") and again.tools == after.tools
    assert _content_objects(store) == was | written
    assert set(store.objects()) == all_after


def test_a_reused_tool_is_rebuilt_when_its_tree_left_the_store(tmp_path):
    root = _records(tmp_path, _installable())
    into = tmp_path / "index"
    built = _index.build(root, into)
    store = _index.open_index(into)
    store.drop_ref(_index.INDEX, "tool", previous=Digest.parse(built.tools["tool"]))
    again = _index.build(root, into)
    assert again.rebuilt == ("tool",)
    assert again.tools == built.tools


def test_a_record_that_went_is_dropped_from_the_pointer_and_the_refs(tmp_path):

    root = _records(
        tmp_path,
        _installable(),
        history("other", ("2.0.0", "2026-03-01", with_flags("x"))),
    )
    into = tmp_path / "index"
    _index.build(root, into)
    (root / "other.jsonl").unlink()
    built = _index.build(root, into)
    assert built.dropped == ("other",) and list(built.tools) == ["tool"]
    store = _index.open_index(into)
    assert store.refs(_index.INDEX) == ["tool"]
    pointer = _index.read_pointer(into)
    assert pointer is not None and list(pointer["tools"]) == ["tool"]


# --- the verb --------------------------------------------------------------------


def test_the_verb_builds_into_the_directory_named_and_says_what_it_did(
    tmp_path, monkeypatch
):
    from livery.toolroom_registry import _tasks as tools
    from toolroom_registry_readings import tools_run

    monkeypatch.setattr(tools, "_RECORDS", _records(tmp_path, _installable()))
    into = tmp_path / "index"
    result = tools_run(["index.build", f"--into={into}"])
    assert result.ok, result.stderr
    built = result.results[0].returned
    assert built.rebuilt == ("tool",)
    assert (into / _index.POINTER).is_file()
    assert f"built tool {built.tools['tool']}" in result.stdout
    assert "pointer:" in result.stdout and "(1 tools)" in result.stdout

    again = tools_run(["index.build", f"--into={into}"])
    assert again.ok, again.stderr
    assert "reused 1: tool" in again.stdout
    fresh = tools_run(["index.build", f"--into={into}", "--from-genesis"])
    assert fresh.ok, fresh.stderr
    assert "built tool" in fresh.stdout


def test_the_verb_defaults_to_the_workspaces_generated_index(tmp_path, monkeypatch):
    from livery.toolroom_registry import _tasks as tools
    from toolroom_registry_readings import tools_run

    root = _records(tmp_path, _installable())
    monkeypatch.setattr(tools, "_RECORDS", root)
    result = tools_run("index.build")
    assert result.ok, result.stderr
    assert (tmp_path / "docs" / "tools" / _index.POINTER).is_file()


def test_the_checked_in_records_build_and_keys_verify_against_the_default_root():
    """Checked-in records build and ``keys.cbor`` chains to ``DEFAULT_INDEX_KEYS``.

    The build and key delegation are what ``tools-publish.yml`` runs on
    ``main``, so both must hold on the checkout as it is.
    """
    import tempfile

    from livery.toolroom import _catalogue, _signing
    from livery.toolroom_registry import _tasks as tools

    records = pathlib.Path(tools._records_dir())
    if not records.is_dir():
        pytest.skip("the checked-in records are a checkout fact")
    keys_path = records.parent / "keys.cbor"
    assert keys_path.is_file()
    verified = _signing.verify_keys_document(
        keys_path.read_bytes(),
        root_key=_catalogue.DEFAULT_INDEX_KEYS,
    )
    assert verified
    with tempfile.TemporaryDirectory() as scratch:
        built = _index.build(records, pathlib.Path(scratch) / "index")
    assert len(built.rebuilt) >= 31
    assert "uv" in built.tools and "ruff_format" in built.tools


def _driven(tmp_path: pathlib.Path, monkeypatch: Any) -> pathlib.Path:
    """Records named like curated tools, so the build finds a driver for them."""
    from livery.toolroom_registry import _drivers

    ruff = history(
        "ruff",
        ("1.0.0", "2026-01-01", reading("quiet"), ["Linux"]),
        ("1.1.0", "2026-02-01", reading("quiet", "fix"), ["Linux", "macOS"]),
    )
    assert _drivers.find("ruff") is not None
    return _records(
        tmp_path, ruff, history("other", ("2.0.0", "2026-03-01", with_flags("x")))
    )


def test_a_build_after_which_nothing_moved_reads_no_record(tmp_path, monkeypatch):
    """Unchanged builds answer from the pointer without loading any record.

    A touched record file, a touched renderer source, or a tree gone
    from the store each invalidate the shortcut and make the next build
    real.
    """
    import os
    import time

    from livery.toolroom import build_current

    root = _driven(tmp_path, monkeypatch)
    into = tmp_path / "index"
    first = _index.build(root, into)
    assert build_current(into)
    loads: list[str] = []
    real = _index.load_records

    def counted(records):
        loads.append(str(records))
        return real(records)

    monkeypatch.setattr(_index, "load_records", counted)
    again = _index.build(root, into)
    assert loads == [] and again.tools == first.tools
    assert again.reused == ("other", "ruff") and again.rebuilt == ()

    stamp = time.time_ns() + 2_000_000_000
    os.utime(root / "ruff.jsonl", ns=(stamp, stamp))
    assert not build_current(into)
    third = _index.build(root, into)
    assert loads and third.reused == ("other", "ruff")  # same bytes: reused, but read
    assert build_current(into)

    loads.clear()
    _index.build(root, into, from_genesis=True)
    assert loads  # genesis always reads
    loads.clear()
    assert _index.build(root, into).reused == ("other", "ruff") and loads == []


def test_index_build_refuses_mutating_a_published_artifact_digest(tmp_path):
    """Mutating a published SHA-256 refuses naming tool, version, and both digests."""
    other_sha = "e" * 64
    original = _installable()
    root = _records(tmp_path, original)
    into = tmp_path / "index"
    _index.build(root, into)

    mutated = Record(
        "tool",
        description="A tool.",
        kind="download",
        hosts=("linux-x64", "windows-x64"),
        layout=Layout(entry_points=("tool",), paths=(".",)),
        host_layouts={"windows-x64": Layout(entry_points=("tool.exe",))},
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"linux-x64": Artifact("https://x/1/linux.zip", other_sha)},
            ),
            RecordDelta(
                2,
                "1.1.0",
                "2026-02-01",
                {
                    "linux-x64": Artifact("https://x/1.1/linux.zip", SHA),
                    "windows-x64": Artifact("https://x/1.1/win.zip", SHA),
                },
            ),
        ),
    )
    mutated.save(root)
    with pytest.raises(
        _index.ImmutabilityError,
        match=rf"tool 1\.0\.0 \(linux-x64\).*{SHA}.*{other_sha}",
    ):
        _index.build(root, into)
    # Even --from-genesis against an existing published index refuses mutation.
    with pytest.raises(_index.ImmutabilityError, match=r"tool 1\.0\.0"):
        _index.build(root, tmp_path / "fresh", from_genesis=True, previous_index=into)


def test_index_build_supports_download_only_records_and_two_level_signing(tmp_path):
    """Download-only records omit surfaces; signed pointers verify in Catalogue."""
    from livery.toolroom import (
        KEYS_FILE,
        Catalogue,
        CatalogueError,
        DelegatedKey,
        Home,
        generate_keypair,
        sign_keys_document,
    )

    download_only = Record(
        "jq",
        description="JSON processor.",
        kind="download",
        hosts=("linux-x64",),
        verify={"method": "attestation", "repo": "jqlang/jq"},
        allowed_origins=("https://github.com/jqlang/jq/releases/",),
        layout=Layout(entry_points=("jq",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.7.1",
                "2024-01-01",
                {
                    "linux-x64": Artifact(
                        "https://github.com/jqlang/jq/releases/download/jq-1.7.1/jq.tar.gz",
                        SHA,
                    )
                },
                published_at="2024-01-01T00:00:00Z",
                provenance={"method": "attestation", "repo": "jqlang/jq"},
            ),
        ),
    )
    root = _records(tmp_path, download_only)
    into = tmp_path / "index"
    root_seed, root_pub = generate_keypair()
    ci_seed, ci_pub = generate_keypair()
    keys_doc = sign_keys_document(
        root_seed, [DelegatedKey(ci_pub, expires="2099-01-01T00:00:00Z")]
    )
    built = _index.build(
        root,
        into,
        sign_seed=ci_seed,
        keys_doc=keys_doc,
        extra_licenses=("Upstream License Text",),
    )
    assert "jq" not in built.surfaces
    pointer = _index.read_pointer(into)
    assert pointer is not None and "surface" not in pointer["tools"]["jq"]
    assert (into / KEYS_FILE).is_file()
    licenses = (into / _index.LICENSES_FILE).read_text(encoding="utf-8")
    assert "Upstream License Text" in licenses

    cat = Catalogue.of_index(
        str(into), home=Home(tmp_path / "home"), index_key=root_pub
    )
    listed = cat.listed("jq")
    assert listed.published_at == {"1.7.1": "2024-01-01T00:00:00Z"}
    assert listed.provenance == {
        "1.7.1": {"method": "attestation", "repo": "jqlang/jq"}
    }
    assert listed.verify == {"method": "attestation", "repo": "jqlang/jq"}
    assert listed.allowed_origins == ("https://github.com/jqlang/jq/releases/",)
    with pytest.raises(CatalogueError) as raised:
        cat.observation("jq", "1.7.1")
    assert raised.value.code == "missing_surface"


def test_gitlab_runner_record_covers_all_lodge_hosts() -> None:
    from livery.toolroom import Catalogue

    records_dir = pathlib.Path(__file__).resolve().parents[1] / "records"
    cat = Catalogue.of_records(records_dir)
    listed = cat.listed("gitlab_runner")
    assert "19.1.1" in listed.versions
    for host in ("macos-arm64", "macos-x64", "linux-x64", "linux-arm64", "windows-x64"):
        dep = cat.deployment("gitlab_runner", "19.1.1", host)
        assert dep.url.startswith("https://gitlab-runner-downloads.s3.amazonaws.com/")
        assert len(dep.sha256) == 64


def test_multicomponent_immutability_resolves_version_and_legacy_core_blob(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-component records compare resolved composite digests across formats."""
    import hashlib
    import json
    import subprocess
    from types import SimpleNamespace

    from livery.toolroom import (
        Artifact,
        Component,
        Layout,
        Record,
        RecordDelta,
        components_digest,
        resolve,
    )

    sha1 = "1" * 64
    sha2 = "2" * 64
    sha_tampered = "9" * 64
    comps = (
        Component(
            "https://vendor.example/overlay/0.69.0/main.tar.gz",
            sha1,
            "overlay-{version}",
        ),
        Component("https://vendor.example/overlay/0.69.0/extra.tar.gz", sha2, "extra"),
    )
    resolved_comps = (
        Component(
            "https://vendor.example/overlay/0.69.0/main.tar.gz", sha1, "overlay-0.69.0"
        ),
        Component("https://vendor.example/overlay/0.69.0/extra.tar.gz", sha2, "extra"),
    )
    expected_digest = components_digest(resolved_comps)
    unresolved_digest = components_digest(comps)
    assert expected_digest != unresolved_digest

    record = Record(
        "overlay",
        description="Multi-component tool.",
        kind="download",
        hosts=("macos-arm64",),
        layout=Layout(entry_points=("bin/overlay",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "0.69.0",
                "2026-12-22",
                {"macos-arm64": Artifact(comps[0].url, unresolved_digest, comps)},
            ),
        ),
    )
    records_dir = tmp_path / "packages" / "toolroom-registry" / "records"
    record.save(records_dir)

    # record_ledger_entries uses resolved {version} composite digest.
    entries = _index.record_ledger_entries(records_dir)
    assert entries[("overlay", "0.69.0", "macos-arm64")].sha256 == expected_digest
    assert resolve(record, "0.69.0", "macos-arm64").sha256 == expected_digest

    # Legacy Phase 1 core blob carries "macos-arm" host key and stale dep["sha256"].
    legacy_host = "macos-" + "arm"
    legacy_json_digest = hashlib.sha256(
        json.dumps(
            [c.to_json() for c in comps],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    legacy_core = {
        "tool": {"name": "overlay"},
        "versions": [
            {
                "version": "0.69.0",
                "hosts": {
                    legacy_host: {
                        "sha256": legacy_json_digest,
                        "components": [c.to_json() for c in resolved_comps],
                    }
                },
            }
        ],
    }
    extracted = _index._extract_tool_digests(legacy_core)
    assert extracted == {("0.69.0", "macos-arm64"): expected_digest}

    # Unchanged component archives pass immutability; mutating a component fails.
    _index._check_immutability([record], {"overlay": extracted})
    tampered_comps = (
        Component(comps[0].url, sha_tampered, comps[0].root),
        comps[1],
    )
    tampered_record = Record(
        "overlay",
        description="Multi-component tool.",
        kind="download",
        hosts=("macos-arm64",),
        layout=Layout(entry_points=("bin/overlay",), paths=("bin",)),
        deltas=(
            RecordDelta(
                1,
                "0.69.0",
                "2026-12-22",
                {
                    "macos-arm64": Artifact(
                        tampered_comps[0].url,
                        components_digest(tampered_comps),
                        tampered_comps,
                    )
                },
            ),
        ),
    )
    with pytest.raises(_index.ImmutabilityError, match="digest is immutable"):
        _index._check_immutability([tampered_record], {"overlay": extracted})

    # _git_baseline_ledger parses native *-arm64, published_at, and CBOR digests.
    from livery.toolroom_registry import _tasks

    ledger_path = tmp_path / "packages" / "toolroom-registry" / "immutability.jsonl"
    ledger_path.write_text("", encoding="utf-8")
    native_ledger = json.dumps(
        {
            "host": "macos-arm64",
            "published_at": "2026-12-22T00:00:00Z",
            "sha256": expected_digest,
            "tool": "overlay",
            "version": "0.69.0",
        }
    )

    def _fake_git(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "merge-base":
            return SimpleNamespace(returncode=0, stdout="abc123\n")  # type: ignore[return-value]
        target = cmd[2]
        if target.endswith("immutability.jsonl"):
            return SimpleNamespace(returncode=0, stdout=native_ledger + "\n")  # type: ignore[return-value]
        return SimpleNamespace(returncode=1, stdout="")  # type: ignore[return-value]

    monkeypatch.setattr(subprocess, "run", _fake_git)
    baseline = _tasks._git_baseline_ledger(tmp_path, ledger_path)
    assert baseline is not None
    assert baseline[("overlay", "0.69.0", "macos-arm64")].sha256 == expected_digest


def test_incremental_core_and_per_tool_surface_packs_and_contract_into(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core pack excludes surface blobs; modifying 1 of N tools keeps N-1 packs."""
    from livery.toolroom_registry import _publish_entry, _tasks
    from toolroom_registry_readings import tools_run

    alpha = history(
        "alpha",
        ("1.0.0", "2026-01-01", reading("quiet"), ["Linux"]),
    )
    beta = history(
        "beta",
        ("1.0.0", "2026-01-02", reading("verbose", "color"), ["Linux"]),
    )
    gamma = history(
        "gamma",
        ("1.0.0", "2026-01-03", with_flags("check", "fix"), ["Linux", "macOS"]),
    )
    dl_only = Record(
        "delta",
        description="Download-only tool with no CLI surface observations.",
        kind="download",
        hosts=("linux-x64",),
        layout=Layout(entry_points=("delta",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-04",
                {"linux-x64": Artifact("https://x/delta.tar.gz", SHA)},
            ),
        ),
    )

    # Direct materialise() covers both surface and download-only records.
    direct_store = _index.open_index(tmp_path / "direct-store")
    core_a, surf_a = _index.materialise(direct_store, alpha)
    core_d, surf_d = _index.materialise(direct_store, dl_only)
    assert str(core_a).startswith("sha256:") and surf_a is not None
    assert str(core_d).startswith("sha256:") and surf_d is None
    direct_store.close()

    rec_v1 = _records(tmp_path / "v1", alpha, beta, gamma, dl_only)
    idx_v1 = tmp_path / "idx-v1"
    built1 = _index.build(rec_v1, idx_v1)

    packs1 = {
        p.name: p.read_bytes()
        for p in sorted((idx_v1 / "objects" / "pack").glob("*.pack"))
    }
    idxs1 = {
        p.name: p.read_bytes()
        for p in sorted((idx_v1 / "objects" / "pack").glob("*.idx"))
    }
    # 1 compact core pack + 3 per-tool surface packs = 4 packs total.
    assert len(packs1) == 4
    assert not (idx_v1 / "objects" / "sha256").exists() or not list(
        (idx_v1 / "objects" / "sha256").rglob("*")
    )

    store1 = _index.open_index(idx_v1)
    pack_digests1 = {
        pname: _publish_entry._pack_idx_digests(idxs1[pname.replace(".pack", ".idx")])
        for pname in packs1
    }
    core_raw1 = {bytes.fromhex(Digest.parse(d).encoded) for d in built1.tools.values()}
    core_packs1 = [p for p, dset in pack_digests1.items() if core_raw1 <= dset]
    assert len(core_packs1) == 1
    core_pack1 = core_packs1[0]

    all_surf_raw1: set[bytes] = set()
    for s_digest in built1.surfaces.values():
        for r in store1.reachable(Digest.parse(s_digest)):
            all_surf_raw1.add(bytes.fromhex(r.encoded))
    # Core pack contains zero surface blobs or surface trees.
    assert not (pack_digests1[core_pack1] & all_surf_raw1)
    surface_packs1 = set(packs1) - {core_pack1}
    assert len(surface_packs1) == 3
    store1.close()

    # Modify 1 of the 3 surface tools (beta) and rebuild into a fresh directory.
    grown_beta = _surfaces.place(
        beta,
        version="1.1.0",
        date="2026-02-01",
        surface=reading("verbose", "color", "json"),
        platforms=["Linux"],
    )
    assert grown_beta is not None
    rec_v2 = _records(tmp_path / "v2", alpha, grown_beta, gamma, dl_only)
    idx_v2 = tmp_path / "idx-v2"
    built2 = _index.build(rec_v2, idx_v2)

    packs2 = {
        p.name: p.read_bytes()
        for p in sorted((idx_v2 / "objects" / "pack").glob("*.pack"))
    }
    idxs2 = {
        p.name: p.read_bytes()
        for p in sorted((idx_v2 / "objects" / "pack").glob("*.idx"))
    }
    assert len(packs2) == 4
    shared_surface_packs = surface_packs1 & set(packs2)
    assert len(shared_surface_packs) == 2
    for pname in shared_surface_packs:
        assert packs1[pname] == packs2[pname]
        iname = pname.replace(".pack", ".idx")
        assert idxs1[iname] == idxs2[iname]
    assert built2.surfaces["alpha"] == built1.surfaces["alpha"]
    assert built2.surfaces["gamma"] == built1.surfaces["gamma"]
    assert built2.surfaces["beta"] != built1.surfaces["beta"]

    # Also test in-place surface withdrawal and orphan SURFACES ref cleanup.
    alpha_no_surf = Record(
        "alpha",
        kind="download",
        hosts=("linux-x64",),
        layout=Layout(entry_points=("alpha",), paths=(".",)),
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {"linux-x64": Artifact("https://x/alpha.tar.gz", SHA)},
            ),
        ),
    )
    alpha_no_surf.save(rec_v1)
    st_orphan = _index.open_index(idx_v1)
    st_orphan.set_ref(
        _index.SURFACES,
        "orphan_surf",
        Digest.parse(built1.surfaces["gamma"]),
        previous=None,
        by=_index.BY,
    )
    st_orphan.close()
    built_inplace = _index.build(rec_v1, idx_v1, from_genesis=True)
    assert "alpha" not in built_inplace.surfaces
    st_after = _index.open_index(idx_v1)
    assert st_after.ref(_index.SURFACES, "alpha") is None
    assert st_after.ref(_index.SURFACES, "orphan_surf") is None
    st_after.close()

    # Honour `[toolroom-publish] index` under `toolroom.index.build --from-contract`.
    ws = tmp_path / "contract-ws"
    ws.mkdir()
    (ws / "workshop.toml").write_text(
        '[toolroom-publish]\nindex = "custom/out-index"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(_tasks, "project_root", lambda: ws)
    monkeypatch.setattr(_tasks, "_RECORDS", rec_v2)
    res_contract = tools_run(["index.build", "--from-contract"])
    assert res_contract.ok, res_contract.stderr
    assert (ws / "custom" / "out-index" / _index.POINTER).is_file()

    # Default `[toolroom-publish]` without `index` key falls back to `dist/tools-index`,
    # and explicit `--into` overrides `[toolroom-publish] index`.
    (ws / "workshop.toml").write_text("[toolroom-publish]\n", encoding="utf-8")
    res_default = tools_run(["index.build", "--from-contract"])
    assert res_default.ok, res_default.stderr
    assert (ws / "dist" / "tools-index" / _index.POINTER).is_file()

    explicit_out = tmp_path / "explicit-out"
    res_explicit = tools_run(
        ["index.build", f"--into={explicit_out}", "--from-contract"]
    )
    assert res_explicit.ok, res_explicit.stderr
    assert (explicit_out / _index.POINTER).is_file()
