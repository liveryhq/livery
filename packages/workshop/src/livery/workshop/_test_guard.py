"""Compatibility re-export of the workshop's test guard.

The ``footman.test_guards`` entry point loads ``livery.workshop_guard._guard``
directly from a PEP 420 namespace package so pytest startup never imports
``livery.workshop.__init__`` into unrelated tests. This module re-exports the
guard surface for direct imports.
"""

from __future__ import annotations

from livery.workshop_guard._guard import (
    LEG_VARIABLE as LEG_VARIABLE,
)
from livery.workshop_guard._guard import (
    MOUNT_MODULES as MOUNT_MODULES,
)
from livery.workshop_guard._guard import (
    SCRUBBED_CI_VARIABLES as SCRUBBED_CI_VARIABLES,
)
from livery.workshop_guard._guard import (
    TRIGGER_VARIABLE as TRIGGER_VARIABLE,
)
from livery.workshop_guard._guard import (
    _clear_walk_caches as _clear_walk_caches,
)
from livery.workshop_guard._guard import (
    _mount_loaded as _mount_loaded,
)
from livery.workshop_guard._guard import (
    _mount_reset as _mount_reset,
)
from livery.workshop_guard._guard import (
    guard as guard,
)
from livery.workshop_guard._guard import (
    mount_state_stays as mount_state_stays,
)
