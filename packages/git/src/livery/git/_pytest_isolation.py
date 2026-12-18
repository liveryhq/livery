"""Compatibility re-export of livery-git's pytest isolation plugin.

The ``pytest11`` entry point loads ``livery.git_pytest._isolation`` directly
from a PEP 420 namespace package so pytest startup never imports
``livery.git.__init__`` into unrelated tests. This module re-exports the
plugin surface for direct imports.
"""

from __future__ import annotations

from livery.git_pytest._isolation import (
    _HOME as _HOME,
)
from livery.git_pytest._isolation import (
    GIT_CONFIG as GIT_CONFIG,
)
from livery.git_pytest._isolation import (
    IDENTITY_VARIABLES as IDENTITY_VARIABLES,
)
from livery.git_pytest._isolation import (
    TEMPLATES as TEMPLATES,
)
from livery.git_pytest._isolation import (
    pytest_configure as pytest_configure,
)
from livery.git_pytest._isolation import (
    pytest_unconfigure as pytest_unconfigure,
)
from livery.git_pytest._isolation import (
    session_config as session_config,
)
