"""The playground and the gallery: the module loads, the samples run, the casts play.

The docs examples themselves are files under ``docs/examples/``, run by
the workshop's examples check; nothing here reads a page for code.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Generator, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def test_playground_module_evaluates(tmp_path: Path):
    """docs/assets/playground.js is a browser ES module built around large
    template literals holding Python source. A stray backtick or `${…}`
    inside one is invisible to every Python-side rehearsal — the Python
    extracts and runs fine — but terminates the literal in JS and kills
    the whole module at load: no run links on any page, a dead playground.
    Evaluate the module the way a browser import does, minimal DOM stubbed.
    """
    # bun is the repo's JS runtime; node is the fallback because GitHub
    # runners preinstall it (and not bun), so the guard still runs in CI.
    runtime = shutil.which("bun") or shutil.which("node")
    if runtime is None:  # pragma: no cover - node is present on every CI runner
        pytest.skip("no JS runtime (bun or node) on PATH")
    probe = tmp_path / "probe.mjs"
    probe.write_text(
        'import { pathToFileURL } from "node:url";\n'
        "globalThis.window ="
        " { document$: { subscribe(fn) { globalThis.cb = fn; } } };\n"
        "globalThis.document = { getElementById: () => null,"
        " querySelector: () => null, addEventListener: () => {},"
        ' readyState: "complete" };\n'
        "globalThis.Node = { TEXT_NODE: 3, COMMENT_NODE: 8 };\n"
        "await import(pathToFileURL(process.argv[2]));\n"
        "globalThis.cb();\n",
        encoding="utf-8",
    )
    out = subprocess.run(
        [runtime, str(probe), str(DOCS / "assets" / "playground.js")],
        capture_output=True,
        text=True,
        # Generous on purpose: a loaded Windows CI runner has taken >60s to
        # cold-start node and evaluate the module (the #295 merge-run flake).
        timeout=120,
        check=False,
    )
    assert out.returncode == 0, out.stderr


def _js_source() -> str:
    return (DOCS / "assets" / "playground.js").read_text(encoding="utf-8")


@functools.cache
def _jedi_cache() -> str:
    """One parso cache per test process, warm across that process's probes."""
    import livery.footman as footman

    return str(footman.scratch_dir("playground-jedi"))


def _js_bootstrap() -> str:
    """The driver: the text of the top-level `const BOOTSTRAP = \\`…\\`;`."""
    match = re.search(r"^const BOOTSTRAP = `(.*?)`;$", _js_source(), re.S | re.M)
    assert match, "playground.js no longer defines BOOTSTRAP"
    return match.group(1)


def _js_default_files() -> dict[str, str]:
    """The editor's opening tabs: `const DEFAULT_FILES = {"name": \\`…\\`, …}`."""
    match = re.search(r"^const DEFAULT_FILES = \{(.*?)^\};$", _js_source(), re.S | re.M)
    assert match, "playground.js no longer defines DEFAULT_FILES"
    return dict(re.findall(r'"([^"]+)": `(.*?)`,', match.group(1), re.S))


#: What a probe process runs after the page's driver: one JSON request a
#: line, one JSON answer a line, with what the driver printed beside it.
#: The directory is emptied first, so a request finds its own files alone.
_DRIVER_LOOP = """
import contextlib, io, json, os, shutil, sys
replies = sys.__stdout__
for request in sys.__stdin__:
    name, arguments, prompts = json.loads(request)
    for left in list(os.scandir()):
        shutil.rmtree(left) if left.is_dir() else os.unlink(left)
    _fm_prompt_queue[:] = prompts
    noise = io.StringIO()
    with contextlib.redirect_stdout(noise), contextlib.redirect_stderr(noise):
        answer = globals()[name](*arguments)
    replies.write(json.dumps([json.loads(answer), noise.getvalue()]) + "\\n")
    replies.flush()
"""


