"""An extension.toml, read without importing the extension: refusals, then the read."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from livery.workshop._declaration import (
    Additions,
    CodedFix,
    Declaration,
    DeclarationError,
    Reference,
    read,
)
from workshop_extension_fakes import fake_extensions
from workshop_installed import skip_unless_installed

BODIES = """\
def judge(ctx):
    del ctx


def mend(ctx):
    del ctx
"""


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """An importable package ``acme_declared`` with step bodies and no declaration."""
    directory = tmp_path / "site" / "acme_declared"
    directory.mkdir(parents=True)
    (directory / "_steps.py").write_text(BODIES)
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    importlib.invalidate_caches()
    yield directory
    sys.modules.pop("acme_declared._steps", None)
    sys.modules.pop("acme_declared", None)


def _declare(package: Path, text: str) -> Declaration:
    (package / "extension.toml").write_text(text)
    found = read("acme", "acme_declared")
    assert found is not None
    return found


def _refusal(package: Path, text: str) -> str:
    (package / "extension.toml").write_text(text)
    with pytest.raises(DeclarationError) as caught:
        read("acme", "acme_declared")
    return str(caught.value)


STEP = '[phases.lint.acme]\nmain = "acme_declared._steps:judge"\n'
WORDS_STEP = (
    '[phases.lint.acme]\ntools = ["acme"]\nmain = ["acme", "check", "{paths}"]\n'
)


# The refusals first.


def test_an_unknown_key_in_extension_toml_refuses_naming_the_file_and_the_nearest(
    package: Path,
) -> None:
    refused = _refusal(package, '[extension]\nlevels = ["workspace"]\n')
    assert refused == (
        f"{package / 'extension.toml'}:\n"
        "  [extension] has no key 'levels': it takes api-version, description,"
        " dormant-until, manifests, plugin, requires, tags"
    )
    refused = _refusal(package, STEP + "input = {}\n")
    assert "[phases.lint.acme] has no key 'input'" in refused
    assert "did you mean 'inputs'?" in refused


def test_the_old_tools_table_in_extension_toml_refuses_naming_toolroom(
    package: Path,
) -> None:
    refused = _refusal(package, '[tools]\nrequires = ["docker>=27"]\n')
    assert "the top level has no key 'tools'" in refused
    assert "did you mean 'toolroom'?" in refused


def test_a_value_of_the_wrong_type_or_outside_its_set_refuses(package: Path) -> None:
    assert "extension.api-version is a string ('1'); it takes an integer" in _refusal(
        package, '[extension]\napi-version = "1"\n'
    )
    refused = _refusal(package, STEP + 'scope = "packages"\n')
    assert (
        "phases.lint.acme.scope is 'packages'; it takes one of workspace, package"
        in (refused)
    )
    assert "did you mean 'package'?" in refused
    assert "phases.lint is a string" in _refusal(package, '[phases]\nlint = "acme"\n')


def test_a_key_spelled_with_an_underscore_refuses_naming_its_spelling(
    package: Path,
) -> None:
    refused = _refusal(package, "[extension]\napi_version = 1\n")
    assert refused == (
        f"{package / 'extension.toml'}: keys are kebab-case; found"
        " extension.api_version (spell it api-version)"
    )
    # A name the author chooses is data: a fragment's file, an env variable.
    _declare(
        package,
        STEP
        + "inputs = { always = true }\n"
        + '[phases.lint.acme.fragments]\n".vscode/settings.json" = "{}"\n'
        + '[env.MY_VAR]\nvalue = "1"\ndoc = "sets a test variable"\n',
    )


def test_a_reference_that_does_not_import_refuses_at_mount(package: Path) -> None:
    where = package / "extension.toml"
    assert _refusal(package, STEP.replace(":judge", ":jduge")) == (
        f"{where}: phases.lint.acme.main names jduge, which acme_declared._steps"
        " does not define at its top level; did you mean 'judge'?"
    )
    assert _refusal(package, STEP.replace("._steps:", "._stpes:")) == (
        f"{where}: phases.lint.acme.main names acme_declared._stpes, which"
        " acme_declared does not contain"
    )
    assert _refusal(package, STEP.replace("acme_declared._steps", "json")) == (
        f"{where}: phases.lint.acme.main names json, outside the extension's package"
        " acme_declared; a reference names the extension's own code"
    )
    assert "a reference is 'module:function'" in _refusal(
        package, STEP.replace(":judge", "")
    )
    # Read from the source: nothing of the extension was imported.
    assert "acme_declared._steps" not in sys.modules


def test_words_name_one_tool_and_a_matrix_key_has_values(package: Path) -> None:
    where = package / "extension.toml"
    # Every mode runs the tool main names first.
    assert _refusal(package, WORDS_STEP + 'fix = ["other", "--fix"]\n') == (
        f"{where}: phases.lint.acme.fix runs other, and main runs acme: a step"
        " runs one tool"
    )
    assert _refusal(package, WORDS_STEP + 'safe-fix = ["acme", "--safe"]\n') == (
        f"{where}: phases.lint.acme.safe-fix is declared without fix: a step that"
        " fixes safely fixes too"
    )
    assert _refusal(package, WORDS_STEP + "matrix = { platform = [] }\n") == (
        f"{where}: phases.lint.acme.matrix.platform has no values: a matrix key"
        " runs one call per value"
    )
    assert _refusal(package, STEP + 'matrix = { platform = ["linux"] }\n') == (
        f"{where}: phases.lint.acme.matrix belongs to a step in words, and this"
        " one runs code; declare main as words, the tool's name then its"
        " arguments, or drop the key"
    )


def test_a_step_in_words_reads_its_words_and_imports_nothing(package: Path) -> None:
    found = _declare(
        package,
        '[phases.typecheck.acme]\ntools = ["acme"]\n'
        'main = ["acme", "--platform={platform}", "{arguments}"]\n'
        'fix = ["acme", "--fix"]\nsafe-fix = ["acme", "--fix", "--safe"]\n'
        'env = { ACME_COLOR = "never" }\n'
        'matrix = { platform = ["linux", "win32"] }\n'
        "inputs = { always = true }\n",
    )
    (record,) = found.additions.steps
    assert record.words is not None
    assert record.words.judge == ("acme", "--platform={platform}", "{arguments}")
    assert record.words.env == (("ACME_COLOR", "never"),)
    assert record.words.matrix == (("platform", ("linux", "win32")),)
    assert str(record.run) == "acme --platform={platform} {arguments}"
    assert record.fix is not None and str(record.fix) == "acme --fix"
    assert record.arguments is True
    assert "acme_declared._steps" not in sys.modules


def test_a_claim_without_a_category_and_a_fragment_off_its_shape_refuse(
    package: Path,
) -> None:
    where = package / "extension.toml"
    assert _refusal(
        package, STEP + 'inputs = { reads = [{ suffixes = [".py"] }] }\n'
    ) == (
        f"{where}: phases.lint.acme.inputs.reads[0] names none of category,"
        " channel, set or glob: name exactly one"
    )
    assert "names invalid glob" in _refusal(
        package, STEP + 'inputs = { reads = [{ glob = "" }] }\n'
    )
    assert "names invalid glob" in _refusal(
        package, STEP + 'inputs = { reads = [{ glob = "/abs/path.json" }] }\n'
    )
    assert "names invalid glob" in _refusal(
        package, STEP + 'inputs = { reads = [{ glob = "../escape.json" }] }\n'
    )
    assert "name exactly one" in _refusal(
        package,
        STEP + 'inputs = { reads = [{ category = "prose", glob = "**/a.md" }] }\n',
    )
    assert "sets ignore outside a category entry of reads" in _refusal(
        package,
        STEP + 'inputs = { reads = [{ glob = "**/a.md", ignore = ["X1"] }] }\n',
    )
    valid = _declare(
        package,
        STEP + 'inputs = { per-file = false, reads = [{ glob = "**/keys.json" }] }\n',
    )
    assert valid.phases["lint"][0].inputs is not None
    assert valid.phases["lint"][0].inputs.reads[0].glob == "**/keys.json"
    assert "is a package file's fragment" in _refusal(
        package,
        STEP + '[phases.lint.acme.fragments.".clang-tidy"]\ntext = "x"\n',
    )


def test_a_declared_output_outside_the_root_or_naming_docs_refuses_at_mount(
    package: Path,
) -> None:
    where = f"{package / 'extension.toml'}: phases.lint.acme.outputs names"
    below_root = "an output is a path below the root, or package/<path> for the path"
    for output, refusal in (
        ("../out/", f"'../out/', which leaves the root; {below_root} in each package"),
        (
            "/srv/out",
            f"'/srv/out', which leaves the root; {below_root} in each package",
        ),
        ("C:/out", f"'C:/out', which leaves the root; {below_root} in each package"),
        (
            "package/../../x",
            f"'package/../../x', which leaves the root; {below_root} in each package",
        ),
        ("./", "'./', the root itself; an output is a path below it"),
        ("package/", "'package/', each package itself; an output is a path below it"),
        (
            "docs/",
            "'docs/', the root's docs/ itself, which holds the authored pages;"
            " an output is a path below it",
        ),
        (
            "package/docs",
            "'package/docs', each package's docs/ itself, which holds"
            " the authored pages; an output is a path below it",
        ),
    ):
        refused = _refusal(package, STEP + f"outputs = [{output!r}]\n")
        assert refused == f"{where} {refusal}", output
    # A path below the root, or below each package, reads as declared.
    declared = _declare(
        package,
        STEP + 'outputs = ["docs/tasks/", "package/htmlcov/"]\n'
        "inputs = { always = true }\n",
    )
    (record,) = declared.additions.steps
    assert record.outputs == ("docs/tasks/", "package/htmlcov/")


def test_a_step_reads_its_body_in_either_shape(package: Path) -> None:
    where = package / "extension.toml"
    # The refusals: no body, a body of the wrong kind for its phase, a
    # fix in the other shape, and a template's keys on a reference.
    assert _refusal(package, '[phases.lint.acme]\ntools = ["acme"]\n') == (
        f"{where}: phases.lint.acme names no main: a step's body is a template,"
        " the tool's name then its arguments, or a reference to its code,"
        " module:function"
    )
    assert _refusal(package, "[phases.lint.acme]\nmain = []\n") == (
        f"{where}: phases.lint.acme.main is empty: the tool's name comes first"
    )
    assert _refusal(package, WORDS_STEP + 'fix = "acme_declared._steps:mend"\n') == (
        f"{where}: phases.lint.acme.fix is 'acme_declared._steps:mend', a"
        " reference to code; in a step in words, fix is words: the tool's name,"
        " then its arguments"
    )
    assert _refusal(package, STEP + 'fix = ["acme", "--fix"]\n') == (
        f"{where}: phases.lint.acme.fix is words, and main is a reference to code:"
        " a step that runs code fixes with code, module:function"
    )
    assert _refusal(package, STEP + 'safe-fix = "acme_declared._steps:mend"\n') == (
        f"{where}: phases.lint.acme.safe-fix is declared without fix: a step that"
        " fixes safely fixes too"
    )
    assert _refusal(package, STEP + 'env = { ACME_COLOR = "never" }\n') == (
        f"{where}: phases.lint.acme.env belongs to a step in words, and this one"
        " runs code; declare main as words, the tool's name then its arguments,"
        " or drop the key"
    )
    assert _refusal(package, WORDS_STEP + 'fix = ["acme", "--files={paths}"]\n') == (
        f"{where}: phases.lint.acme.fix names {{paths}} in '--files={{paths}}';"
        " it stands alone as one word, where the run's paths go"
    )
    # A template: {paths} narrows by the paths the run reaches, and the
    # fix and safe-fix are templates too.
    found = _declare(
        package,
        WORDS_STEP + 'fix = ["acme", "fix", "{paths}"]\n'
        'safe-fix = ["acme", "fix", "--safe", "{paths}"]\n'
        'env = { ACME_COLOR = "never" }\nmatrix = { platform = ["linux", "win32"] }\n'
        "inputs = { always = true }\n",
    )
    (record,) = found.additions.steps
    assert (record.name, record.phase, record.step) == ("lint.acme", "lint", "acme")
    assert record.words is not None
    assert record.words.judge == ("acme", "check", "{paths}")
    assert record.words.safe_fix == ("acme", "fix", "--safe", "{paths}")
    assert record.words.env == (("ACME_COLOR", "never"),)
    assert record.words.matrix == (("platform", ("linux", "win32")),)
    assert str(record.run) == "acme check {paths}"
    assert record.fix is not None and str(record.fix) == "acme fix {paths}"
    assert (record.narrowing, record.arguments) == ("paths", False)
    assert "acme_declared._steps" not in sys.modules
    # A template without {paths} runs whole, and {arguments} takes the
    # words after --.
    found = _declare(
        package,
        '[phases.lint.acme]\ntools = ["acme"]\nmain = ["acme", "{arguments}"]\n'
        "inputs = { always = true }\n",
    )
    (record,) = found.additions.steps
    assert (record.narrowing, record.arguments) == ("none", True)
    # A reference: its fix and safe-fix are references, the safe one
    # run under --safe-fix.
    found = _declare(
        package,
        STEP + 'fix = "acme_declared._steps:mend"\n'
        'safe-fix = "acme_declared._steps:judge"\n'
        'extensions = ["python"]\n'
        "inputs = { always = true }\n",
    )
    (record,) = found.additions.steps
    assert (str(record.run), record.words, record.narrowing) == (
        "acme_declared._steps:judge",
        None,
        "packages",
    )
    assert isinstance(record.fix, CodedFix)
    assert (str(record.fix.fix), str(record.fix.safe_fix)) == (
        "acme_declared._steps:mend",
        "acme_declared._steps:judge",
    )
    found = _declare(
        package,
        STEP + 'fix = "acme_declared._steps:mend"\ninputs = { always = true }\n',
    )
    (record,) = found.additions.steps
    assert isinstance(record.fix, Reference)


def test_a_step_in_code_says_what_its_code_does(package: Path) -> None:
    # A workspace step in code targeting extensions (or in an ungated phase
    # without inputs) narrows by the packages the run reaches; one with inputs
    # and no extensions is selected by them and judges the whole; a package
    # step narrows by its packages and says none. Without tools, none takes the
    # words after --.
    (record,) = _declare(
        package, STEP + 'extensions = ["python"]\ninputs = { always = true }\n'
    ).additions.steps
    assert (record.narrowing, record.arguments) == ("packages", False)
    (record,) = _declare(
        package, STEP + 'inputs = { reads = [{ category = "prose" }] }\n'
    ).additions.steps
    assert (record.narrowing, record.arguments) == ("none", False)
    (record,) = _declare(
        package,
        STEP
        + 'scope = "package"\nextensions = ["python"]\ninputs = { always = true }\n',
    ).additions.steps
    assert (record.narrowing, record.arguments) == ("none", False)
    # A step in code that names tools wraps them: its verb hands them
    # the words after --.
    (record,) = _declare(
        package,
        STEP
        + 'extensions = ["python"]\ntools = ["acme"]\ninputs = { always = true }\n',
    ).additions.steps
    assert (record.narrowing, record.arguments) == ("packages", True)


def test_a_steps_own_keys_refuse_off_their_shape(package: Path) -> None:
    where = package / "extension.toml"
    assert _refusal(
        package, STEP + 'provides = { wheel = "path" }\nreads = ["wheel"]\n'
    ) == (
        f"{where}: phases.lint.acme.reads names wheel, which its provides names"
        " too; a step reads what another step provides"
    )
    # Removed replaces and deletes keys are refused by the extension contract.
    assert "has no key 'replaces'" in _refusal(
        package, STEP + 'replaces = { "acme.base:lint.acme" = "faster" }\n'
    )
    assert "has no key 'deletes'" in _refusal(
        package, STEP + 'deletes = { "acme.base:lint.acme" = "gone" }\n'
    )
    assert "has no key 'replaces'" in _refusal(
        package, '[replaces]\n"acme.base:x.txt" = "ours"\n'
    )
    assert "has no key 'deletes'" in _refusal(
        package, '[deletes]\n"acme.base:x.txt" = "gone"\n'
    )


def test_a_step_reads_every_key_it_takes(package: Path) -> None:
    skip_unless_installed("python")
    # Every key a step table takes, in one text. The read judges the
    # text against the contract, so the keys the step table declares
    # pass it.
    found = _declare(
        package,
        STEP + 'fix = "acme_declared._steps:mend"\n'
        'scope = "workspace"\nextensions = ["acme-kind"]\ntools = ["acme"]\n'
        'after = ["lint.other"]\ntests-only = true\n'
        "reads-dependencies = false\nvariants = []\n"
        'flags = ["trigger"]\n'
        'inputs = { reads = [{ category = "source", ignore = ["X1"],'
        ' suffixes = [".py"] }], widens = [{ set = "graph" }],'
        ' on-removal = true, widen = "acme_declared._steps:mend",'
        " per-file = false }\n"
        'enabled = false\nreads = ["wheel"]\n'
        '[phases.lint.acme.provides]\nreport = "path"\n'
        '[phases.lint.acme.options.strict]\ntype = "bool"\ndefault = false\n'
        'doc = "refuses warnings too"\n'
        '[phases.lint.acme.fragments.".acme"]\nextensions = ["acme-kind"]\n'
        'text = "strict: true\\n"\n',
    )
    (record,) = found.additions.steps
    assert (record.name, str(record.run), str(record.fix)) == (
        "lint.acme",
        "acme_declared._steps:judge",
        "acme_declared._steps:mend",
    )
    assert (
        record.scope,
        record.extensions,
        record.tools,
        record.after,
        record.tests_only,
        record.reads_dependencies,
        record.variants,
        record.flags,
    ) == (
        "workspace",
        ("acme-kind",),
        ("acme",),
        ("lint.other",),
        True,
        False,
        (),
        ("trigger",),
    )
    assert [(c.category, c.ignore, c.suffixes) for c in record.category_reads] == [
        ("source", ("X1",), (".py",))
    ]
    assert record.inputs is not None and record.inputs.per_file is False
    assert [(o.name, o.kind, o.default, o.doc) for o in record.options] == [
        ("strict", "bool", False, "refuses warnings too")
    ]
    assert [(f.file, f.extensions) for f in record.fragments] == [
        (".acme", ("acme-kind",))
    ]
    # The lint phase has one side, so its step names none.
    assert (
        record.enabled,
        record.isolated,
        record.reads,
        record.provides,
    ) == (
        False,
        None,
        ("wheel",),
        (("report", "path"),),
    )
    # A step in code targeting extensions narrows by packages; one that names
    # tools takes the words after --.
    assert (record.narrowing, record.arguments) == ("packages", True)


def test_a_package_level_phases_steps_read_as_any_step_and_run_per_package(
    package: Path,
) -> None:
    where = package / "extension.toml"
    identity = "[extension]\n"
    # The refusals first: the phase's level says how often a step runs,
    # so a step of a package-level phase names no scope and no
    # extensions.
    assert _refusal(
        package,
        identity + '[phases.build.acme]\nmain = "acme_declared._steps:judge"\n'
        'scope = "workspace"\n',
    ) == (
        f"{where}: phases.build.acme.scope is not read on a step of the build"
        " phase, which runs once per package whose set holds the extension, as"
        " the phase's level says"
    )
    assert _refusal(
        package,
        identity + '[phases.build.acme]\nmain = "acme_declared._steps:judge"\n'
        'extensions = ["acme"]\n',
    ).startswith(f"{where}: phases.build.acme.extensions is not read on a step")
    # Then the read: several steps in one phase, in code or in words,
    # each a package record naming the extension. The gate runs the
    # build phase's tree side, which a step naming no side serves, so
    # both register in the gate as well.
    found = _declare(
        package,
        identity + '[phases.build.acme]\nmain = "acme_declared._steps:judge"\n'
        'provides = { wheel = "path" }\nreads = ["epoch"]\n'
        "inputs = { always = true }\n"
        '[phases.build.other]\ntools = ["acme"]\nmain = ["acme", "build"]\n'
        'after = ["build.acme"]\n'
        "inputs = { always = true }\n",
    )
    assert found.additions.steps == found.phases["build"]
    first, second = found.phases["build"]
    assert (first.name, str(first.run), first.scope, first.extensions) == (
        "build.acme",
        "acme_declared._steps:judge",
        "package",
        ("acme",),
    )
    assert (first.provides, first.reads) == ((("wheel", "path"),), ("epoch",))
    assert (second.name, second.after, second.scope, second.extensions) == (
        "build.other",
        ("build.acme",),
        "package",
        ("acme",),
    )
    assert second.words is not None
    assert "acme_declared._steps" not in sys.modules


def test_a_steps_inputs_name_their_reads_and_a_widen_that_resolves(
    package: Path,
) -> None:
    from livery.workshop._influence import InputEntry

    where = package / "extension.toml"
    assert _refusal(package, STEP + "inputs = { on-removal = true }\n") == (
        f"{where}: phases.lint.acme.inputs names no reads: inputs name the files"
        " it reads, or set always = true"
    )
    assert "names no inputs" in _refusal(package, STEP)
    assert "names no inputs" in _refusal(
        package,
        '[phases.build.acme]\nmain = "acme_declared._steps:judge"\nisolated = false\n',
    )
    assert "sets always = true alongside reads or widening rules" in _refusal(
        package,
        STEP + 'inputs = { always = true, reads = [{ category = "prose" }] }\n',
    )
    # Isolated release-train steps and non-gated phases need no inputs table.
    iso = _declare(
        package,
        '[phases.build.acme]\nmain = "acme_declared._steps:judge"\nisolated = true\n',
    )
    assert iso.phases["build"][0].inputs is None
    ungated = _declare(
        package,
        '[phases.sync.acme]\nmain = "acme_declared._steps:judge"\n',
    )
    assert ungated.additions.steps[0].inputs is None
    # Explicit always = true is accepted on gated tree-side steps.
    always_decl = _declare(package, STEP + "inputs = { always = true }\n")
    assert always_decl.additions.steps[0].inputs is not None
    assert always_decl.additions.steps[0].inputs.always is True
    assert always_decl.additions.steps[0].inputs.reads == ()

    assert "names gone, which acme_declared._steps does not define" in _refusal(
        package,
        STEP + 'inputs = { reads = [{ category = "prose" }],'
        ' widen = "acme_declared._steps:gone" }\n',
    )
    found = _declare(
        package,
        STEP + 'inputs = { reads = [{ category = "prose" }],'
        ' widens = [{ set = "graph" }],'
        ' on-removal = true, widen = "acme_declared._steps:mend" }\n',
    )
    (record,) = found.additions.steps
    assert record.inputs is not None
    assert record.inputs.reads == (InputEntry(category="prose"),)
    assert record.inputs.widens == (InputEntry(set="graph"),)
    assert record.inputs.on_removal is True
    assert record.inputs.per_file is True
    assert record.inputs.always is False
    assert str(record.inputs.widen) == "acme_declared._steps:mend"


def test_a_query_combines_by_a_rule_or_a_reference_that_resolves(
    package: Path,
) -> None:
    from livery.workshop._queries import QuerySpec

    where = package / "extension.toml"
    assert _refusal(package, '[queries."acme.style"]\ncombine = "longest"\n') == (
        f"{where}: queries.\"acme.style\".combine is 'longest'; a query combines"
        " its answers by 'union', 'nearest', 'agreed', or a function 'module:name'"
    )
    assert "names gone, which acme_declared._steps does not define" in _refusal(
        package, '[queries."acme.style"]\ncombine = "acme_declared._steps:gone"\n'
    )
    # A query the base declares is not declared again.
    assert _refusal(package, '[queries.public-modules]\ncombine = "union"\n') == (
        f"{where}: queries.public-modules declares the public-modules query, which"
        " livery.workshop declares; one extension declares a query"
    )
    found = _declare(
        package,
        '[queries."acme.depth"]\nlevel = "workspace"\ncombine = "nearest"\n'
        'default = "shallow"\nvalues = ["shallow", "deep"]\n'
        '[queries."acme.style"]\ncombine = "acme_declared._steps:mend"\n'
        '[queries."acme.paths"]\nlevel = "package"\n',
    )
    depth, style, paths = found.query_specs.values()
    assert depth == QuerySpec(
        "acme.depth", "nearest", "workspace", "shallow", ("shallow", "deep"), "acme"
    )
    assert str(style.combine) == "acme_declared._steps:mend"
    assert (style.level, paths.combine, paths.values) == ("package", "union", None)
    assert found.queries == {}


JOB = '[ci.jobs.pull-request.prose]\nentries = ["acme.prose"]\n'


def test_a_job_joins_a_builtin_point_under_a_name_the_point_does_not_have(
    package: Path,
) -> None:
    where = package / "extension.toml"
    assert _refusal(package, '[ci.jobs.weekly.prose]\nentries = ["acme"]\n') == (
        f"{where}: ci.jobs.weekly.prose names the trigger 'weekly', which is not"
        " builtin; a job joins one of pull-request, merge, audit, maintenance, release"
    )
    # A table naming a job the trigger has joins it, and a join that
    # gates refuses: the verdict's needs are the job's own.
    assert _refusal(package, "[ci.jobs.pull-request.test]\ngates = true\n") == (
        f"{where}: ci.jobs.pull-request.test.gates joins the pull-request trigger's"
        " test job and gates; a join adds entries and plumbing, and the verdict's"
        " needs stay the job's own"
    )


def test_a_table_naming_a_job_the_point_has_joins_it(package: Path) -> None:
    found = _declare(
        package,
        '[ci.jobs.pull-request.prose]\nentries = ["acme.prose"]\n'
        '[ci.jobs.merge.prose]\npublishes = "book"\npaths = ["book"]\n'
        '[ci.jobs.merge.gate]\nentries = ["acme.ship"]\ncollects = "book"\n',
    )
    jobs = {(item.trigger, item.job.name): item for item in found.additions.jobs}
    assert not jobs[("pull-request", "prose")].job.joins
    # Declared earlier in the same file, or inherited from the pull-request
    # point: both read as joins, with the artifact keys they carry.
    assert jobs[("merge", "prose")].job.joins
    assert jobs[("merge", "prose")].job.publishes == "book"
    assert jobs[("merge", "prose")].job.paths == ("book",)
    assert jobs[("merge", "gate")].job.joins
    assert jobs[("merge", "gate")].job.collects == "book"
    assert [e.task for e in jobs[("merge", "gate")].entries] == ["acme.ship"]


def test_an_unknown_key_or_a_grant_in_a_job_table_refuses_naming_the_file(
    package: Path,
) -> None:
    where = str(package / "extension.toml")
    unknown = _refusal(package, JOB + "writes = true\n")
    assert unknown.startswith(where) and "has no key 'writes'" in unknown
    secret = _refusal(package, JOB + 'token = "secret"\n')
    assert secret.startswith(where)
    assert "ci.jobs.pull-request.prose.token is 'secret'; it takes one of job" in secret


def test_a_jobs_inputs_name_their_reads(package: Path) -> None:
    from livery.workshop._influence import InputEntry

    where = package / "extension.toml"
    assert _refusal(package, JOB + "inputs = { on-removal = true }\n") == (
        f"{where}: ci.jobs.pull-request.prose.inputs names no reads: inputs name the"
        " files it reads, or set always = true"
    )
    found = _declare(package, JOB + 'inputs = { reads = [{ category = "prose" }] }\n')
    (prose,) = found.additions.jobs
    assert prose.job.inputs is not None
    assert prose.job.inputs.reads == (InputEntry(category="prose"),)


def test_a_jobs_functions_resolve_against_the_extensions_sources(
    package: Path,
) -> None:
    assert "names gone, which acme_declared._steps does not define" in _refusal(
        package, JOB + 'installs = "acme_declared._steps:gone"\n'
    )
    assert "outside the extension's package acme_declared" in _refusal(
        package, JOB + 'when = "elsewhere._seams:pages"\n'
    )
    where = package / "extension.toml"
    assert _refusal(package, JOB + 'labels = "acme_declared._runners:labels"\n') == (
        f"{where}: ci.jobs.pull-request.prose.labels names acme_declared._runners,"
        " which acme_declared does not contain"
    )
    assert _refusal(package, JOB + 'labels = "acme_declared._steps:lables"\n') == (
        f"{where}: ci.jobs.pull-request.prose.labels names lables, which"
        " acme_declared._steps does not define at its top level"
    )


def test_a_join_of_a_job_the_point_inherits_names_no_needs(package: Path) -> None:
    where = package / "extension.toml"
    # The merge trigger inherits the gate job from pull-request, whose
    # runs never have the merge trigger's jobs.
    assert _refusal(package, '[ci.jobs.merge.gate]\nneeds = ["govern"]\n') == (
        f"{where}: ci.jobs.merge.gate.needs joins the gate job the merge trigger"
        " inherits from the pull-request trigger; that job waits for the"
        " pull-request trigger's jobs alone, so a join of it names no needs"
    )
    # A join of a job the trigger has of its own takes needs, a job declared
    # earlier in the same file among them.
    found = _declare(
        package,
        '[ci.jobs.release.book]\nentries = ["acme.book"]\n'
        '[ci.jobs.release.publish]\nneeds = ["book"]\n'
        '[ci.jobs.merge.govern]\nneeds = ["gate"]\n',
    )
    jobs = {(item.trigger, item.job.name): item.job for item in found.additions.jobs}
    assert jobs[("release", "publish")].joins
    assert jobs[("release", "publish")].needs == ("book",)
    assert jobs[("merge", "govern")].needs == ("gate",)


def test_judges_on_a_job_that_is_not_the_verdict_s_refuse(package: Path) -> None:
    from livery.footman import Failed
    from livery.workshop import _triggers
    from workshop_docs_declared import jobs_restored

    where = package / "extension.toml"
    # Judges join a trigger's own verdict job alone: the check legs, the
    # merge trigger's inherited gate job and the scheduled workflow have none.
    for trigger, job in (
        ("pull-request", "test"),
        ("merge", "gate"),
        ("audit", "suite"),
    ):
        assert _refusal(
            package, f'[ci.jobs.{trigger}.{job}]\njudges = ["acme.x"]\n'
        ) == (
            f"{where}: ci.jobs.{trigger}.{job}.judges names judges on the {trigger}"
            f" trigger's {job} job, which is not a verdict job a trigger declares;"
            " judges join the pull-request trigger's gate job, the audit trigger's"
            " audit-verdict job, before it collects the run's rows"
        )
    # The registry refuses the same, for a contribution that never came
    # through a declaration file.
    entry = _triggers.Entry("pull-request", "test", "acme.x", judges=True)
    with (
        jobs_restored(),
        pytest.raises((SystemExit, Failed), match="acme names judges"),
    ):
        _triggers.contribute_job(
            "pull-request",
            _triggers.Job("test", joins=True),
            entries=(entry,),
            extension="acme",
        )
    # On the verdict job a judge reads as one, beside the join's entries.
    found = _declare(
        package,
        '[ci.jobs.pull-request.gate]\nentries = ["acme.after"]\njudges = ["acme.x"]\n',
    )
    (item,) = found.additions.jobs
    assert item.job.joins
    assert [(entry.task, entry.judges) for entry in item.entries] == [
        ("acme.after", False),
        ("acme.x", True),
    ]


def test_a_contract_key_outside_a_workspace_contract_refuses(package: Path) -> None:
    where = package / "extension.toml"
    assert _refusal(
        package, '[contract.extension.extension]\nx = { types = ["str"] }\n'
    ) == (
        f"{where}: [contract.extension] names no contract; an extension declares"
        " keys in root, package"
    )
    assert "[contract.root.acme] types is ['text']" in _refusal(
        package, '[contract.root.acme]\ntypes = ["text"]\n'
    )


# Then the read.


def test_every_key_is_optional(package: Path) -> None:
    found = _declare(package, "")
    assert found.api_version == 1
    assert found.plugin == ""
    assert found.additions.steps == ()


def test_a_declaration_reads_into_records_named_for_the_extension(
    package: Path,
) -> None:
    found = _declare(
        package,
        '[extension]\nplugin = "acme.tasks"\n'
        'requires = ["docs"]\n'
        '[toolroom]\nrequires = ["docker>=27"]\n'
        + STEP
        + 'fix = "acme_declared._steps:mend"\n'
        'extensions = ["python"]\ntools = ["acme"]\n'
        'inputs = { reads = [{ category = "source", ignore = ["X1"],'
        ' suffixes = [".py"] }] }\n'
        "[phases.lint.acme.options.strict]\n"
        'type = "bool"\ndefault = false\ndoc = "refuses warnings too"\n'
        '[phases.lint.acme.fragments.".acme"]\nextensions = ["cpp", "cmake"]\n'
        'text = "strict: true\\n"\n'
        '[contract.root.acme.mode]\ntypes = ["str"]\nvalues = ["fast", "slow"]\n'
        'doc = "how hard acme looks"\n',
    )
    assert (found.plugin, found.requires, found.tools) == (
        "acme.tasks",
        ("docs",),
        ("docker>=27",),
    )
    (record,) = found.additions.steps
    assert (record.name, record.extension) == ("lint.acme", "acme")
    assert (str(record.run), str(record.fix)) == (
        "acme_declared._steps:judge",
        "acme_declared._steps:mend",
    )
    assert [(c.category, c.ignore, c.suffixes) for c in record.category_reads] == [
        ("source", ("X1",), (".py",))
    ]
    assert [(o.name, o.kind, o.default) for o in record.options] == [
        ("strict", "bool", False)
    ]
    assert [(f.file, f.extensions) for f in record.fragments] == [
        (".acme", ("cpp", "cmake")),
    ]
    assert record.extensions == ("python",)


def test_a_job_reads_into_a_contribution_named_for_the_extension(
    package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_extensions(tmp_path, monkeypatch, other="[extension]\napi-version = 1\n")
    found = _declare(
        package,
        '[ci.jobs.merge.book]\nentries = ["acme.book.build", "acme.book.publish"]\n'
        'needs = ["gate"]\nfetch = "tags"\ntoken = "job"\n'
        'installs = "acme_declared._steps:judge"\n'
        'when = "acme_declared._steps:mend"\nnote = "The book."\n'
        '[for."acme.other".ci.jobs.pull-request.prose]\nentries = ["acme.prose"]\n'
        "gates = true\n",
    )
    (book,) = found.additions.jobs
    assert (book.trigger, book.job.name, book.gates, book.extension) == (
        "merge",
        "book",
        False,
        "acme",
    )
    assert (book.job.needs, book.job.fetch, book.job.token, book.job.note) == (
        ("gate",),
        "tags",
        "job",
        "The book.",
    )
    assert str(book.job.installs) == "acme_declared._steps:judge"
    assert str(book.job.when) == "acme_declared._steps:mend"
    assert [(e.trigger, e.job, e.task, e.source) for e in book.entries] == [
        ("merge", "book", "acme.book.build", "acme"),
        ("merge", "book", "acme.book.publish", "acme"),
    ]
    (prose,) = found.targets["acme.other"].jobs
    assert (prose.trigger, prose.job.name, prose.gates) == (
        "pull-request",
        "prose",
        True,
    )
    assert (prose.job.installs, prose.job.when) == (None, None)
    # A job without labels runs once, on one runner, and keeps no conan home.
    assert (book.job.matrix, book.job.labels, book.job.conan_cache) == ("", None, False)


def test_a_for_table_is_read_while_its_target_is_installed(
    package: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A [for.<target>] table names the phases its target declares. While
    # no installed distribution declares the target, nothing reads the
    # table, and the extension's own tables still read.
    text = (
        STEP
        + "inputs = { always = true }\n"
        + '\n[for."acme.site".phases.pages.acme]\n'
        + 'main = "acme_declared._steps:mend"\n'
    )
    found = _declare(package, text)
    assert [record.name for record in found.additions.steps] == ["lint.acme"]
    assert "acme.site" not in found.targets
    # Installed, the target declares the phase, and the table reads.
    fake_extensions(
        tmp_path,
        monkeypatch,
        site='[extension]\napi-version = 1\n\n[phases.pages]\nlevel = "workspace"\n'
        "gated = false\nverb = false\n",
    )
    found = _declare(package, text)
    (record,) = found.targets["acme.site"].steps
    assert record.name == "pages.acme"


def test_a_job_naming_labels_fans_out_over_the_runners_its_function_names(
    package: Path,
) -> None:
    found = _declare(
        package,
        '[ci.jobs.release.wheels]\nentries = ["acme.wheels"]\n'
        'labels = "acme_declared._steps:judge"\nconan-cache = true\n',
    )
    (wheels,) = found.additions.jobs
    assert wheels.job.matrix == "runners"
    assert wheels.job.labels == Reference("acme_declared._steps", "judge")
    assert wheels.job.conan_cache is True


def test_a_job_naming_cache_dir_renders_a_github_cache_step(
    package: Path,
) -> None:
    from livery.ci import (
        CacheSpec,
        DispatchTrigger,
        Eq,
        EventRef,
        FormatExpr,
        GithubActions,
        HashFiles,
        JobSpec,
        PipelineSpec,
        RunnerRef,
        StepSpec,
        TriggerSpec,
        WorkflowSpec,
    )

    found = _declare(
        package,
        '[ci.jobs.pull-request.docs]\nentries = ["acme.docs"]\n'
        'cache-dir = ".workshop/.cache/zensical"\n',
    )
    (docs,) = found.additions.jobs
    assert docs.job.cache_dir == ".workshop/.cache/zensical"
    key = FormatExpr(
        ("docs-", RunnerRef("os"), "-", RunnerRef("arch"), "-", HashFiles(("uv.lock",)))
    )
    restore_prefix = FormatExpr(("docs-", RunnerRef("os"), "-", RunnerRef("arch"), "-"))
    wf = WorkflowSpec(
        name="docs-cache",
        filename="docs-cache.yml",
        triggers=TriggerSpec(workflow_dispatch=DispatchTrigger()),
        jobs=(
            JobSpec(
                name="docs",
                runs_on="ubuntu-latest",
                steps=(
                    CacheSpec(
                        key=key,
                        paths=(docs.job.cache_dir,),
                        restore_keys=(restore_prefix,),
                        mode="restore",
                    ),
                    StepSpec(name="Build", run="echo ok"),
                    CacheSpec(
                        key=key,
                        paths=(docs.job.cache_dir,),
                        mode="save",
                        condition=Eq(EventRef("ref"), "refs/heads/main"),
                    ),
                ),
            ),
        ),
    )
    rendered = GithubActions().render(PipelineSpec(workflows=(wf,)))[
        ".github/workflows/docs-cache.yml"
    ]
    assert "actions/cache/restore@" in rendered
    assert "path: .workshop/.cache/zensical\n" in rendered
    assert (
        "key: docs-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('uv.lock') }}\n"
        in rendered
    )
    assert "github.sha" not in rendered
    assert "restore-keys: docs-${{ runner.os }}-${{ runner.arch }}-\n" in rendered
    assert "actions/cache/save@" in rendered
    assert "if: github.ref == 'refs/heads/main'\n" in rendered


def test_a_reference_imports_when_it_runs(package: Path) -> None:
    found = _declare(package, STEP + "inputs = { always = true }\n")
    (record,) = found.additions.steps
    assert "acme_declared._steps" not in sys.modules
    record.run(object())  # type: ignore[arg-type]
    assert "acme_declared._steps" in sys.modules


def test_the_contract_keys_a_declaration_owns_are_read_without_the_rest(
    package: Path,
) -> None:
    from livery.workshop._declaration import contract_keys

    (package / "extension.toml").write_text(
        '[contract.package.acme."paths[]"]\ntypes = ["table"]\n'
        'path = { types = ["str"], doc = "a path" }\n'
    )
    assert [
        (k.contract, k.path, k.types, k.doc) for k in contract_keys("acme_declared")
    ] == [
        ("package", "acme.paths[]", ("table",), ""),
        ("package", "acme.paths[].path", ("str",), "a path"),
    ]
    assert contract_keys("acme_absent_package") == ()


def test_declared_steps_register_under_the_listed_name(package: Path) -> None:
    from livery.workshop import _steps
    from livery.workshop._extensions import register_declared

    found = _declare(package, STEP + "inputs = { always = true }\n")
    state = _steps.snapshot()
    try:
        assert register_declared("acme.listed", found.additions) is True
        assert _steps.steps_by_name()["lint.acme"].extension == "acme.listed"
        assert register_declared("acme.listed", Additions()) is False
    finally:
        _steps.restore(state)


def test_declared_jobs_join_their_points_under_the_listed_name(package: Path) -> None:
    from livery.workshop._extensions import register_declared
    from livery.workshop._triggers import (
        Entry,
        builtin_schedule,
        trigger_by_name,
        verdict_needs,
    )

    found = _declare(package, JOB + "gates = true\n")
    assert register_declared("acme.listed", found.additions) is False
    names = [job.name for job in trigger_by_name(None)["pull-request"].jobs]
    assert names.index("prose") == names.index("gate") - 1
    assert "prose" in verdict_needs("pull-request")
    assert (
        Entry("pull-request", "prose", "acme.prose", source="acme.listed")
        in builtin_schedule()
    )


def test_the_tasks_an_extension_defines_are_read_from_its_sources(
    tmp_path: Path,
) -> None:
    from livery.workshop._declaration import defined_tasks, task_docs

    package = tmp_path / "acme_tasks"
    package.mkdir()
    (package / "_verbs.py").write_text(
        "from livery.footman import group\n\n"
        'acme = group("acme", help="the acme verbs")\n'
        'deep = acme.group("deep")\n\n\n'
        "@acme.default\n"
        "def everything() -> None: ...\n\n\n"
        '@acme.task(name="build")\n'
        "def acme_build() -> None: ...\n\n\n"
        "@acme.task\n"
        "def publish_site_() -> None: ...\n\n\n"
        "@deep.task\n"
        "def dig() -> None:\n"
        '    """Dig one level deeper.\n\n    The rest is the long help.\n    """\n\n\n'
        "def helper() -> None: ...\n"
    )
    (package / "_more.py").write_text(
        "from acme_tasks._verbs import acme\n\n\n@acme.task\ndef serve() -> None: ...\n"
    )
    # A match object's group is no footman group.
    (package / "_unrelated.py").write_text(
        "import re\n\n"
        'found = re.match("x", "x")\n'
        'first = found.group(0) if found else ""\n'
    )
    assert defined_tasks(package) == {
        "acme",
        "acme.build",
        "acme.publish-site",
        "acme.deep.dig",
        "acme.serve",
    }
    assert defined_tasks(tmp_path / "acme_tasks" / "_none_here") == frozenset()
    # A task's doc line is its docstring's first line, empty without one.
    assert task_docs(package) == {
        "acme": "",
        "acme.build": "",
        "acme.publish-site": "",
        "acme.deep.dig": "Dig one level deeper.",
        "acme.serve": "",
    }


# A file the extension's code writes: the refusals first.


def test_a_fragment_without_its_render_refuses_naming_it(package: Path) -> None:
    refused = _refusal(package, '[fragments."NOTES.md"]\nlocal = true\n')
    assert "NOTES.md" in refused and "names no render" in refused
    refused = _refusal(package, '[fragments."NOTES.md"]\nrender = "elsewhere:judge"\n')
    assert "outside the extension's package acme_declared" in refused


def test_a_fragment_declares_its_target_its_render_and_whether_it_is_local(
    package: Path,
) -> None:
    from livery.workshop._declaration import DeclaredOutput, Reference

    found = _declare(
        package,
        '[fragments."NOTES.md"]\nrender = "acme_declared._steps:judge"\n\n'
        '[fragments.".acme/"]\nrender = "acme_declared._steps:mend"\nlocal = true\n',
    )
    assert found.fragments == (
        DeclaredOutput("NOTES.md", Reference("acme_declared._steps", "judge")),
        DeclaredOutput(".acme/", Reference("acme_declared._steps", "mend"), local=True),
    )


def test_a_for_table_s_fragment_refuses_naming_its_key_and_reads_by_target(
    package: Path,
) -> None:
    from livery.workshop._declaration import DeclaredOutput

    refused = _refusal(package, '[for.docs.fragments."NOTES.md"]\nlocal = true\n')
    assert 'for.docs.fragments."NOTES.md" names no render' in refused
    found = _declare(
        package,
        '[for.docs.fragments."NOTES.md"]\nrender = "acme_declared._steps:judge"\n',
    )
    assert found.fragments == ()
    assert found.target_fragments == {
        "docs": (
            DeclaredOutput("NOTES.md", Reference("acme_declared._steps", "judge")),
        )
    }


def test_a_for_table_s_tools_refuse_off_their_shape_and_read_by_target(
    package: Path,
) -> None:
    refused = _refusal(package, '[for.docs.toolroom]\nrequires = "docker"\n')
    assert (
        "for.docs.toolroom.requires is a string ('docker'); it takes a list of strings"
        in refused
    )
    found = _declare(
        package,
        '[toolroom]\nrequires = ["git"]\n\n'
        '[for.docs.toolroom]\nrequires = ["docker>=27@linux"]\n\n'
        "[for.coverage]\n",
    )
    assert found.tools == ("git",)
    # A target whose table requires nothing is left out.
    assert found.target_tools == {"docs": ("docker>=27@linux",)}


def test_content_for_a_target_with_no_for_table_refuses_naming_both(
    package: Path,
) -> None:
    # The files under content/for/<target>/ are delivered while the
    # [for.<target>] table applies; with no table they never would be.
    shipped = package / "content" / "for" / "acme.python" / "root"
    shipped.mkdir(parents=True)
    (shipped / "notes.txt").write_text("notes\n")
    refused = _refusal(package, STEP + "inputs = { always = true }\n")
    assert (
        "content/for/acme.python/ ships files for acme.python, and the file"
        ' declares no [for."acme.python"] table; declare one, or move the files'
    ) in refused
    found = _declare(
        package, STEP + 'inputs = { always = true }\n\n[for."acme.python"]\n'
    )
    assert found.target_tables == {"acme.python": {}}


def test_dormant_until_says_what_another_extension_does_for_this_one(
    package: Path,
) -> None:
    assert _declare(package, STEP + "inputs = { always = true }\n").dormant_until == ""
    found = _declare(package, '[extension]\ndormant-until = "measures"\n')
    assert found.dormant_until == "measures"


def test_ci_triggers_credentials_oidc_and_hosts_parse_and_refuse_malformed(
    package: Path,
) -> None:
    # Full valid CI model declaration: triggers, credentials (with OIDC),
    # standalone OIDC, host-keyed permissions/steps, and jobs targeting the
    # declared trigger with hosts/concurrency/oidc.
    valid = """\
