"""Release notes: the one-answer query the release train writes notes through.

A release stamps a version, and a package's history says what the
version holds. The train never writes that history itself: it asks
the provider the listed extensions answer the ``release-notes`` query
with for the entry the unreleased commits earn, has the provider
record it, and has it judge the recorded notes before a tag is cut. A
workspace whose extensions answer nothing releases without notes, and
the train says so where it would have written them.

One answer at a time: the query combines by ``nearest``, so two
listed extensions answering, neither requiring the other, refuse
naming both.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from livery.workshop._queries import answer
from livery.workshop_sdk import RELEASE_NOTES as RELEASE_NOTES
from livery.workshop_sdk import ReleaseNotes as ReleaseNotes

if TYPE_CHECKING:
    from pathlib import Path


def release_notes(root: Path) -> ReleaseNotes | None:
    """The provider the extensions listed at *root* answer; None when none answers.

    The answer is imported when first asked, so a mount imports none
    of the answering extension's code.

    Raises:
        QueryError: when two listed extensions answer and neither
            requires the other, naming both.
    """
    return answer(root, RELEASE_NOTES)


#: What the train prints where it would have written notes and has no provider.
NO_PROVIDER = "no release notes: no listed extension writes them, so none are written"

NO_RELEASE_NOTES_PROVIDER = NO_PROVIDER