class _Driver:
    """The shipped browser driver in CPython, one process for the module.

    The page is one process that answers every command and every question,
    and so is this: starting an interpreter and importing footman or jedi
    costs about a second, and a request after that costs milliseconds.

    It is a process of its own because the driver replaces
    `subprocess.Popen` in the whole process. That sandbox tracks footman's
    own call surface: a `run()` that grows a keyword the simulated child
    does not take breaks every task in the page, and nothing else
    exercises it, since Pyodide is not a test dependency.
    """

    def __init__(self, process: subprocess.Popen[str]) -> None:
        self._process = process

    def ask(
        self, name: str, *arguments: str, prompts: Sequence[str] = ()
    ) -> tuple[Any, str]:
        """What the driver's function *name* answers, and what it printed.

        *prompts* are the sandbox's canned answers for the page's prompt
        seam: what a person would type into the browser dialogs, in order.
        """
        assert self._process.stdin is not None and self._process.stdout is not None
        request = json.dumps([name, arguments, list(prompts)])
        self._process.stdin.write(request + "\n")
        self._process.stdin.flush()
        reply = self._process.stdout.readline()
        assert reply, "the driver died; its stderr is above"
        answer, noise = json.loads(reply)
        return answer, noise


@contextlib.contextmanager
def _driving(home: Path, *, before: str = "", after: str = "") -> Generator[_Driver]:
    """The page's driver in a process under *home*, between *before* and *after*."""
    probe = home / "probe.py"
    probe.write_text(
        before + _js_bootstrap() + "\n" + after + _DRIVER_LOOP, encoding="utf-8"
    )
    work = home / "work"
    work.mkdir()
    env = {**os.environ, "_FM_PLAYGROUND_SIM": "1", "_FM_JEDI_CACHE": _jedi_cache()}
    process = subprocess.Popen(
        [sys.executable, str(probe)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=work,
        env=env,
    )
    try:
        yield _Driver(process)
    finally:
        # Its input ending ends the loop; a process that stays is killed.
        try:
            process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()


class _Page:
    """The page's Run button and its Tab key."""

    def __init__(self, driver: _Driver) -> None:
        self._driver = driver

    def invoke(
        self,
        line: str,
        files: dict[str, str] | None = None,
        prompts: Sequence[str] = (),
    ) -> tuple[int, str]:
        """Run *line* over *files*, or over the shipped default files."""
        if files is None:
            files = _js_default_files()
            assert set(files) == {"tasks.py", "test_demo.py"}, files
        result, _ = self._driver.ask(
            "_fm_invoke", json.dumps(files), line, prompts=prompts
        )
        # The page prints both streams into the one output pane; so does this.
        return int(result["exit_code"]), str(result["stdout"]) + str(result["stderr"])

    def complete(self, files: dict[str, str], line: str) -> list[str]:
        """What Tab offers after *line*."""
        answer, _ = self._driver.ask("_fm_complete", json.dumps(files), line)
        return [candidate.split("\t")[0] for candidate in answer]


@pytest.fixture(scope="module")
def page(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Page]:
    """The page, in one process for every command the module runs."""
    with _driving(tmp_path_factory.mktemp("page")) as driver:
        yield _Page(driver)


# The browser's own `-s` (one thread, so the page always runs sequentially)
# is injected off `sys.platform == "emscripten"`, which no rehearsal can
# reach — spell it here instead.
def test_playground_default_sample_runs(page: _Page):
    """`fm check` on the default sample: lint green through the simulated
    child, then the deliberately wrong test failing with pytest's own diff —
    the first thing a visitor sees, and what the page's prose promises."""
    code, output = page.invoke("-s check")
    assert code == 1, output
    assert re.search(r"^ok\s+lint", output, re.M), output
    assert re.search(r"^FAIL\s+test", output, re.M), output
    assert "assert '4' == 'fizz'" in output, output
    assert "1 failed, 2 passed" in output, output


def test_a_second_run_tests_what_the_editor_says_then(page: _Page):
    """The page runs pytest in its own process, so a module the first run
    imported would answer the second one too if it stayed imported."""
    for value, expected in ((1, 0), (2, 1)):
        test = f"def test_it():\n    assert {value} == 1\n"
        code, output = page.invoke(
            "-s test", files={**_js_default_files(), "test_demo.py": test}
        )
        assert code == expected, output


def test_playground_default_sample_spells_its_tools(page: _Page):
    """The sample's `ruff.check("src", fix=fix)` builds the command a reader
    would write by hand, in both states of the flag."""
    for line, command in (
        ("-s --dry-run lint", "$ ruff check src"),
        ("-s --dry-run lint --fix", "$ ruff check src --fix"),
    ):
        _, output = page.invoke(line)
        assert command in output, output


def test_playground_path_requirements_pass(page: _Page):
    """A path requirement passes in the sandbox: the page's filesystem holds
    only the editor's files, so the cookbook's `Annotated[Path, isfile]`
    example would otherwise refuse before anything ran. Both seats are
    dummied — the splitter's eager CLI-token check and the executor's late
    one (variadic values) — while the rest of the validation ladder stays
    real: the `check(fn)` beside it still refuses."""
    tasks = """\
from pathlib import Path
from typing import Annotated
from livery.footman import task
from livery.footman._params import check, isfile

def semver(value: str) -> None:
    import re
    if not re.fullmatch(r"\\d+\\.\\d+\\.\\d+", value):
        raise ValueError(f"expected MAJOR.MINOR.PATCH, got {value!r}")

@task
def deploy(config: Annotated[Path, isfile],
           version: Annotated[str, check(semver)]):
    "Roll out."
    print(config, version)

@task
def overlay(*paths: Annotated[Path, isfile]):
    "Apply overlays."
    print(*paths)
"""
    files = {"tasks.py": tasks}
    code, output = page.invoke("-s deploy missing.toml 1.2.3", files=files)
    assert code == 0, output
    code, output = page.invoke("-s overlay a.toml b.toml", files=files)
    assert code == 0, output
    code, output = page.invoke("-s deploy missing.toml not-a-version", files=files)
    assert code != 0, output
    assert "MAJOR.MINOR.PATCH" in output, output


# --- the example gallery -----------------------------------------------------
#
# docs/assets/examples.json is dual-read: the playground page fetches it for
# its dropdown, these tests drive every command line of every entry through
# the shipped driver. An example that stops doing what its chip promises
# fails here, not in a visitor's browser.


def _gallery_examples():
    data = json.loads((DOCS / "assets" / "examples.json").read_text(encoding="utf-8"))
    return data["examples"]


_GALLERY = _gallery_examples()

GALLERY_FEATURES = {
    # feature -> the example that demonstrates it. The gallery grows toward
    # covering every feature; a feature listed here without a live example
    # fails, so coverage is enforced, not aspirational.
    "pre-tasks scheduled into a gate": "basics/gate",
    "keep-going collects every failure": "basics/gate",
    "dry-run shows the built command": "basics/gate",
    "typed coercion and choices teach": "typing/coercion",
    "stacked validation markers teach": "validation/deploy",
    "passthrough lands in *args": "variadic/bench",
    "prerequisites and chains": "scheduling/pipeline",
    "run() and shell pipelines": "tools/shell",
    "stdin binding and structured returns": "results/stdin-json",
    "the config cascade": "config/cascade",
    "include() mounts shared tasks": "compose/include",
    "grammar-aware completion": "completion/grammar",
    "ask() prompts in the page": "input/ask",
}


def test_gallery_entries_are_wellformed():
    ids = [example["id"] for example in _GALLERY]
    assert len(ids) == len(set(ids)), "duplicate example ids"
    for example in _GALLERY:
        assert example["title"] and example["category"] and example["blurb"], example[
            "id"
        ]
        assert example["files"], example["id"]
        for name, lines in example["files"].items():
            assert isinstance(lines, list), (example["id"], name)
            assert all(isinstance(line, str) for line in lines), (example["id"], name)
        packages = example.get("packages", [])
        assert isinstance(packages, list), example["id"]
        assert all(isinstance(p, str) and p for p in packages), example["id"]
        assert example["commands"], example["id"]
        for command in example["commands"]:
            assert command["line"] and command["note"], (example["id"], command)
            assert isinstance(command["exit"], int), (example["id"], command)
            assert command["shows"], (example["id"], command)
            prompts = command.get("prompts", [])
            assert isinstance(prompts, list), (example["id"], command)
            assert all(isinstance(p, str) for p in prompts), (example["id"], command)


def test_gallery_features_have_examples():
    ids = {example["id"] for example in _GALLERY}
    for feature, example_id in GALLERY_FEATURES.items():
        assert example_id in ids, f"{feature!r} points at missing {example_id!r}"


def test_gallery_gate_is_the_default_sample():
    """The dropdown's first entry IS the page's built-in sample — the
    fallback when examples.json cannot be fetched. Drift here would show
    two different "default" states depending on how the page loaded."""
    gate = _GALLERY[0]
    joined = {n: "\n".join(lines) + "\n" for n, lines in gate["files"].items()}
    assert joined == _js_default_files()
    match = re.search(r'^const DEFAULT_ARGS = "(.*)";$', _js_source(), re.M)
    assert match, "playground.js no longer defines DEFAULT_ARGS"
    assert gate["commands"][0]["line"] == match.group(1)


@pytest.mark.parametrize(
    ("example", "command"),
    [(e, c) for e in _GALLERY for c in e["commands"]],
    ids=[f"{e['id']}:{c['line']}" for e in _GALLERY for c in e["commands"]],
)
def test_gallery_command_lines_run_as_promised(page: _Page, example, command):
    """Every command chip of every entry, driven exactly as the page runs
    it (the leading `-s` mirrors the sandbox's own injection)."""
    files = {n: "\n".join(lines) + "\n" for n, lines in example["files"].items()}
    code, output = page.invoke(
        "-s " + command["line"],
        files=files,
        prompts=command.get("prompts", ()),
    )
    assert code == command["exit"], output
    for marker in command["shows"]:
        assert marker in output, (marker, output)


def test_playground_simulated_child_honours_the_bytes_contract(page: _Page):
    """A real Popen answers in bytes unless text mode was asked for. The
    stand-in answered str unconditionally, and platform._syscmd_file's
    `.decode()` took platform.platform() down with it in the page — a
    branch macOS rehearsals never take, so this pins the contract
    directly rather than through platform."""
    files = {
        "tasks.py": (
            "import subprocess\n"
            "from livery.footman import task\n"
            "\n"
            "@task\n"
            "def contract():\n"
            '    "Both modes of the simulated child."\n'
            '    b = subprocess.run(["file", "x"], capture_output=True)\n'
            "    t = subprocess.run(\n"
            '        ["file", "x"], capture_output=True, text=True\n'
            "    )\n"
            "    assert isinstance(b.stdout, bytes), type(b.stdout)\n"
            "    assert isinstance(t.stdout, str), type(t.stdout)\n"
            '    print("bytes and text both honoured")\n'
        )
    }
    code, output = page.invoke("-s contract", files=files)
    assert code == 0, output
    assert "bytes and text both honoured" in output, output


def test_playground_completes_the_homepages_git_branches(page: _Page):
    """The homepage's suggest(branches) parses `git branch` output — in the
    page that child is simulated, and the canned world answers with branch
    names, so Tab offers branches instead of the echo line chopped into
    words (Willem's screenshot: --branch=[simulated], --branch=git, …)."""
    files = {
        "tasks.py": (
            "from typing import Annotated\n"
            "from livery.footman import suggest, task\n"
            "from livery.tools import git\n"
            "\n"
            "def branches() -> list[str]:\n"
            '    return git.branch(format="%(refname:short)").stdout.split()\n'
            "\n"
            "@task\n"
            "def deploy(branch: Annotated[str, suggest(branches)] = 'main'):\n"
            '    "Ship a branch."\n'
        )
    }
    got = page.complete(files, "deploy --branch=")
    assert got == [
        "--branch=main",
        "--branch=develop",
        "--branch=feature/checkout-flow",
    ], got


def test_playground_dynamic_completion_answers_fresh(page: _Page):
    """A suggest() completer runs in the page — the stand-in for the
    _suggest child a real shell respawns — and reads the editor's files
    as they are NOW: two Tabs over different branches.txt contents answer
    differently, which is the whole point of a dynamic completer."""
    entry = next(e for e in _GALLERY if e["id"] == "completion/grammar")
    files = {n: "\n".join(lines) + "\n" for n, lines in entry["files"].items()}

    first = page.complete(files, "switch ")
    assert "feature/gallery" in first, first

    edited = dict(files)
    edited["branches.txt"] = "hotfix/one\nhotfix/two\n"
    second = page.complete(edited, "switch hot")
    assert second == ["hotfix/one", "hotfix/two"], second

    # The static grammar still answers, and a path value still defers to
    # a real shell's file completion (an empty answer, never candidates).
    static = page.complete(files, "deploy staging --regions=e")
    assert any("eu" in c for c in static), static
    deploy = next(e for e in _GALLERY if e["id"] == "validation/deploy")
    vfiles = {n: "\n".join(lines) + "\n" for n, lines in deploy["files"].items()}
    handoff = page.complete(vfiles, "deploy conf")
    assert handoff == [], handoff


# A ruff surface as the records hold one: the verb is a nested class in the
# rendering, the handle an attribute of that type, the flags typed and
# documented in an Args section.
_RUFF_SURFACE = {
    "": {"help": "", "wraps": False, "positional": "any", "lead": "", "options": {}},
    "check": {
        "help": "Run Ruff on the given files or directories",
        "wraps": False,
        "positional": "any",
        "lead": "",
        "options": {
            "diff": {
                "flags": ["--diff"],
                "negation": "",
                "help": "Avoid writing any fixed files back; instead, output a diff.",
                "type": "bool",
                "default": None,
                "choices": [],
            },
            "fix": {
                "flags": ["--fix"],
                "negation": "",
                "help": "Apply fixes to resolve lint violations.",
                "type": "bool",
                "default": None,
                "choices": [],
            },
            "select": {
                "flags": ["--select"],
                "negation": "",
                "help": "Comma-separated list of rule codes to enable.",
                "type": "str",
                "default": None,
                "choices": [],
            },
        },
    },
}


def _write_index(index: Path, tools: dict[str, dict[str, dict[str, Any]]]) -> None:
    """An index directory in the store's layout: *tools* maps a name to its
    versions, oldest first, each a surface (its verbs) or empty for a
    version never read.
    """
    import hashlib

    def put(data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        path = index / "objects" / "sha256" / digest[:2] / digest[2:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return "sha256:" + digest

    def tree(entries: dict[str, str]) -> str:
        listed = [
            {
                "digest": digest,
                "executable": False,
                "kind": "blob",
                "name": name,
                "size": 0,
            }
            for name, digest in entries.items()
        ]
        return put(json.dumps({"entries": listed}).encode("utf-8"))

    pointer: dict[str, dict[str, str]] = {}
    for name, versions in tools.items():
        core_doc = {
            "tool": {"name": name, "description": "", "kind": "pypi", "hosts": []},
            "versions": [{"version": v, "date": ""} for v in versions],
        }
        entry: dict[str, str] = {
            "core": put(json.dumps(core_doc).encode("utf-8")),
            "record": "x",
        }
        surface_entries: dict[str, str] = {}
        for version, verbs in versions.items():
            if verbs:
                about = {"help": "Ruff.", "platforms": ["Linux"], "extractor": 1}
                parts = {
                    "observation": put(json.dumps(about).encode("utf-8")),
                    "surface": put(json.dumps(verbs).encode("utf-8")),
                }
                surface_entries[version] = tree(parts)
        if surface_entries:
            entry["surface"] = tree(surface_entries)
        pointer[name] = entry
    (index / "pointer.json").write_text(json.dumps({"schema": 1, "tools": pointer}))


def test_the_playground_installs_the_newest_stubs_from_the_index_and_refuses_a_bad_object(
    tmp_path: Path,
) -> None:
    """The page's own installer, run in CPython over an index built here:
    refusals first. An object whose bytes do not match the digest naming
    it is refused, and a tool with no stubs is skipped; then the newest
    version's stub is rendered into the target, beside an empty `__init__`. The
    target is named: re-importing the tools package from a copy in this
    process would leave the parent package pointing at the copy for every
    later test on the worker.
    """
    import hashlib

    namespace: dict[str, Any] = {}
    exec(_js_bootstrap(), namespace)
    install = namespace["_fm_install_stubs"]

    target = tmp_path / "pkg"
    index = tmp_path / "index"
    _write_index(index, {"ruff": {"0.9.0": {}, "0.16.0": _RUFF_SURFACE}, "bare": {}})
    surface = json.dumps(_RUFF_SURFACE).encode("utf-8")
    digest = hashlib.sha256(surface).hexdigest()
    surface_object = index / "objects" / "sha256" / digest[:2] / digest[2:]
    # Bytes, not text: a text write on Windows would land CRLF and the
    # restored object would still fail its digest.
    surface_object.write_bytes(b"tampered\n")
    with pytest.raises(ValueError, match=r"sha256:" + digest + r" does not match"):
        install(index.as_uri(), target=str(target))
    surface_object.write_bytes(surface)

    assert install(index.as_uri(), target=str(target)) == 1
    text = (target / "stubs" / "ruff.pyi").read_text()
    assert "# Read from ruff 0.16.0 on Linux." in text  # the newest read
    assert "class Ruff(ToolBase[_R]):" in text and "def __call__(" in text
    assert (target / "stubs" / "__init__.pyi").read_text() == ""
    assert (target / "handles.pyi").read_text() == (
        "from livery.tools import Result\n"
        "from livery.tools_stubs.stubs.ruff import Ruff as Ruff\n"
        "\n"
        "ruff: Ruff[Result]\n"
    )
    assert not (target / "stubs" / "bare.pyi").exists()


class _Editor:
    """The shipped editor functions, asked at a place in a buffer."""

    def __init__(self, driver: _Driver) -> None:
        self._driver = driver

    def _ask(self, name: str, source: str, line: int, column: int) -> tuple[Any, str]:
        return self._driver.ask(name, "{}", source, str(line), str(column))

    def complete(
        self, source: str, line: int, column: int
    ) -> tuple[list[dict[str, Any]], str]:
        """The shipped completer's candidates, and what it printed."""
        return self._ask("_fm_editor_complete", source, line, column)

    def help(
        self, source: str, line: int, column: int
    ) -> tuple[dict[str, Any] | None, str]:
        """The shipped hover help's answer, and what it printed."""
        return self._ask("_fm_editor_help", source, line, column)

    def sighelp(
        self, source: str, line: int, column: int
    ) -> tuple[dict[str, Any] | None, str]:
        """The shipped parameter hints' answer, and what it printed."""
        return self._ask("_fm_editor_sighelp", source, line, column)


@pytest.fixture(scope="module")
def editor(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Editor]:
    """The editor over a copy of the tools package with the newest ruff stub.

    The wheel ships no stubs and jedi reads them only from inside the
    package, so the process imports a copy and installs into it from an
    index built here.
    """
    import livery.tools as tools

    home = tmp_path_factory.mktemp("editor")
    shutil.copytree(
        Path(tools.__file__).resolve().parent,
        home / "pkg" / "livery" / "tools",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    index = home / "index"
    _write_index(index, {"ruff": {"0.9.0": {}, "0.16.0": _RUFF_SURFACE}, "bare": {}})
    with _driving(
        home,
        before=f"import sys\nsys.path.insert(0, {str(home / 'pkg')!r})\n",
        after=(
            f"_fm_install_stubs({index.as_uri()!r})\n"
            "import jedi.settings\n"
            'jedi.settings.cache_directory = os.environ["_FM_JEDI_CACHE"]\n'
        ),
    ) as driver:
        yield _Editor(driver)


def test_playground_editor_completion_carries_docstrings(editor: _Editor):
    """The editor's completion asks jedi over the buffer with footman and
    toolroom importable — so a toolroom handle completes its real methods
    and carries their docstrings, which is the whole point. (The shipped
    completer swallows failures — the page must degrade to no candidates —
    but under SIM it prints the traceback, carried into the messages here.)"""
    got, err = editor.complete("import json\njson.du", 2, 7)
    labels = [c["label"] for c in got]
    assert "dump" in labels and "dumps" in labels, (labels, err)
    dump = next(c for c in got if c["label"] == "dump")
    assert "info" in dump and "obj" in dump["info"], dump

    got, err = editor.complete("from livery.tools import ruff\nruff.che", 2, 8)
    labels = [c["label"] for c in got]
    assert "check" in labels, (labels, err)


def test_playground_editor_completion_is_relevant(editor: _Editor):
    """Willem's critique, pinned: no hunting through a big list. Private
    and dunder names stay out unless nothing else answers, and the list
    caps at 20 — every kept entry a real candidate."""
    got, err = editor.complete("import json\njson.", 2, 5)
    labels = [c["label"] for c in got]
    assert labels, err
    assert len(labels) <= 20, labels
    assert not any(name.startswith("_") for name in labels), labels

    # Typing the underscore is asking for the private names.
    got, err = editor.complete("import json\njson._", 2, 6)
    labels = [c["label"] for c in got]
    assert labels and all(name.startswith("_") for name in labels), (labels, err)


def test_playground_editor_completion_ranks_like_an_ide(editor: _Editor):
    """Willem's screenshot, pinned: Ctrl-Space inside a call answered an
    alphabetical soup starting at `abs`. The IDE order instead: the call's
    own keyword parameters lead (boosted, each carrying its declaration and
    its Args prose through the __call__ reprobe — jedi drops native param
    completions for a stub handle's synthesized __call__), a name defined
    in the user's own buffer outranks an import, and builtins sink."""
    prefix = 'ruff.check("src", '
    got, err = editor.complete(
        "from livery.tools import ruff\n" + prefix,
        2,
        len(prefix),
    )
    labels = [c["label"] for c in got]
    assert "fix=" in labels, (labels, err)
    fix = next(c for c in got if c["label"] == "fix=")
    assert fix.get("boost") == 2 and "fix" in fix.get("info", ""), fix
    params = [c for c in got if c["label"].endswith("=")]
    assert any("\n\n" in c.get("info", "") for c in params), params
    rest = [c for c in got if not c["label"].endswith("=")]
    assert any(c.get("boost") == -1 for c in rest), rest

    src = "from livery.footman import task\n\n@task\ndef build_wheels():\n    pass\n\nbui\n"
    got, err = editor.complete(src, 7, 3)
    own = next((c for c in got if c["label"] == "build_wheels"), None)
    assert own is not None, (got, err)
    assert own.get("boost") == 1, own


def test_playground_hover_help_answers_signatures(editor: _Editor):
    """Hover answers about the symbol under the pointer: a name renders
    its signature and the docstring behind it. The toolroom case is the
    point — hover ruff.check and read its stub."""
    on_call = "import json\njson.dumps(1)"
    help_, err = editor.help(on_call, 2, 7)
    assert help_ is not None, err
    assert "dumps(" in help_["label"], help_

    on_name = "from livery.tools import ruff\nruff.check"
    help_, err = editor.help(on_name, 2, 7)
    assert help_ is not None, err
    # The stub's signature line, not a bare name — a Name's docstring()
    # leads with it, and dropping to `label or doc` once let a bare
    # "check" slide (Willem's screenshot). The label leads with the name
    # the source spells: the handle's synthesized signature renders its
    # CLASS, so an unfixed label said `Check(` where the code says check.
    assert help_["label"].startswith("check("), help_
    # The stub's __call__ docstring rides along: the summary line and the
    # Args section documenting every flag — the whole reason to hover.
    assert "Args:" in help_["doc"], help_
    assert "diff:" in help_["doc"], help_
    # A signature is the panel's footer and stays one line; the prose
    # leads (Willem's layout).
    assert help_["footer"] is True, help_
    assert "\n" not in help_["label"], help_

    # Hovering a keyword ARGUMENT answers about that argument — its
    # declaration as the label, its Args entry as the doc — never the
    # whole signature (Willem: "the documentation for fix").
    # A @task-decorated function in the buffer answers with ITS signature
    # and docstring — not the TaskFn protocol the decorator's static
    # annotation says it is (Willem's screenshot: hovering `test` showed
    # TaskFn(*args, **kwargs) and the protocol's prose).
    own = (
        "from livery.footman import task\n"
        "\n"
        "@task\n"
        "def build(target: str = 'app'):\n"
        '    "Compile the thing."\n'
    )
    help_, err = editor.help(own, 4, 5)
    assert help_ is not None, err
    assert help_["label"].startswith("build("), help_
    assert "Compile the thing" in help_["doc"], help_

    on_keyword = "from livery.tools import ruff\nruff.check('src', fix=True)"
    col = on_keyword.split("\n")[1].index("fix=") + 1
    help_, err = editor.help(on_keyword, 2, col)
    assert help_ is not None, err
    assert help_["label"].startswith("fix"), help_
    assert "Check(" not in help_["label"], help_
    assert "Apply fixes" in help_["doc"], help_
    # A parameter's declaration is the subject, not a signature: it
    # stays on top rather than becoming a footer.
    assert help_["footer"] is False, help_

    # What the call returns is read out of the Google-style Returns
    # section — the docstring's own answer, previously never surfaced.
    returning = (
        "def build(target: str = 'app') -> str:\n"
        '    """Compile one bundle.\n'
        "\n"
        "    Args:\n"
        "        target: Which bundle to compile.\n"
        "\n"
        "    Returns:\n"
        "        The artifact's path.\n"
        '    """\n'
        "    return target\n"
    )
    help_, err = editor.help(returning, 1, 5)
    assert help_ is not None, err
    assert help_["returns"] == "The artifact's path.", help_


def test_playground_hover_needs_a_symbol(editor: _Editor):
    """Willem's screenshot: resting the pointer just right of the comma
    in `ruff.check("src", fix=fix)` recited the callee's whole signature.
    Hover answers about a SYMBOL — no identifier under the pointer means
    no tooltip, the way every IDE behaves. Which call the cursor sits in
    is the parameter-hints panel's question now."""
    src = "from livery.tools import ruff\nfix = False\nruff.check('src', fix=fix)"
    line = src.split("\n")[2]

    # A position adjacent to an identifier still belongs to it — the
    # editor reports the gap between two characters, so the right edge
    # of a word must stay hoverable. These three touch no identifier.
    for col, what in (
        (line.index(",") + 1, "the gap right of the comma"),
        (line.index(","), "the comma itself"),
        (len(line), "past the closing bracket"),
    ):
        help_, err = editor.help(src, 3, col)
        assert help_ is None, (what, help_, err)

    # The identifiers around those gaps still answer.
    help_, err = editor.help(src, 3, line.index("fix="))
    assert help_ is not None, err
    assert help_["label"].startswith("fix"), help_


def test_playground_parameter_hints_track_the_cursor(editor: _Editor):
    """The IDE gesture for positionals: typing ( or , asks which parameter
    the cursor is on (jedi's Signature.index) and the panel answers
    prose-first (Willem's layout): docstring summary, what the call
    returns, the active parameter's Args entry — and the signature as a
    one-line footer, the callee spelled as the user typed it (never the
    tool handle's class), the active parameter's span marked for inline
    highlight. A variadic positional rides on the summary line."""
    pre = "ruff.check("
    help_, err = editor.sighelp("from livery.tools import ruff\n" + pre, 2, len(pre))
    assert help_ is not None, err
    assert help_["label"].startswith("check("), help_
    assert "\n" not in help_["label"], help_  # collapsed to one line
    assert help_["active"] == "args", help_
    assert help_["sig"][1].startswith("*args"), help_
    assert "Run Ruff" in help_["summary"], help_

    # Past the comma the highlight moves to the next parameter, and a
    # documented one answers with its own Args prose.
    src = 'def deploy(target, region="eu"):\n    pass\n\ndeploy("prod", '
    help_, err = editor.sighelp(src, 4, len('deploy("prod", '))
    assert help_ is not None, err
    assert help_["active"] == "region", help_
    assert help_["sig"] == ["deploy(target, ", 'region="eu"', ")"], help_
    pre = 'ruff.check("src", fix='
    help_, err = editor.sighelp("from livery.tools import ruff\n" + pre, 2, len(pre))
    assert help_ is not None, err
    assert help_["active"] == "fix", help_
    assert "Apply fixes" in help_["doc"], help_

    # A Google-style Returns section surfaces — the panel says what the
    # call answers with, not just what it takes.
    own = (
        "def build(target: str = 'app') -> str:\n"
        '    """Compile one bundle.\n'
        "\n"
        "    Args:\n"
        "        target: Which bundle to compile.\n"
        "\n"
        "    Returns:\n"
        "        The artifact's path.\n"
        '    """\n'
        "    return target\n"
        "\n"
        "build(\n"
    )
    help_, err = editor.sighelp(own, 12, 6)
    assert help_ is not None, err
    assert "Compile one bundle" in help_["summary"], help_
    assert help_["returns"] == "The artifact's path.", help_
    assert help_["active"] == "target", help_
    assert "Which bundle" in help_["doc"], help_

    # Outside a call there is nothing to say, and a comma inside a
    # string literal is prose, not an argument boundary.
    help_, err = editor.sighelp("x = 1\n", 1, 5)
    assert help_ is None, help_
    pre = 'run("git commit -m foo, bar'
    help_, err = editor.sighelp("from livery.footman import run\n" + pre, 2, len(pre))
    assert help_ is None, help_
