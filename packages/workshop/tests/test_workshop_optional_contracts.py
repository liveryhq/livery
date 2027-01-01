"""Contractless discovery, extension-declared manifests, and native identity."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from livery import git
from livery.workshop import Package, discover_packages
from livery.workshop._declaration import Declaration, DeclarationError, _parse_manifests
from livery.workshop._packages import (
    is_group,
    package_file_bytes,
    package_identity_problems,
    sparse_head_packages,
)
from livery.workshop._queries import (
    PACKAGE_DETECT,
    PACKAGE_IDENTITY,
    QueryError,
    by_extension,
    combine_identity,
)
from livery.workshop._roots import package_directories
from livery.workshop._sparse import is_package_materialized, materialized_packages
from livery.workshop_sdk import ManifestIdentity
from workshop_installed import skip_unless_installed


def _write_root(root: Path, extensions: tuple[str, ...], *, extra: str = "") -> Path:
    listed = ", ".join(f'"{ext}"' for ext in extensions)
    (root / "workshop.toml").write_text(
        "[workspace]\n"
        'name = "acme"\n'
        'namespace = "acme"\n'
        'authors = [{ name = "Acme", email = "dev@acme.test" }]\n'
        'copyright-year = "2026"\n'
        f"extensions = [{listed}]\n"
        f"{extra}",
        encoding="utf-8",
    )
    return root


def _init_git(root: Path) -> None:
    git.run(root, "init", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as cfg:
        cfg.write(
            "[user]\n\tname = Test User\n\temail = test@acme.test\n"
            "[commit]\n\tgpgsign = false\n"
        )
    git.commit_all(root, "initial")


def _write_pyproject(
    directory: Path,
    *,
    name: str,
    description: str = "",
    build_requires: tuple[str, ...] = ("uv_build>=0.11",),
    build_backend: str = "uv_build",
    classifiers: tuple[str, ...] = (),
    dependencies: tuple[str, ...] = (),
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    reqs = ", ".join(f'"{r}"' for r in build_requires)
    cls_line = (
        f"classifiers = [{', '.join(json.dumps(c) for c in classifiers)}]\n"
        if classifiers
        else ""
    )
    desc_line = f"description = {json.dumps(description)}\n" if description else ""
    deps_line = (
        f"dependencies = [{', '.join(json.dumps(d) for d in dependencies)}]\n"
        if dependencies
        else "dependencies = []\n"
    )
    (directory / "pyproject.toml").write_text(
        "[build-system]\n"
        f"requires = [{reqs}]\n"
        f'build-backend = "{build_backend}"\n\n'
        "[project]\n"
        f'name = "{name}"\n'
        'version = "0.1.0"\n'
        f"{desc_line}{cls_line}{deps_line}",
        encoding="utf-8",
    )


def _write_cargo(
    directory: Path,
    *,
    name: str,
    description: str | None = "",
    workspace_desc: bool = False,
    publish: bool | list[str] | None = None,
    dependencies: dict[str, str] | None = None,
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["[package]", f'name = "{name}"', 'version = "0.1.0"', 'edition = "2021"']
    if workspace_desc:
        lines.append("description = { workspace = true }")
    elif description:
        lines.append(f"description = {json.dumps(description)}")
    if publish is False:
        lines.append("publish = false")
    elif publish == []:
        lines.append("publish = []")
    if dependencies:
        lines.append("\n[dependencies]")
        for dep, spec in dependencies.items():
            lines.append(f"{dep} = {spec}")
    (directory / "Cargo.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_conan(
    directory: Path,
    *,
    name: str = "",
    version: str = "",
    description: str = "",
    requires: tuple[str, ...] = (),
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    body = ["from conan import ConanFile", "", "class Pkg(ConanFile):"]
    if name:
        body.append(f'    name = "{name}"')
    if version:
        body.append(f'    version = "{version}"')
    if description:
        body.append(f'    description = "{description}"')
    if requires:
        items = ", ".join(f'"{r}"' for r in requires)
        comma = "," if len(requires) == 1 else ""
        body.append(f"    requires = ({items}{comma})")
    if len(body) == 3:
        body.append("    pass")
    (directory / "conanfile.py").write_text("\n".join(body) + "\n", encoding="utf-8")


def _write_cmake(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(demo)\n", encoding="utf-8"
    )


def _write_astro(
    directory: Path,
    *,
    name: str,
    description: str = "",
    private: bool = False,
    with_dep: bool = True,
    with_config: bool = False,
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {"name": name, "version": "0.1.0"}
    if description:
        payload["description"] = description
    if private:
        payload["private"] = True
    if with_dep:
        payload["dependencies"] = {"astro": "^5.0.0"}
    (directory / "package.json").write_text(json.dumps(payload), encoding="utf-8")
    if with_config:
        (directory / "astro.config.mjs").write_text(
            "export default {};\n", encoding="utf-8"
        )


def test_parse_manifests_rejects_invalid_entries(tmp_path: Path) -> None:
    decl = tmp_path / "extension.toml"
    assert _parse_manifests((), decl) == ()
    assert _parse_manifests(["a.toml", "b.json"], decl) == ("a.toml", "b.json")
    for bad in ([""], ["sub/a.toml"], ["sub\\a.toml"], ["."], [".."]):
        with pytest.raises(DeclarationError, match="single relative filename"):
            _parse_manifests(bad, decl)
    with pytest.raises(DeclarationError, match="more than once"):
        _parse_manifests(["a.toml", "a.toml"], decl)


def test_combine_identity_rules_and_by_extension() -> None:
    decl_path = Path("extension.toml")
    decls = {
        "base": Declaration("base", "base", decl_path),
        "child": Declaration("child", "child", decl_path, requires=("base",)),
        "peer_a": Declaration(
            "peer_a", "peer_a", decl_path, target_tables={"peer_b": {}}
        ),
        "peer_b": Declaration("peer_b", "peer_b", decl_path),
        "stranger": Declaration("stranger", "stranger", decl_path),
    }

    def lookup(name: str) -> Declaration | None:
        return decls.get(name)

    assert by_extension({"a": 1, "b": None}, lookup) == {"a": 1}
    assert combine_identity({}, lookup) is None
    assert combine_identity({"a": None}, lookup) is None

    # Single nearest wins over its dependency.
    assert combine_identity(
        {
            "base": ManifestIdentity("pkg", "base desc", True),
            "child": ManifestIdentity("pkg", "child desc", False),
        },
        lookup,
    ) == ManifestIdentity("pkg", "child desc", False)

    # Compatible peers via [for.<other>] reconcile when names agree & one publishes.
    assert combine_identity(
        {
            "peer_a": ManifestIdentity("dual", "cargo desc", False),
            "peer_b": ManifestIdentity("dual", "conan desc", True),
        },
        lookup,
    ) == ManifestIdentity("dual", "conan desc", True)

    # Unrelated peers refuse.
    with pytest.raises(QueryError, match="neither requires the other"):
        combine_identity(
            {
                "base": ManifestIdentity("a"),
                "stranger": ManifestIdentity("b"),
            },
            lookup,
        )

    # Name mismatch between compatible peers refuses.
    with pytest.raises(QueryError, match="disagree on package name"):
        combine_identity(
            {
                "peer_a": ManifestIdentity("one", "", False),
                "peer_b": ManifestIdentity("two", "", True),
            },
            lookup,
        )

    # Dual publishers among compatible peers refuse.
    with pytest.raises(QueryError, match="both publish distributions"):
        combine_identity(
            {
                "peer_a": ManifestIdentity("dual", "", True),
                "peer_b": ManifestIdentity("dual", "", True),
            },
            lookup,
        )


def test_contractless_discovery_all_ten_shapes(tmp_path: Path) -> None:
    skip_unless_installed(
        "python",
        "nanobind",
        "scikit-build-core",
        "maturin",
        "rust",
        "conan",
        "cmake",
        "cpp",
        "astro",
    )
    _write_root(
        tmp_path,
        (
            "python",
            "nanobind",
            "scikit-build-core",
            "maturin",
            "rust",
            "conan",
            "cmake",
            "cpp",
            "astro",
        ),
    )

    # 1. python-library (private classifier -> publish = False)
    _write_pyproject(
        tmp_path / "packages" / "py-lib",
        name="acme-py-lib",
        description="Python lib",
        classifiers=("Private :: Do Not Upload",),
    )
    # 2. nanobind-module (pyproject + CMakeLists + consumer conanfile)
    nb_dir = tmp_path / "packages" / "nb-mod"
    _write_pyproject(
        nb_dir,
        name="acme-nb-mod",
        description="Nanobind mod",
        build_requires=("scikit-build-core>=0.10", "nanobind>=2.5"),
        build_backend="scikit_build_core.build",
    )
    _write_cmake(nb_dir)
    _write_conan(nb_dir, requires=("acme-cpp/[^0.1.0]",))
    # 3. scikit-build-module (pyproject + CMakeLists, no nanobind)
    sk_dir = tmp_path / "packages" / "sk-mod"
    _write_pyproject(
        sk_dir,
        name="acme-sk-mod",
        description="Scikit-build mod",
        build_requires=("scikit-build-core>=0.10",),
        build_backend="scikit_build_core.build",
    )
    _write_cmake(sk_dir)
    # 4. python-cmake-library (workshop.toml sets kind = "library")
    pcl_dir = tmp_path / "packages" / "py-cmake-lib"
    _write_pyproject(
        pcl_dir,
        name="acme-py-cmake-lib",
        description="Python CMake lib",
        build_requires=("scikit-build-core>=0.10",),
        build_backend="scikit_build_core.build",
    )
    _write_cmake(pcl_dir)
    (pcl_dir / "workshop.toml").write_text(
        '[scikit-build-core]\nkind = "library"\n', encoding="utf-8"
    )
    # 5. maturin-module (pyproject + Cargo.toml)
    mat_dir = tmp_path / "packages" / "mat-mod"
    _write_pyproject(
        mat_dir,
        name="acme-mat-mod",
        description="Maturin mod",
        build_requires=("maturin>=1.8,<2",),
        build_backend="maturin",
    )
    _write_cargo(mat_dir, name="acme_mat_mod", description="Rust inner")
    # 6. rust-library (nested crates/* sub-crate) & rust-binary (publish = [])
    rs_lib = tmp_path / "packages" / "rs-lib"
    _write_cargo(rs_lib, name="acme-rs-lib", description="Rust lib")
    _write_cargo(rs_lib / "crates" / "internal", name="acme-rs-internal")
    rs_bin = tmp_path / "packages" / "rs-bin"
    _write_cargo(rs_bin, name="acme-rs-bin", description="Rust bin", publish=[])
    # 6b. crates/*-only Rust package
    rs_sub = tmp_path / "packages" / "rs-sub"
    _write_cargo(rs_sub / "crates" / "only", name="acme-rs-only", description="Sub")
    # 7. Virtual Cargo workspace group containing two crates
    virt = tmp_path / "packages" / "rs-group"
    virt.mkdir(parents=True)
    (virt / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["a", "b"]\n', encoding="utf-8"
    )
    _write_cargo(virt / "a", name="acme-group-a", description="Group A")
    _write_cargo(virt / "b", name="acme-group-b", description="Group B")
    # 8a. Cargo + consumer conanfile
    rc_cons = tmp_path / "packages" / "rs-conan-consumer"
    _write_cargo(rc_cons, name="acme-rs-consumer", description="Rust consumer")
    _write_conan(rc_cons, requires=("acme-cpp/[^0.1.0]",))
    # 8b. rust-c-library (Cargo publish = false + publishing conanfile)
    rc_pub = tmp_path / "packages" / "rs-c-lib"
    _write_cargo(rc_pub, name="acme-ffi", description="Cargo desc", publish=False)
    _write_conan(rc_pub, name="acme-ffi", version="0.1.0", description="Conan desc")
    # 9. cpp-package (CMakeLists + publishing conanfile)
    cpp_dir = tmp_path / "packages" / "cpp-lib"
    _write_cmake(cpp_dir)
    _write_conan(cpp_dir, name="acme-cpp", version="0.1.0", description="C++ lib")
    # 10. Conan-free cmake-package (workshop.toml supplies name/description)
    cmake_dir = tmp_path / "packages" / "cmake-only"
    _write_cmake(cmake_dir)
    (cmake_dir / "workshop.toml").write_text(
        'name = "acme-cmake"\ndescription = "Standalone CMake"\n', encoding="utf-8"
    )
    # 11. astro-site (via dep and via astro.config.mjs, private = true)
    _write_astro(
        tmp_path / "packages" / "web-dep",
        name="@acme/web-dep",
        description="Astro dep",
        private=True,
    )
    _write_astro(
        tmp_path / "packages" / "web-cfg",
        name="@acme/web-cfg",
        description="Astro cfg",
        with_dep=False,
        with_config=True,
    )

    assert is_group(virt, root=tmp_path) is True
    assert is_group(rs_lib, root=tmp_path) is False
    discovered = {p.path: p for p in discover_packages(tmp_path)}

    assert "packages/rs-group" not in discovered
    assert "packages/rs-lib/crates/internal" not in discovered
    assert set(discovered) == {
        "packages/py-lib",
        "packages/nb-mod",
        "packages/sk-mod",
        "packages/py-cmake-lib",
        "packages/mat-mod",
        "packages/rs-lib",
        "packages/rs-bin",
        "packages/rs-sub",
        "packages/rs-group/a",
        "packages/rs-group/b",
        "packages/rs-conan-consumer",
        "packages/rs-c-lib",
        "packages/cpp-lib",
        "packages/cmake-only",
        "packages/web-dep",
        "packages/web-cfg",
    }

    assert discovered["packages/py-lib"].extensions == ("python",)
    assert discovered["packages/py-lib"].name == "acme-py-lib"
    assert discovered["packages/py-lib"].description == "Python lib"
    assert discovered["packages/py-lib"].publish is False

    assert discovered["packages/nb-mod"].extensions == ("nanobind",)
    assert discovered["packages/nb-mod"].name == "acme-nb-mod"
    assert discovered["packages/sk-mod"].extensions == ("scikit-build-core",)
    assert discovered["packages/py-cmake-lib"].extensions == ("scikit-build-core",)
    assert discovered["packages/mat-mod"].extensions == ("maturin",)
    assert discovered["packages/mat-mod"].name == "acme-mat-mod"
    assert discovered["packages/mat-mod"].description == "Maturin mod"

    assert discovered["packages/rs-lib"].extensions == ("rust",)
    assert discovered["packages/rs-lib"].publish is True
    assert discovered["packages/rs-bin"].publish is False
    assert discovered["packages/rs-sub"].name == "acme-rs-only"
    assert discovered["packages/rs-group/a"].extensions == ("rust",)
    assert discovered["packages/rs-group/b"].extensions == ("rust",)

    assert discovered["packages/rs-conan-consumer"].extensions == ("conan", "rust")
    assert discovered["packages/rs-conan-consumer"].name == "acme-rs-consumer"
    assert discovered["packages/rs-conan-consumer"].publish is True

    assert discovered["packages/rs-c-lib"].extensions == ("conan", "rust")
    assert discovered["packages/rs-c-lib"].name == "acme-ffi"
    assert discovered["packages/rs-c-lib"].description == "Conan desc"
    assert discovered["packages/rs-c-lib"].publish is True

    assert discovered["packages/cpp-lib"].extensions == ("cmake", "conan")
    assert discovered["packages/cpp-lib"].name == "acme-cpp"
    assert discovered["packages/cpp-lib"].description == "C++ lib"

    assert discovered["packages/cmake-only"].extensions == ("cmake", "cpp")
    assert discovered["packages/cmake-only"].name == "acme-cmake"
    assert discovered["packages/cmake-only"].description == "Standalone CMake"

    assert discovered["packages/web-dep"].extensions == ("astro",)
    assert discovered["packages/web-dep"].publish is False
    assert discovered["packages/web-cfg"].extensions == ("astro",)
    assert discovered["packages/web-cfg"].publish is True

    # package_identity_problems accepts contractless & Conan-free cmake packages.
    assert package_identity_problems(tmp_path, tuple(discovered.values())) == []

    # Add retired `extensions` and duplicate `name`/`description` to verify refusals.
    from livery.footman import Failed
    from livery.workshop import load_contract
    from livery.workshop._packages import graph_problems

    py_contract = tmp_path / "packages" / "py-lib" / "workshop.toml"
    py_contract.write_text(
        'extensions = ["python"]\nname = "dup"\ndescription = "dup"\n',
        encoding="utf-8",
    )
    with pytest.raises(Failed, match="no key 'extensions'"):
        load_contract(py_contract)
    problems = package_identity_problems(tmp_path, tuple(discovered.values()))
    assert any("per-package `extensions` is retired" in p for p in problems)
    assert any("`name` must not be set" in p for p in problems)
    assert any("`description` must not be set" in p for p in problems)

    # graph_problems refuses duplicate name/description even when contract loads.
    py_contract.write_text(
        'name = "dup"\ndescription = "dup"\n',
        encoding="utf-8",
    )
    graph = graph_problems(tmp_path, discover_packages(tmp_path))
    assert any("`name` must not be set" in p for p in graph)
    assert any("`description` must not be set" in p for p in graph)


def test_dual_manifest_rust_conan_refusals(tmp_path: Path) -> None:
    skip_unless_installed("rust", "conan")
    _write_root(tmp_path, ("rust", "conan"))
    mismatch = tmp_path / "packages" / "mismatch"
    _write_cargo(mismatch, name="cargo-name", publish=False)
    _write_conan(mismatch, name="conan-name", version="0.1.0")
    with pytest.raises(ValueError, match="disagree on package name"):
        discover_packages(tmp_path)

    (mismatch / "Cargo.toml").write_text(
        '[package]\nname = "same-name"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    _write_conan(mismatch, name="same-name", version="0.1.0")
    with pytest.raises(ValueError, match="both publish distributions"):
        discover_packages(tmp_path)


def test_ambiguous_unreduced_claims_refuse(tmp_path: Path) -> None:
    skip_unless_installed("python", "rust")
    _write_root(tmp_path, ("python", "rust"))
    amb = tmp_path / "packages" / "amb"
    _write_pyproject(amb, name="acme-amb")
    _write_cargo(amb, name="acme-amb")
    with pytest.raises(ValueError, match="ambiguous manifests claimed by"):
        discover_packages(tmp_path)


def test_ambiguous_pyproject_conan_without_nanobind_refuses(tmp_path: Path) -> None:
    skip_unless_installed("python", "conan")
    _write_root(tmp_path, ("python", "conan"))
    amb = tmp_path / "packages" / "amb"
    _write_pyproject(amb, name="acme-amb")
    _write_conan(amb, requires=("dep/[^0.1.0]",))
    with pytest.raises(ValueError, match="ambiguous manifests claimed by"):
        discover_packages(tmp_path)


def test_sparse_contractless_discovery_and_materialization(tmp_path: Path) -> None:
    skip_unless_installed("python", "rust", "astro", "conan")
    _write_root(tmp_path, ("python", "rust", "astro", "conan"))
    _write_pyproject(
        tmp_path / "packages" / "py-a", name="acme-py-a", description="Py A"
    )
    _write_pyproject(
        tmp_path / "packages" / "py-b",
        name="acme-py-b",
        description="Py B",
        dependencies=("acme-py-a>=0.1.0",),
    )
    virt = tmp_path / "packages" / "rs-group"
    virt.mkdir(parents=True)
    (virt / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["c1"]\n', encoding="utf-8"
    )
    _write_cargo(virt / "c1", name="acme-c1", description="Crate 1")
    rs_nested = tmp_path / "packages" / "rs-nested"
    _write_cargo(rs_nested / "crates" / "inner", name="acme-inner", description="Inner")
    _write_astro(
        tmp_path / "packages" / "site",
        name="@acme/site",
        description="Site",
        private=True,
    )
    _init_git(tmp_path)

    git.run(
        tmp_path,
        "sparse-checkout",
        "set",
        "--cone",
        "--sparse-index",
        "packages/py-a",
    )
    assert not (tmp_path / "packages" / "py-b").exists()
    assert not (tmp_path / "packages" / "rs-group").exists()
    assert not (tmp_path / "packages" / "site").exists()

    all_pkgs = discover_packages(tmp_path)
    by_path = {p.path: p for p in all_pkgs}
    assert set(by_path) == {
        "packages/py-a",
        "packages/py-b",
        "packages/rs-group/c1",
        "packages/rs-nested",
        "packages/site",
    }
    assert by_path["packages/py-b"].name == "acme-py-b"
    assert by_path["packages/py-b"].description == "Py B"
    assert by_path["packages/rs-group/c1"].name == "acme-c1"
    assert by_path["packages/rs-nested"].name == "acme-inner"
    assert by_path["packages/site"].publish is False

    mat = materialized_packages(tmp_path, all_pkgs)
    assert [p.path for p in mat] == ["packages/py-a"]
    assert is_package_materialized(by_path["packages/py-a"]) is True
    assert is_package_materialized(by_path["packages/py-b"]) is False
    assert is_package_materialized(by_path["packages/site"]) is False

    accepted, contracts, _manifests, _nested = sparse_head_packages(
        tmp_path, ("packages",)
    )
    assert "packages/py-b" in accepted
    assert contracts == {}
    assert package_file_bytes(tmp_path, tmp_path / "packages" / "py-b", "nope") is None
    assert package_file_bytes(tmp_path, tmp_path / "outside", "pyproject.toml") is None


def test_workspace_rust_description_and_detector_queries(tmp_path: Path) -> None:
    skip_unless_installed("rust", "python", "conan", "cmake", "cpp", "astro")
    _write_root(tmp_path, ("rust", "python", "conan", "cmake", "cpp", "astro"))
    (tmp_path / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["packages/r1"]\n\n'
        '[workspace.package]\ndescription = "Inherited desc"\n',
        encoding="utf-8",
    )
    _write_cargo(tmp_path / "packages" / "r1", name="acme-r1", workspace_desc=True)
    # Verify workspace package_directories & PACKAGE_DETECT handle contractless roots.
    dirs = package_directories(tmp_path)
    assert dirs == (tmp_path / "packages" / "r1",)
    pkgs = discover_packages(tmp_path)
    assert pkgs[0].description == "Inherited desc"
    assert PACKAGE_DETECT.name == "package.detect"
    assert PACKAGE_IDENTITY.name == "package.identity"

    # Non-existent dir & malformed manifests return clean False/None.
    from livery.extensions.astro import _answers as astro_answers
    from livery.extensions.cmake import _build as cmake_build
    from livery.extensions.conan import _package as conan_pkg
    from livery.extensions.maturin import _ci as maturin_ci
    from livery.extensions.nanobind import _ci as nanobind_ci
    from livery.extensions.rust import _answers as rust_answers
    from livery.extensions.scikit.build.core import _ci as skbc_ci

    bad = tmp_path / "packages" / "bad"
    bad.mkdir()
    (bad / "pyproject.toml").write_text("not = [valid toml", encoding="utf-8")
    (bad / "Cargo.toml").write_text("not = [valid toml", encoding="utf-8")
    (bad / "conanfile.py").write_text("class Broken(:\n", encoding="utf-8")
    (bad / "CMakeLists.txt").write_text("project(bad)\n", encoding="utf-8")
    (bad / "workshop.toml").write_text("not = [valid toml", encoding="utf-8")

    assert nanobind_ci.package_detect(tmp_path)(bad) is False
    assert skbc_ci.package_detect(tmp_path)(bad) is False
    assert maturin_ci.package_detect(tmp_path)(bad) is False
    assert rust_answers.package_detect(tmp_path)(bad) is False
    assert cmake_build.package_detect(tmp_path)(bad) is False
    assert astro_answers.package_detect(tmp_path)(bad) is False
    assert conan_pkg.recipe_identity_from_text("class Broken(:\n") is None
    assert (
        conan_pkg.recipe_identity(
            Package(directory=bad, path="packages/bad", name="", depends=())
        )
        is None
    )
    from livery.workshop._sdk_host import bind_workshop_host
    from livery.workshop_sdk import PackageInfo

    with bind_workshop_host(tmp_path, extension="astro"):
        assert (
            astro_answers.package_identity(
                PackageInfo(path="packages/bad", name="bad", version="0.0.0")
            )
            is None
        )
    assert re.search(r"packages/r1", pkgs[0].path)


def test_identity_roster_materialized_and_problem_edge_branches(
    tmp_path: Path,
) -> None:
    skip_unless_installed("python", "rust")
    from livery.workshop import _identity

    _write_root(tmp_path, ("python", "rust"))
    _write_pyproject(tmp_path / "packages" / "py", name="acme-py", description="Py pkg")
    rs_sub = tmp_path / "packages" / "rs-sub"
    _write_cargo(rs_sub / "crates" / "inner", name="acme-inner")
    pkgs = discover_packages(tmp_path)
    by_path = {p.path: p for p in pkgs}

    # roster() and package_facts() work cleanly without <package>/workshop.toml.
    rows = _identity.roster(tmp_path, packages=pkgs)
    assert any(row["name"] == "acme-py" and row["dev"] == "acme-py" for row in rows)
    facts = _identity.package_facts(tmp_path, tmp_path / "packages" / "py")
    assert facts["package_dir"] == "py"

    # is_package_materialized handles crates/* manifests and missing directories.
    assert is_package_materialized(by_path["packages/rs-sub"]) is True
    missing_pkg = Package(
        directory=tmp_path / "packages" / "gone",
        path="packages/gone",
        name="gone",
        depends=(),
        extensions=("python",),
    )
    assert is_package_materialized(missing_pkg) is False

    # package_identity_problems skips invalid workshop.toml and missing contracts.
    (tmp_path / "packages" / "py" / "workshop.toml").write_text(
        "not = [valid toml", encoding="utf-8"
    )
    assert package_identity_problems(tmp_path, pkgs) == []
