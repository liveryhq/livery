"""Tests for `extends` component overlays across records, locking, views, and GC."""

from __future__ import annotations

import io
import json
import platform
import shutil
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from livery.strongroom import FolderSource, cbor, digest_of
from livery.strongroom import Store as ObjectStore
from livery.toolroom import (
    Artifact,
    Catalogue,
    Deployment,
    Env,
    EnvError,
    Home,
    Layout,
    Listed,
    LockError,
    Record,
    RecordDelta,
    RecordError,
    Requirement,
    Store,
    StoreError,
    _catalogue,
    _engine,
    host_key,
    resolve_lock,
    with_runtimes,
)

HERE = host_key(platform.system(), platform.machine())
OTHER = "linux-x64" if HERE != "linux-x64" else "macos-arm64"


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in sorted(files.items()):
            zf.writestr(name, data)
    return buf.getvalue()


def _base_record(
    versions: dict[str, tuple[bytes, tuple[str, ...]]],
    *,
    name: str = "rust",
    published_at: str = "2026-11-27T00:00:00Z",
) -> Record:
    all_hosts = sorted({h for _, hs in versions.values() for h in hs})
    deltas = tuple(
        RecordDelta(
            idx,
            ver,
            "2026-11-27",
            {
                h: Artifact(
                    f"https://example.invalid/{name}-{ver}-{h}.zip",
                    digest_of(payload).encoded,
                )
                for h in hs
            },
            published_at=published_at,
        )
        for idx, (ver, (payload, hs)) in enumerate(versions.items(), start=1)
    )
    return Record(
        name,
        description="Base toolchain",
        kind="download",
        hosts=tuple(all_hosts),
        layout=Layout(paths=("bin",), entry_points=("bin/rustc",)),
        deltas=deltas,
    )


def _overlay_record(
    versions: dict[str, tuple[bytes, tuple[str, ...]]],
    *,
    name: str = "rust_std_wasm",
    extends: str = "rust",
    mode: str = "",
    published_at: str = "2026-11-27T00:00:00Z",
) -> Record:
    all_hosts = sorted({h for _, hs in versions.values() for h in hs})
    deltas = tuple(
        RecordDelta(
            idx,
            ver,
            "2026-11-27",
            {
                h: Artifact(
                    f"https://example.invalid/{name}-{ver}-{h}.zip",
                    digest_of(payload).encoded,
                )
                for h in hs
            },
            published_at=published_at,
        )
        for idx, (ver, (payload, hs)) in enumerate(versions.items(), start=1)
    )
    return Record(
        name,
        description="Target stdlib overlay",
        kind="download",
        extends=extends,
        mode=mode,
        hosts=tuple(all_hosts),
        layout=Layout(root="pkg"),
        deltas=deltas,
    )


