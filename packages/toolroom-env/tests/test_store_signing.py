"""Pure-stdlib Ed25519 signing, two-level key delegation, and pointer verification."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import Store as ObjectStore
from livery.strongroom import canonical
from livery.toolroom.env import (
    DEFAULT_INDEX_KEY,
    KEYS_FILE,
    Catalogue,
    CatalogueError,
    DelegatedKey,
    Home,
    SignatureError,
    _engine,
    _signing,
    decode_public_key,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    encode_public_key,
    generate_keypair,
    key_id,
    sign_document,
    sign_keys_document,
    verify_keys_document,
    verify_pointer,
)

# Official RFC 8032 Section 7.1 test vectors 1, 2, and 3.
_RFC8032_VECTORS = [
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
        "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
]


def test_ed25519_matches_rfc8032_vectors_and_rejects_malformed_inputs() -> None:
    """Pure-stdlib Ed25519 matches RFC 8032 vectors and refuses bad inputs."""
    assert len(decode_public_key(DEFAULT_INDEX_KEY)) == 32
    for seed_hex, pub_hex, msg_hex, sig_hex in _RFC8032_VECTORS:
        seed = bytes.fromhex(seed_hex)
        pub = bytes.fromhex(pub_hex)
        msg = bytes.fromhex(msg_hex)
        sig = bytes.fromhex(sig_hex)
        assert ed25519_public_key(seed) == pub
        assert ed25519_sign(seed, msg) == sig
        assert ed25519_verify(pub, msg, sig) is True
        assert ed25519_verify(pub, msg + b"x", sig) is False

    # Length / range / non-curve-point rejections in primitives.
    with pytest.raises(SignatureError, match="32 bytes"):
        ed25519_public_key(b"short")
    with pytest.raises(SignatureError, match="32 bytes"):
        ed25519_sign(b"short", b"msg")
    with pytest.raises(SignatureError, match="32 bytes"):
        encode_public_key(b"short")
    with pytest.raises(SignatureError, match="unsupported public key format"):
        decode_public_key("rsa:abc")
    with pytest.raises(SignatureError, match="malformed base64"):
        decode_public_key("ed25519:!!!")
    with pytest.raises(SignatureError, match="32 bytes"):
        decode_public_key("ed25519:" + base64.b64encode(b"short").decode("ascii"))

    # Verification edge cases: wrong length, y >= p, non-square x^2, x=0 with sign=1, s >= L.
    assert not ed25519_verify(b"short", b"", b"\x00" * 64)
    assert not ed25519_verify(b"\xff" * 32, b"", b"\x00" * 64)  # y >= p
    assert _signing._point_decode(b"short") is None
    assert _signing._recover_x(1, 0) == 0  # x^2 == 0, sign == 0 -> x == 0
    assert _signing._recover_x(1, 1) is None  # x^2 == 0, sign == 1 -> invalid
    # Find a small y where x^2 has no square root mod p (invalid point).
    invalid_y = next(y for y in range(2, 50) if _signing._recover_x(y, 0) is None)
    assert not ed25519_verify(invalid_y.to_bytes(32, "little"), b"", b"\x00" * 64)
    # Valid point, valid R, but s >= L.
    valid_pub = bytes.fromhex(_RFC8032_VECTORS[0][1])
    valid_sig = bytes.fromhex(_RFC8032_VECTORS[0][3])
    bad_s = valid_sig[:32] + _signing._L.to_bytes(32, "little")
    assert not ed25519_verify(valid_pub, b"", bad_s)


def test_two_level_key_hierarchy_and_pq_dual_signing() -> None:
    """Root key delegates rotating pointer key via `keys.json`; unknown algorithms are skipped."""
    root_seed, root_pub = generate_keypair()
    ci_seed, ci_pub = generate_keypair()
    other_seed, other_pub = generate_keypair()
    now = datetime(2026, 6, 1, tzinfo=UTC)

    keys_doc = sign_keys_document(
        root_seed,
        [
            DelegatedKey(ci_pub, expires="2027-01-01T00:00:00Z"),
            DelegatedKey(other_pub, expires="2025-01-01T00:00:00Z"),  # expired
        ],
    )
    active = verify_keys_document(keys_doc, root_pub, now=now)
    assert active == {key_id(ci_pub): ci_pub}

    # Pointer signed with delegated CI key + future post-quantum dual signature.
    pointer: dict[str, Any] = {
        "schema": 1,
        "tools": {},
        "signatures": [{"alg": "ml-dsa-65", "keyid": "sha256:future", "sig": "AAAA"}],
    }
    signed = sign_document(pointer, ci_seed)
    assert len(signed["signatures"]) == 2
    assert verify_pointer(signed, root_pub, keys_doc=keys_doc, now=now) == key_id(
        ci_pub
    )

    # Expired delegated key is refused.
    expired_ptr = sign_document({"schema": 1, "tools": {}}, other_seed)
    with pytest.raises(
        SignatureError, match="no signature matches a trusted active key"
    ):
        verify_pointer(expired_ptr, root_pub, keys_doc=keys_doc, now=now)

    # Tampered payload is refused.
    tampered = dict(signed, tools={"evil": {"core": "sha256:" + "0" * 64}})
    with pytest.raises(SignatureError, match="invalid ed25519 signature"):
        verify_pointer(tampered, root_pub, keys_doc=keys_doc, now=now)

    # Malformed signature envelopes and keys.json documents refuse cleanly.
    with pytest.raises(SignatureError, match="unsigned document"):
        verify_pointer({"schema": 1, "tools": {}}, root_pub)
    with pytest.raises(SignatureError, match="malformed signature entry"):
        verify_pointer({"schema": 1, "tools": {}, "signatures": ["bad"]}, root_pub)
    with pytest.raises(SignatureError, match="string alg, keyid, sig"):
        verify_pointer({"schema": 1, "tools": {}, "signatures": [{}]}, root_pub)
    with pytest.raises(SignatureError, match="no supported signature algorithm"):
        verify_pointer(
            {
                "schema": 1,
                "tools": {},
                "signatures": [{"alg": "ml-dsa-65", "keyid": "k", "sig": "s"}],
            },
            root_pub,
        )
    with pytest.raises(SignatureError, match="malformed base64 signature"):
        verify_pointer(
            {
                "schema": 1,
                "tools": {},
                "signatures": [
                    {"alg": "ed25519", "keyid": key_id(root_pub), "sig": "!!!"}
                ],
            },
            root_pub,
        )

    # Malformed keys.json cases.
    with pytest.raises(SignatureError, match="expected schema 1"):
        verify_keys_document({"schema": 99}, root_pub)
    bad_keys = sign_document({"schema": 1, "keys": "nope"}, root_seed)
    with pytest.raises(SignatureError, match="keys must be a list"):
        verify_keys_document(bad_keys, root_pub)
    bad_entry = sign_document({"schema": 1, "keys": ["nope"]}, root_seed)
    with pytest.raises(SignatureError, match="key entry must be an object"):
        verify_keys_document(bad_entry, root_pub)
    missing_fields = sign_document({"schema": 1, "keys": [{}]}, root_seed)
    with pytest.raises(SignatureError, match="missing key, keyid, expires, or role"):
        verify_keys_document(missing_fields, root_pub)
    wrong_kid = sign_document(
        {
            "schema": 1,
            "keys": [
                {
                    "key": ci_pub,
                    "keyid": "sha256:" + "0" * 64,
                    "expires": "2099-01-01T00:00:00Z",
                    "role": "pointer",
                }
            ],
        },
        root_seed,
    )
    with pytest.raises(SignatureError, match="does not match key"):
        verify_keys_document(wrong_kid, root_pub)
    bad_tz = sign_keys_document(root_seed, [DelegatedKey(ci_pub, expires="2099-01-01")])
    with pytest.raises(SignatureError, match="RFC 3339 UTC"):
        verify_keys_document(bad_tz, root_pub)
    bad_dt = sign_keys_document(root_seed, [DelegatedKey(ci_pub, expires="nopeZ")])
    with pytest.raises(SignatureError, match="invalid timestamp"):
        verify_keys_document(bad_dt, root_pub)


def test_catalogue_of_index_enforces_signatures_and_index_key_table_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Catalogue.of_index` and `from_table` enforce signatures, `keys.json`, and `[toolroom] index-key`."""
    root_seed, root_pub = generate_keypair()
    ci_seed, ci_pub = generate_keypair()
    wrong_seed, wrong_pub = generate_keypair()
    keys_doc = sign_keys_document(
        root_seed, [DelegatedKey(ci_pub, expires="2099-01-01T00:00:00Z")]
    )

    index = tmp_path / "index"
    store = ObjectStore.create(index)
    core = store.put(
        canonical(
            {
                "tool": {
                    "name": "ruff",
                    "description": "",
                    "kind": "pypi",
                    "hosts": [],
                },
                "versions": [{"version": "1.0.0", "date": ""}],
            }
        )
    )
    base_pointer = {
        "schema": 1,
        "tools": {"ruff": {"core": str(core), "record": "x"}},
    }
    signed_pointer = sign_document(base_pointer, ci_seed)
    (index / "pointer.json").write_text(json.dumps(signed_pointer), encoding="utf-8")
    (index / KEYS_FILE).write_text(json.dumps(keys_doc), encoding="utf-8")

    home = Home(tmp_path / "home")
    # Validated via [toolroom] index-key through Catalogue.from_table.
    cat = Catalogue.from_table(
        tmp_path,
        {"index": "index", "index-key": root_pub},
        home=home,
    )
    assert list(cat.tools) == ["ruff"]

    # Wrong root key refuses cleanly.
    with pytest.raises(
        CatalogueError, match="no signature matches a trusted active key"
    ):
        Catalogue.of_index(str(index), home=home, index_key=wrong_pub)

    # Tampered pointer after signing refuses cleanly.
    tampered = dict(signed_pointer, tools={})
    (index / "pointer.json").write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(CatalogueError, match="invalid ed25519 signature"):
        Catalogue.of_index(str(index), home=home, index_key=root_pub)

    # Corrupt keys.json refuses cleanly.
    (index / "pointer.json").write_text(json.dumps(signed_pointer), encoding="utf-8")
    (index / KEYS_FILE).write_text("{broken", encoding="utf-8")
    with pytest.raises(CatalogueError, match=r"keys\.json cannot be read"):
        Catalogue.of_index(str(index), home=home, index_key=root_pub)
    (index / KEYS_FILE).write_text("[]", encoding="utf-8")
    with pytest.raises(CatalogueError, match=r"keys\.json is not a JSON object"):
        Catalogue.of_index(str(index), home=home, index_key=root_pub)

    # Missing keys.json when pointer uses delegated key refuses cleanly.
    (index / KEYS_FILE).unlink()
    with pytest.raises(
        CatalogueError, match="no signature matches a trusted active key"
    ):
        Catalogue.of_index(str(index), home=home, index_key=root_pub)

    # HTTP index fetches keys.json when pointer uses a delegated key, and tolerates missing keys.json.
    served = {
        "https://idx.test/pointer.json": json.dumps(signed_pointer).encode("utf-8"),
        "https://idx.test/keys.json": json.dumps(keys_doc).encode("utf-8"),
    }

    def fake_download(url: str) -> bytes:
        if url not in served:
            raise OSError("404")
        return served[url]

    monkeypatch.setattr(_engine, "download", fake_download)
    remote = Catalogue.of_index("https://idx.test", home=home, index_key=root_pub)
    assert list(remote.tools) == ["ruff"]

    # Missing remote keys.json falls back to root-only verification and refuses delegated key.
    del served["https://idx.test/keys.json"]
    with pytest.raises(
        CatalogueError, match="no signature matches a trusted active key"
    ):
        Catalogue.of_index("https://idx.test", home=home, index_key=root_pub)

    # Pointer signed with wrong key directly (no keys.json) refuses.
    wrong_ptr = sign_document(base_pointer, wrong_seed)
    served["https://idx.test/pointer.json"] = json.dumps(wrong_ptr).encode("utf-8")
    with pytest.raises(
        CatalogueError, match="no signature matches a trusted active key"
    ):
        Catalogue.of_index("https://idx.test", home=home, index_key=root_pub)
