"""Directory names and environment variables the workshop and its extensions share."""

from __future__ import annotations

#: The default directory workspace packages live under, relative to the root.
PACKAGES_DIR = "packages"


#: The variable the job runner sets for every entry it spawns, naming
#: the check leg (``check-ubuntu-latest-3.14``).
LEG_VARIABLE = "WORKSHOP_LEG"


#: The environment variable naming the CI trigger a process runs at:
#: ``pull-request``, ``merge``, ``scheduled`` or ``release``.
TRIGGER_VARIABLE = "WORKSHOP_TRIGGER"


#: Environment variable hiding unreached workspace distributions' extension entries.
HIDDEN_DISTS_VARIABLE = "LIVERY_HIDDEN_WORKSPACE_DISTS"
