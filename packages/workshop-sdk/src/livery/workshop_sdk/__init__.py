"""Zero-dependency WASM-ready guest SDK for Livery workshop extensions.

Extensions exchange CBOR/WIT-serializable value records
([livery.workshop_sdk.PackageInfo][], [livery.workshop_sdk.StepInput][],
[livery.workshop_sdk.UnitResult][], [livery.workshop_sdk.ExecRequest][],
[livery.workshop_sdk.ExecResult][], [livery.workshop_sdk.DirEntry][],
[livery.workshop_sdk.ActionRequest][], [livery.workshop_sdk.ActionResult][],
[livery.workshop_sdk.DeployTarget][], and [livery.workshop_sdk.DeployOutcome][])
with a [livery.workshop_sdk.HostBindings][] implementation bound via
[livery.workshop_sdk.bind_host][].

Runtime dependencies are the Python standard library and nothing else.
"""

from __future__ import annotations

# Literal-False spelling honoured by type checkers without importing `typing`
# at runtime; `__getattr__` loads each symbol lazily from its private module.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from livery.workshop_sdk import testing as testing
    from livery.workshop_sdk._errors import (
        ALL_SDK_ERROR_CODES as ALL_SDK_ERROR_CODES,
    )
    from livery.workshop_sdk._errors import SdkError as SdkError
    from livery.workshop_sdk._errors import SdkErrorCode as SdkErrorCode
    from livery.workshop_sdk._host import HostBindings as HostBindings
    from livery.workshop_sdk._host import answer as answer
    from livery.workshop_sdk._host import bind_host as bind_host
    from livery.workshop_sdk._host import exec as exec
    from livery.workshop_sdk._host import exec_tool as exec_tool
    from livery.workshop_sdk._host import is_host_bound as is_host_bound
    from livery.workshop_sdk._host import list_dir as list_dir
    from livery.workshop_sdk._host import log as log
    from livery.workshop_sdk._host import read_file as read_file
    from livery.workshop_sdk._host import read_series as read_series
    from livery.workshop_sdk._host import read_text as read_text
    from livery.workshop_sdk._host import write_series as write_series
    from livery.workshop_sdk._path import normalize_relpath as normalize_relpath
    from livery.workshop_sdk._path import (
        validate_series_name as validate_series_name,
    )
    from livery.workshop_sdk._standalone import (
        find_workspace_root as find_workspace_root,
    )
    from livery.workshop_sdk._standalone import (
        load_standalone_contract as load_standalone_contract,
    )
    from livery.workshop_sdk._toml import TOMLDecodeError as TOMLDecodeError
    from livery.workshop_sdk._toml import parse_toml_text as parse_toml_text
    from livery.workshop_sdk._toml import read_toml_section as read_toml_section
    from livery.workshop_sdk._types import ActionRequest as ActionRequest
    from livery.workshop_sdk._types import ActionResult as ActionResult
    from livery.workshop_sdk._types import DeployOutcome as DeployOutcome
    from livery.workshop_sdk._types import DeployTarget as DeployTarget
    from livery.workshop_sdk._types import DirEntry as DirEntry
    from livery.workshop_sdk._types import EntryKind as EntryKind
    from livery.workshop_sdk._types import ExecRequest as ExecRequest
    from livery.workshop_sdk._types import ExecResult as ExecResult
    from livery.workshop_sdk._types import LogLevel as LogLevel
    from livery.workshop_sdk._types import PackageInfo as PackageInfo
    from livery.workshop_sdk._types import StepInput as StepInput
    from livery.workshop_sdk._types import UnitResult as UnitResult
    from livery.workshop_sdk._types import UnitStatus as UnitStatus

__version__: str
"""Package version of ``livery-workshop-sdk``."""

__all__ = [
    "ALL_SDK_ERROR_CODES",
    "ActionRequest",
    "ActionResult",
    "DeployOutcome",
    "DeployTarget",
    "DirEntry",
    "EntryKind",
    "ExecRequest",
    "ExecResult",
    "HostBindings",
    "LogLevel",
    "PackageInfo",
    "SdkError",
    "SdkErrorCode",
    "StepInput",
    "TOMLDecodeError",
    "UnitResult",
    "UnitStatus",
    "__version__",
    "answer",
    "bind_host",
    "exec",
    "exec_tool",
    "find_workspace_root",
    "is_host_bound",
    "list_dir",
    "load_standalone_contract",
    "log",
    "normalize_relpath",
    "parse_toml_text",
    "read_file",
    "read_series",
    "read_text",
    "read_toml_section",
    "testing",
    "validate_series_name",
    "write_series",
]

_EXPORTS: dict[str, str] = {
    "ALL_SDK_ERROR_CODES": "livery.workshop_sdk._errors",
    "ActionRequest": "livery.workshop_sdk._types",
    "ActionResult": "livery.workshop_sdk._types",
    "DeployOutcome": "livery.workshop_sdk._types",
    "DeployTarget": "livery.workshop_sdk._types",
    "DirEntry": "livery.workshop_sdk._types",
    "EntryKind": "livery.workshop_sdk._types",
    "ExecRequest": "livery.workshop_sdk._types",
    "ExecResult": "livery.workshop_sdk._types",
    "HostBindings": "livery.workshop_sdk._host",
    "LogLevel": "livery.workshop_sdk._types",
    "PackageInfo": "livery.workshop_sdk._types",
    "SdkError": "livery.workshop_sdk._errors",
    "SdkErrorCode": "livery.workshop_sdk._errors",
    "StepInput": "livery.workshop_sdk._types",
    "TOMLDecodeError": "livery.workshop_sdk._toml",
    "UnitResult": "livery.workshop_sdk._types",
    "UnitStatus": "livery.workshop_sdk._types",
    "answer": "livery.workshop_sdk._host",
    "bind_host": "livery.workshop_sdk._host",
    "exec": "livery.workshop_sdk._host",
    "exec_tool": "livery.workshop_sdk._host",
    "find_workspace_root": "livery.workshop_sdk._standalone",
    "is_host_bound": "livery.workshop_sdk._host",
    "list_dir": "livery.workshop_sdk._host",
    "load_standalone_contract": "livery.workshop_sdk._standalone",
    "log": "livery.workshop_sdk._host",
    "normalize_relpath": "livery.workshop_sdk._path",
    "parse_toml_text": "livery.workshop_sdk._toml",
    "read_file": "livery.workshop_sdk._host",
    "read_series": "livery.workshop_sdk._host",
    "read_text": "livery.workshop_sdk._host",
    "read_toml_section": "livery.workshop_sdk._toml",
    "validate_series_name": "livery.workshop_sdk._path",
    "write_series": "livery.workshop_sdk._host",
}

_PACKAGES = ("testing",)


def __getattr__(name: str) -> object:
    """Serve a public name from its private module on first use, then cache it."""
    import importlib

    if name == "__version__":
        import importlib.metadata

        value: object = importlib.metadata.version("livery-workshop-sdk")
    elif name in _PACKAGES:
        value = importlib.import_module(f"livery.workshop_sdk.{name}")
    else:
        module = _EXPORTS.get(name)
        if module is None:
            raise AttributeError(
                f"module 'livery.workshop_sdk' has no attribute {name!r}"
            )
        value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value