[ci.triggers.queue]
events = ["push", "pull_request_target", "workflow_run"]
pull-request-types = ["labeled"]
note = "serialised merge queue"

[ci.triggers.queue.workflow-run]
workflows = ["ci"]
activities = ["completed"]
branches = ["main"]

[ci.triggers.queue.concurrency]
group = "merge-queue"
cancel-in-progress = false

[ci.triggers.pr-custom]
events = ["pull_request"]

[credentials.pypi]
access = "write"
reads-as = "PYPI_TOKEN"
secret = "PYPI_SECRET"
optional = true
doc = "PyPI upload token"
create = "https://pypi.org/manage/account/token/"
audience = "pypi"
oidc-reads-as = "PYPI_ID_TOKEN"

[ci.oidc.extra]
audience = "sigstore"
reads-as = "SIGSTORE_ID_TOKEN"

[ci.hosts.github-actions.write]
permissions = { deployments = "write" }

[[ci.hosts.github-actions.write.steps]]
id = "notify"
name = "Notify"
uses = "actions/checkout@0000000000000000000000000000000000000000"
run = "echo ok"
if = "always()"
with = { depth = "1" }
env = { FLAG = "1" }

[ci.jobs.queue.worker]
access = "write"
hosts = ["github-actions"]
isolated = "acme_declared._steps"
isolated-args = ["--once"]
isolated-package = "acme-declared"

