"""Jobs an extension contributes to a builtin point: refusals, then composition."""

from __future__ import annotations

from pathlib import Path

import pytest

from livery.footman import Failed
from livery.workshop._triggers import (
    DECLARED,
    Entry,
    Job,
    builtin_schedule,
    composed_triggers,
    contribute_job,
    contributed_jobs,
    job_installs,
    restore,
    snapshot,
    trigger_by_name,
    verdict_needs,
)

# The site's jobs are the docs extension's, added as the mount adds them.
from workshop_docs_declared import docs_jobs  # noqa: F401
from workshop_installed import skip_unless_installed

_FAILURES = (SystemExit, Failed)


def test_a_test_leaves_the_jobs_contributed_before_it_in_place() -> None:
    # A mount earlier in the session contributed lint-prose; a test adds
    # publish-book. Afterwards the jobs are the mount's again.
    from workshop_docs_declared import jobs_restored

    contribute_job("pull-request", Job("lint-prose"), extension="acme.prose")
    with jobs_restored():
        contribute_job("scheduled", Job("publish-book"), extension="acme.prose")
    assert [item.job.name for item in contributed_jobs("pull-request")].count(
        "lint-prose"
    ) == 1
    assert "publish-book" not in [
        item.job.name for item in contributed_jobs("scheduled")
    ]


def test_a_contribution_to_an_unknown_point_names_the_points() -> None:
    with pytest.raises(
        _FAILURES,
        match=(
            r"'weekly', which is not a builtin trigger; the triggers are pull-request"
        ),
    ):
        contribute_job("weekly", Job("lint-prose"), extension="acme.prose")


def test_a_job_the_point_declares_or_another_extension_contributed_refuses() -> None:
    with pytest.raises(
        _FAILURES, match=r"the pull-request trigger, which declares it already"
    ):
        contribute_job("pull-request", Job("check"), extension="acme.prose")
    contribute_job("pull-request", Job("lint-prose"), extension="acme.prose")
    with pytest.raises(_FAILURES, match=r"which acme.prose contributed already"):
        contribute_job("pull-request", Job("lint-prose"), extension="acme.other")
    # The same extension may restate its own job.
    contribute_job("pull-request", Job("lint-prose", fetch="2"), extension="acme.prose")
    assert contributed_jobs("pull-request")[-1].job.fetch == "2"


def test_an_entry_naming_another_job_refuses() -> None:
    with pytest.raises(_FAILURES, match=r"an entry for merge/deploy; an entry names"):
        contribute_job(
            "pull-request",
            Job("lint-prose"),
            entries=(Entry("merge", "deploy", "acme.publish"),),
            extension="acme.prose",
        )


# Then the composition: the job sits before the verdict, gates it when it
# says so, and its entries ride the schedule.


def test_a_gating_job_sits_before_the_verdict_and_joins_its_needs() -> None:
    state = snapshot()
    before = [job.name for job in trigger_by_name(None)["pull-request"].jobs]
    contribute_job(
        "pull-request",
        Job("lint-prose", fetch="2"),
        entries=(Entry("pull-request", "lint-prose", "acme.prose.lint"),),
        gates=True,
        extension="acme.prose",
    )
    pull_request = trigger_by_name(None)["pull-request"]
    names = [job.name for job in pull_request.jobs]
    assert names.index("lint-prose") == names.index("gate") - 1
    assert "lint-prose" in verdict_needs("pull-request")
    assert pull_request.jobs[-1].needs == verdict_needs("pull-request")
    entries = builtin_schedule()
    assert Entry("pull-request", "lint-prose", "acme.prose.lint") in entries
    verdict = next(entry for entry in entries if entry.task == "ci.verdict")
    assert verdict.args == (f"--needs={','.join(verdict_needs('pull-request'))}",)
    assert "lint-prose" in verdict.args[0]
    # Declared points are untouched; the composition is read each time.
    assert "lint-prose" not in [job.name for job in DECLARED[0].jobs]
    restore(state)
    assert [job.name for job in trigger_by_name(None)["pull-request"].jobs] == before


def test_a_job_on_a_point_without_a_verdict_lands_last_with_its_entries() -> None:
    contribute_job(
        "scheduled",
        Job("publish-book", needs=("scheduled",)),
        entries=(Entry("scheduled", "publish-book", "acme.book.publish"),),
        extension="acme.prose",
    )
    scheduled = trigger_by_name(None)["scheduled"]
    assert scheduled.jobs[-1].name == "publish-book"
    assert Entry("scheduled", "publish-book", "acme.book.publish") in builtin_schedule()
    assert scheduled.name == composed_triggers()[2].name


