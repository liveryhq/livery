"""Binary and deterministic CBOR format codecs for strongroom (`layout = 1`).

Every persisted object, pack, index, policy, and record codec lives in
this package. External runtime helpers (`compression.zstd` /
`backports.zstd` and optional `blake3`) load lazily through
`importlib.import_module` behind typed protocols.
"""

from __future__ import annotations
