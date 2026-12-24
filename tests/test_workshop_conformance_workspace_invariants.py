"""Workspace-wide conformance invariants over installed extensions and builtins."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from livery.workshop.testing import CLAUSES, Subject, builtin_subject, judge


def test_every_installed_extension_passes_the_declaration_clauses() -> None:
    from livery.footman import installed_entry_points

    packages = sorted(
        {
            entry.value.partition(":")[0]
            for entry in installed_entry_points("workshop.extensions")
        }
    )
    if not packages:
        pytest.skip("no extension is installed here")
    clauses = {
        "declaration-validates",
        "references-register-nothing",
        "entries-name-defined-tasks",
        "claims-name-categories",
        "words-are-answerable",
        "plugin-is-an-entry-point",
        "requirements-in-metadata",
        "declaration-documented",
    }
    in_process = [
        clause
        for clause in CLAUSES
        if clause.name in clauses and clause.name != "references-register-nothing"
    ]
    (import_clause,) = [
        clause for clause in CLAUSES if clause.name == "references-register-nothing"
    ]
    subjects = [Subject(package) for package in packages]
    found = [
        str(violation)
        for subject in subjects
        for clause in in_process
        for violation in clause.judge(subject)
    ]
    workers = min(8, os.cpu_count() or 4, len(subjects))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for violations in pool.map(import_clause.judge, subjects):
            found.extend(str(violation) for violation in violations)
    assert found == []


def test_every_template_here_composes() -> None:
    from livery.footman import installed_entry_points
    from livery.workshop._extensions import extension_package
    from livery.workshop._scaffolding import available_templates
    from livery.workshop._steps import BASE_EXTENSION

    subjects = sorted(
        {
            BASE_EXTENSION,
            *(
                entry.value.partition(":")[0]
                for entry in installed_entry_points("workshop.extensions")
            ),
        }
    )
    templates = available_templates()
    assert set(templates) >= {
        "cpp-package",
        "nanobind-module",
        "python-library",
        "workshop-extension",
    }
    assert {extension_package(t.extension) for t in templates.values()} <= set(subjects)
    (clause,) = [item for item in CLAUSES if item.name == "template-composes"]
    found = [
        str(item) for subject in subjects for item in clause.judge(Subject(subject))
    ]
    assert found == []


def test_the_builtin_steps_pass_every_clause() -> None:
    from livery.workshop._extensions import composes_per_package, installed_extensions

    subject = builtin_subject()
    composing = {
        (name,) for name in installed_extensions() if composes_per_package(name)
    }
    assert set(subject.sets) == {(), *composing}
    assert {record.name for record in subject.steps} == {
        "drift.check",
        "provenance.check",
        "security.check",
        "layering.graph",
        "layering.base-imports-no-extension",
        "layering.sibling-references",
    }
    assert judge(subject) == []