[ci.jobs.queue.worker.concurrency]
group = "worker-group"
cancel-in-progress = true

[[ci.jobs.queue.worker.oidc]]
audience = "custom-aud"
reads-as = "CUSTOM_ID_TOKEN"
"""
    found = _declare(package, valid)
    by_trig = {item.trigger.name: item.trigger for item in found.additions.triggers}
    assert set(by_trig) == {"queue", "pr-custom"}
    assert by_trig["queue"].trust == "trusted"
    assert by_trig["queue"].workflow == "queue.yml"
    assert by_trig["queue"].workflow_run is not None
    assert by_trig["queue"].workflow_run.workflows == ("ci",)
    assert by_trig["queue"].workflow_run.branches == ("main",)
    assert by_trig["queue"].concurrency is not None
    assert by_trig["queue"].concurrency.group == "merge-queue"
    assert by_trig["pr-custom"].trust == "untrusted"

    assert len(found.additions.credentials) == 1
    assert found.additions.credentials[0].name == "pypi"
    assert found.additions.credentials[0].secret == "PYPI_SECRET"
    assert {o.audience for o in found.additions.oidc} == {"pypi", "sigstore"}
    assert len(found.additions.hosts) == 1
    assert found.additions.hosts[0].host == "github-actions"
    assert found.additions.hosts[0].permissions == (("deployments", "write"),)
    assert found.additions.hosts[0].steps[0].step_id == "notify"

    assert len(found.additions.jobs) == 1
    worker = found.additions.jobs[0].job
    assert worker.access == "write"
    assert worker.hosts == ("github-actions",)
    assert worker.concurrency is not None
    assert worker.concurrency.group == "worker-group"
    assert worker.oidc_audiences[0].audience == "custom-aud"

    # Trigger refusals.
    assert "builtin trigger" in _refusal(
        package, '[ci.triggers.merge]\nevents = ["push"]\n'
    )
    assert "not a valid trigger name" in _refusal(
        package, '[ci.triggers."Bad-Name"]\nevents = ["push"]\n'
    )
    assert "at least one event" in _refusal(
        package, "[ci.triggers.custom]\nevents = []\n"
    )
    assert "unknown event" in _refusal(
        package, '[ci.triggers.custom]\nevents = ["bogus"]\n'
    )
    assert "must name at least one upstream workflow" in _refusal(
        package,
        '[ci.triggers.custom]\nevents = ["workflow_run"]\n'
        "[ci.triggers.custom.workflow-run]\nworkflows = []\n",
    )
    assert "no [workflow-run] filter is declared" in _refusal(
        package, '[ci.triggers.custom]\nevents = ["workflow_run"]\n'
    )
    assert "must be a non-empty string" in _refusal(
        package,
        '[ci.triggers.custom]\nevents = ["push"]\n'
        '[ci.triggers.custom.concurrency]\ngroup = ""\n',
    )

    # Credential & OIDC refusals.
    assert "cannot bind to 'minimal'" in _refusal(
        package,
        '[credentials.tok]\naccess = "minimal"\nreads-as = "TOK"\ndoc = "d"\n',
    )
    assert "must name the environment variable" in _refusal(
        package,
        '[credentials.tok]\naccess = "write"\nreads-as = "TOK"\n'
        'doc = "d"\naudience = "pypi"\n',
    )
    assert "must be a non-empty string" in _refusal(
        package, '[ci.oidc.empty]\naudience = ""\nreads-as = "TOK"\n'
    )
    assert "must be a non-empty string" in _refusal(
        package, '[ci.oidc.empty]\naudience = "pypi"\nreads-as = ""\n'
    )

    # Host refusals.
    assert "unknown CI host" in _refusal(
        package, "[ci.hosts.jenkins.write]\npermissions = {}\n"
    )
    assert "unknown access" in _refusal(
        package, "[ci.hosts.github-actions.superuser]\npermissions = {}\n"
    )

    # Job refusals for access, hosts, and concurrency.
    assert "untrusted trigger" in _refusal(
        package, '[ci.jobs.pull-request.bad]\naccess = "write"\n'
    )
    assert "unknown CI host" in _refusal(
        package, '[ci.jobs.merge.bad]\nhosts = ["jenkins"]\n'
    )
    assert "must be a non-empty string" in _refusal(
        package, '[ci.jobs.merge.bad.concurrency]\ngroup = ""\n'
    )

    # Governance refusal directly and inside [for.<target>.governance].
    assert "6-character hex 'color'" in _refusal(
        package,
        '[[governance.labels]]\nname = "ci:queued"\ncolor = "bad"\n',
    )
    from livery.workshop._extensions import ships_declaration

    if ships_declaration("queue"):
        assert "6-character hex 'color'" in _refusal(
            package,
            '[[for.queue.governance.labels]]\nname = "ci:queued"\ncolor = "bad"\n',
        )


def test_same_tick_same_size_declaration_rewrite_never_returns_stale_stat_cache(
    package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import time

    from livery.workshop import _declaration

    tick_ns = 1_000_000_000_000
    clock = [tick_ns]
    monkeypatch.setattr(time, "time_ns", lambda: clock[0])

    decl_file = package / "extension.toml"
    decl_file.write_text(
        '[ci.jobs.pull-request.acme]\nentries = ["acme.biuld"]\n', encoding="utf-8"
    )
    os.utime(decl_file, ns=(tick_ns, tick_ns))
    actual_mtime = decl_file.stat().st_mtime_ns
    clock[0] = actual_mtime + 1_000_000  # +1 ms: inside 50 ms racy window

    first = _declaration.read("acme", "acme_declared")
    assert first is not None
    assert first.additions.jobs[0].entries[0].task == "acme.biuld"
    # Repeat read inside the 50 ms window hits text-verified racy cache.
    again = _declaration.read("acme", "acme_declared")
    assert again is first

    # Same byte size (53 B) and identical st_mtime_ns within the clock tick,
    # even when read > 50 ms later after worker preemption, observes new text.
    decl_file.write_text(
        '[ci.jobs.pull-request.acme]\nentries = ["acme.build"]\n', encoding="utf-8"
    )
    os.utime(decl_file, ns=(actual_mtime, actual_mtime))
    clock[0] = actual_mtime + 60_000_000  # +60 ms: past window, latched racy fires
    second = _declaration.read("acme", "acme_declared")
    assert second is not None
    assert second.additions.jobs[0].entries[0].task == "acme.build"

    # Un-smudging path: a latched racy entry read unchanged >= 50 ms later upgrades.
    clock[0] = actual_mtime + 2_000_000
    _declaration._STAT_READ_CACHE.clear()  # pyright: ignore[reportPrivateUsage]
    racy_read = _declaration.read("acme", "acme_declared")
    assert racy_read is not None
    clock[0] = actual_mtime + 80_000_000
    unsmudged = _declaration.read("acme", "acme_declared")
    assert unsmudged is racy_read
