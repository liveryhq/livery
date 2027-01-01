"""The python extension's names another extension reads to stamp, build and test wheels.

The python extension builds, versions, publishes and tests a package
whose set holds python. An extension that builds such a package's
wheels with a tool of its own, as nanobind builds them with
cibuildwheel, reads three of its functions.
[livery.extensions.python.stamp][] writes a release's version into the
package's ``pyproject.toml`` and every ``__version__``, and raises
there the floors on the members released with it.
[livery.extensions.python.module_docs][] copies the package's ``docs/``
into its source tree as the wheel's embedded ``_docs`` for one build,
and removes the copy after it. [livery.extensions.python.run_isolated_test][]
installs a built wheel into a fresh venv and runs the package's tests
against the installed copy.
"""

from __future__ import annotations

from importlib.metadata import version as _distribution_version

# The literal-False spelling the checkers honour without importing
# `typing`: the names below are what a checker sees, and at runtime
# `__getattr__` serves each from its module when it is read, so importing
# this module loads none of the extension's modules.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.extensions.python._answers import (
        pyproject_identity as pyproject_identity,
    )
    from livery.extensions.python._backend import module_docs as module_docs
    from livery.extensions.python._backend import (
        run_isolated_test as run_isolated_test,
    )
    from livery.extensions.python._backend import stamp as stamp
    from livery.extensions.python._wheels import (
        DEFAULT_MANYLINUX as DEFAULT_MANYLINUX,
    )
    from livery.extensions.python._wheels import (
        DEFAULT_MUSLLINUX as DEFAULT_MUSLLINUX,
    )
    from livery.extensions.python._wheels import WheelPass as WheelPass
    from livery.extensions.python._wheels import (
        audit_stable_wheels as audit_stable_wheels,
    )
    from livery.extensions.python._wheels import cibw_build_set as cibw_build_set
    from livery.extensions.python._wheels import (
        declared_wheel_abi as declared_wheel_abi,
    )
    from livery.extensions.python._wheels import (
        parse_cibw_pythons as parse_cibw_pythons,
    )
    from livery.extensions.python._wheels import (
        plan_wheel_passes as plan_wheel_passes,
    )
    from livery.extensions.python._wheels import (
        run_wheel_passes as run_wheel_passes,
    )
    from livery.extensions.python._wheels import stubtest_modules as stubtest_modules
    from livery.extensions.python._wheels import (
        verify_free_threaded_import as verify_free_threaded_import,
    )
    from livery.extensions.python._wheels import (
        verify_native_stubs as verify_native_stubs,
    )

__version__: str = _distribution_version("livery-extensions-python")

__all__ = [
    "DEFAULT_MANYLINUX",
    "DEFAULT_MUSLLINUX",
    "WheelPass",
    "__version__",
    "audit_stable_wheels",
    "cibw_build_set",
    "declared_wheel_abi",
    "module_docs",
    "parse_cibw_pythons",
    "plan_wheel_passes",
    "pyproject_identity",
    "run_isolated_test",
    "run_wheel_passes",
    "stamp",
    "stubtest_modules",
    "verify_free_threaded_import",
    "verify_native_stubs",
]

# The module each lazily served name lives in.
_EXPORTS: dict[str, str] = {
    "DEFAULT_MANYLINUX": "livery.extensions.python._wheels",
    "DEFAULT_MUSLLINUX": "livery.extensions.python._wheels",
    "WheelPass": "livery.extensions.python._wheels",
    "audit_stable_wheels": "livery.extensions.python._wheels",
    "cibw_build_set": "livery.extensions.python._wheels",
    "declared_wheel_abi": "livery.extensions.python._wheels",
    "module_docs": "livery.extensions.python._backend",
    "parse_cibw_pythons": "livery.extensions.python._wheels",
    "plan_wheel_passes": "livery.extensions.python._wheels",
    "pyproject_identity": "livery.extensions.python._answers",
    "run_isolated_test": "livery.extensions.python._backend",
    "run_wheel_passes": "livery.extensions.python._wheels",
    "stamp": "livery.extensions.python._backend",
    "stubtest_modules": "livery.extensions.python._wheels",
    "verify_free_threaded_import": "livery.extensions.python._wheels",
    "verify_native_stubs": "livery.extensions.python._wheels",
}


def __getattr__(name: str) -> object:
    """Serve a public name from its module, each time it is read.

    The value is never kept here, so a test that patches the name in
    its module is read through.
    """
    import importlib

    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(
            f"module 'livery.extensions.python' has no attribute {name!r}"
        )
    return getattr(importlib.import_module(module), name)
