"""Phase C6: [tests] selection contract, escape detection, and store.show --escapes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from livery import git
from livery.footman import Failed
from livery.git.testing import seeded
from livery.workshop import _proved, _store_tasks
from livery.workshop._ci_context import RunContext
from livery.workshop._footprint import file_digest
from livery.workshop._packages import _validate_test_selection, discover_packages

_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _build_bare_and_clone(base: Path) -> None:
    bare = base / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", "main")
    clone = base / "work"
    _git(base, "clone", "-q", str(bare), str(clone))
    (clone / "workshop.toml").write_text("[workspace]\n")
    _git(clone, "add", "workshop.toml")
    _git(clone, "commit", "-q", "-m", "seed")
    _git(clone, "push", "-q", "-u", "origin", "main")


def _bare_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    seeded(_build_bare_and_clone, tmp_path)
    bare = tmp_path / "origin.git"
    clone = tmp_path / "work"
    return bare, clone


def _ci_store(root: Path) -> git.StateStore:
    return git.StateStore(
        root,
        in_ci=True,
        identity=("tester", "tester@example.invalid"),
        snapshot_variable="WORKSHOP_SNAPSHOT",
    )


# --- Refusals first ----------------------------------------------------------


def test_invalid_tests_selection_refuses_in_schema_and_validator(
    tmp_path: Path,
) -> None:
    """Unknown [tests] selection values refuse naming allowed values."""
    (tmp_path / "workshop.toml").write_text("[workspace]\n")
    pkg = tmp_path / "packages" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "workshop.toml").write_text(
        'extensions = []\nname = "acme-demo"\n[tests]\nselection = "maybe"\n'
    )
    with pytest.raises(Failed, match="tests\\.selection"):
        discover_packages(tmp_path)

    with pytest.raises(ValueError, match=r"demo: \[tests\] selection"):
        _validate_test_selection("demo", "maybe")
    with pytest.raises(ValueError, match=r"demo: \[tests\] selection"):
        _validate_test_selection("demo", 42)


def test_store_show_escapes_refuses_wrong_series_and_conflicting_flags(
    tmp_path: Path,
) -> None:
    """--escapes belongs to proved alone and refuses conflicting flags."""
    _, clone = _bare_and_clone(tmp_path)
    with pytest.raises(Failed, match="--escapes applies only to the proved family"):
        _store_tasks.show_flow(clone, "metrics", escapes=True)
    with pytest.raises(Failed, match="cannot combine --escapes"):
        _store_tasks.show_flow(clone, "proved", escapes=True, key="main,ubuntu")
    with pytest.raises(Failed, match="cannot combine --escapes"):
        _store_tasks.show_flow(clone, "proved", escapes=True, row="r")
    with pytest.raises(Failed, match="cannot combine --escapes"):
        _store_tasks.show_flow(clone, "proved", escapes=True, run="101")
    with pytest.raises(Failed, match="cannot combine --escapes"):
        _store_tasks.show_flow(clone, "proved", escapes=True, item="tests/test_a.py")
    with pytest.raises(Failed, match="cannot combine --flaky"):
        _store_tasks.show_flow(clone, "proved", flaky=True, escapes=True)
    with pytest.raises(Failed, match="cannot combine --differences"):
        _store_tasks.show_flow(clone, "proved", differences=True, escapes=True)


# --- Contract parsing, escape recording, active block & auto-clear -----------


def test_tests_selection_parses_off_shadow_on_with_shadow_default(
    tmp_path: Path,
) -> None:
    """[tests] selection defaults to shadow and parses off, shadow, and on."""
    (tmp_path / "workshop.toml").write_text("[workspace]\n")
    for name, sel in (
        ("defaulted", ""),
        ("off_pkg", '[tests]\nselection = "off"\n'),
        ("on_pkg", '[tests]\nselection = "on"\n'),
    ):
        pkg = tmp_path / "packages" / name
        pkg.mkdir(parents=True)
        (pkg / "workshop.toml").write_text(f'name = "acme-{name}"\n{sel}')
    by_path = {p.path: p.test_selection for p in discover_packages(tmp_path)}
    assert by_path == {
        "packages/defaulted": "shadow",
        "packages/off_pkg": "off",
        "packages/on_pkg": "on",
    }


def test_escape_record_blocks_package_until_contract_or_item_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recording an escape blocks selection until contract or item changes."""
    _, clone = _bare_and_clone(tmp_path)
    pkg = clone / "packages" / "demo"
    (pkg / "tests").mkdir(parents=True)
    contract = pkg / "workshop.toml"
    contract.write_text('name = "acme-demo"\n[tests]\nselection = "on"\n')
    item = pkg / "tests" / "test_demo.py"
    item.write_text("def test_ok(): assert True\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "add demo")
    _git(clone, "push", "-q", "origin", "main")

    store = _ci_store(clone)
    monkeypatch.setattr("livery.workshop._ci_context.state_store", lambda root: store)
    monkeypatch.setattr(
        "livery.workshop._ci_context.run_context",
        lambda: RunContext("github", "91", "schedule", "refs/heads/main"),
    )

    assert _store_tasks.show_flow(clone, "proved", escapes=True) == [
        "  proved: no escapes recorded"
    ]
    assert (
        json.loads(
            _store_tasks.show_flow(clone, "proved", escapes=True, as_json=True)[0]
        )
        == []
    )

    esc = _proved.Escape(
        unit="test.fake@packages/demo/tests/test_demo.py",
        item="packages/demo/tests/test_demo.py",
        package="packages/demo",
        changed_files=("packages/demo/fixtures/banner.txt",),
        proved_sha="1" * 40,
        proved_run="90",
        audit_sha="2" * 40,
        audit_run="91",
        leg="check-ubuntu-latest-3.14",
        contract_digest=file_digest(clone, "packages/demo/workshop.toml"),
        item_digest=file_digest(clone, "packages/demo/tests/test_demo.py"),
        when="2026-12-04T05:00:00+00:00",
    )
    assert _proved.record_escapes(clone, [esc], local=True, store=store) == ""

    # Package is actively blocked while contract & item are unchanged.
    blocked, why = _proved.active_escaped_packages(clone, store=store)
    assert why == ""
    assert blocked == frozenset({"packages/demo"})

    # store.show proved --escapes lists the escape in text and JSON.
    lines = _store_tasks.show_flow(clone, "proved", escapes=True)
    text = "\n".join(lines)
    assert "proved (escapes): 1 record(s)" in text
    assert "test.fake@packages/demo/tests/test_demo.py" in text
    assert "packages/demo/fixtures/banner.txt" in text
    as_json = json.loads(
        _store_tasks.show_flow(clone, "proved", escapes=True, as_json=True)[0]
    )
    assert len(as_json) == 1
    assert as_json[0]["package"] == "packages/demo"

    # Declaring [tests] reads in packages/demo/workshop.toml clears the block!
    contract.write_text(
        'name = "acme-demo"\n'
        '[tests]\nselection = "on"\nreads = ["fixtures/banner.txt"]\n'
    )
    blocked_after, why_after = _proved.active_escaped_packages(clone, store=store)
    assert why_after == ""
    assert blocked_after == frozenset()
