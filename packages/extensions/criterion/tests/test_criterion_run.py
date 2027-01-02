"""Running a crate's benchmarks and reading the files Criterion saves."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

import livery.extensions.rust as rust
from livery.extensions.benchmarks import RESULTS_VARIABLE, Request, Result
from livery.extensions.criterion import _run
from livery.workshop_sdk import ExecRequest, ExecResult

CRITERION = _run.tools(Path())["criterion"]


def save(home: Path, name: str, median: float = 5.0) -> Path:
    """Write the files that Criterion 0.8 saves for one benchmark."""
    at = home / name.replace("/", "_") / "new"
    at.mkdir(parents=True)
    interval = {
        "confidence_level": 0.95,
        "lower_bound": median - 1,
        "upper_bound": median + 1,
    }
    estimate = {
        "confidence_interval": interval,
        "point_estimate": median,
        "standard_error": 0.1,
    }
    files: dict[str, object] = {
        "benchmark": {"group_id": name, "full_id": name, "title": name},
        "estimates": {"mean": estimate, "median": estimate, "slope": None},
        "sample": {"sampling_mode": "Flat", "iters": [1.0, 1.0], "times": [4.0, 6.0]},
    }
    for file, data in files.items():
        (at / f"{file}.json").write_text(json.dumps(data))
    return at


def answer(code: int = 0, out: str = "", err: str = "") -> ExecResult:
    return ExecResult(
        exit_code=code, stdout=out.encode(), stderr=err.encode(), duration_ms=1
    )


Cargo = Callable[[ExecRequest], ExecResult]


@pytest.fixture
def crate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[Cargo], None]:
    """A workspace with the crate ``packages/acme``; the answer sets what cargo does."""
    packages = (
        SimpleNamespace(path="packages/acme", extensions=("cpp", "rust")),
        SimpleNamespace(path="packages/snake", extensions=("python",)),
    )
    monkeypatch.setattr(_run, "discover_packages", lambda _tree: packages)
    monkeypatch.setattr(_run, "_workspace", lambda: tmp_path)
    monkeypatch.setattr(rust, "crate_names_of", lambda _package: ("acme",))
    monkeypatch.setattr(rust, "rust_env", lambda _root: {"RUSTFLAGS": "-Cslow"})
    monkeypatch.setattr(rust, "resolve_rust_tool", lambda _root, name: Path(name))
    metadata = {
        "packages": [
            {"name": "other", "targets": [{"kind": ["bench"], "name": "theirs"}]},
            {
                "name": "acme",
                "targets": [
                    {"kind": ["lib"], "name": "acme"},
                    {"kind": ["bench"], "name": "beads"},
                    {
                        "kind": ["bench"],
                        "name": "rods",
                        "required-features": ["fs", "http"],
                    },
                ],
            },
        ]
    }

    def use(cargo: Cargo) -> None:
        def execute(request: ExecRequest) -> ExecResult:
            if request.argv[1] == "metadata":
                return answer(out=json.dumps(metadata))
            return cargo(request)

        monkeypatch.setattr(_run, "sdk_exec", execute)

    return use


def request_for(
    root: Path, part: str, *, only: str = "", quick: bool = False
) -> Request:
    scratch = root / "scratch"
    scratch.mkdir()
    tree = root / ".workshop" / "tree"
    return Request(tree, "packages/acme", part, only, quick, root / "build", scratch)


def test_a_benchmark_that_crashes_is_reported_with_its_output(
    tmp_path: Path, crate: Callable[[Cargo], None]
) -> None:
    crate(lambda _: answer(101, err="thread 'main' panicked"))
    with pytest.raises(ValueError, match=r"cargo bench exited 101:\nthread 'main'"):
        CRITERION.run(request_for(tmp_path, "beads"))


def test_a_manifest_that_cargo_refuses_is_reported(
    tmp_path: Path,
    crate: Callable[[Cargo], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crate(lambda _: answer())
    monkeypatch.setattr(_run, "sdk_exec", lambda _: answer(101, err="bad manifest"))
    with pytest.raises(ValueError, match=r"cargo metadata exited 101:\nbad manifest"):
        CRITERION.parts(tmp_path, "packages/acme")


@pytest.mark.parametrize(
    ("file", "text"),
    [
        ("estimates", "not json"),
        ("estimates", '{"mean": {}}'),
        ("estimates", '{"median": {"point_estimate": "fast"}}'),
        ("benchmark", "[]"),
        ("sample", None),
    ],
)
def test_a_file_of_another_form_is_refused_by_its_place(
    file: str, text: str | None, tmp_path: Path
) -> None:
    at = save(tmp_path, "add") / f"{file}.json"
    if text is None:
        at.unlink()
    else:
        at.write_text(text)
    with pytest.raises(ValueError, match="cannot be read") as refused:
        _run.read_saved(tmp_path)
    assert str(at.parent) in str(refused.value)


def test_the_parts_are_the_benchmark_programs_of_the_crate(
    tmp_path: Path, crate: Callable[[Cargo], None]
) -> None:
    crate(lambda _: answer())
    assert CRITERION.parts(tmp_path, "packages/acme") == ("beads", "rods")
    assert CRITERION.parts(tmp_path, "packages/snake") == ()
    assert CRITERION.parts(tmp_path, "packages/absent") == ()


def test_parts_of_several_crates_name_their_crate(
    tmp_path: Path, crate: Callable[[Cargo], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[ExecRequest] = []

    def cargo(request: ExecRequest) -> ExecResult:
        asked.append(request)
        return answer()

    crate(cargo)
    monkeypatch.setattr(rust, "crate_names_of", lambda _package: ("acme", "other"))
    parts = ("other/theirs", "acme/beads", "acme/rods")
    assert CRITERION.parts(tmp_path, "packages/acme") == parts
    assert CRITERION.run(request_for(tmp_path, "other/theirs")) == ()
    assert {"--package=other", "--bench=theirs"} <= set(asked[0].argv)


def test_a_run_reads_criterion_and_what_the_program_wrote_itself(
    tmp_path: Path, crate: Callable[[Cargo], None]
) -> None:
    asked: list[ExecRequest] = []

    def cargo(request: ExecRequest) -> ExecResult:
        asked.append(request)
        save(Path(request.env["CRITERION_HOME"]), "add/1")
        rows = [
            {"name": name, "metric": "memory", "unit": "bytes", "value": 9}
            for name in ("add all", "sub all")
        ]
        Path(request.env[RESULTS_VARIABLE]).write_text(
            "\n".join(json.dumps(row) for row in rows)
        )
        return answer()

    crate(cargo)
    found = CRITERION.run(request_for(tmp_path, "rods", only="add", quick=True))
    assert found == (
        Result("add/1", "time", "ns", 5.0, 4.0, 6.0, 2),
        Result("add all", "memory", "bytes", 9.0, 9.0, 9.0),
    )
    (request,) = asked
    assert request.argv == (
        "cargo",
        "bench",
        "--locked",
        "--package=acme",
        "--bench=rods",
        "--features=fs,http",
        "--",
        "add",
        "--quick",
    )
    assert request.cwd == ".workshop/tree"
    assert request.env["CARGO_TARGET_DIR"] == str(tmp_path / "build")
    # The host takes these out of the environment.
    assert request.env["RUSTFLAGS"] == request.env["CARGO_ENCODED_RUSTFLAGS"] == "\0"


def test_the_workspace_is_the_one_that_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_run, "answer", lambda _name: "/work")
    assert _run._workspace() == Path("/work")
