"""Packages, graph records, lock closures and read footprints, as the SDK has them."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from livery.workshop_sdk import (
    FOOTPRINT_V2_SCHEMA,
    PART_TESTS,
    CompositeRegistry,
    Delta,
    Edge,
    Footprint,
    Neighbours,
    Package,
    PathTable,
    RegistryTarget,
    RunContext,
    Shard,
    WorkspaceLock,
    clean_relpath,
    decode_footprints_v2,
    dependencies_closure,
    encode_footprints_v2,
    generated_header,
    is_example,
    is_main_push,
    json_section_digest,
    match_route_path,
    node_id,
    order_topologically,
    own_source_env,
    parse_lock_closures,
    platform_leg,
    release_tag,
    scripts_dir,
    semver_caret_ceiling,
    shard_of,
    toml_section_digest,
    venv_python,
    within_semver_caret,
)


def _package(path: str, *depends: tuple[str, str]) -> Package:
    return Package(
        directory=Path("/ws") / path,
        path=path,
        name=f"acme-{path.rsplit('/', 1)[-1]}",
        depends=tuple(
            Edge(path=dep, kind=kind, floor="0.1.0") for dep, kind in depends
        ),
    )


def test_a_package_knows_its_member_address_and_its_root() -> None:
    """The address drops the default root; the root is the directory less the path."""
    assert _package("packages/forge").member == "forge"
    assert _package("apps/billing").member == "apps/billing"
    assert _package("packages/extensions/widgets").root == Path("/ws")
    at_root = Package(directory=Path("/ws"), path=".", name="ws", depends=())
    assert at_root.root == Path("/ws")
    astray = Package(
        directory=Path("/elsewhere"), path="packages/forge", name="x", depends=()
    )
    with pytest.raises(ValueError, match="does not end with the package's path"):
        _ = astray.root


def test_a_reference_belongs_to_the_longest_matching_module_root() -> None:
    """Two distributions share a prefix, and the longer one owns the name."""
    found = Neighbours(
        owners={"acme": "packages/acme", "acme.tools": "packages/tools"}, by_path={}
    )
    assert found.owner_of("acme.tools.run") == "packages/tools"
    assert found.owner_of("acme.core") == "packages/acme"
    assert found.owner_of("acmes") == ""


def test_release_tags_name_a_package_and_a_version() -> None:
    """A tag with no package path, or no bare semver, is no release tag."""
    assert release_tag("packages/extensions/widgets/v1.2.0") == (
        "packages/extensions/widgets",
        "1.2.0",
    )
    assert release_tag("v1.2.0") is None
    assert release_tag("packages/forge/v1.2.0rc1") is None


def test_the_closure_follows_test_edges_from_a_seed_alone() -> None:
    """A dependency's own test edge adds nothing."""
    packages = (
        _package(
            "packages/app",
            ("packages/lib", "runtime"),
            ("packages/core", "runtime"),
            ("packages/fake", "test"),
        ),
        _package("packages/lib", ("packages/rig", "test"), ("packages/core", "build")),
        _package("packages/fake", ("packages/core", "extra:x")),
        _package("packages/rig"),
        _package("packages/core", ("packages/gone", "runtime")),
    )
    names = [p.member for p in dependencies_closure(packages, {"packages/app"})]
    assert names == ["app", "lib", "fake", "core"]


def test_release_order_puts_a_dependency_first() -> None:
    """Runtime and build edges order; a test edge does not."""
    packages = (
        _package("packages/app", ("packages/lib", "runtime"), ("packages/rig", "test")),
        _package("packages/rig", ("packages/app", "runtime")),
        _package("packages/lib"),
    )
    assert [p.member for p in order_topologically(packages)] == ["lib", "app", "rig"]


def test_a_delta_names_what_it_adds_and_removes() -> None:
    """The tokens hold each name once, and a removed directory holds its files."""
    delta = Delta(
        added=(_package("packages/new"),),
        removed=(("packages/old", "acme-old"),),
        extra_tokens=("acme-old", ""),
    )
    assert delta.tokens == ("packages/new", "acme-new", "packages/old", "acme-old")
    assert delta.holds("packages/old/src/a.py")
    assert not delta.holds("packages/older/a.py")
    assert node_id("./packages/new/", PART_TESTS) == "packages/new:tests"
    assert node_id(".", PART_TESTS) == ".:tests"


