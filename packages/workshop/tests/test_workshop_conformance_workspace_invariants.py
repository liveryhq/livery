"""Workspace-wide conformance invariants over installed extensions and builtins.

Kept separate from the synthetic unit suite in ``test_workshop_conformance.py``
so probing every installed extension's declarations, templates, and import
hooks does not widen the unit suite's narrowing read-set across all extension
packages.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from livery.workshop.testing import CLAUSES, Subject, builtin_subject, judge
from workshop_installed import skip_unless_installed


def test_every_installed_extension_passes_the_declaration_clauses() -> None:
    from livery.footman import installed_entry_points

    packages = sorted(
        {
            entry.value.partition(":")[0]
            for entry in installed_entry_points("workshop.extensions")
        }
    )
    # Every extension ships in a distribution of its own, and a run of
    # the workshop's wheel alone installs none.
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
    # Run the in-process clauses first so declaration/phase caches warm on the
    # main thread, then run each extension's subprocess import probe in parallel.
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
    # conan's C++ templates list cmake.
    skip_unless_installed("cmake", "conan", "nanobind")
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
    # Each template's declarer is a subject, so the clause judges every one.
    assert {extension_package(t.extension) for t in templates.values()} <= set(subjects)
    (clause,) = [item for item in CLAUSES if item.name == "template-composes"]
    found = [
        str(item) for subject in subjects for item in clause.judge(Subject(subject))
    ]
    assert found == []


def test_the_builtin_steps_pass_every_clause() -> None:
    from livery.workshop._extensions import composes_per_package, installed_extensions

    subject = builtin_subject()
    # A package that lists nothing, and one listing each installed
    # extension that composes something in a package: each ships in a
    # distribution of its own, such as cmake, conan, cpp, nanobind and
    # python, and a run of the workshop's wheel alone installs none.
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
    # The base's workshop-extension template lists python, which the
    # template-composes clause reads to show the template composes.
    skip_unless_installed("python")
    assert judge(subject) == []
