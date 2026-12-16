"""The nanobind extension's CI jobs, declared as the mount declares them.

The mount adds nanobind's jobs for a workspace whose packages hold
nanobind, and a test that renders or runs the release trigger calls the
code directly, with no mount before it. A test that uses the
``nanobind_jobs`` fixture has the wheels job and the publish job's wait
on it in the release trigger, read from the extension's own
declaration; the contributed jobs are put back as they were after it.
The nanobind extension is a distribution of its own,
``livery-extensions-nanobind``, so the test skips while it is not
installed.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from workshop_docs_declared import jobs_restored
from workshop_installed import skip_unless_installed


@pytest.fixture
def nanobind_jobs() -> Iterator[None]:
    """Add nanobind's jobs from its declaration file, for the test alone."""
    from livery.workshop._declaration import job_declarations
    from livery.workshop._extensions import extension_package, register_jobs

    skip_unless_installed("nanobind")
    jobs = job_declarations("nanobind", extension_package("nanobind"))
    with jobs_restored():
        register_jobs("nanobind", jobs)
        yield