def test_record_and_catalogue_extends_validation(tmp_path: Path) -> None:
    payload = _zip({"pkg/lib/libcore.rlib": b"core"})
    rec = _overlay_record({"1.0.0": (payload, (HERE,))}, mode="none")
    assert rec.to_json()["extends"] == "rust"
    parsed = Record.parse(
        "\n".join(json.dumps(line) for line in rec.lines()) + "\n",
        where="rust_std_wasm.jsonl",
    )
    assert parsed.extends == "rust"

    with pytest.raises(RecordError) as err_kind:
        Record("bad_kind", kind="pypi", extends="rust")
    assert err_kind.value.code == "invalid_extends"

    with pytest.raises(RecordError) as err_self:
        Record("rust", kind="download", extends="rust")
    assert err_self.value.code == "invalid_extends"

    with pytest.raises(RecordError) as err_ident:
        Record("bad_ident", kind="download", extends="Bad-Name")
    assert err_ident.value.code == "invalid_extends"

    with pytest.raises(RecordError) as err_mode:
        _overlay_record({"1.0.0": (payload, (HERE,))}, mode="path")
    assert err_mode.value.code == "invalid_extends"

    with pytest.raises(RecordError) as err_exposes:
        Record(
            "bad_exposes",
            kind="download",
            extends="rust",
            hosts=(HERE,),
            layout=Layout(paths=("bin",), entry_points=("bin/x",)),
            deltas=(
                RecordDelta(
                    1,
                    "1.0.0",
                    "2026-01-01",
                    {
                        HERE: Artifact(
                            "https://example.invalid/x.zip",
                            digest_of(payload).encoded,
                        )
                    },
                ),
            ),
        )
    assert err_exposes.value.code == "invalid_deployment"

    with pytest.raises(RecordError) as err_env:
        Record(
            "bad_env",
            kind="download",
            extends="rust",
            hosts=(HERE,),
            layout=Layout(env={"STD_DIR": "$package/lib"}),
            deltas=(
                RecordDelta(
                    1,
                    "1.0.0",
                    "2026-01-01",
                    {
                        HERE: Artifact(
                            "https://example.invalid/x.zip",
                            digest_of(payload).encoded,
                        )
                    },
                ),
            ),
        )
    assert err_env.value.code == "invalid_deployment"

    # Catalogue validation: missing base, non-download base, multi-hop chain,
    # and valid core parsing.
    d_missing = tmp_path / "cat_missing"
    rec.save(d_missing)
    with pytest.raises(RecordError) as cat_missing:
        Catalogue.of_records(d_missing)
    assert cat_missing.value.code == "invalid_extends"

    d_pypi = tmp_path / "cat_pypi"
    Record("pypi_base", kind="pypi").save(d_pypi)
    _overlay_record({"1.0.0": (payload, (HERE,))}, extends="pypi_base").save(d_pypi)
    with pytest.raises(RecordError) as cat_pypi:
        Catalogue.of_records(d_pypi)
    assert cat_pypi.value.code == "invalid_extends"

    d_chain = tmp_path / "cat_chain"
    base_rec = _base_record({"1.0.0": (payload, (HERE,))})
    base_rec.save(d_chain)
    rec.save(d_chain)
    _overlay_record(
        {"1.0.0": (payload, (HERE,))},
        name="rust_std_extra",
        extends="rust_std_wasm",
    ).save(d_chain)
    with pytest.raises(RecordError) as cat_chain:
        Catalogue.of_records(d_chain)
    assert cat_chain.value.code == "invalid_extends"

    d_ok = tmp_path / "cat_ok"
    base_rec.save(d_ok)
    rec.save(d_ok)
    cat = Catalogue.of_records(d_ok)
    assert cat.listed("rust_std_wasm").extends == "rust"

    deployments: dict[tuple[str, str, str], Deployment] = {}
    dep = cat.deployment("rust_std_wasm", "1.0.0", HERE)
    core_listed = _catalogue._parse_core(
        "rust_std_wasm",
        {
            "tool": rec.to_json(),
            "versions": [
                {"version": "1.0.0", "hosts": {HERE: dep.to_json()}},
            ],
        },
        deployments,
        where="core",
    )
    assert core_listed.extends == "rust"


