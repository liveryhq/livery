"""Ed25519 signing (via PyCA PyNaCl), CBOR envelopes, two-level delegation, and verification."""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import Digest, cbor
from livery.strongroom import Store as ObjectStore
from livery.toolroom import (
    DEFAULT_INDEX_KEY,
    KEYS_FILE,
    KEYS_SCHEMA,
    POINTER_FILE,
    POINTER_SCHEMA,
    ROLE_KEYS,
    ROLE_POINTER,
    SSHSIG_KEYS_NAMESPACE,
    SSHSIG_POINTER_NAMESPACE,
    Catalogue,
    CatalogueError,
    DelegatedKey,
    Home,
    SignatureError,
    _engine,
    decode_envelope,
    decode_keys_payload,
    decode_pointer_payload,
    decode_public_key,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    encode_envelope,
    encode_pointer_payload,
    encode_public_key,
    generate_keypair,
    key_id,
    sign_document,
    sign_keys_document,
    validate_public_key,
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

_RECORD_DIGEST = bytes.fromhex("bb" * 32)
_CORE_DIGEST = bytes.fromhex("aa" * 32)
_SURFACE_DIGEST = bytes.fromhex("cc" * 32)


def _core_blob() -> bytes:
    return cbor.encode(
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


def test_ed25519_matches_rfc8032_vectors_and_rejects_malformed_inputs() -> None:
    """PyNaCl-backed Ed25519 matches RFC 8032 vectors and refuses weak/bad keys."""
    from livery.toolroom import (
        decode_sk_public_key,
        encode_sk_public_key,
        parse_openssh_public_key,
        verify_sk_sshsig,
        verify_ssh_sshsig,
    )
    from livery.toolroom._signing import (
        SK_SSH_KEY_TYPE,
        SSH_ED25519_KEY_TYPE,
        _ssh_pack_string,
    )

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

    # Length / format rejections in primitives.
    with pytest.raises(SignatureError) as raised:
        ed25519_public_key(b"short")
    assert raised.value.code == "invalid_seed"
    with pytest.raises(SignatureError) as raised:
        ed25519_sign(b"short", b"msg")
    assert raised.value.code == "invalid_seed"
    with pytest.raises(SignatureError) as raised:
        encode_public_key(b"short")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        decode_public_key("rsa:abc")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        decode_public_key("ed25519:!!!")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        decode_public_key("ed25519:" + base64.b64encode(b"short").decode("ascii"))
    assert raised.value.code == "invalid_public_key"

    # Small-order and non-canonical public keys (including the identity point
    # 01 00..00, order-2, order-8, y >= p, and off-curve y) must be refused by
    # validate_public_key, decode_public_key, decode_sk_public_key,
    # parse_openssh_public_key, and verification entrypoints.
    identity_point = b"\x01" + b"\x00" * 31
    order2_point = bytes.fromhex(
        "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"
    )
    order8_point = bytes.fromhex(
        "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a"
    )
    non_canonical = b"\xff" * 32
    off_curve = (2).to_bytes(32, "little")
    for bad_pub in (
        identity_point,
        order2_point,
        order8_point,
        non_canonical,
        off_curve,
    ):
        assert not ed25519_verify(bad_pub, b"", b"\x00" * 64)
        assert not verify_ssh_sshsig(bad_pub, b"", b"", expected_namespace="ns")
        assert not verify_sk_sshsig(bad_pub, "ssh:", b"", b"", expected_namespace="ns")
        encoded = encode_public_key(bad_pub)
        with pytest.raises(SignatureError) as raised:
            validate_public_key(encoded)
        assert raised.value.code == "invalid_public_key"
        with pytest.raises(SignatureError) as raised:
            decode_public_key(encoded)
        assert raised.value.code == "invalid_public_key"
        encoded_sk = encode_sk_public_key(bad_pub)
        with pytest.raises(SignatureError) as raised:
            validate_public_key(encoded_sk)
        assert raised.value.code == "invalid_public_key"
        with pytest.raises(SignatureError) as raised:
            decode_sk_public_key(encoded_sk)
        assert raised.value.code == "invalid_public_key"

    bad_ssh_wire = _ssh_pack_string(
        SSH_ED25519_KEY_TYPE.encode("ascii")
    ) + _ssh_pack_string(identity_point)
    with pytest.raises(SignatureError) as raised:
        parse_openssh_public_key(
            f"{SSH_ED25519_KEY_TYPE} {base64.b64encode(bad_ssh_wire).decode('ascii')}"
        )
    assert raised.value.code == "invalid_public_key"
    bad_sk_wire = (
        _ssh_pack_string(SK_SSH_KEY_TYPE.encode("ascii"))
        + _ssh_pack_string(identity_point)
        + _ssh_pack_string(b"ssh:")
    )
    with pytest.raises(SignatureError) as raised:
        parse_openssh_public_key(
            f"{SK_SSH_KEY_TYPE} {base64.b64encode(bad_sk_wire).decode('ascii')}"
        )
    assert raised.value.code == "invalid_public_key"

    # Verification edge cases: wrong pubkey/signature length and non-canonical s >= L.
    valid_pub = bytes.fromhex(_RFC8032_VECTORS[0][1])
    valid_sig = bytes.fromhex(_RFC8032_VECTORS[0][3])
    assert not ed25519_verify(b"short", b"", valid_sig)
    assert not ed25519_verify(valid_pub, b"", valid_sig[:-1])
    ed25519_order = (1 << 252) + 27742317777372353535851937790883648493
    bad_s = valid_sig[:32] + ed25519_order.to_bytes(32, "little")
    assert not ed25519_verify(valid_pub, b"", bad_s)


def test_envelope_payload_roundtrip_and_domain_separation() -> None:
    """CBOR envelope helpers round-trip, enforce roles/namespaces, verify pre-decode, and validate UTC."""
    root_seed, root_pub = generate_keypair()
    now = datetime(2026, 6, 1, tzinfo=UTC)

    # encode_pointer_payload / decode_pointer_payload round-trip across input types.
    core_digest_obj = Digest.parse("sha256:" + _CORE_DIGEST.hex())
    record_hex = "sha256:" + _RECORD_DIGEST.hex()
    payload_map = encode_pointer_payload(
        tools={
            "zeta": {"core": _CORE_DIGEST, "record": _RECORD_DIGEST},
            "alpha": {
                "core": core_digest_obj,
                "record": record_hex,
                "surface": _SURFACE_DIGEST,
            },
        },
        version=3,
        expires="2099-01-01T00:00:00Z",
    )
    assert list(payload_map["tools"]) == ["alpha", "zeta"]
    assert payload_map["schema"] == POINTER_SCHEMA
    assert payload_map["role"] == ROLE_POINTER
    assert payload_map["tools"]["alpha"]["core"] == _CORE_DIGEST
    encoded_payload = cbor.encode(payload_map)
    decoded = decode_pointer_payload(encoded_payload)
    assert decoded == {
        "schema": POINTER_SCHEMA,
        "role": ROLE_POINTER,
        "algorithm": "sha256",
        "version": 3,
        "expires": "2099-01-01T00:00:00Z",
        "tools": {
            "alpha": {
                "core": "sha256:" + _CORE_DIGEST.hex(),
                "record": "sha256:" + _RECORD_DIGEST.hex(),
                "surface": "sha256:" + _SURFACE_DIGEST.hex(),
            },
            "zeta": {
                "core": "sha256:" + _CORE_DIGEST.hex(),
                "record": "sha256:" + _RECORD_DIGEST.hex(),
            },
        },
    }

    # encode_pointer_payload validation refusals.
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(tools={}, algorithm="sha512")
    assert raised.value.code == "unsupported_algorithm"
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(tools={"bad": "nope"})  # type: ignore[dict-item]
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(
            tools={"bad": {"core": _CORE_DIGEST, "record": _RECORD_DIGEST, "extra": 1}}
        )
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(tools={"bad": {"core": _CORE_DIGEST}})
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(
            tools={"bad": {"core": b"short", "record": _RECORD_DIGEST}}
        )
    assert raised.value.code == "invalid_digest"
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(
            tools={"bad": {"core": "not-a-digest", "record": _RECORD_DIGEST}}
        )
    assert raised.value.code == "invalid_digest"
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(
            tools={"bad": {"core": "sha512:" + "00" * 64, "record": _RECORD_DIGEST}}
        )
    assert raised.value.code == "invalid_digest"
    custom_seed, _ = generate_keypair()
    custom_env = sign_document({"custom": 1}, custom_seed, namespace="custom")
    assert cbor.decode(decode_envelope(custom_env)[0]) == {"custom": 1}
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(tools={"bad": {"core": 123, "record": _RECORD_DIGEST}})
    assert raised.value.code == "invalid_digest"
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(tools={}, version=0)
    assert raised.value.code == "invalid_version"
    with pytest.raises(SignatureError) as raised:
        encode_pointer_payload(tools={}, version=True)
    assert raised.value.code == "invalid_version"

    # decode_pointer_payload validation refusals.
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(b"\xff\xff")
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(cbor.encode([]))
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(cbor.encode({"schema": 99, "role": ROLE_POINTER}))
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(
            cbor.encode({"schema": POINTER_SCHEMA, "role": ROLE_KEYS})
        )
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(
            cbor.encode(
                {"schema": POINTER_SCHEMA, "role": ROLE_POINTER, "algorithm": "sha512"}
            )
        )
    assert raised.value.code == "unsupported_algorithm"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(
            cbor.encode(
                {
                    "schema": POINTER_SCHEMA,
                    "role": ROLE_POINTER,
                    "algorithm": "sha256",
                    "tools": [],
                }
            )
        )
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(
            cbor.encode(
                {
                    "schema": POINTER_SCHEMA,
                    "role": ROLE_POINTER,
                    "algorithm": "sha256",
                    "tools": {"ruff": []},
                }
            )
        )
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(
            cbor.encode(
                {
                    "schema": POINTER_SCHEMA,
                    "role": ROLE_POINTER,
                    "algorithm": "sha256",
                    "tools": {"ruff": {"core": _CORE_DIGEST}},
                }
            )
        )
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(
            cbor.encode(
                {
                    "schema": POINTER_SCHEMA,
                    "role": ROLE_POINTER,
                    "algorithm": "sha256",
                    "tools": {
                        "ruff": {
                            "core": _CORE_DIGEST,
                            "record": _RECORD_DIGEST,
                            "extra": b"\x00" * 32,
                        }
                    },
                }
            )
        )
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_pointer_payload(
            cbor.encode(
                {
                    "schema": POINTER_SCHEMA,
                    "role": ROLE_POINTER,
                    "algorithm": "sha256",
                    "tools": {"ruff": {"core": b"short", "record": _RECORD_DIGEST}},
                }
            )
        )
    assert raised.value.code == "invalid_digest"

    # decode_keys_payload round-trip and validation refusals.
    valid_keys_bytes = cbor.encode(
        {"schema": KEYS_SCHEMA, "role": ROLE_KEYS, "version": 1, "keys": []}
    )
    assert decode_keys_payload(valid_keys_bytes) == {
        "schema": KEYS_SCHEMA,
        "role": ROLE_KEYS,
        "version": 1,
        "keys": [],
    }
    with pytest.raises(SignatureError) as raised:
        decode_keys_payload(b"\xff\xff")
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_keys_payload(cbor.encode([]))
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_keys_payload(cbor.encode({"schema": 99, "role": ROLE_KEYS}))
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_keys_payload(cbor.encode({"schema": KEYS_SCHEMA, "role": ROLE_POINTER}))
    assert raised.value.code == "invalid_payload"
    with pytest.raises(SignatureError) as raised:
        decode_keys_payload(
            cbor.encode({"schema": KEYS_SCHEMA, "role": ROLE_KEYS, "keys": "nope"})
        )
    assert raised.value.code == "invalid_payload"

    # encode_envelope / decode_envelope round-trip and refusals.
    sig_entry = {"alg": "ed25519", "keyid": key_id(root_pub), "sig": b"\x01" * 64}
    env_from_map = encode_envelope(payload_map, [sig_entry])
    env_from_bytes = encode_envelope(encoded_payload, [sig_entry])
    assert env_from_map == env_from_bytes
    out_payload, out_sigs = decode_envelope(env_from_map)
    assert out_payload == encoded_payload
    assert out_sigs == [sig_entry]

    with pytest.raises(SignatureError) as raised:
        encode_envelope(b"x", [{"alg": "ed25519", "keyid": "k", "sig": "not-bytes"}])
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        decode_envelope("not-bytes")  # type: ignore[arg-type]
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        decode_envelope(b"\xff\xff")
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        decode_envelope(cbor.encode([b"only-one"]))
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        decode_envelope(cbor.encode(["not-bytes", []]))
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        decode_envelope(cbor.encode([b"ok", {}]))
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        decode_envelope(cbor.encode([b"ok", [{"alg": "ed25519"}]]))
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        decode_envelope(
            cbor.encode([b"ok", [{"alg": "ed25519", "keyid": "k", "sig": "bad"}]])
        )
    assert raised.value.code == "invalid_envelope"

    # Domain-separation cross-document rejection for raw alg="ed25519".
    keys_payload_bytes = cbor.encode(
        {"schema": KEYS_SCHEMA, "role": ROLE_KEYS, "version": 1, "keys": []}
    )
    keys_signed_as_ptr = sign_document(
        encode_envelope(keys_payload_bytes),
        root_seed,
        namespace=SSHSIG_POINTER_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(keys_signed_as_ptr, root_pub, now=now)
    assert raised.value.code == "invalid_signature"

    ptr_signed_as_keys = sign_document(
        encode_envelope(encoded_payload),
        root_seed,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(ptr_signed_as_keys, root_pub, now=now)
    assert raised.value.code == "invalid_signature"

    # Role mismatch rejection even when signed under the document's own namespace.
    keys_in_ptr_envelope = sign_document(
        encode_envelope(
            cbor.encode(
                {
                    "schema": POINTER_SCHEMA,
                    "role": ROLE_KEYS,
                    "algorithm": "sha256",
                    "version": 1,
                    "expires": "2099-01-01T00:00:00Z",
                    "tools": {},
                }
            )
        ),
        root_seed,
        namespace=SSHSIG_POINTER_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(keys_in_ptr_envelope, root_pub, now=now)
    assert raised.value.code == "invalid_payload"

    ptr_in_keys_envelope = sign_document(
        encode_envelope(
            cbor.encode(
                {
                    "schema": KEYS_SCHEMA,
                    "role": ROLE_POINTER,
                    "version": 1,
                    "keys": [],
                }
            )
        ),
        root_seed,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(ptr_in_keys_envelope, root_pub, now=now)
    assert raised.value.code == "invalid_payload"

    # Pre-decode signature verification: corrupt inner CBOR with invalid signature
    # raises signature error, never CBOR decode error.
    corrupt_inner = b"\xff\xff\x81"
    bad_sig_envelope = encode_envelope(
        corrupt_inner,
        [{"alg": "ed25519", "keyid": key_id(root_pub), "sig": b"\x00" * 64}],
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(bad_sig_envelope, root_pub, now=now)
    assert raised.value.code == "invalid_signature"
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(bad_sig_envelope, root_pub, now=now)
    assert raised.value.code == "invalid_signature"

    # With a valid signature, corrupt inner CBOR surfaces invalid CBOR payload.
    signed_corrupt_ptr = sign_document(
        encode_envelope(corrupt_inner), root_seed, namespace=SSHSIG_POINTER_NAMESPACE
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(signed_corrupt_ptr, root_pub, now=now)
    assert raised.value.code == "invalid_payload"

    # Strict 20-byte ASCII YYYY-MM-DDTHH:MM:SSZ timestamp validation.
    bad_timestamps = (
        "2099-01-01T00:00:00+00:00",
        "2099-01-01T00:00:00.123Z",
        "2099-01-01T00:00:00z",
        "2099-01-01",
        "2099-02-30T00:00:00Z",
        "2099-13-01T00:00:00Z",
        "nopeZ",
    )
    for bad_ts in bad_timestamps:
        with pytest.raises(SignatureError) as raised:
            DelegatedKey(root_pub, expires=bad_ts).to_json()
        assert raised.value.code == "invalid_timestamp"
        with pytest.raises(SignatureError) as raised:
            encode_pointer_payload(tools={}, version=1, expires=bad_ts)
        assert raised.value.code == "invalid_timestamp"
        signed_bad_ptr = sign_document(
            encode_envelope(
                cbor.encode(
                    {
                        "schema": POINTER_SCHEMA,
                        "role": ROLE_POINTER,
                        "algorithm": "sha256",
                        "version": 1,
                        "expires": bad_ts,
                        "tools": {},
                    }
                )
            ),
            root_seed,
        )
        with pytest.raises(SignatureError) as raised:
            verify_pointer(signed_bad_ptr, root_pub, now=now)
        assert raised.value.code == "invalid_timestamp"
        signed_bad_keys = sign_document(
            encode_envelope(
                cbor.encode(
                    {
                        "schema": KEYS_SCHEMA,
                        "role": ROLE_KEYS,
                        "version": 1,
                        "keys": [
                            {
                                "key": root_pub,
                                "keyid": key_id(root_pub),
                                "expires": bad_ts,
                                "role": ROLE_POINTER,
                            }
                        ],
                    }
                )
            ),
            root_seed,
            namespace=SSHSIG_KEYS_NAMESPACE,
        )
        with pytest.raises(SignatureError) as raised:
            verify_keys_document(signed_bad_keys, root_pub, now=now)
        assert raised.value.code == "invalid_timestamp"


def test_two_level_key_hierarchy_and_pq_dual_signing() -> None:
    """Root key delegates rotating pointer key via `keys.cbor`; unknown algorithms are skipped."""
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
    pointer_body = encode_pointer_payload(
        tools={}, version=1, expires="2099-01-01T00:00:00Z"
    )
    pq_envelope = encode_envelope(
        pointer_body,
        [{"alg": "ml-dsa-65", "keyid": "sha256:future", "sig": b"\x00\x00\x00"}],
    )
    signed = sign_document(pq_envelope, ci_seed)
    signed_payload, signed_sigs = decode_envelope(signed)
    assert len(signed_sigs) == 2
    assert verify_pointer(signed, root_pub, keys_doc=keys_doc, now=now) == key_id(
        ci_pub
    )

    # Expired delegated key is refused.
    expired_ptr = sign_document(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z"),
        other_seed,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(expired_ptr, root_pub, keys_doc=keys_doc, now=now)
    assert raised.value.code == "expired_key"

    # Tampered payload is refused.
    tampered_body = cbor.encode(
        encode_pointer_payload(
            tools={"evil": {"core": bytes(32), "record": _RECORD_DIGEST}},
            version=1,
            expires="2099-01-01T00:00:00Z",
        )
    )
    tampered = encode_envelope(tampered_body, signed_sigs)
    with pytest.raises(SignatureError) as raised:
        verify_pointer(tampered, root_pub, keys_doc=keys_doc, now=now)
    assert raised.value.code == "invalid_signature"

    # Malformed signature envelopes refuse cleanly.
    with pytest.raises(SignatureError) as raised:
        verify_pointer(encode_envelope(signed_payload, ()), root_pub)
    assert raised.value.code == "unsigned_document"
    with pytest.raises(SignatureError) as raised:
        verify_pointer(cbor.encode([signed_payload, ["bad"]]), root_pub)
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        verify_pointer(cbor.encode([signed_payload, [{}]]), root_pub)
    assert raised.value.code == "invalid_envelope"
    with pytest.raises(SignatureError) as raised:
        verify_pointer(
            encode_envelope(
                signed_payload,
                [{"alg": "ml-dsa-65", "keyid": "k", "sig": b"s"}],
            ),
            root_pub,
        )
    assert raised.value.code == "unsupported_algorithm"

    # Malformed keys.cbor cases.
    bad_schema_keys = sign_document(
        encode_envelope(
            cbor.encode({"schema": 99, "role": ROLE_KEYS, "version": 1, "keys": []})
        ),
        root_seed,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(bad_schema_keys, root_pub)
    assert raised.value.code == "invalid_payload"
    bad_keys = sign_document(
        {"schema": KEYS_SCHEMA, "role": ROLE_KEYS, "version": 1, "keys": "nope"},
        root_seed,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(bad_keys, root_pub)
    assert raised.value.code == "invalid_payload"
    bad_entry = sign_document(
        {"schema": KEYS_SCHEMA, "role": ROLE_KEYS, "version": 1, "keys": ["nope"]},
        root_seed,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(bad_entry, root_pub)
    assert raised.value.code == "invalid_payload"
    missing_fields = sign_document(
        {"schema": KEYS_SCHEMA, "role": ROLE_KEYS, "version": 1, "keys": [{}]},
        root_seed,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(missing_fields, root_pub)
    assert raised.value.code == "invalid_payload"
    wrong_kid = sign_document(
        {
            "schema": KEYS_SCHEMA,
            "role": ROLE_KEYS,
            "version": 1,
            "keys": [
                {
                    "key": ci_pub,
                    "keyid": "sha256:" + "0" * 64,
                    "expires": "2099-01-01T00:00:00Z",
                    "role": ROLE_POINTER,
                }
            ],
        },
        root_seed,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(wrong_kid, root_pub)
    assert raised.value.code == "invalid_public_key"


def test_catalogue_of_index_enforces_signatures_and_index_key_table_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Catalogue.of_index` and `from_table` enforce signatures, `keys.cbor`, and `[toolroom] index-key`."""
    root_seed, root_pub = generate_keypair()
    ci_seed, ci_pub = generate_keypair()
    wrong_seed, wrong_pub = generate_keypair()
    keys_doc = sign_keys_document(
        root_seed, [DelegatedKey(ci_pub, expires="2099-01-01T00:00:00Z")]
    )

    index = tmp_path / "index"
    store = ObjectStore.create(index)
    core = store.put(_core_blob())
    base_pointer = encode_pointer_payload(
        tools={"ruff": {"core": core, "record": _RECORD_DIGEST}},
        version=1,
        expires="2099-01-01T00:00:00Z",
    )
    signed_pointer = sign_document(base_pointer, ci_seed)
    (index / POINTER_FILE).write_bytes(signed_pointer)
    (index / KEYS_FILE).write_bytes(keys_doc)

    home = Home(tmp_path / "home")
    # Validated via [toolroom] index-key through Catalogue.from_table.
    cat = Catalogue.from_table(
        tmp_path,
        {"index": "index", "index-key": root_pub},
        home=home,
    )
    assert list(cat.tools) == ["ruff"]

    # Wrong root key refuses cleanly.
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home, index_key=wrong_pub)
    assert raised.value.code == "pointer_verification_failed"
    assert isinstance(raised.value.__cause__, SignatureError)
    assert raised.value.__cause__.code == "untrusted_signer"

    # Tampered pointer after signing refuses cleanly.
    _, ptr_sigs = decode_envelope(signed_pointer)
    tampered = encode_envelope(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z"),
        ptr_sigs,
    )
    (index / POINTER_FILE).write_bytes(tampered)
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home, index_key=root_pub)
    assert raised.value.code == "pointer_verification_failed"
    assert isinstance(raised.value.__cause__, SignatureError)
    assert raised.value.__cause__.code == "invalid_signature"

    # Corrupt keys.cbor refuses cleanly.
    (index / POINTER_FILE).write_bytes(signed_pointer)
    (index / KEYS_FILE).write_bytes(b"\xff\xff")
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home, index_key=root_pub)
    assert raised.value.code == "pointer_verification_failed"
    assert isinstance(raised.value.__cause__, SignatureError)
    assert raised.value.__cause__.code == "invalid_envelope"
    (index / KEYS_FILE).write_bytes(cbor.encode([]))
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home, index_key=root_pub)
    assert raised.value.code == "pointer_verification_failed"
    assert isinstance(raised.value.__cause__, SignatureError)
    assert raised.value.__cause__.code == "invalid_envelope"

    # Missing keys.cbor when pointer uses delegated key refuses cleanly.
    (index / KEYS_FILE).unlink()
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index(str(index), home=home, index_key=root_pub)
    assert raised.value.code == "pointer_verification_failed"
    assert isinstance(raised.value.__cause__, SignatureError)
    assert raised.value.__cause__.code == "untrusted_signer"

    # HTTP index fetches keys.cbor when pointer uses a delegated key, and tolerates missing keys.cbor.
    served = {
        f"https://idx.test/{POINTER_FILE}": signed_pointer,
        f"https://idx.test/{KEYS_FILE}": keys_doc,
    }

    def fake_download(url: str) -> bytes:
        if url not in served:
            raise OSError("404")
        return served[url]

    monkeypatch.setattr(_engine, "download", fake_download)
    remote = Catalogue.of_index("https://idx.test", home=home, index_key=root_pub)
    assert list(remote.tools) == ["ruff"]

    # Missing remote keys.cbor falls back to root-only verification and refuses delegated key.
    del served[f"https://idx.test/{KEYS_FILE}"]
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index("https://idx.test", home=home, index_key=root_pub)
    assert raised.value.code == "pointer_verification_failed"
    assert isinstance(raised.value.__cause__, SignatureError)
    assert raised.value.__cause__.code == "untrusted_signer"

    # Pointer signed with wrong key directly (no keys.cbor) refuses.
    wrong_ptr = sign_document(base_pointer, wrong_seed)
    served[f"https://idx.test/{POINTER_FILE}"] = wrong_ptr
    with pytest.raises(CatalogueError) as raised:
        Catalogue.of_index("https://idx.test", home=home, index_key=root_pub)
    assert raised.value.code == "pointer_verification_failed"
    assert isinstance(raised.value.__cause__, SignatureError)
    assert raised.value.__cause__.code == "untrusted_signer"


def test_fido2_sk_sshsig_verification_multi_root_and_refusals(tmp_path: Path) -> None:
    """FIDO2 sk-ssh-ed25519 SSHSIG verification, OpenSSH .pub parsing, and 1-of-N roots."""
    from livery.toolroom import (
        attach_sk_sshsig,
        build_sk_sshsig_blob,
        decode_sk_public_key,
        encode_sk_public_key,
        extract_sshsig_blob,
        parse_openssh_public_key,
        parse_root_keys,
        verify_sk_sshsig,
    )
    from livery.toolroom._signing import (
        SK_SSH_KEY_TYPE,
        SSH_ED25519_KEY_TYPE,
        _ssh_pack_string,
    )

    primary_seed = bytes.fromhex(
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
    )
    backup_seed = bytes.fromhex(
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"
    )
    ci_seed = bytes.fromhex(
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7"
    )
    primary_pub_raw = ed25519_public_key(primary_seed)
    backup_pub_raw = ed25519_public_key(backup_seed)
    primary_sk = encode_sk_public_key(primary_pub_raw, application="ssh:livery")
    backup_sk = encode_sk_public_key(backup_pub_raw)
    ci_pub = encode_public_key(ed25519_public_key(ci_seed))

    # Encode/decode sk-ssh-ed25519 key refusals and round-trip.
    assert decode_sk_public_key(primary_sk) == (primary_pub_raw, "ssh:livery")
    with pytest.raises(SignatureError) as raised:
        encode_sk_public_key(b"short")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        encode_sk_public_key(primary_pub_raw, application="   ")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        decode_sk_public_key("ed25519:abc")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        decode_sk_public_key("sk-ssh-ed25519:onlyonepart")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        decode_sk_public_key("sk-ssh-ed25519:!!!:ssh:")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        decode_sk_public_key(
            f"sk-ssh-ed25519:{base64.b64encode(b'short').decode()}:ssh:"
        )
    assert raised.value.code == "invalid_public_key"

    # OpenSSH .pub parser for both ssh-ed25519 and sk-ssh-ed25519@openssh.com.
    ssh_wire = _ssh_pack_string(SSH_ED25519_KEY_TYPE.encode()) + _ssh_pack_string(
        primary_pub_raw
    )
    assert parse_openssh_public_key(
        f"{SSH_ED25519_KEY_TYPE} {base64.b64encode(ssh_wire).decode()} willem@mac"
    ) == encode_public_key(primary_pub_raw)
    sk_wire = (
        _ssh_pack_string(SK_SSH_KEY_TYPE.encode())
        + _ssh_pack_string(primary_pub_raw)
        + _ssh_pack_string(b"ssh:livery")
    )
    assert (
        parse_openssh_public_key(
            f"{SK_SSH_KEY_TYPE} {base64.b64encode(sk_wire).decode()} yubikey-1"
        )
        == primary_sk
    )
    with pytest.raises(SignatureError) as raised:
        parse_openssh_public_key("only-one-token")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        parse_openssh_public_key("ssh-ed25519 !!!")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        parse_openssh_public_key(f"ssh-ed25519 {base64.b64encode(sk_wire).decode()}")
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        parse_openssh_public_key(
            f"ssh-ed25519 {base64.b64encode(ssh_wire + b'x').decode()}"
        )
    assert raised.value.code == "invalid_public_key"
    with pytest.raises(SignatureError) as raised:
        parse_openssh_public_key(
            f"{SK_SSH_KEY_TYPE} {base64.b64encode(sk_wire + b'x').decode()}"
        )
    assert raised.value.code == "invalid_public_key"
    rsa_wire = _ssh_pack_string(b"ssh-rsa")
    with pytest.raises(SignatureError) as raised:
        parse_openssh_public_key(f"ssh-rsa {base64.b64encode(rsa_wire).decode()}")
    assert raised.value.code == "invalid_public_key"

    # extract_sshsig_blob armor stripping and refusals.
    with pytest.raises(SignatureError) as raised:
        extract_sshsig_blob(
            "-----BEGIN SSH SIGNATURE-----\n-----END SSH SIGNATURE-----"
        )
    assert raised.value.code == "invalid_sshsig"
    with pytest.raises(SignatureError) as raised:
        extract_sshsig_blob("!!!")
    assert raised.value.code == "invalid_sshsig"

    # parse_root_keys: single, comma-separated, sequence with dedupe, and empty refusal.
    assert parse_root_keys(f"{primary_sk}, {backup_sk}, {primary_sk}") == (
        primary_sk,
        backup_sk,
    )
    assert parse_root_keys([primary_sk, f" , {backup_sk}"]) == (primary_sk, backup_sk)
    with pytest.raises(SignatureError) as raised:
        parse_root_keys(" , ")
    assert raised.value.code == "invalid_public_key"

    # Build valid SSHSIG blobs (sha512 + sha256) and verify all refusal edge cases.
    with pytest.raises(SignatureError) as raised:
        build_sk_sshsig_blob(
            primary_seed, b"msg", namespace=SSHSIG_KEYS_NAMESPACE, hash_alg="md5"
        )
    assert raised.value.code == "unsupported_algorithm"
    blob512 = build_sk_sshsig_blob(
        primary_seed,
        b"hello",
        namespace=SSHSIG_KEYS_NAMESPACE,
        application="ssh:livery",
        hash_alg="sha512",
    )
    blob256 = build_sk_sshsig_blob(
        primary_seed,
        b"hello",
        namespace=SSHSIG_KEYS_NAMESPACE,
        application="ssh:livery",
        hash_alg="sha256",
    )
    assert verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        blob512,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    assert verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        blob256,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    # Armored round-trip.
    armored = (
        "-----BEGIN SSH SIGNATURE-----\n"
        + base64.b64encode(blob512).decode("ascii")
        + "\n-----END SSH SIGNATURE-----\n"
    )
    assert extract_sshsig_blob(armored) == blob512

    # Refusals: bad lengths, magic, version, truncation, trailing bytes, wrong ns,
    # bad hash_alg, malformed pubkey/sig blobs, missing User Presence flag (0x00).
    assert not verify_sk_sshsig(
        b"short",
        "ssh:livery",
        b"hello",
        blob512,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        b"NOPE1234567890",
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        b"SSHSIG" + (2).to_bytes(4, "big") + blob512[10:],
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        blob512[:12],
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        b"SSHSIG" + (1).to_bytes(4, "big") + (999).to_bytes(4, "big") + b"ab",
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        blob512 + b"\x00",
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    assert not verify_sk_sshsig(
        primary_pub_raw, "ssh:livery", b"hello", blob512, expected_namespace="wrong-ns"
    )
    # Unsupported hash alg inside wire blob.
    bad_hash_blob = (
        b"SSHSIG"
        + (1).to_bytes(4, "big")
        + _ssh_pack_string(sk_wire)
        + _ssh_pack_string(SSHSIG_KEYS_NAMESPACE.encode())
        + _ssh_pack_string(b"")
        + _ssh_pack_string(b"md5")
        + _ssh_pack_string(b"x")
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        bad_hash_blob,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    # Truncated pubkey blob & truncated sig blob inside SSHSIG.
    bad_pk_blob = (
        b"SSHSIG"
        + (1).to_bytes(4, "big")
        + _ssh_pack_string(b"\x00\x00")
        + _ssh_pack_string(SSHSIG_KEYS_NAMESPACE.encode())
        + _ssh_pack_string(b"")
        + _ssh_pack_string(b"sha512")
        + _ssh_pack_string(b"x")
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        bad_pk_blob,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    bad_sig_blob = (
        b"SSHSIG"
        + (1).to_bytes(4, "big")
        + _ssh_pack_string(sk_wire)
        + _ssh_pack_string(SSHSIG_KEYS_NAMESPACE.encode())
        + _ssh_pack_string(b"")
        + _ssh_pack_string(b"sha512")
        + _ssh_pack_string(b"\x00\x00")
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        bad_sig_blob,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    wrong_sig_type_blob = (
        b"SSHSIG"
        + (1).to_bytes(4, "big")
        + _ssh_pack_string(sk_wire)
        + _ssh_pack_string(SSHSIG_KEYS_NAMESPACE.encode())
        + _ssh_pack_string(b"")
        + _ssh_pack_string(b"sha512")
        + _ssh_pack_string(
            _ssh_pack_string(b"ssh-ed25519")
            + _ssh_pack_string(b"\x00" * 64)
            + b"\x01\x00\x00\x00\x01"
        )
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        wrong_sig_type_blob,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    # Wrong application / wrong key.
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:other",
        b"hello",
        blob512,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )
    # Missing User Presence flag (0x00) refused.
    no_up_blob = build_sk_sshsig_blob(
        primary_seed,
        b"hello",
        namespace=SSHSIG_KEYS_NAMESPACE,
        application="ssh:livery",
        flags=0x00,
    )
    assert not verify_sk_sshsig(
        primary_pub_raw,
        "ssh:livery",
        b"hello",
        no_up_blob,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )

    # Full 2-level delegation with FIDO2 hardware root key + 1-of-2 backup root anchor.
    unsigned_keys = {
        "schema": KEYS_SCHEMA,
        "role": ROLE_KEYS,
        "version": 1,
        "keys": [DelegatedKey(ci_pub, expires="2099-01-01T00:00:00Z").to_json()],
    }
    unsigned_keys_bytes = cbor.encode(unsigned_keys)
    keys_sig = build_sk_sshsig_blob(
        backup_seed,
        unsigned_keys_bytes,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    # Attaching with wrong key refuses before writing.
    with pytest.raises(SignatureError) as raised:
        attach_sk_sshsig(encode_envelope(unsigned_keys_bytes), primary_sk, keys_sig)
    assert raised.value.code == "invalid_signature"
    # Attaching with backup key succeeds (also test appending to existing signatures).
    keys_doc = attach_sk_sshsig(
        encode_envelope(unsigned_keys_bytes), backup_sk, keys_sig
    )
    keys_sig_primary = build_sk_sshsig_blob(
        primary_seed,
        unsigned_keys_bytes,
        namespace=SSHSIG_KEYS_NAMESPACE,
        application="ssh:livery",
    )
    dual_keys = attach_sk_sshsig(
        keys_doc,
        primary_sk,
        "-----BEGIN SSH SIGNATURE-----\n"
        + base64.b64encode(keys_sig_primary).decode("ascii")
        + "\n-----END SSH SIGNATURE-----\n",
    )
    assert len(decode_envelope(dual_keys)[1]) == 2

    # 1-of-2 trust anchor accepts backup-signed keys.cbor even when primary is first.
    now = datetime(2026, 6, 1, tzinfo=UTC)
    active = verify_keys_document(keys_doc, (primary_sk, backup_sk), now=now)
    assert active == {key_id(ci_pub): ci_pub}

    # Pointer signed by delegated CI key verifies against (primary_sk, backup_sk).
    pointer = sign_document(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z"),
        ci_seed,
    )
    assert verify_pointer(
        pointer, (primary_sk, backup_sk), keys_doc=keys_doc, now=now
    ) == key_id(ci_pub)
    # Direct sk-ssh-ed25519 signature on pointer.cbor + algorithm/key mismatch refusal.
    direct_body = encode_pointer_payload(
        tools={}, version=1, expires="2099-01-01T00:00:00Z"
    )
    direct_body_bytes = cbor.encode(direct_body)
    direct_sig = build_sk_sshsig_blob(
        backup_seed,
        direct_body_bytes,
        namespace=SSHSIG_POINTER_NAMESPACE,
    )
    direct_ptr = attach_sk_sshsig(
        encode_envelope(direct_body_bytes),
        backup_sk,
        direct_sig,
        expected_namespace=SSHSIG_POINTER_NAMESPACE,
    )
    assert verify_pointer(direct_ptr, (primary_sk, backup_sk), now=now) == key_id(
        backup_sk
    )
    # Mismatched alg vs key type refuses cleanly (sk-ssh-ed25519 alg with ed25519 key).
    raw_root_pub = encode_public_key(backup_pub_raw)
    mismatched_ptr = encode_envelope(
        direct_body_bytes,
        [
            {
                "alg": "sk-ssh-ed25519",
                "keyid": key_id(raw_root_pub),
                "sig": direct_sig,
            }
        ],
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(mismatched_ptr, raw_root_pub, now=now)
    assert raised.value.code == "invalid_signature"

    # Catalogue.of_index accepts a sequence of root keys (and comma-separated string).
    index = tmp_path / "sk-index"
    ObjectStore.create(index)
    (index / POINTER_FILE).write_bytes(pointer)
    (index / KEYS_FILE).write_bytes(keys_doc)
    home = Home(tmp_path / "sk-home")
    cat = Catalogue.of_index(str(index), home=home, index_key=(primary_sk, backup_sk))
    assert list(cat.tools) == []
    cat_csv = Catalogue.of_index(
        str(index), home=home, index_key=f"{primary_sk}, {backup_sk}"
    )
    assert list(cat_csv.tools) == []
    cat_unsigned = Catalogue.of_index(str(index), home=home, index_key=())
    assert list(cat_unsigned.tools) == []


def test_ssh_ed25519_sshsig_verification_and_refusals() -> None:
    """ssh-ed25519 SSHSIG (1Password / ssh-agent) verification and refusals."""
    from livery.toolroom import (
        SSH_SIGNATURE_ALG,
        attach_sshsig,
        build_ssh_sshsig_blob,
        verify_ssh_sshsig,
    )
    from livery.toolroom._signing import (
        SSH_ED25519_KEY_TYPE,
        _ssh_pack_string,
    )

    root_seed = bytes.fromhex(
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
    )
    other_seed = bytes.fromhex(
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"
    )
    ci_seed = bytes.fromhex(
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7"
    )
    root_pub_raw = ed25519_public_key(root_seed)
    root_pub = encode_public_key(root_pub_raw)
    other_pub = encode_public_key(ed25519_public_key(other_seed))
    ci_pub = encode_public_key(ed25519_public_key(ci_seed))

    with pytest.raises(SignatureError) as raised:
        build_ssh_sshsig_blob(
            root_seed, b"msg", namespace=SSHSIG_KEYS_NAMESPACE, hash_alg="md5"
        )
    assert raised.value.code == "unsupported_algorithm"

    blob512 = build_ssh_sshsig_blob(
        root_seed, b"hello", namespace=SSHSIG_KEYS_NAMESPACE, hash_alg="sha512"
    )
    blob256 = build_ssh_sshsig_blob(
        root_seed, b"hello", namespace=SSHSIG_KEYS_NAMESPACE, hash_alg="sha256"
    )
    assert verify_ssh_sshsig(
        root_pub_raw, b"hello", blob512, expected_namespace=SSHSIG_KEYS_NAMESPACE
    )
    assert verify_ssh_sshsig(
        root_pub_raw, b"hello", blob256, expected_namespace=SSHSIG_KEYS_NAMESPACE
    )

    # Refusals: bad pubkey length, bad outer SSHSIG, truncated pubkey/sig blobs,
    # wrong key type, wrong namespace, tampered message.
    assert not verify_ssh_sshsig(
        b"short", b"hello", blob512, expected_namespace=SSHSIG_KEYS_NAMESPACE
    )
    assert not verify_ssh_sshsig(
        root_pub_raw, b"hello", b"NOPE", expected_namespace=SSHSIG_KEYS_NAMESPACE
    )
    assert not verify_ssh_sshsig(
        root_pub_raw, b"hello", blob512, expected_namespace="wrong-ns"
    )
    assert not verify_ssh_sshsig(
        root_pub_raw, b"tampered", blob512, expected_namespace=SSHSIG_KEYS_NAMESPACE
    )

    ssh_wire = _ssh_pack_string(SSH_ED25519_KEY_TYPE.encode()) + _ssh_pack_string(
        root_pub_raw
    )
    bad_pk_blob = (
        b"SSHSIG"
        + (1).to_bytes(4, "big")
        + _ssh_pack_string(b"\x00\x00")
        + _ssh_pack_string(SSHSIG_KEYS_NAMESPACE.encode())
        + _ssh_pack_string(b"")
        + _ssh_pack_string(b"sha512")
        + _ssh_pack_string(b"x")
    )
    assert not verify_ssh_sshsig(
        root_pub_raw, b"hello", bad_pk_blob, expected_namespace=SSHSIG_KEYS_NAMESPACE
    )
    wrong_pk_blob = (
        b"SSHSIG"
        + (1).to_bytes(4, "big")
        + _ssh_pack_string(
            _ssh_pack_string(b"ssh-rsa") + _ssh_pack_string(root_pub_raw)
        )
        + _ssh_pack_string(SSHSIG_KEYS_NAMESPACE.encode())
        + _ssh_pack_string(b"")
        + _ssh_pack_string(b"sha512")
        + _ssh_pack_string(b"x")
    )
    assert not verify_ssh_sshsig(
        root_pub_raw, b"hello", wrong_pk_blob, expected_namespace=SSHSIG_KEYS_NAMESPACE
    )
    bad_sig_blob = (
        b"SSHSIG"
        + (1).to_bytes(4, "big")
        + _ssh_pack_string(ssh_wire)
        + _ssh_pack_string(SSHSIG_KEYS_NAMESPACE.encode())
        + _ssh_pack_string(b"")
        + _ssh_pack_string(b"sha512")
        + _ssh_pack_string(b"\x00\x00")
    )
    assert not verify_ssh_sshsig(
        root_pub_raw, b"hello", bad_sig_blob, expected_namespace=SSHSIG_KEYS_NAMESPACE
    )
    wrong_sig_type_blob = (
        b"SSHSIG"
        + (1).to_bytes(4, "big")
        + _ssh_pack_string(ssh_wire)
        + _ssh_pack_string(SSHSIG_KEYS_NAMESPACE.encode())
        + _ssh_pack_string(b"")
        + _ssh_pack_string(b"sha512")
        + _ssh_pack_string(
            _ssh_pack_string(b"ssh-rsa") + _ssh_pack_string(b"\x00" * 64)
        )
    )
    assert not verify_ssh_sshsig(
        root_pub_raw,
        b"hello",
        wrong_sig_type_blob,
        expected_namespace=SSHSIG_KEYS_NAMESPACE,
    )

    # Two-level delegation: ssh-ed25519 SSHSIG root signs keys.cbor, CI key signs pointer.cbor.
    unsigned_keys = {
        "schema": KEYS_SCHEMA,
        "role": ROLE_KEYS,
        "version": 1,
        "keys": [DelegatedKey(ci_pub, expires="2099-01-01T00:00:00Z").to_json()],
    }
    unsigned_keys_bytes = cbor.encode(unsigned_keys)
    keys_sig = build_ssh_sshsig_blob(
        root_seed, unsigned_keys_bytes, namespace=SSHSIG_KEYS_NAMESPACE
    )
    with pytest.raises(SignatureError) as raised:
        attach_sshsig(encode_envelope(unsigned_keys_bytes), other_pub, keys_sig)
    assert raised.value.code == "invalid_signature"
    keys_doc = attach_sshsig(encode_envelope(unsigned_keys_bytes), root_pub, keys_sig)
    assert decode_envelope(keys_doc)[1][0]["alg"] == SSH_SIGNATURE_ALG

    now = datetime(2026, 6, 1, tzinfo=UTC)
    assert verify_keys_document(keys_doc, root_pub, now=now) == {key_id(ci_pub): ci_pub}
    pointer = sign_document(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z"),
        ci_seed,
    )
    assert verify_pointer(pointer, root_pub, keys_doc=keys_doc, now=now) == key_id(
        ci_pub
    )

    # Direct ssh-ed25519 SSHSIG on pointer.cbor + invalid signature refusal.
    direct_body_bytes = cbor.encode(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z")
    )
    direct_sig = build_ssh_sshsig_blob(
        root_seed,
        direct_body_bytes,
        namespace=SSHSIG_POINTER_NAMESPACE,
    )
    direct_ptr = attach_sshsig(
        encode_envelope(direct_body_bytes),
        root_pub,
        direct_sig,
        expected_namespace=SSHSIG_POINTER_NAMESPACE,
    )
    assert verify_pointer(direct_ptr, root_pub, now=now) == key_id(root_pub)
    bad_direct = encode_envelope(
        cbor.encode(
            encode_pointer_payload(
                tools={"x": {"core": _CORE_DIGEST, "record": _RECORD_DIGEST}},
                version=1,
                expires="2099-01-01T00:00:00Z",
            )
        ),
        [
            {
                "alg": SSH_SIGNATURE_ALG,
                "keyid": key_id(root_pub),
                "sig": direct_sig,
            }
        ],
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(bad_direct, root_pub, now=now)
    assert raised.value.code == "invalid_signature"


def test_catalogue_from_table_and_at_enforce_index_key_with_custom_readers(
    tmp_path: Path,
) -> None:
    """`Catalogue.from_table` forwards `index_key` and refuses readers that drop it."""
    from livery.toolroom import Record, RecordDelta, Surface

    root_seed, root_pub = generate_keypair()
    index = tmp_path / "index"
    store = ObjectStore.create(index)
    core = store.put(_core_blob())
    signed_ptr = sign_document(
        encode_pointer_payload(
            tools={"ruff": {"core": core, "record": _RECORD_DIGEST}},
            version=1,
            expires="2099-01-01T00:00:00Z",
        ),
        root_seed,
    )
    (index / POINTER_FILE).write_bytes(signed_ptr)
    home = Home(tmp_path / "home")

    # A 1-arg reader refuses when [toolroom] index-key is configured.
    with pytest.raises(CatalogueError) as raised:
        Catalogue.from_table(
            tmp_path,
            {"index": "index", "index-key": root_pub},
            home=home,
            read_catalogue=lambda src: Catalogue.at(src, home=home),
        )
    assert raised.value.code == "invalid_config"

    # A reader accepting index_key receives the configured key cleanly.
    seen: list[tuple[str, object]] = []

    def kw_reader(src: str, *, index_key: object = "") -> Catalogue:
        seen.append((src, index_key))
        return Catalogue.at(src, home=home, index_key=str(index_key))

    cat = Catalogue.from_table(
        tmp_path,
        {"index": "index", "index-key": root_pub},
        home=home,
        read_catalogue=kw_reader,
    )
    assert list(cat.tools) == ["ruff"]
    assert seen == [(str(index), root_pub)]

    # A 2-arg positional reader receives (source, index_key), and a 1-arg reader
    # still works when no [toolroom] index-key is configured.
    pos_seen: list[tuple[str, object]] = []

    def pos_reader(src: str, key: object) -> Catalogue:
        pos_seen.append((src, key))
        return Catalogue.at(src, home=home, index_key=str(key))

    assert list(
        Catalogue.from_table(
            tmp_path,
            {"index": "index", "index-key": root_pub},
            home=home,
            read_catalogue=pos_reader,
        ).tools
    ) == ["ruff"]
    assert pos_seen == [(str(index), root_pub)]
    assert list(
        Catalogue.from_table(
            tmp_path,
            {"index": "index"},
            home=home,
            read_catalogue=lambda src: Catalogue.at(src, home=home),
        ).tools
    ) == ["ruff"]

    # Raw unsigned records directory refuses when index-key is configured.
    raw_dir = tmp_path / "records"
    Record(
        "ruff",
        kind="pypi",
        deltas=(
            RecordDelta(
                1,
                "1.0.0",
                "2026-01-01",
                {},
                surface=Surface(("Linux",), 1, "Ruff.", {}),
            ),
        ),
    ).save(raw_dir)
    with pytest.raises(CatalogueError) as raised:
        Catalogue.at(str(raw_dir), home=home, index_key=root_pub)
    assert raised.value.code == "invalid_config"


def test_signed_index_rollback_expiry_offline_cache_and_keys_fetch_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Version rollback, expiry, offline pointer cache, ssh-ed25519 keys lookup, and 5xx errors."""
    from livery.toolroom import (
        FetchError,
        attach_sshsig,
        build_ssh_sshsig_blob,
    )
    from livery.toolroom._catalogue import (
        _INDEX_STATE_FILE,
        _LazyTools,
        _needs_keys_doc,
    )

    root_seed, root_pub = generate_keypair()
    ci1_seed, ci1_pub = generate_keypair()
    ci2_seed, ci2_pub = generate_keypair()
    now = datetime(2026, 6, 1, tzinfo=UTC)

    # Invalid versions and pointer expiry refusals in signing primitives.
    with pytest.raises(SignatureError) as raised:
        sign_keys_document(root_seed, [], version=0)
    assert raised.value.code == "invalid_version"
    with pytest.raises(SignatureError) as raised:
        sign_keys_document(root_seed, [], version=True)
    assert raised.value.code == "invalid_version"

    bad_ver_keys = sign_document(
        {"schema": KEYS_SCHEMA, "role": ROLE_KEYS, "version": 0, "keys": []},
        root_seed,
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(bad_ver_keys, root_pub, now=now)
    assert raised.value.code == "invalid_version"

    keys_gen1 = sign_keys_document(
        root_seed,
        [DelegatedKey(ci1_pub, expires="2099-01-01T00:00:00Z")],
        version=1,
    )
    keys_gen2 = sign_keys_document(
        root_seed,
        [
            DelegatedKey(ci2_pub, expires="2099-01-01T00:00:00Z"),
            DelegatedKey(ci1_pub, expires="2099-01-01T00:00:00Z", role="other"),
        ],
        version=2,
    )
    keys_unversioned = sign_keys_document(
        root_seed,
        [DelegatedKey(ci2_pub, expires="2099-01-01T00:00:00Z")],
        version=None,
    )
    assert verify_keys_document(keys_gen2, root_pub, now=now, min_version=2) == {
        key_id(ci2_pub): ci2_pub
    }
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(keys_gen1, root_pub, now=now, min_version=2)
    assert raised.value.code == "version_rollback"
    with pytest.raises(SignatureError) as raised:
        verify_keys_document(keys_unversioned, root_pub, now=now)
    assert raised.value.code == "invalid_version"

    # Distinct expired delegated key error.
    expired_keys = sign_keys_document(
        root_seed,
        [DelegatedKey(ci1_pub, expires="2025-01-01T00:00:00Z")],
        version=1,
    )
    ptr_by_expired = sign_document(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z"),
        ci1_seed,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(ptr_by_expired, root_pub, keys_doc=expired_keys, now=now)
    assert raised.value.code == "expired_key"

    # Pointer expiry and rollback refusals.
    expired_ptr = sign_document(
        encode_pointer_payload(tools={}, version=1, expires="2026-06-01T00:00:00Z"),
        root_seed,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(expired_ptr, root_pub, now=now)
    assert raised.value.code == "expired_pointer"

    non_str_exp = sign_document(
        encode_envelope(
            cbor.encode(
                {
                    "schema": POINTER_SCHEMA,
                    "role": ROLE_POINTER,
                    "algorithm": "sha256",
                    "version": 1,
                    "expires": 12345,
                    "tools": {},
                }
            )
        ),
        root_seed,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(non_str_exp, root_pub, now=now)
    assert raised.value.code == "invalid_timestamp"

    unversioned_ptr = sign_document(
        encode_pointer_payload(tools={}, version=None, expires="2099-01-01T00:00:00Z"),
        root_seed,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(unversioned_ptr, root_pub, now=now)
    assert raised.value.code == "invalid_version"

    missing_exp_ptr = sign_document(
        encode_pointer_payload(tools={}, version=1, expires=""),
        root_seed,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(missing_exp_ptr, root_pub, now=now)
    assert raised.value.code == "invalid_timestamp"

    ptr_gen1 = sign_document(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z"),
        root_seed,
    )
    with pytest.raises(SignatureError) as raised:
        verify_pointer(ptr_gen1, root_pub, now=now, min_version=2)
    assert raised.value.code == "version_rollback"

    # First-contact refusal through Catalogue.at on a fresh empty Home.
    fc_dir = tmp_path / "first-contact"
    ObjectStore.create(fc_dir)
    fc_home = Home(tmp_path / "first-contact-home")
    (fc_dir / POINTER_FILE).write_bytes(unversioned_ptr)
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(str(fc_dir), home=fc_home, index_key=root_pub)
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "invalid_version"
    (fc_dir / POINTER_FILE).write_bytes(missing_exp_ptr)
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(str(fc_dir), home=fc_home, index_key=root_pub)
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "invalid_timestamp"
    delegated_fc_ptr = sign_document(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z"),
        ci2_seed,
    )
    (fc_dir / POINTER_FILE).write_bytes(delegated_fc_ptr)
    (fc_dir / KEYS_FILE).write_bytes(keys_unversioned)
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(str(fc_dir), home=fc_home, index_key=root_pub)
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "invalid_version"
    assert KEYS_FILE in str(cat_raised.value.__cause__)

    # _needs_keys_doc recognizes delegated ssh-ed25519 (SSH_SIGNATURE_ALG) signatures.
    delegated_body_bytes = cbor.encode(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z")
    )
    delegated_ssh_sig = build_ssh_sshsig_blob(
        ci1_seed,
        delegated_body_bytes,
        namespace=SSHSIG_POINTER_NAMESPACE,
    )
    delegated_ssh_ptr = attach_sshsig(
        encode_envelope(delegated_body_bytes),
        ci1_pub,
        delegated_ssh_sig,
        expected_namespace=SSHSIG_POINTER_NAMESPACE,
    )
    assert _needs_keys_doc(delegated_ssh_ptr, (root_pub,)) is True

    # End-to-end HTTP index caching, rollback enforcement, HTTP 503 reporting, and --offline.
    origin = tmp_path / "origin"
    store = ObjectStore.create(origin)
    core = store.put(_core_blob())
    base_tools: dict[str, dict[str, Any]] = {
        "ruff": {"core": core, "record": _RECORD_DIGEST}
    }
    ptr_http_gen1 = sign_document(
        encode_pointer_payload(
            tools=base_tools, version=1, expires="2099-01-01T00:00:00Z"
        ),
        ci1_seed,
    )
    ptr_http_gen2 = sign_document(
        encode_pointer_payload(
            tools=base_tools, version=2, expires="2099-01-01T00:00:00Z"
        ),
        ci2_seed,
    )
    ptr_revoked_gen3 = sign_document(
        encode_pointer_payload(
            tools=base_tools, version=3, expires="2099-01-01T00:00:00Z"
        ),
        ci1_seed,
    )

    url = "https://rollback.test"
    served: dict[str, bytes] = {
        f"{url}/{POINTER_FILE}": ptr_http_gen2,
        f"{url}/{KEYS_FILE}": keys_gen2,
    }
    fail_keys_503 = [False]
    download_calls: list[str] = []

    def fake_download(target_url: str) -> bytes:
        download_calls.append(target_url)
        if fail_keys_503[0] and target_url.endswith(f"/{KEYS_FILE}"):
            raise FetchError(f"{target_url}: HTTP 503", status=503)
        if target_url not in served:
            raise FetchError(f"{target_url}: HTTP 404", status=404)
        return served[target_url]

    monkeypatch.setattr(_engine, "download", fake_download)
    home = Home(tmp_path / "home")

    # Offline before any online read refuses cleanly without calling download().
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    assert cat_raised.value.code == "pointer_unreachable"
    assert download_calls == []

    # HTTP 503 fetching keys.cbor surfaces fetch failure rather than key mismatch.
    fail_keys_503[0] = True
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, index_key=root_pub)
    assert cat_raised.value.code == "pointer_unreachable"
    assert KEYS_FILE in str(cat_raised.value)
    fail_keys_503[0] = False

    # Online read verifies revision-2 pointer + revision-2 keys and caches them under home.index_dir(url).
    cat_online = Catalogue.at(url, home=home, index_key=root_pub)
    assert list(cat_online.tools) == ["ruff"]
    idx_dir = home.index_dir(url)
    assert (idx_dir / POINTER_FILE).is_file()
    assert (idx_dir / KEYS_FILE).is_file()
    assert _INDEX_STATE_FILE == "state.cbor"
    assert cbor.decode((idx_dir / _INDEX_STATE_FILE).read_bytes()) == {
        "keys_version": 2,
        "pointer_version": 2,
        "source": url,
    }

    # Offline read succeeds from cached verified pointer/keys without calling download().
    download_calls.clear()
    cat_offline = Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    assert list(cat_offline.tools) == ["ruff"]
    assert download_calls == []
    assert isinstance(cat_offline.tools, _LazyTools)
    assert cat_offline.tools.refresh("ruff") is False
    assert download_calls == []

    # Replaying older pointer revision 1 after observing revision 2 is refused.
    served[f"{url}/{POINTER_FILE}"] = ptr_http_gen1
    served[f"{url}/{KEYS_FILE}"] = sign_keys_document(
        root_seed,
        [
            DelegatedKey(ci1_pub, expires="2099-01-01T00:00:00Z"),
            DelegatedKey(ci2_pub, expires="2099-01-01T00:00:00Z"),
        ],
        version=2,
    )
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, index_key=root_pub)
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "version_rollback"

    # Replaying older keys.cbor revision 1 (revoked ci1 key signing pointer revision 3) is refused.
    served[f"{url}/{POINTER_FILE}"] = ptr_revoked_gen3
    served[f"{url}/{KEYS_FILE}"] = keys_gen1
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, index_key=root_pub)
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "version_rollback"
    assert KEYS_FILE in str(cat_raised.value.__cause__)

    # Corrupt cached files and invalid root key error paths under offline / online reads.
    (idx_dir / POINTER_FILE).write_bytes(b"\xff\xff")
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    assert cat_raised.value.code == "invalid_pointer"
    (idx_dir / POINTER_FILE).write_bytes(cbor.encode([]))
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    assert cat_raised.value.code == "invalid_pointer"
    (idx_dir / POINTER_FILE).write_bytes(ptr_http_gen2)
    (idx_dir / KEYS_FILE).write_bytes(b"\xff\xff")
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "invalid_envelope"
    (idx_dir / KEYS_FILE).write_bytes(cbor.encode([]))
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "invalid_envelope"
    (idx_dir / KEYS_FILE).write_bytes(keys_gen2)
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, offline=True, index_key=ci1_pub)
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "untrusted_signer"
    with pytest.raises(CatalogueError) as cat_raised:
        Catalogue.at(url, home=home, index_key="rsa:invalid")
    assert cat_raised.value.code == "pointer_verification_failed"
    assert isinstance(cat_raised.value.__cause__, SignatureError)
    assert cat_raised.value.__cause__.code == "invalid_public_key"

    # Corrupt state.cbor resets gracefully to (1, 1) on fresh verification.
    (idx_dir / _INDEX_STATE_FILE).write_bytes(b"\xff\xff")
    served[f"{url}/{POINTER_FILE}"] = ptr_http_gen2
    served[f"{url}/{KEYS_FILE}"] = keys_gen2
    assert list(Catalogue.at(url, home=home, index_key=root_pub).tools) == ["ruff"]
    (idx_dir / _INDEX_STATE_FILE).write_bytes(cbor.encode([]))
    assert list(Catalogue.at(url, home=home, index_key=root_pub).tools) == ["ruff"]

    # Root-signed HTTP index without keys.cbor also caches and reads cleanly offline.
    direct_url = "https://direct-root.test"
    direct_ptr = sign_document(
        encode_pointer_payload(
            tools=base_tools, version=1, expires="2099-01-01T00:00:00Z"
        ),
        root_seed,
    )
    served[f"{direct_url}/{POINTER_FILE}"] = direct_ptr
    assert list(Catalogue.at(direct_url, home=home, index_key=root_pub).tools) == [
        "ruff"
    ]
    download_calls.clear()
    assert list(
        Catalogue.at(direct_url, home=home, offline=True, index_key=root_pub).tools
    ) == ["ruff"]
    assert download_calls == []


def test_catalogue_pointer_helpers_report_corrupt_and_unreadable_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover corrupt CBOR and OSError paths in `_catalogue` pointer/keys helpers."""
    from livery.toolroom import _catalogue

    seed, root_pub = generate_keypair()
    bad_dir = tmp_path / "bad-index"
    bad_dir.mkdir()
    (bad_dir / POINTER_FILE).write_bytes(b"\xff\xff")
    with pytest.raises(CatalogueError) as cat_raised:
        _catalogue.read_pointer(str(bad_dir))
    assert cat_raised.value.code == "invalid_pointer"
    assert _catalogue._needs_keys_doc(b"\xff\xff", (root_pub,)) is False
    assert _catalogue._doc_version(b"\xff\xff") == 0

    (bad_dir / KEYS_FILE).write_bytes(b"placeholder")
    real_read_bytes = Path.read_bytes

    def fail_on_keys(self: Path) -> bytes:
        if self.name == KEYS_FILE:
            raise OSError("permission denied")
        return real_read_bytes(self)

    def fail_on_pointer(self: Path) -> bytes:
        if self.name == POINTER_FILE:
            raise OSError("permission denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_on_keys)
    with pytest.raises(CatalogueError) as cat_raised:
        _catalogue._read_keys_bytes(str(bad_dir))
    assert cat_raised.value.code == "pointer_unreachable"
    assert KEYS_FILE in str(cat_raised.value)

    valid_ptr = sign_document(
        encode_pointer_payload(tools={}, version=1, expires="2099-01-01T00:00:00Z"),
        seed,
    )
    (bad_dir / POINTER_FILE).write_bytes(valid_ptr)
    with pytest.raises(CatalogueError) as cat_raised:
        _catalogue._read_cached_index("https://example.test", bad_dir)
    assert cat_raised.value.code == "pointer_unreachable"
    assert KEYS_FILE in str(cat_raised.value)

    monkeypatch.setattr(Path, "read_bytes", fail_on_pointer)
    with pytest.raises(CatalogueError) as cat_raised:
        _catalogue._read_cached_index("https://example.test", bad_dir)
    assert cat_raised.value.code == "pointer_unreachable"
    assert POINTER_FILE in str(cat_raised.value)
