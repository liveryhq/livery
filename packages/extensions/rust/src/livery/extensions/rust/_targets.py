"""Cargo sub-crate/target projection, ``.d`` dep-info footprints, and narrowing."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import livery.footman as footman
from livery.extensions.rust._lock import digest_cargo_toml_piece
from livery.extensions.rust._splitter import (
    digest_rust_source_piece,
    discover_cfg_test_mod_files,
)
from livery.extensions.rust._toolchain import resolve_rust_tool, rust_env
from livery.workshop_sdk import (
    PART_BENCHES,
    PART_TESTS,
    Footprint,
    ManifestEdge,
    Package,
    PartRule,
    SubTarget,
    TOMLDecodeError,
    discover_packages,
    extension_set,
    open_toml,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: Workspace-relative file persisting parsed ``.d`` dep-info footprints.
DEP_FOOTPRINTS_REL = Path(".workshop") / "rust" / "dep-footprints.json"

#: Static fallback pattern detecting crates that read their version from env/macros.
_VERSION_READ_RE = re.compile(
    r'\b(?:env|option_env)!\s*\(\s*"CARGO_PKG_VERSION"\s*\)|\bcrate_version!\s*\('
)

#: Environment dep marker Cargo emits in ``.d`` dep-info files.
_ENV_DEP_VERSION_PREFIX = "# env-dep:CARGO_PKG_VERSION="

#: Windows absolute path drive prefix (e.g. ``C:/`` or ``C:\``).
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")


@dataclass(frozen=True)
class CargoTarget:
    """One Cargo compilation or test target inside a crate."""

    name: str
    kind: str
    src_path: str


@dataclass(frozen=True)
class CargoCrate:
    """Metadata for one Cargo crate discovered in a workspace package."""

    name: str
    manifest_dir: str
    targets: tuple[CargoTarget, ...]
    local_deps: tuple[str, ...] = ()
    has_build_script: bool = False


@dataclass(frozen=True)
class CargoNarrowPlan:
    """Scoped Cargo crates and target flags for build, lint, docs, and nextest."""

    build_crates: tuple[str, ...]
    clippy_crates: tuple[str, ...]
    rustdoc_crates: tuple[str, ...]
    nextest_crates: tuple[str, ...]
    nextest_target_args: tuple[str, ...] = ()
    doctest_crates: tuple[str, ...] = ()


def _norm_kind(raw_kinds: Sequence[str]) -> str:
    for candidate in ("custom-build", "test", "bench", "bin", "lib", "proc-macro"):
        if candidate in raw_kinds:
            return "lib" if candidate == "proc-macro" else candidate
    return raw_kinds[0] if raw_kinds else "lib"


def _static_crate_targets(
    root: Path, crate_dir: Path, data: Mapping[str, Any]
) -> tuple[CargoTarget, ...]:
    pkg_tbl = data.get("package")
    pkg_dict = pkg_tbl if isinstance(pkg_tbl, dict) else {}
    pkg_name = str(pkg_dict.get("name") or crate_dir.name)
    targets: list[CargoTarget] = []
    seen: set[tuple[str, str]] = set()

    def _add(name: str, kind: str, path: Path) -> None:
        key = (kind, name)
        if key in seen:
            return
        seen.add(key)
        try:
            rel = path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            rel = path.as_posix()
        targets.append(CargoTarget(name=name, kind=kind, src_path=rel))

    def _add_declared(entries: Any, kind: str) -> None:
        if not isinstance(entries, list):
            return
        for item in entries:
            if not isinstance(item, dict):
                continue
            tname = str(item.get("name") or pkg_name)
            tpath = item.get("path")
            if isinstance(tpath, str) and tpath.strip():
                _add(tname, kind, crate_dir / tpath)

    lib_tbl = data.get("lib")
    if isinstance(lib_tbl, dict):
        lib_path = str(lib_tbl.get("path") or "src/lib.rs")
        lib_name = str(lib_tbl.get("name") or pkg_name.replace("-", "_"))
        _add(lib_name, "lib", crate_dir / lib_path)
    elif (
        pkg_dict.get("autolib", True) is not False
        and (crate_dir / "src" / "lib.rs").is_file()
    ):
        _add(pkg_name.replace("-", "_"), "lib", crate_dir / "src" / "lib.rs")

    _add_declared(data.get("bin"), "bin")
    if pkg_dict.get("autobins", True) is not False:
        if (crate_dir / "src" / "main.rs").is_file():
            _add(pkg_name, "bin", crate_dir / "src" / "main.rs")
        bin_dir = crate_dir / "src" / "bin"
        if bin_dir.is_dir():
            for entry in sorted(bin_dir.iterdir(), key=lambda p: p.as_posix()):
                if entry.is_file() and entry.suffix == ".rs":
                    _add(entry.stem, "bin", entry)
                elif entry.is_dir() and (entry / "main.rs").is_file():
                    _add(entry.name, "bin", entry / "main.rs")

    _add_declared(data.get("test"), "test")
    if pkg_dict.get("autotests", True) is not False:
        tests_dir = crate_dir / "tests"
        if tests_dir.is_dir():
            for entry in sorted(tests_dir.iterdir(), key=lambda p: p.as_posix()):
                if entry.is_file() and entry.suffix == ".rs":
                    _add(entry.stem, "test", entry)
                elif entry.is_dir() and (entry / "main.rs").is_file():
                    _add(entry.name, "test", entry / "main.rs")

    _add_declared(data.get("bench"), "bench")
    if pkg_dict.get("autobenches", True) is not False:
        benches_dir = crate_dir / "benches"
        if benches_dir.is_dir():
            for entry in sorted(benches_dir.iterdir(), key=lambda p: p.as_posix()):
                if entry.is_file() and entry.suffix == ".rs":
                    _add(entry.stem, "bench", entry)
                elif entry.is_dir() and (entry / "main.rs").is_file():
                    _add(entry.name, "bench", entry / "main.rs")

    if (crate_dir / "build.rs").is_file():
        _add("build-script-build", "custom-build", crate_dir / "build.rs")
    elif isinstance(pkg_dict.get("build"), str):
        _add("build-script-build", "custom-build", crate_dir / pkg_dict["build"])

    return tuple(targets)


def _discover_crates_static(
    root: Path, crate_dirs: Sequence[Path]
) -> tuple[CargoCrate, ...]:
    root_res = root.resolve()
    parsed: list[tuple[Path, str, dict[str, Any]]] = []
    by_name: dict[str, str] = {}
    by_dir: dict[Path, str] = {}
    for cdir in crate_dirs:
        manifest = cdir / "Cargo.toml"
        if not manifest.is_file():
            continue
        try:
            data = open_toml(manifest).to_dict()
        except (OSError, TOMLDecodeError, UnicodeDecodeError):
            continue
        pkg_tbl = data.get("package")
        if not isinstance(pkg_tbl, dict):
            continue
        name = str(pkg_tbl.get("name") or cdir.name)
        rel_dir = cdir.resolve().relative_to(root_res).as_posix()
        parsed.append((cdir, name, data))
        by_name[name] = name
        by_dir[cdir.resolve()] = name
    crates: list[CargoCrate] = []
    for cdir, name, data in parsed:
        local_deps: set[str] = set()
        for sec in ("dependencies", "build-dependencies"):
            tbl = data.get(sec)
            if not isinstance(tbl, dict):
                continue
            for raw_key, spec in tbl.items():
                if isinstance(spec, dict):
                    raw_path = spec.get("path")
                    if isinstance(raw_path, str) and raw_path.strip():
                        target_name = by_dir.get((cdir / raw_path).resolve())
                        if target_name and target_name != name:
                            local_deps.add(target_name)
                            continue
                    dep_name = str(spec.get("package") or raw_key)
                else:
                    dep_name = raw_key
                if dep_name in by_name and dep_name != name:
                    local_deps.add(dep_name)
        targets = _static_crate_targets(root, cdir, data)
        has_build = any(t.kind == "custom-build" for t in targets)
        rel_dir = cdir.resolve().relative_to(root_res).as_posix()
        crates.append(
            CargoCrate(
                name=name,
                manifest_dir=rel_dir,
                targets=targets,
                local_deps=tuple(sorted(local_deps)),
                has_build_script=has_build,
            )
        )
    return tuple(sorted(crates, key=lambda c: c.name))


def _discover_crates_via_metadata(root: Path) -> tuple[CargoCrate, ...] | None:
    if not (root / "Cargo.toml").is_file():
        return None
    try:
        cargo = resolve_rust_tool(root, "cargo")
    except Exception:
        return None
    res = footman.run(
        [str(cargo), "metadata", "--no-deps", "--format-version=1", "--locked"],
        cwd=root,
        env=rust_env(root),
        nofail=True,
        recorded=False,
    )
    if res.code != 0:
        return None
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError:
        return None
    raw_pkgs = data.get("packages")
    if not isinstance(raw_pkgs, list):
        return None
    root_res = root.resolve()
    ws_names = {
        str(entry.get("name", "")) for entry in raw_pkgs if isinstance(entry, dict)
    }
    crates: list[CargoCrate] = []
    for entry in raw_pkgs:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        manifest_raw = str(entry.get("manifest_path") or "")
        if not name or not manifest_raw:
            continue
        manifest_path = Path(manifest_raw).resolve()
        try:
            rel_dir = manifest_path.parent.relative_to(root_res).as_posix()
        except ValueError:
            continue
        targets: list[CargoTarget] = []
        for raw_t in entry.get("targets") or ():
            if not isinstance(raw_t, dict):
                continue
            kinds = [str(k) for k in (raw_t.get("kind") or ())]
            t_src = str(raw_t.get("src_path") or "")
            try:
                rel_src = Path(t_src).resolve().relative_to(root_res).as_posix()
            except ValueError:
                rel_src = t_src
            targets.append(
                CargoTarget(
                    name=str(raw_t.get("name") or name),
                    kind=_norm_kind(kinds),
                    src_path=rel_src,
                )
            )
        local_deps: set[str] = set()
        for raw_d in entry.get("dependencies") or ():
            if not isinstance(raw_d, dict):
                continue
            if raw_d.get("kind") in (None, "build"):
                dep_name = str(raw_d.get("name") or "")
                if dep_name in ws_names and dep_name != name:
                    local_deps.add(dep_name)
        has_build = any(t.kind == "custom-build" for t in targets)
        crates.append(
            CargoCrate(
                name=name,
                manifest_dir=rel_dir,
                targets=tuple(targets),
                local_deps=tuple(sorted(local_deps)),
                has_build_script=has_build,
            )
        )
    return tuple(sorted(crates, key=lambda c: c.name))


def _package_crate_dirs(package: Package) -> tuple[Path, ...]:
    dirs: list[Path] = []
    if (package.directory / "Cargo.toml").is_file():
        dirs.append(package.directory)
    crates_dir = package.directory / "crates"
    if crates_dir.is_dir():
        for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix()):
            if child.is_dir() and (child / "Cargo.toml").is_file():
                dirs.append(child)
    return tuple(dirs)


def discover_cargo_crates(
    root: Path,
    package: Package | None = None,
    *,
    use_metadata: bool = True,
) -> tuple[CargoCrate, ...]:
    """Discover Cargo crates and targets via ``cargo metadata`` or static fallback."""
    crates: tuple[CargoCrate, ...] | None = (
        _discover_crates_via_metadata(root) if use_metadata else None
    )
    if crates is None:
        all_dirs: list[Path] = []
        if package is not None:
            all_dirs.extend(_package_crate_dirs(package))
        elif (root / "workshop.toml").is_file():
            for member in discover_packages(root):
                if "rust" in extension_set(member):
                    all_dirs.extend(_package_crate_dirs(member))
        elif (root / "Cargo.toml").is_file():
            all_dirs.append(root)
        crates = _discover_crates_static(root, all_dirs)
    if package is None:
        return crates
    prefix = f"{package.path}/"
    return tuple(
        c
        for c in crates
        if c.manifest_dir == package.path or c.manifest_dir.startswith(prefix)
    )


def part_rules(package: Package) -> tuple[PartRule, ...]:
    """Answer ``graph.part-rules`` for Rust tests, benches, and test modules."""
    if "rust" not in extension_set(package):
        return ()
    test_patterns: list[str] = ["tests/**"]
    for crate_dir in _package_crate_dirs(package):
        rel_prefix = (
            ""
            if crate_dir.resolve() == package.directory.resolve()
            else crate_dir.resolve().relative_to(package.directory.resolve()).as_posix()
            + "/"
        )
        for pat in discover_cfg_test_mod_files(crate_dir):
            test_patterns.append(f"{rel_prefix}{pat}")
    return (
        PartRule(part=PART_TESTS, patterns=tuple(test_patterns), precedence=25),
        PartRule(part=PART_BENCHES, directories=("benches",), precedence=25),
    )


def subtargets(package: Package) -> tuple[SubTarget, ...]:
    """Answer ``graph.subtargets`` projecting ``crates/*`` sub-crates into the graph."""
    if "rust" not in extension_set(package):
        return ()
    crates_dir = package.directory / "crates"
    if not crates_dir.is_dir():
        return ()
    sub_dirs = [
        child
        for child in sorted(crates_dir.iterdir(), key=lambda p: p.as_posix())
        if child.is_dir() and (child / "Cargo.toml").is_file()
    ]
    if not sub_dirs:
        return ()
    crates = _discover_crates_static(package.root, _package_crate_dirs(package))
    by_crate_name = {c.name: c for c in crates}
    out: list[SubTarget] = []
    for sub_dir in sub_dirs:
        sub_rel_in_pkg = f"crates/{sub_dir.name}"
        sub_manifest_dir = f"{package.path}/{sub_rel_in_pkg}"
        crate = next((c for c in crates if c.manifest_dir == sub_manifest_dir), None)
        if crate is None:
            continue
        edges: list[ManifestEdge] = []
        for dep_name in crate.local_deps:
            dep_crate = by_crate_name.get(dep_name)
            if dep_crate is not None and dep_crate.manifest_dir != crate.manifest_dir:
                edges.append(
                    ManifestEdge(target=dep_crate.manifest_dir, kind="runtime")
                )
        local_test_pats = ("tests/**", *discover_cfg_test_mod_files(sub_dir))
        out.append(
            SubTarget(
                name=sub_rel_in_pkg,
                directory=sub_rel_in_pkg,
                edges=tuple(edges),
                part_rules=(
                    PartRule(part=PART_TESTS, patterns=local_test_pats, precedence=25),
                    PartRule(
                        part=PART_BENCHES, directories=("benches",), precedence=25
                    ),
                ),
            )
        )
    return tuple(out)


def _split_dep_tokens(raw: str) -> list[str]:
    """Split Makefile prerequisite tokens, respecting backslash-escaped spaces."""
    tokens: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n and raw[i + 1] == " ":
            buf.append(" ")
            i += 2
            continue
        if ch in (" ", "\t"):
            if buf:
                tokens.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def _find_dep_colon(line: str) -> int:
    """Return index of Makefile rule separator ``:`` skipping Windows drive prefixes."""
    start = 2 if _WIN_DRIVE_RE.match(line) else 0
    return line.find(":", start)


def parse_depinfo(text: str, root: Path) -> tuple[tuple[str, ...], bool]:
    """Parse Cargo ``.d`` dep-info into ``(repo_rel_files, reads_pkg_version)``."""
    reads_version = False
    files: set[str] = set()
    root_res = root.resolve()
    unfolded: list[str] = []
    acc = ""
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            if line.strip().startswith(_ENV_DEP_VERSION_PREFIX):
                reads_version = True
            continue
        if line.endswith("\\"):
            acc += line[:-1] + " "
            continue
        unfolded.append(acc + line)
        acc = ""
    if acc:
        unfolded.append(acc)
    for entry in unfolded:
        colon = _find_dep_colon(entry)
        if colon == -1:
            continue
        rhs = entry[colon + 1 :].strip()
        for token in _split_dep_tokens(rhs):
            cleaned = token.replace("\\", "/")
            p = Path(token)
            if not p.is_absolute():
                p = root_res / cleaned
            try:
                rel = p.resolve().relative_to(root_res).as_posix()
            except ValueError:
                continue
            files.add(rel)
    return tuple(sorted(files)), reads_version


def depinfo_to_footprint(
    root: Path, crate_manifest_rel: str, depinfo_text: str
) -> Footprint:
    """Build a `Footprint` from Cargo ``.d`` dep-info and ``CARGO_PKG_VERSION``."""
    dep_files, reads_version = parse_depinfo(depinfo_text, root)
    file_digests: dict[str, str] = {}
    for rel in dep_files:
        full = root / rel
        if full.is_file():
            file_digests[rel] = hashlib.sha256(full.read_bytes()).hexdigest()
    manifest_full = root / crate_manifest_rel
    pieces: dict[tuple[str, str], str] = {}
    if manifest_full.is_file():
        raw = manifest_full.read_bytes()
        piece_name = "package.version" if reads_version else "build-inputs"
        pieces[(crate_manifest_rel, piece_name)] = digest_cargo_toml_piece(
            root, crate_manifest_rel, piece_name, raw
        )
    return Footprint(files=file_digests, pieces=pieces)


def collect_target_dep_footprints(
    root: Path, target_dir: Path | None = None
) -> dict[str, Footprint]:
    """Scan ``target/**/deps/*.d`` and persist dep-footprints JSON."""
    tdir = target_dir or (root / "target")
    if not tdir.is_dir():
        return {}
    by_crate_dir: dict[str, str] = {}
    for crate in discover_cargo_crates(root, use_metadata=False):
        norm = crate.name.replace("-", "_")
        by_crate_dir[norm] = f"{crate.manifest_dir}/Cargo.toml"
    collected: dict[str, Footprint] = {}
    for dep_file in sorted(tdir.rglob("*.d"), key=lambda p: p.as_posix()):
        if "deps" not in dep_file.parts:
            continue
        stem = dep_file.stem
        crate_key = stem.rpartition("-")[0] if "-" in stem else stem
        crate_key = crate_key.removeprefix("lib")
        manifest_rel = by_crate_dir.get(crate_key)
        if manifest_rel is None:
            continue
        text = dep_file.read_text("utf-8", errors="replace")
        fp = depinfo_to_footprint(root, manifest_rel, text)
        existing = collected.get(crate_key)
        if existing is None:
            collected[crate_key] = fp
        else:
            collected[crate_key] = Footprint(
                files={**existing.files, **fp.files},
                pieces={**existing.pieces, **fp.pieces},
            )
    if collected:
        dest = root / DEP_FOOTPRINTS_REL
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            name: {
                "files": dict(sorted(fp.files.items())),
                "pieces": {f"{p}#{k}": v for (p, k), v in sorted(fp.pieces.items())},
            }
            for name, fp in sorted(collected.items())
        }
        dest.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return collected


def _crate_reads_pkg_version(root: Path, crate: CargoCrate) -> bool:
    fp_file = root / DEP_FOOTPRINTS_REL
    if fp_file.is_file():
        try:
            raw = json.loads(fp_file.read_text("utf-8"))
        except (OSError, ValueError):
            raw = {}
        entry = raw.get(crate.name.replace("-", "_")) if isinstance(raw, dict) else None
        if isinstance(entry, dict):
            pieces = entry.get("pieces")
            if isinstance(pieces, dict):
                return any(str(k).endswith("#package.version") for k in pieces)
    cdir = root / crate.manifest_dir
    for rs_file in sorted(cdir.rglob("*.rs"), key=lambda p: p.as_posix()):
        try:
            text = rs_file.read_text("utf-8", errors="replace")
        except OSError:
            continue
        if _VERSION_READ_RE.search(text):
            return True
    return False


def _reverse_crate_dependents(
    crates: Sequence[CargoCrate], seeds: set[str]
) -> set[str]:
    rev: dict[str, set[str]] = {}
    for crate in crates:
        for dep in crate.local_deps:
            rev.setdefault(dep, set()).add(crate.name)
    reached = set(seeds)
    stack = list(seeds)
    while stack:
        cur = stack.pop()
        for parent in rev.get(cur, ()):
            if parent not in reached:
                reached.add(parent)
                stack.append(parent)
    return reached


def _owning_crate(rel_path: str, crates: Sequence[CargoCrate]) -> CargoCrate | None:
    best: CargoCrate | None = None
    best_len = -1
    for crate in crates:
        prefix = f"{crate.manifest_dir}/"
        if (rel_path == crate.manifest_dir or rel_path.startswith(prefix)) and len(
            crate.manifest_dir
        ) > best_len:
            best = crate
            best_len = len(crate.manifest_dir)
    return best


def narrow_cargo_targets(
    root: Path,
    packages: Sequence[Package],
    *,
    changed_paths: Sequence[str] | None = None,
    before_bytes: Mapping[str, bytes] | None = None,
    use_metadata: bool = False,
) -> CargoNarrowPlan:
    """Narrow Cargo crates, rustdoc, and nextest targets for *changed_paths*."""
    all_crates: list[CargoCrate] = []
    if use_metadata and (root / "Cargo.toml").is_file():
        meta = _discover_crates_via_metadata(root)
        if meta is not None:
            all_crates = list(meta)
    if not all_crates:
        all_dirs: list[Path] = []
        seen_dirs: set[Path] = set()
        for pkg in packages:
            for cdir in _package_crate_dirs(pkg):
                resolved = cdir.resolve()
                if resolved not in seen_dirs:
                    seen_dirs.add(resolved)
                    all_dirs.append(cdir)
        all_crates = list(_discover_crates_static(root, all_dirs))
    all_crates.sort(key=lambda c: c.name)
    all_names = tuple(c.name for c in all_crates)
    all_libs = tuple(
        c.name for c in all_crates if any(t.kind == "lib" for t in c.targets)
    )
    if not all_names or changed_paths is None:
        return CargoNarrowPlan(
            build_crates=all_names,
            clippy_crates=all_names,
            rustdoc_crates=all_libs,
            nextest_crates=all_names,
            doctest_crates=all_libs,
        )

    old_map = before_bytes or {}
    source_seeds: set[str] = set()
    test_only_crates: set[str] = set()
    version_only_crates: set[str] = set()
    int_test_targets: set[str] = set()
    saw_non_int_test = False
    saw_unknown = False

    for raw_path in changed_paths:
        rel = raw_path.replace("\\", "/").lstrip("./")
        owner = _owning_crate(rel, all_crates)
        if owner is None:
            saw_unknown = True
            break
        crate_rel = rel[len(owner.manifest_dir) + 1 :]
        if crate_rel == "Cargo.toml" and rel in old_map and (root / rel).is_file():
            new_raw = (root / rel).read_bytes()
            if digest_cargo_toml_piece(
                root, rel, "build-inputs", old_map[rel]
            ) == digest_cargo_toml_piece(root, rel, "build-inputs", new_raw):
                version_only_crates.add(owner.name)
                if _crate_reads_pkg_version(root, owner):
                    source_seeds.add(owner.name)
                continue
        if rel.endswith(".rs"):
            if crate_rel.startswith("tests/"):
                test_only_crates.add(owner.name)
                target_match = next(
                    (
                        t.name
                        for t in owner.targets
                        if t.kind == "test" and t.src_path == rel
                    ),
                    None,
                )
                if target_match is not None:
                    int_test_targets.add(target_match)
                else:
                    saw_non_int_test = True
                continue
            if rel in old_map and (root / rel).is_file():
                new_raw = (root / rel).read_bytes()
                if digest_rust_source_piece(
                    root, rel, "source", old_map[rel]
                ) == digest_rust_source_piece(root, rel, "source", new_raw):
                    test_only_crates.add(owner.name)
                    saw_non_int_test = True
                    continue
        source_seeds.add(owner.name)
        saw_non_int_test = True

    if saw_unknown:
        return CargoNarrowPlan(
            build_crates=all_names,
            clippy_crates=all_names,
            rustdoc_crates=all_libs,
            nextest_crates=all_names,
            doctest_crates=all_libs,
        )

    propagated = _reverse_crate_dependents(all_crates, source_seeds)
    active = tuple(sorted(propagated | test_only_crates))
    if not active and version_only_crates:
        return CargoNarrowPlan(
            build_crates=(),
            clippy_crates=(),
            rustdoc_crates=(),
            nextest_crates=(),
            doctest_crates=(),
        )
    rustdoc = tuple(
        sorted(
            c.name for c in all_crates if c.name in propagated and c.name in all_libs
        )
    )
    if source_seeds or saw_non_int_test or not int_test_targets:
        target_args: tuple[str, ...] = ()
        doctests = tuple(
            sorted(
                c.name for c in all_crates if c.name in active and c.name in all_libs
            )
        )
    else:
        target_args = tuple(
            arg for name in sorted(int_test_targets) for arg in ("--test", name)
        )
        doctests = ()
    return CargoNarrowPlan(
        build_crates=active,
        clippy_crates=active,
        rustdoc_crates=rustdoc,
        nextest_crates=active,
        nextest_target_args=target_args,
        doctest_crates=doctests,
    )