def test_lock_coversion_resolution_and_refusals(tmp_path: Path) -> None:
    p_base = _zip({"bin/rustc": b"rustc"})
    p_ov = _zip({"pkg/lib/libcore.rlib": b"core"})
    rec_dir = tmp_path / "records"
    # Base has 1.0.0, 1.1.0, and 1.2.0; overlay has 1.0.0 and 1.1.0 (lacks 1.2.0).
    _base_record(
        {
            "1.0.0": (p_base, (HERE, OTHER)),
            "1.1.0": (p_base, (HERE, OTHER)),
            "1.2.0": (p_base, (HERE, OTHER)),
        }
    ).save(rec_dir)
    _overlay_record(
        {
            "1.0.0": (p_ov, (HERE, OTHER)),
            "1.1.0": (p_ov, (HERE,)),
        }
    ).save(rec_dir)
    cat = Catalogue.of_records(rec_dir)

    # 1. with_runtimes pulls in base automatically.
    expanded = with_runtimes([Requirement("rust_std_wasm")], cat)
    assert [r.name for r in expanded] == ["rust_std_wasm", "rust"]

    # 2. Direct resolve_lock (without with_runtimes) on both hosts selects 1.0.0
    #    because 1.1.0 lacks OTHER on rust_std_wasm and 1.2.0 lacks rust_std_wasm.
    locked_both = resolve_lock(
        cat,
        [Requirement("rust_std_wasm")],
        hosts=(HERE, OTHER),
    )
    assert list(locked_both.tools) == ["rust", "rust_std_wasm"]
    assert locked_both.tools["rust"].version == "1.0.0"
    assert locked_both.tools["rust_std_wasm"].version == "1.0.0"

    # 3. Scoped required on HERE + optional on OTHER selects 1.1.0, leaving OTHER
    #    out on rust_std_wasm with a note while keeping rust on HERE + OTHER.
    reqs_scoped = [
        Requirement("rust"),
        Requirement.parse(f"rust_std_wasm@{HERE}"),
        Requirement.parse(f"rust_std_wasm?@{OTHER}"),
    ]
    locked_11 = resolve_lock(cat, reqs_scoped, hosts=(HERE, OTHER))
    assert locked_11.tools["rust"].version == "1.1.0"
    assert locked_11.tools["rust_std_wasm"].version == "1.1.0"
    assert locked_11.tools["rust_std_wasm"].on == (HERE,)
    assert any("no artifact" in n for n in locked_11.notes)

    # 4. keep preserves 1.0.0 when both satisfy; upgrading overlay moves both to 1.1.0.
    kept = resolve_lock(
        cat,
        [Requirement("rust"), Requirement("rust_std_wasm")],
        hosts=(HERE,),
        keep=locked_both,
    )
    assert kept.tools["rust"].version == "1.0.0"
    assert kept.tools["rust_std_wasm"].version == "1.0.0"

    upgraded = resolve_lock(
        cat,
        [Requirement("rust"), Requirement("rust_std_wasm")],
        hosts=(HERE,),
        keep=locked_both,
        upgrade=("rust_std_wasm",),
    )
    assert upgraded.tools["rust"].version == "1.1.0"
    assert upgraded.tools["rust_std_wasm"].version == "1.1.0"

    # 5. Optional-only overlay: omitted with note when base picks 1.2.0,
    #    included when base is constrained to <=1.1.0 (and kept across exclude_newer).
    opt_miss = resolve_lock(
        cat,
        [Requirement("rust"), Requirement.parse("rust_std_wasm?")],
        hosts=(HERE,),
    )
    assert opt_miss.tools["rust"].version == "1.2.0"
    assert "rust_std_wasm" not in opt_miss.tools
    assert any("no matching overlay" in n for n in opt_miss.notes)

    opt_hit = resolve_lock(
        cat,
        [Requirement.parse("rust<=1.1.0"), Requirement.parse("rust_std_wasm?")],
        hosts=(HERE,),
    )
    assert opt_hit.tools["rust"].version == "1.1.0"
    assert opt_hit.tools["rust_std_wasm"].version == "1.1.0"
    assert opt_hit.tools["rust_std_wasm"].optional is True

    opt_kept = resolve_lock(
        cat,
        [Requirement.parse("rust<=1.1.0"), Requirement.parse("rust_std_wasm?")],
        hosts=(HERE,),
        keep=opt_hit,
        exclude_newer=datetime(2020, 1, 1, tzinfo=UTC),
    )
    assert opt_kept.tools["rust_std_wasm"].version == "1.1.0"

    # 6. Optional overlay whose optional base is left out (or uncatalogued).
    opt_base_out = resolve_lock(
        cat,
        [
            Requirement.parse("ghost_opt?"),
            Requirement.parse("rust?>=9.0.0"),
            Requirement.parse("rust_std_wasm?"),
        ],
        hosts=(HERE,),
    )
    assert opt_base_out.tools == {}
    assert any("base tool rust was left out" in n for n in opt_base_out.notes)

    # 7. Disjoint versions between base and required overlay refuse cleanly.
    disjoint_dir = tmp_path / "disjoint"
    _base_record({"2.0.0": (p_base, (HERE,))}).save(disjoint_dir)
    _overlay_record({"1.0.0": (p_ov, (HERE,))}).save(disjoint_dir)
    disjoint_cat = Catalogue.of_records(disjoint_dir)
    with pytest.raises(LockError) as err_disjoint:
        resolve_lock(disjoint_cat, [Requirement("rust_std_wasm")], hosts=(HERE,))
    assert err_disjoint.value.code == "constraint_unsatisfied"

    # 8. env_tools and synthetic invalid base refusals.
    with pytest.raises(LockError) as err_env:
        resolve_lock(
            cat,
            [Requirement("rust_std_wasm")],
            hosts=(HERE,),
            env_tools={"rust": "1.1.0"},
        )
    assert err_env.value.code == "invalid_config"

    orphan_cat = Catalogue({"orphan_ov": cat.listed("rust_std_wasm")})
    with pytest.raises(LockError) as err_unk_base:
        resolve_lock(orphan_cat, [Requirement("orphan_ov")], hosts=(HERE,))
    assert err_unk_base.value.code == "unknown_tool"

    opt_orphan = resolve_lock(
        orphan_cat, [Requirement.parse("orphan_ov?")], hosts=(HERE,)
    )
    assert opt_orphan.tools == {}

    bad_base_cat = Catalogue(
        {
            "rust": Listed("rust", "pypi", "", ("1.0.0",), {"1.0.0": {}}),
            "rust_std_wasm": cat.listed("rust_std_wasm"),
        }
    )
    with pytest.raises(LockError) as err_bad_base:
        resolve_lock(bad_base_cat, [Requirement("rust_std_wasm")], hosts=(HERE,))
    assert err_bad_base.value.code == "invalid_config"


