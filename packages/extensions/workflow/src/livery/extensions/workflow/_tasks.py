"""The workflow extension's footman plugin entry.

Mounted through ``livery.extensions.workflow`` while a workspace lists
``workflow`` (directly or transitively via ``issues``) in
``[workspace] extensions``. Importing registers the development verbs
(``start``, ``commit``, ``submit``, ``abandon``,
``finish``, ``status``) and the reserved-branch / release-train verbs
(``workflow.*``, ``release.*``).
"""

from __future__ import annotations

from livery.extensions.workflow import (  # noqa: F401
    _canary,
    _commit,
    _prune,
    _release,
    _release_driver,
    _start,
    _submit,
    _update,
    _update_driver,
    _verdict,
    _workflow_tasks,
)
