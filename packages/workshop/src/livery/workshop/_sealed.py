"""Keep each unit of a leg's bundle as one byte string until somebody reads it.

A check leg leaves the parts its units measured as one CBOR map, and the gate
job folds the maps of a platform's shards into one. The fold only moves units
from one map to another. So each unit, and each fact the units share, is stored
in the map as one byte string, and the fold never looks inside one unless two
shards measured the same unit.

The byte string is JSON, because the standard library reads and writes JSON in
C and CBOR in Python: on the coverage parts of this size that is the difference
between seconds and minutes. A value JSON cannot hold, such as raw bytes, is
stored as CBOR instead. [livery.workshop._sealed.opened][] reads both.

[livery.workshop._metrics.leave_leg_cbor][] seals what it writes and
[livery.workshop._metrics.read_leg_cbor][] opens what it reads, so only code
that works on a whole bundle needs this module.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

#: The members of a bundle whose values are sealed, one by one.
SEALED_MEMBERS = ("units", "facts")


def sealed(value: Any) -> Any:
    """*value* as one byte string; a value that is no map, or is sealed, unchanged."""
    if not isinstance(value, Mapping):
        return value
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        from livery.strongroom import cbor
        from livery.workshop._local_strongroom import to_cbor_value

        return cbor.encode(to_cbor_value(value))
    return text.encode("utf-8")


def opened(value: Any) -> Any:
    """The value `sealed` stored; anything that is no byte string unchanged.

    Raises:
        ValueError: When the byte string is neither JSON nor CBOR.
    """
    if not isinstance(value, bytes):
        return value
    if value.startswith(b"{"):
        return json.loads(value)
    from livery.strongroom import cbor

    return cbor.decode(value)


def seal_bundle(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """*bundle* with each unit and each fact sealed, in every namespace."""
    return _each_member(bundle, sealed)


def open_bundle(bundle: Mapping[str, Any]) -> dict[str, Any]:
    """*bundle* with each unit and each fact opened, in every namespace.

    Raises:
        ValueError: When a byte string among them is neither JSON nor CBOR.
    """
    return _each_member(bundle, opened)


def _each_member(
    bundle: Mapping[str, Any], change: Callable[[Any], Any]
) -> dict[str, Any]:
    """*bundle* with *change* applied to each value of its `SEALED_MEMBERS`."""
    out = dict(bundle)
    for member in SEALED_MEMBERS:
        held = out.get(member)
        if isinstance(held, Mapping):
            out[member] = {str(key): change(value) for key, value in held.items()}
    namespaces = out.get("namespaces")
    if isinstance(namespaces, Mapping):
        out["namespaces"] = {
            str(name): _each_member(inner, change)
            if isinstance(inner, Mapping)
            else inner
            for name, inner in namespaces.items()
        }
    return out