def test_composite_view_materialisation_prolly_overlay_and_gc(tmp_path: Path) -> None:
    base_zip = _zip(
        {
            "bin/rustc": b"#!/bin/sh\necho 1.0.0\n",
            "lib/rustlib/host/lib/libcore.rlib": b"host-core",
            "manifest.in": b"rust-manifest\n",
        }
    )
    wasm_zip = _zip(
        {
            "pkg/lib/rustlib/wasm32-unknown-unknown/lib/libcore.rlib": b"wasm-core",
            "pkg/manifest.in": b"wasm-manifest\n",
        }
    )
    # Second overlay with > 260 files in one directory exercises SRP1 directory
    # reading, writing, and merging.
    many_files = {
        f"pkg/lib/rustlib/many/file_{idx:03d}.rlib": f"blob-{idx}".encode()
        for idx in range(265)
    }
    many_zip = _zip(many_files)

    mirror_dir = tmp_path / "mirror"
    mirror = ObjectStore.create(mirror_dir)
    mirror.put(base_zip)
    mirror.put(wasm_zip)
    mirror.put(many_zip)
    sources = (FolderSource(mirror_dir),)

    rec_dir = tmp_path / "records"
    _base_record({"1.0.0": (base_zip, (HERE,))}).save(rec_dir)
    _base_record({"1.0.0": (base_zip, (HERE,))}, name="extra_tool").save(rec_dir)
    _overlay_record({"1.0.0": (wasm_zip, (HERE,))}).save(rec_dir)
    _overlay_record({"1.0.0": (many_zip, (HERE,))}, name="rust_std_many").save(rec_dir)
    cat = Catalogue.of_records(rec_dir)

    lock = resolve_lock(
        cat,
        [
            Requirement("extra_tool"),
            Requirement("rust_std_wasm"),
            Requirement("rust_std_many"),
        ],
        hosts=(HERE,),
    )
    home = Home(tmp_path / "home")
    env = Env(tmp_path / "project" / ".toolroom")

    # Invalid mode override on an extends overlay refuses cleanly.
    with pytest.raises(EnvError) as bad_mode:
        env.create(
            lock,
            cat,
            home=home,
            sources=sources,
            offline=True,
            modes={"rust_std_wasm": "path"},
            host=HERE,
        )
    assert bad_mode.value.code == "invalid_mode"

    # First provision builds composite view and creates zero standalone overlay dirs.
    first = env.create(lock, cat, home=home, sources=sources, offline=True, host=HERE)
    assert {m.receipt.tool for m in first if m.receipt is not None} == {
        "extra_tool",
        "rust",
        "rust_std_many",
        "rust_std_wasm",
    }
    assert all(m.installed for m in first)
    view_dirs = sorted(
        p.name for p in home.tools.iterdir() if not p.name.startswith(".")
    )
    assert len(view_dirs) == 2
    assert any(v.startswith("rust@1.0.0-") for v in view_dirs)

    receipts = env.receipts()
    composite_dir = Path(receipts["rust"].tool_dir)
    assert receipts["rust_std_wasm"].tool_dir == str(composite_dir)
    assert receipts["rust_std_wasm"].mode == "none"
    assert (composite_dir / "bin" / "rustc").is_file()
    assert (
        composite_dir / "lib" / "rustlib" / "host" / "lib" / "libcore.rlib"
    ).read_bytes() == b"host-core"
    assert (
        composite_dir
        / "lib"
        / "rustlib"
        / "wasm32-unknown-unknown"
        / "lib"
        / "libcore.rlib"
    ).read_bytes() == b"wasm-core"
    assert (composite_dir / "manifest.in").read_bytes() == b"wasm-manifest\n"
    assert (
        composite_dir / "lib" / "rustlib" / "many" / "file_264.rlib"
    ).read_bytes() == b"blob-264"
    assert env.check(lock, host=HERE) == {
        "extra_tool": "",
        "rust": "",
        "rust_std_many": "",
        "rust_std_wasm": "",
    }

    # Second provision hits cached probe + cached composite view.
    second = env.create(lock, cat, home=home, sources=sources, offline=True, host=HERE)
    assert not any(m.installed for m in second)

    # Partial names=("rust",) preserves existing overlays; names=("rust_std_wasm",)
    # pulls in base tool via _runtimes_first.
    partial_base = env.create(
        lock,
        cat,
        home=home,
        sources=sources,
        offline=True,
        names=("rust",),
        host=HERE,
    )
    assert Path(partial_base[0].receipt.tool_dir) == composite_dir  # type: ignore[union-attr]

    env2 = Env(tmp_path / "project2" / ".toolroom")
    partial_ov = env2.create(
        lock,
        cat,
        home=home,
        sources=sources,
        offline=True,
        names=("rust_std_wasm",),
        host=HERE,
    )
    assert {m.receipt.tool for m in partial_ov if m.receipt is not None} == {
        "rust",
        "rust_std_wasm",
    }
    env2.remove(home=home)

    # Dropping the composite view directory re-materialises it from existing_tree.
    store = Store(home, host=HERE, sources=sources, offline=True)
    stale_view = store._view_of(composite_dir)
    assert stale_view is not None
    store.objects.drop_view(stale_view.id)
    assert not composite_dir.exists()
    remade = env.create(lock, cat, home=home, sources=sources, offline=True, host=HERE)
    assert any(m.installed for m in remade)
    assert composite_dir.is_dir()

    # Home.gc() reaps env2's dropped 1-overlay view while retaining env's active
    # 2-overlay composite view, then reaps composite_dir once superseded by
    # standalone rust.
    gc_keep = home.gc()
    assert gc_keep.removed_views == 1
    assert composite_dir.is_dir()

    base_only_lock = resolve_lock(cat, [Requirement("rust")], hosts=(HERE,))
    env.create(base_only_lock, cat, home=home, sources=sources, offline=True, host=HERE)
    standalone_dir = Path(env.receipts()["rust"].tool_dir)
    assert standalone_dir != composite_dir
    assert standalone_dir.is_dir()
    gc_reap = home.gc()
    assert gc_reap.removed_views >= 1
    assert not composite_dir.exists()
    assert standalone_dir.is_dir()