_LOCK = """
version = 1
requires-python = ">=3.11"

[[package]]
name = "root"
source = { virtual = "." }
dependencies = [{ name = "app" }]

[[package]]
name = "app"
source = { editable = "./packages/app" }
dependencies = [{ name = "Lib_A" }]
[package.optional-dependencies]
test = [{ name = "lib-b" }]
[package.dev-dependencies]
dev = [{ name = "lib-b" }, { name = "unlocked" }]

[[package]]
name = "lib-a"
version = "1.0"
source = { registry = "https://example.invalid/simple" }
dependencies = [{ name = "app" }]

[[package]]
name = "lib-b"
version = "2.0"
"""


def test_lock_closures_follow_every_group_of_every_member() -> None:
    """Names match by their normal form, and a cycle ends."""
    closures = parse_lock_closures(_LOCK)
    assert closures is not None
    assert {name for name, _, _ in closures.members["packages/app"]} == {
        "app",
        "lib-a",
        "lib-b",
    }
    assert {name for name, _, _ in closures.root} == {"root", "app", "lib-a", "lib-b"}
    assert dict(closures.settings) == {"version": 1, "requires-python": ">=3.11"}
    found = closures.dist_closure("LIB.B")
    assert found is not None
    assert [name for name, _, _ in found] == ["lib-b"]
    assert closures.dist_closure("") is None
    assert closures.dist_closure("absent") is None


def test_an_empty_or_broken_lock_has_no_closures() -> None:
    """The caller then treats the whole workspace as changed."""
    assert parse_lock_closures("") is None
    assert parse_lock_closures("not = [toml") is None


def test_section_digests_follow_the_section_alone() -> None:
    """An edit outside the section leaves its digest as it was."""
    before, after = b"[a]\nx = 1\n[b]\ny = 2\n", b"[a]\nx = 1\n[b]\ny = 3\n"
    assert toml_section_digest(before, "a") == toml_section_digest(after, "a")
    assert toml_section_digest(before, "b") != toml_section_digest(after, "b")
    assert toml_section_digest(before, "c") == toml_section_digest(after, "c")
    assert toml_section_digest(b"[broken", "a") != toml_section_digest(b"[brokem", "a")
    old, new = b'{"a": 1, "b": 2}', b'{"a": 1, "b": 3}'
    assert json_section_digest(old, "a") == json_section_digest(new, "a")
    assert json_section_digest(old, "c") == json_section_digest(new, "c")
    assert json_section_digest(b"[1]", "a") != json_section_digest(b"[2]", "a")
    assert json_section_digest(b"{", "a") != json_section_digest(b"{{", "a")


def test_a_path_table_keeps_one_number_per_path() -> None:
    """Two spellings of one path are one entry."""
    table = PathTable(["./a/b", "c"])
    assert table.intern("a/b") == 0
    assert (len(table), "a/b" in table, 3 in table) == (2, True, False)
    assert (table.path_of(1), table.get_id("./c"), table.get_id("d")) == ("c", 1, None)
    assert PathTable.from_list(table.to_list()).to_list() == ["a/b", "c"]
    assert clean_relpath("././packages\\foo/.bar") == "packages/foo/.bar"


_FULL = Footprint(
    files={"a.py": "1" * 64},
    absent=("gone.py",),
    dirs={"src": "2" * 64},
    dists={"attrs": "1.0"},
    native_tools=("git",),
    native_tool_versions={"git": "2.0"},
    unrecorded=False,
    fallback_fingerprint="3" * 64,
    pieces={("pyproject.toml", "project"): "4" * 64},
    writes=("out.txt",),
    env_keys=("HOME",),
)


