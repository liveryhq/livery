"""Compatibility re-export of footman's pytest plugin.

The ``pytest11`` entry point loads ``livery.footman_pytest._plugin`` directly
from a PEP 420 namespace package so pytest startup never imports
``livery.footman.__init__`` into unrelated tests. This module re-exports the
plugin surface for direct imports.
"""

from __future__ import annotations

from livery.footman_pytest._plugin import (
    _BASELINE as _BASELINE,
)
from livery.footman_pytest._plugin import (
    _DIRECTORIES as _DIRECTORIES,
)
from livery.footman_pytest._plugin import (
    _GUARDS as _GUARDS,
)
from livery.footman_pytest._plugin import (
    _HOME as _HOME,
)
from livery.footman_pytest._plugin import (
    _LOADED as _LOADED,
)
from livery.footman_pytest._plugin import (
    _PYTEST_OWN as _PYTEST_OWN,
)
from livery.footman_pytest._plugin import (
    _SHARED as _SHARED,
)
from livery.footman_pytest._plugin import (
    TEST_GUARDS as TEST_GUARDS,
)
from livery.footman_pytest._plugin import (
    _attr_from_module as _attr_from_module,
)
from livery.footman_pytest._plugin import (
    _environment_stays as _environment_stays,
)
from livery.footman_pytest._plugin import (
    _footman_dir as _footman_dir,
)
from livery.footman_pytest._plugin import (
    _fresh_entry_point_scan as _fresh_entry_point_scan,
)
from livery.footman_pytest._plugin import (
    _from_a_test as _from_a_test,
)
from livery.footman_pytest._plugin import (
    _from_tests as _from_tests,
)
from livery.footman_pytest._plugin import (
    _global_registry_stays as _global_registry_stays,
)
from livery.footman_pytest._plugin import (
    _is_type_checking_guard as _is_type_checking_guard,
)
from livery.footman_pytest._plugin import (
    _join_profile as _join_profile,
)
from livery.footman_pytest._plugin import (
    _load_test_guards as _load_test_guards,
)
from livery.footman_pytest._plugin import (
    _matches_origin as _matches_origin,
)
from livery.footman_pytest._plugin import (
    _module_copy_origins as _module_copy_origins,
)
from livery.footman_pytest._plugin import (
    _no_inherited_drop_box as _no_inherited_drop_box,
)
from livery.footman_pytest._plugin import (
    _point_directories_away as _point_directories_away,
)
from livery.footman_pytest._plugin import (
    _resolve_relative as _resolve_relative,
)
from livery.footman_pytest._plugin import (
    _restore_copies as _restore_copies,
)
from livery.footman_pytest._plugin import (
    _source as _source,
)
from livery.footman_pytest._plugin import (
    _test_guards_stay as _test_guards_stay,
)
from livery.footman_pytest._plugin import (
    _TraceRecorder as _TraceRecorder,
)
from livery.footman_pytest._plugin import (
    _variables as _variables,
)
from livery.footman_pytest._plugin import (
    fm as fm,
)
from livery.footman_pytest._plugin import (
    fm_project as fm_project,
)
from livery.footman_pytest._plugin import (
    fm_record as fm_record,
)
from livery.footman_pytest._plugin import (
    pytest_collection_finish as pytest_collection_finish,
)
from livery.footman_pytest._plugin import (
    pytest_configure as pytest_configure,
)
from livery.footman_pytest._plugin import (
    pytest_runtest_protocol as pytest_runtest_protocol,
)
from livery.footman_pytest._plugin import (
    pytest_runtest_setup as pytest_runtest_setup,
)
from livery.footman_pytest._plugin import (
    pytest_runtest_teardown as pytest_runtest_teardown,
)
from livery.footman_pytest._plugin import (
    pytest_sessionstart as pytest_sessionstart,
)
from livery.footman_pytest._plugin import (
    pytest_unconfigure as pytest_unconfigure,
)

__all__ = ["fm", "fm_project", "fm_record"]
