"""Phase B1 pinning and refusal tests for unified set-based ``inputs``."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.workshop import _declaration, _influence, _provenance, _steps
from livery.workshop._influence import Changes, InputEntry, Inputs, select
from livery.workshop._triggers import triggers
from workshop_installed import skip_unless_installed


def _read_extension(
    tmp_path: Path, name: str, body: str
) -> _declaration.Declaration | None:
    pkg = tmp_path / name
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "_steps.py").write_text("def run(ctx):\n    del ctx\n", encoding="utf-8")
    toml = pkg / "extension.toml"
    text = '[extension]\ndescription = "acme"\napi-version = 1\n\n' + body
    toml.write_text(text, encoding="utf-8")
    return _declaration._read(name, name, toml, text, frozenset())


def test_an_entry_naming_an_unknown_set_refuses_naming_the_step(
    tmp_path: Path,
) -> None:
    with pytest.raises(
        _declaration.DeclarationError, match=r"phases\.lint\.acme\.inputs\.reads\[0\]"
    ) as exc:
        _read_extension(
            tmp_path,
            "acme_set",
            '[phases.lint.acme]\nmain = "acme_set._steps:run"\n'
            '[phases.lint.acme.inputs]\nreads = [{ set = "bogus" }]\n',
        )
    assert "bogus" in str(exc.value)
    assert "graph" in str(exc.value)


def test_an_entry_naming_an_unknown_category_or_channel_refuses_naming_the_step(
    tmp_path: Path,
) -> None:
    with pytest.raises(
        _declaration.DeclarationError, match=r"phases\.lint\.acme\.inputs\.reads\[0\]"
    ) as exc:
        _read_extension(
            tmp_path / "cat",
            "acme_cat",
            '[phases.lint.acme]\nmain = "acme_cat._steps:run"\n'
            '[phases.lint.acme.inputs]\nreads = [{ category = "not-a-category" }]\n',
        )
    assert "not-a-category" in str(exc.value)

    with pytest.raises(
        _declaration.DeclarationError, match=r"phases\.lint\.acme\.inputs\.reads\[0\]"
    ) as exc:
        _read_extension(
            tmp_path / "chan",
            "acme_chan",
            '[phases.lint.acme]\nmain = "acme_chan._steps:run"\n'
            '[phases.lint.acme.inputs]\nreads = [{ channel = "not-a-channel" }]\n',
        )
    assert "not-a-channel" in str(exc.value)


def test_an_entry_with_ambiguous_axis_or_misplaced_ignore_refuses(
    tmp_path: Path,
) -> None:
    with pytest.raises(_declaration.DeclarationError, match="name exactly one"):
        _read_extension(
            tmp_path / "both",
            "acme_both",
            '[phases.lint.acme]\nmain = "acme_both._steps:run"\n'
            "[phases.lint.acme.inputs]\n"
            'reads = [{ category = "source", set = "graph" }]\n',
        )

    with pytest.raises(
        _declaration.DeclarationError,
        match="sets ignore outside a category entry of reads",
    ):
        _read_extension(
            tmp_path / "ign",
            "acme_ign",
            '[phases.lint.acme]\nmain = "acme_ign._steps:run"\n'
            '[phases.lint.acme.inputs]\nreads = [{ set = "tasks", ignore = ["D1"] }]\n',
        )


def test_a_change_to_the_rendered_claude_md_selects_drift_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Bug #1878: a rendered/composed markdown file such as CLAUDE.md was
    # previously dropped by drift.check's ignores = ["**/*.md", ...].
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = []\n\n[forge]\nkind = "github"\nowner = "o"\n',
        encoding="utf-8",
    )
    (tmp_path / "CLAUDE.md").write_text("# composed\n", encoding="utf-8")
    monkeypatch.setattr(
        _provenance,
        "classify_channels",
        lambda root, paths: dict.fromkeys(paths, "composed"),
    )
    drift = _steps.step_for("drift.check")
    assert drift.inputs is not None
    selected = select(drift.inputs, Changes(tmp_path, ("CLAUDE.md",)))
    assert selected.runs
    assert selected.files == ("CLAUDE.md",)


def test_explain_prints_category_channel_sets_and_steps_for_a_path() -> None:
    skip_unless_installed("docs", "python")
    root = Path(__file__).resolve().parents[3]
    with _provenance._workspace_scan_cache(root):
        lines = _provenance.describe(root, Path("tasks.py"))
        joined = "\n".join(lines)
        assert "category: configuration" in joined
        assert "channel: composed" in joined
        assert "sets: tasks" in joined
        assert "drift.check" in joined
        assert "layering.base-imports-no-extension" in joined

        lock_lines = "\n".join(_provenance.describe(root, Path("toolroom.lock")))
        assert "channel: toolchain" in lock_lines

        contract_lines = "\n".join(_provenance.describe(root, Path("workshop.toml")))
        assert "channel: contract" in contract_lines
        assert "sets: graph" in contract_lines
        assert "layering.graph" in contract_lines


def test_set_based_inputs_select_expected_files_on_this_workspace() -> None:
    skip_unless_installed("docs", "python")
    root = Path(__file__).resolve().parents[3]
    # Every declared step and job with inputs uses InputEntry sets (no patterns).
    for name, record in _steps.steps_by_name().items():
        if record.inputs is not None:
            assert all(isinstance(e, InputEntry) for e in record.inputs.reads), name
            assert all(isinstance(e, InputEntry) for e in record.inputs.widens), name
    for point in triggers(root):
        for job in point.jobs:
            if job.inputs is not None:
                assert all(isinstance(e, InputEntry) for e in job.inputs.reads), (
                    f"{point.name}/{job.name}"
                )
    # Spot-check the four documented improvements over the old pattern declarations:
    # 1. packages/extensions/docs/README.md is no longer misread as site prose.
    if "lint.doclinks" in _steps.steps_by_name():
        doclinks = _steps.step_for("lint.doclinks")
        assert doclinks.inputs is not None
        assert not select(
            doclinks.inputs, Changes(root, ("packages/extensions/docs/README.md",))
        ).runs
    # 2. Root tasks.py is in the tasks set and triggers
    # layering.base-imports-no-extension.
    base_rule = _steps.step_for("layering.base-imports-no-extension")
    assert base_rule.inputs is not None
    assert select(base_rule.inputs, Changes(root, ("tasks.py",))).files == ("tasks.py",)
    # 3. Documentation examples no longer trigger layering rules.
    assert not select(
        base_rule.inputs, Changes(root, ("packages/footman/docs/examples/ci.py",))
    ).runs
    # 4. Shipped extension content carries the hyphenated channel extension-content.
    prov = _steps.step_for("provenance.check")
    assert prov.inputs is not None
    sample = "packages/workshop/src/livery/workshop/content/root/.taplo.toml"
    assert _provenance.classify(root, Path(sample)).channel == "extension-content"
    assert select(prov.inputs, Changes(root, (sample,))).files == (sample,)
    assert isinstance(Inputs(reads=(InputEntry(set="graph"),)), Inputs)
    assert "graph" in _influence.NAMED_SETS