@pytest.mark.parametrize("footprint", [_FULL, Footprint(), Footprint(unrecorded=True)])
def test_a_footprint_reads_back_from_both_layouts(footprint: Footprint) -> None:
    """The plain and the indexed layout each hold the whole record."""
    assert Footprint.from_dict(footprint.to_dict()) == footprint
    assert Footprint.from_compact_dict(footprint.to_compact_dict()) == footprint
    encoded = encode_footprints_v2({"x": footprint}, table=PathTable(["a.py"]))
    assert decode_footprints_v2(encoded) == {"x": footprint}
    assert footprint.input_fp_bytes().hex() == footprint.fingerprint()


def test_what_a_unit_fell_back_to_changes_its_fingerprint() -> None:
    """A footprint with a fallback beside its reads is another footprint."""
    plain = Footprint(files={"a.py": "1" * 64})
    fallen = Footprint(files={"a.py": "1" * 64}, fallback_fingerprint="2" * 64)
    assert plain.fingerprint() != fallen.fingerprint()


def test_a_footprint_reads_lists_of_names_and_ignores_other_shapes() -> None:
    """A name without a version is kept, and a field of another type is empty."""
    from_names = Footprint.from_dict({"dists": ["b", "a"], "env_keys": ["X"]})
    assert from_names.dists == {"a": "", "b": ""}
    assert from_names.env_keys == ("X",)
    assert Footprint.from_dict({"pieces": [["a", "b"], 3], "dists": 4}) == Footprint()
    names: object = frozenset({"b", "a"})
    assert Footprint(dists=names).dists == {"a": "", "b": ""}  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unsupported footprint schema 99"):
        decode_footprints_v2({"schema": 99})
    bare = {"schema": FOOTPRINT_V2_SCHEMA, "paths": [], "digests": [], "entries": {}}
    assert decode_footprints_v2(bare) == {}


def test_a_registry_target_reads_back_and_refuses_other_tables() -> None:
    """A refusal names the key and never its value."""
    target = RegistryTarget(
        kind="wheels", url="https://example.invalid", token="s3cret"
    )
    assert RegistryTarget.from_table(target.to_table()) == target
    with pytest.raises(ValueError, match="the table holds extra"):
        RegistryTarget.from_table({"kind": "a", "url": "b", "extra": 1})
    with pytest.raises(ValueError, match="the table has no url"):
        RegistryTarget.from_table({"kind": "a"})
    with pytest.raises(ValueError, match="token takes a str") as wrong:
        RegistryTarget.from_table({"kind": "a", "url": "b", "token": 12345})
    assert "12345" not in str(wrong.value)
    with pytest.raises(ValueError, match="local takes a bool"):
        RegistryTarget.from_table({"kind": "a", "url": "b", "local": "yes"})


class _Serves:
    def __init__(self, *versions: str) -> None:
        self._versions = versions

    def versions(self, name: str) -> tuple[str, ...]:
        del name
        return self._versions


def test_a_version_is_served_when_every_place_serves_it() -> None:
    """No place, or one that has nothing, serves nothing."""
    both = CompositeRegistry([_Serves("1.0", "1.1"), _Serves("1.1", "1.2")])
    assert both.versions("acme") == ("1.1",)
    assert CompositeRegistry([_Serves("1.0"), _Serves()]).versions("acme") == ()
    assert CompositeRegistry([]).versions("acme") == ()


def test_a_shard_reads_from_the_end_of_a_leg() -> None:
    """A leg without a shard is the one shard of one."""
    run = RunContext(
        forge="github", run_id="1", event="push", ref="main", leg="check-linux-2of4"
    )
    assert (run.shard, str(run.shard), run.shard.first) == (Shard(2, 4), "2of4", False)
    assert shard_of("check-linux") == Shard(1, 1)
    assert platform_leg("check-linux-2of4") == "check-linux"
    assert platform_leg("check-linux") == "check-linux"


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda: Shard(1, 0), "the count is at least 1"),
        (lambda: Shard(0, 1), "the index counts from 1"),
        (lambda: Shard.parse("3of2"), "the index is at most the count"),
        (lambda: Shard.parse("two"), "is not a shard"),
    ],
)
def test_an_unsound_shard_is_refused(make: Callable[[], Shard], message: str) -> None:
    """The refusal says what is wrong with it."""
    with pytest.raises(ValueError, match=message):
        make()