def test_a_job_another_job_of_its_point_waits_for_sits_before_it() -> None:
    from workshop_docs_declared import jobs_restored

    with jobs_restored():
        # The fallback first: nothing waits for the job and the trigger has
        # no verdict, so it lands last.
        contribute_job(
            "release",
            Job("book", publishes="book", paths=("book",)),
            extension="acme.prose",
        )
        assert [job.name for job in trigger_by_name(None)["release"].jobs] == [
            "build",
            "publish",
            "receipts",
            "book",
        ]
        # A join of the publish job on its own point adds its needs to the
        # job's, and the job it waits for moves before it.
        contribute_job(
            "release",
            Job("publish", joins=True, needs=("book",), collects="book"),
            extension="acme.prose",
        )
        release = trigger_by_name(None)["release"]
        assert [job.name for job in release.jobs if not job.joins] == [
            "build",
            "book",
            "publish",
            "receipts",
        ]
        publish = next(job for job in release.jobs if job.name == "publish")
        assert publish.needs == ("build", "book")
    assert "book" not in [job.name for job in trigger_by_name(None)["release"].jobs]


def test_a_join_of_a_job_the_point_lacks_or_one_that_gates_refuses() -> None:
    with pytest.raises(_FAILURES, match=r"joins the job 'book' of the merge trigger"):
        contribute_job("merge", Job("book", joins=True), extension="acme.prose")
    with pytest.raises(
        _FAILURES, match=r"joins the job 'gate' of the merge trigger and"
    ):
        contribute_job(
            "merge", Job("gate", joins=True), gates=True, extension="acme.prose"
        )


def test_a_join_rides_the_point_and_its_entries_run_before_the_jobs_last() -> None:
    from workshop_docs_declared import jobs_restored

    skip_unless_installed("docs")

    with jobs_restored():
        contribute_job(
            "merge",
            Job("docs", joins=True, publishes="book", paths=("book",)),
            extension="acme.prose",
        )
        contribute_job(
            "merge",
            Job("gate", joins=True, collects="book"),
            entries=(Entry("merge", "gate", "acme.book.publish"),),
            extension="acme.prose",
        )
        merge = trigger_by_name(None)["merge"]
        joined = [job for job in merge.jobs if job.joins and job.name == "gate"]
        assert [job.collects for job in joined][-1] == "book"
        # The merge trigger still renders no job of that name of its own.
        assert [job.name for job in merge.jobs if not job.joins] == [
            "release-dispatch",
            "govern",
        ]
        gate_entries = [
            entry.task
            for entry in builtin_schedule()
            if (entry.trigger, entry.job) == ("merge", "gate")
        ]
        # The joins' entries run before the janitor last.
        assert gate_entries[-1] == "janitor"
        assert gate_entries.index("acme.book.publish") < gate_entries.index("janitor")
    assert "acme.book.publish" not in [e.task for e in builtin_schedule()]


def test_the_docs_extension_declares_the_build_and_joins_the_merge_points_jobs(
    tmp_path: Path,
) -> None:
    skip_unless_installed("docs")
    pull_request = trigger_by_name(None)["pull-request"]
    assert [job.name for job in pull_request.jobs] == ["check", "docs", "gate"]
    assert pull_request.jobs[-1].needs == ("check", "docs")
    assert pull_request.jobs[1].fetch == "tags"
    merge = trigger_by_name(None)["merge"]
    assert "govern" in [job.name for job in merge.jobs if not job.joins]
    joins = [job for job in merge.jobs if job.joins]
    docs_join = next(job for job in joins if job.name == "docs")
    assert docs_join.publishes == "site" and docs_join.paths == ("site",)
    assert any(job.name == "gate" and job.collects == "site" for job in joins)
    # The functions the jobs name answer from the root contract.
    (tmp_path / "workshop.toml").write_text(
        '[workspace]\nextensions = ["docs"]\n[forge]\nkind = "gitea"\nowner = "acme"\n'
    )
    assert job_installs(tmp_path) == {("pull-request", "docs"): ()}
    entries = builtin_schedule()
    tasks = [(entry.trigger, entry.job, entry.task) for entry in entries]
    assert ("pull-request", "docs", "docs.build") in tasks
    gate_tasks = [
        task for point, job, task in tasks if (point, job) == ("merge", "gate")
    ]
    assert gate_tasks == ["docs.publish", "janitor"]
    verdict = next(entry for entry in entries if entry.task == "ci.verdict")
    assert verdict.args == ("--needs=check,docs",)
    assert all(
        entry.source == "docs" for entry in entries if entry.task.startswith("docs.")
    )