def test_overlay_engine_edge_cases_and_fallbacks(tmp_path: Path) -> None:
    base_zip = _zip({"bin/rustc": b"rustc"})
    miss_zip = _zip({"pkg/lib/libcore.rlib": b"missing-from-mirror"})

    mirror_dir = tmp_path / "mirror"
    mirror = ObjectStore.create(mirror_dir)
    mirror.put(base_zip)
    sources = (FolderSource(mirror_dir),)

    rec_dir = tmp_path / "records"
    _base_record({"1.0.0": (base_zip, (HERE,))}).save(rec_dir)
    _overlay_record({"1.0.0": (miss_zip, (HERE,))}).save(rec_dir)
    cat = Catalogue.of_records(rec_dir)

    home = Home(tmp_path / "home")
    store = Store(home, host=HERE, sources=sources, offline=True)
    dep_base = cat.deployment("rust", "1.0.0", HERE)
    ens_base = store.supply(
        "rust", "download", "1.0.0", dep_base, materialize_view=False
    )

    # Empty overlays returns base unchanged; tree=None refuses.
    assert store.overlay_ensured(ens_base, ()) == ens_base
    no_tree = _engine.Ensured("sys", "1.0.0", False, tmp_path, dep_base, None)
    with pytest.raises(StoreError) as err_notree:
        store.overlay_ensured(no_tree, (ens_base,))
    assert err_notree.value.code == "deployment_required"

    # Identical SRT1 and SRP1 directory nodes short-circuit cleanly.
    from livery.strongroom import EngineBlockStore

    adapter = EngineBlockStore(store.objects.engine)
    assert ens_base.tree is not None
    base_raw = bytes.fromhex(ens_base.tree.encoded)
    assert _engine._overlay_directory_nodes(adapter, base_raw, base_raw) == (
        2,
        base_raw,
    )
    large_entries: dict[str, list[cbor.Value]] = {
        f"entry_{idx:03d}": [0, 4, base_raw] for idx in range(260)
    }
    kind_large, raw_large = _engine._write_directory_node(adapter, large_entries)
    assert kind_large == 5
    assert _engine._overlay_directory_nodes(adapter, raw_large, raw_large) == (
        5,
        raw_large,
    )
    # Merging another entry onto SRP1 reads and writes SRP1 cleanly.
    small_entries: dict[str, list[cbor.Value]] = {"extra": [0, 4, base_raw]}
    _, raw_small = _engine._write_directory_node(adapter, small_entries)
    merged_kind, _ = _engine._overlay_directory_nodes(adapter, raw_large, raw_small)
    assert merged_kind == 5

    # <= 256 entries exceeding 16 KiB encoded SRT1 byte cap also promotes to SRP1.
    wide_entries: dict[str, list[cbor.Value]] = {
        f"{'x' * 170}_{idx:03d}": [0, 4, base_raw] for idx in range(100)
    }
    wide_kind, _ = _engine._write_directory_node(adapter, wide_entries)
    assert wide_kind == 5

    # Missing tree object in _probe_download(..., materialize_view=False) and
    # overlay_ensured falls back to re-staging / re-merging when object was erased.
    fake_digest = digest_of(b"unpresent-tree-object")
    key_base = _engine._tool_key("rust", "1.0.0", dep_base)
    cur_ref = store.objects.ref("tools", key_base)
    store.objects.set_ref(
        "tools",
        key_base,
        fake_digest,
        previous=cur_ref,
        by=_engine.BY,
        meta={"deployment": str(dep_base.digest())},
    )
    assert (
        store._probe_download("rust", "1.0.0", dep_base, materialize_view=False) is None
    )
    re_ensured = store.supply(
        "rust", "download", "1.0.0", dep_base, materialize_view=False
    )
    assert re_ensured.installed is True

    # Pre-seed composite ref with an absent tree digest so overlay_ensured exercises
    # the state != "present" rebuild fallthrough.
    comp_digest = digest_of(
        cbor.encode(
            {
                "base": ["rust", "1.0.0", str(dep_base.digest())],
                "overlays": [["rust", str(dep_base.digest())]],
            }
        )
    )
    comp_key = f"rust@1.0.0-{comp_digest.encoded[:12]}"
    store.objects.set_ref(
        "tools",
        comp_key,
        fake_digest,
        previous=None,
        by=_engine.BY,
        meta={"deployment": str(comp_digest)},
    )
    rebuilt_comp = store.overlay_ensured(re_ensured, (re_ensured,))
    assert rebuilt_comp.installed is True
    shutil.rmtree(rebuilt_comp.tool_dir, ignore_errors=True)

    # Required overlay offline miss under strict=True raises supply_failed;
    # optional overlay offline miss under strict=False populates standalone base view;
    # base offline miss skips overlay assembly cleanly.
    env_req = Env(tmp_path / "env_req")
    req_lock = resolve_lock(cat, [Requirement("rust_std_wasm")], hosts=(HERE,))
    with pytest.raises(EnvError) as err_strict:
        env_req.create(
            req_lock, cat, home=home, sources=sources, offline=True, host=HERE
        )
    assert err_strict.value.code == "supply_failed"

    env_opt = Env(tmp_path / "env_opt")
    opt_lock = resolve_lock(
        cat,
        [Requirement("rust"), Requirement.parse("rust_std_wasm?")],
        hosts=(HERE,),
    )
    opt_res = env_opt.create(
        opt_lock,
        cat,
        home=home,
        sources=sources,
        offline=True,
        strict=False,
        host=HERE,
    )
    assert opt_res[0].receipt is not None
    assert Path(opt_res[0].receipt.tool_dir).is_dir()
    assert opt_res[1].receipt is None

    empty_mirror_dir = tmp_path / "empty_mirror"
    ObjectStore.create(empty_mirror_dir)
    empty_home = Home(tmp_path / "empty_home")
    env_no_base = Env(tmp_path / "env_no_base")
    no_base_res = env_no_base.create(
        opt_lock,
        cat,
        home=empty_home,
        sources=(FolderSource(empty_mirror_dir),),
        offline=True,
        strict=False,
        host=HERE,
    )
    assert all(m.receipt is None for m in no_base_res)