def test_caret_ranges_follow_cargo() -> None:
    """The leftmost part that is not zero is the one that may not change."""
    ceilings = {
        "1.2.3": "2.0.0",
        "0.2.3": "0.3.0",
        "0.0.3": "0.0.4",
        "1.2.3rc1": "2.0.0",
    }
    for version, ceiling in ceilings.items():
        assert semver_caret_ceiling(version) == ceiling
    for bad in ("1.2", "1.x.3", "1.2.rc1"):
        with pytest.raises(ValueError, match="does not start with"):
            semver_caret_ceiling(bad)
    assert within_semver_caret("0.2.9", "0.2.3")
    assert not within_semver_caret("0.3.0", "0.2.3")
    assert not within_semver_caret("1.2", "1.0.0")


def test_paths_answer_without_the_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Examples, route globs and a venv's files are decided by the names."""
    assert is_example(Path("packages/a/docs/examples/run.py"))
    assert not is_example(Path("packages/a/docs/examples/conftest.py"))
    assert not is_example(Path("packages/a/docs/examples/run.sh"))
    assert not is_example(Path("packages/a/docs/run.py"))
    assert match_route_path("./tests/live/test_a.py", "./tests/**/test_*.py")
    assert match_route_path("tests/test_a.py", "**")
    assert match_route_path("tests/a/b", "tests/**")
    assert not match_route_path("tests/a/b.py", "tests/?.py")
    assert not match_route_path("", "**")
    monkeypatch.setattr("sys.platform", "win32")
    assert venv_python(Path("v")) == Path("v/Scripts/python.exe")
    monkeypatch.setattr("sys.platform", "linux")
    assert venv_python(Path("v")) == scripts_dir(Path("v")) / "python"


def test_a_generated_header_is_a_comment_in_the_files_own_style() -> None:
    """Without lines of its own it says the file is generated."""
    assert generated_header("#") == (
        "# Generated by workshop. Edits will be overwritten.\n"
    )
    assert generated_header("html", ("one", "two")) == "<!-- one\n     two\n-->\n"


def _never(root: Path) -> tuple[str, ...]:
    del root
    return ()


def test_a_workspace_lock_without_an_updater_updates_nothing() -> None:
    """The default updater reports no change."""
    lock = WorkspaceLock(
        lock_file="Acme.lock",
        manifest_name="acme.toml",
        write=lambda root: None,
        stale=_never,
        affected=lambda root, before, now, delta: None,
    )
    assert lock.update(Path(), ("a",)) == ()


@pytest.mark.parametrize(
    ("event", "ref", "expected"),
    [
        ("push", "refs/heads/main", True),
        ("push", "refs/heads/topic", False),
        ("pull_request", "refs/heads/main", False),
    ],
)
def test_a_push_to_the_default_branch_is_a_main_push(
    event: str, ref: str, expected: bool
) -> None:
    """Another event, another branch, and no run at all are not."""
    run = RunContext(forge="github", run_id="1", event=event, ref=ref)
    assert is_main_push(run) is expected
    assert is_main_push(None) is False


def test_only_a_package_used_from_its_release_goes_first_on_the_python_path(
    tmp_path: Path,
) -> None:
    import os

    plain = Package(tmp_path / "plain", "packages/plain", "plain", ())
    codec = Package(tmp_path / "codec", "packages/codec", "codec", (), use_release=True)
    env = {"PATH": "bin", "PYTHONPATH": "given"}
    assert own_source_env(env, (plain,)) == env
    source = str(tmp_path / "codec" / "src")
    once = own_source_env(env, (plain, codec))
    assert once == {"PATH": "bin", "PYTHONPATH": os.pathsep.join((source, "given"))}
    assert own_source_env(once, (codec,)) == once
    assert own_source_env({}, (codec,)) == {"PYTHONPATH": source}
