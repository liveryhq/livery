"""Import modules and print what each import registered, as JSON.

The conformance kit runs ``python -m livery.workshop.testing._import_probe
<package> <module>...`` in a process of its own. Starting the process
costs far more than an import, so one process probes every module the
package's declaration names, and the package's own modules are unloaded
before each: every module is imported as if it came first, so what it
registers is its own, and an import that only works after a sibling's
still fails. Modules outside the package stay loaded between probes.

The workshop's own registering modules are imported before the recording
starts, so a builtin they register is never counted. Then each of their
registration functions records its calls, and footman's task tree is
captured, for each import.
"""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import Sequence
from typing import Any

#: Each workshop module that registers, with its registration functions.
REGISTRARS: dict[str, tuple[str, ...]] = {
    "livery.workshop._categories": ("register_channels",),
    "livery.workshop._steps": ("register_step",),
    "livery.workshop._triggers": ("contribute_job",),
}


def probe(package: str, modules: Sequence[str]) -> dict[str, dict[str, Any]]:
    """What importing each of *modules* registers, and how it fails.

    Args:
        package: the dotted package whose modules are unloaded before
            each import.
        modules: the modules to import, each as if it came first.

    Returns:
        Each module's ``registered`` lines, one per registration, and
        its ``error``, empty when the import succeeds.
    """
    from livery.footman import capture

    found: list[str] = []
    for name, functions in REGISTRARS.items():
        owner = importlib.import_module(name)
        for function in functions:
            setattr(owner, function, _recording(getattr(owner, function), found))
    answers: dict[str, dict[str, Any]] = {}
    for module in modules:
        _unload(package)
        found.clear()
        error = ""
        with capture() as captured:
            try:
                importlib.import_module(module)
            except Exception as raised:
                error = f"{type(raised).__name__}: {raised}"
        registered = list(found)
        registered += [
            f"the footman group {name!r}" for name in sorted(captured.groups)
        ]
        registered += [f"the footman task {name!r}" for name in sorted(captured.tasks)]
        answers[module] = {"registered": registered, "error": error}
    return answers


def _unload(package: str) -> None:
    """Drop *package* and every module under it, so the next import is its first."""
    for name in list(sys.modules):
        if name == package or name.startswith(f"{package}."):
            del sys.modules[name]


def _recording(function: Any, found: list[str]) -> Any:
    """*function*, noting each call in *found* by the function's name."""

    def recorder(*args: Any, **kwargs: Any) -> Any:
        found.append(f"a call to {function.__module__}.{function.__name__}")
        return function(*args, **kwargs)

    return recorder


def main() -> None:
    """Print what importing each module registers, for the package named first."""
    package, *modules = sys.argv[1:]
    answers = probe(package, modules)
    # The answer is the last line: a module that prints at import comes before.
    print(f"\n{json.dumps(answers)}")


if __name__ == "__main__":
    main()
