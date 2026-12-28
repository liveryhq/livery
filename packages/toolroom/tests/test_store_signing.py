"""Ed25519 signing (via PyCA PyNaCl), two-level key delegation, and pointer verification."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from livery.strongroom import Store as ObjectStore
from livery.toolroom import (
    DEFAULT_INDEX_KEY,
    KEYS_FILE,
    Catalogue,
    CatalogueError,
    DelegatedKey,
    Home,
    SignatureError,
    _engine,
    decode_public_key,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    encode_public_key,
    generate_keypair,
    key_id,
    sign_document,
    sign_keys_document,
    validate_public_key,
    verify_keys_document,
    verify_pointer,
)
from livery.toolroom._signing import _canonical_json as canonical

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
        with pytest.raises(SignatureError, match="valid main-subgroup curve point"):
            validate_public_key(encoded)
        with pytest.raises(SignatureError, match="valid main-subgroup curve point"):
            decode_public_key(encoded)
        encoded_sk = encode_sk_public_key(bad_pub)
        with pytest.raises(SignatureError, match="valid main-subgroup curve point"):
            validate_public_key(encoded_sk)
        with pytest.raises(SignatureError, match="valid main-subgroup curve point"):
            decode_sk_public_key(encoded_sk)

    bad_ssh_wire = _ssh_pack_string(
        SSH_ED25519_KEY_TYPE.encode("ascii")
    ) + _ssh_pack_string(identity_point)
    with pytest.raises(SignatureError, match="valid main-subgroup curve point"):
        parse_openssh_public_key(
            f"{SSH_ED25519_KEY_TYPE} {base64.b64encode(bad_ssh_wire).decode('ascii')}"
        )
    bad_sk_wire = (
        _ssh_pack_string(SK_SSH_KEY_TYPE.encode("ascii"))
        + _ssh_pack_string(identity_point)
        + _ssh_pack_string(b"ssh:")
    )
    with pytest.raises(SignatureError, match="valid main-subgroup curve point"):
        parse_openssh_public_key(
            f"{SK_SSH_KEY_TYPE} {base64.b64encode(bad_sk_wire).decode('ascii')}"
        )

    # Verification edge cases: wrong pubkey/signature length and non-canonical s >= L.
    valid_pub = bytes.fromhex(_RFC8032_VECTORS[0][1])
    valid_sig = bytes.fromhex(_RFC8032_VECTORS[0][3])
    assert not ed25519_verify(b"short", b"", valid_sig)
    assert not ed25519_verify(valid_pub, b"", valid_sig[:-1])
    ed25519_order = (1 << 252) + 27742317777372353535851937790883648493
    bad_s = valid_sig[:32] + ed25519_order.to_bytes(32, "little")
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
        "schema": 2,
        "version": 1,
        "expires": "2099-01-01T00:00:00Z",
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
    bad_keys = sign_document({"schema": 1, "version": 1, "keys": "nope"}, root_seed)
    with pytest.raises(SignatureError, match="keys must be a list"):
        verify_keys_document(bad_keys, root_pub)
    bad_entry = sign_document({"schema": 1, "version": 1, "keys": ["nope"]}, root_seed)
    with pytest.raises(SignatureError, match="key entry must be an object"):
        verify_keys_document(bad_entry, root_pub)
    missing_fields = sign_document({"schema": 1, "version": 1, "keys": [{}]}, root_seed)
    with pytest.raises(SignatureError, match="missing key, keyid, expires, or role"):
        verify_keys_document(missing_fields, root_pub)
    wrong_kid = sign_document(
        {
            "schema": 1,
            "version": 1,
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
        "schema": 2,
        "version": 1,
        "expires": "2099-01-01T00:00:00Z",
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


def test_fido2_sk_sshsig_verification_multi_root_and_refusals(tmp_path: Path) -> None:
    """Pure-stdlib sk-ssh-ed25519 SSHSIG verification, OpenSSH .pub parsing, and 1-of-N roots."""
    import base64
    from datetime import UTC, datetime

    from livery.toolroom import (
        SSHSIG_KEYS_NAMESPACE,
        SSHSIG_POINTER_NAMESPACE,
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
    from livery.toolroom._signing import _canonical_json as canonical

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
    with pytest.raises(SignatureError, match="must be 32 bytes"):
        encode_sk_public_key(b"short")
    with pytest.raises(SignatureError, match="application cannot be empty"):
        encode_sk_public_key(primary_pub_raw, application="   ")
    with pytest.raises(SignatureError, match="unsupported FIDO2 public key"):
        decode_sk_public_key("ed25519:abc")
    with pytest.raises(SignatureError, match="malformed FIDO2 public key"):
        decode_sk_public_key("sk-ssh-ed25519:onlyonepart")
    with pytest.raises(SignatureError, match="malformed base64"):
        decode_sk_public_key("sk-ssh-ed25519:!!!:ssh:")
    with pytest.raises(SignatureError, match="must decode to 32 bytes"):
        decode_sk_public_key(
            f"sk-ssh-ed25519:{base64.b64encode(b'short').decode()}:ssh:"
        )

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
    with pytest.raises(SignatureError, match="malformed OpenSSH public key line"):
        parse_openssh_public_key("only-one-token")
    with pytest.raises(SignatureError, match="malformed base64"):
        parse_openssh_public_key("ssh-ed25519 !!!")
    with pytest.raises(SignatureError, match="header mismatch"):
        parse_openssh_public_key(f"ssh-ed25519 {base64.b64encode(sk_wire).decode()}")
    with pytest.raises(SignatureError, match="trailing bytes"):
        parse_openssh_public_key(
            f"ssh-ed25519 {base64.b64encode(ssh_wire + b'x').decode()}"
        )
    with pytest.raises(SignatureError, match="trailing bytes"):
        parse_openssh_public_key(
            f"{SK_SSH_KEY_TYPE} {base64.b64encode(sk_wire + b'x').decode()}"
        )
    rsa_wire = _ssh_pack_string(b"ssh-rsa")
    with pytest.raises(SignatureError, match="unsupported OpenSSH key type"):
        parse_openssh_public_key(f"ssh-rsa {base64.b64encode(rsa_wire).decode()}")

    # extract_sshsig_blob armor stripping and refusals.
    with pytest.raises(SignatureError, match="empty SSH signature"):
        extract_sshsig_blob(
            "-----BEGIN SSH SIGNATURE-----\n-----END SSH SIGNATURE-----"
        )
    with pytest.raises(SignatureError, match="malformed base64"):
        extract_sshsig_blob("!!!")

    # parse_root_keys: single, comma-separated, sequence with dedupe, and empty refusal.
    assert parse_root_keys(f"{primary_sk}, {backup_sk}, {primary_sk}") == (
        primary_sk,
        backup_sk,
    )
    assert parse_root_keys([primary_sk, f" , {backup_sk}"]) == (primary_sk, backup_sk)
    with pytest.raises(SignatureError, match="at least one root public key"):
        parse_root_keys(" , ")

    # Build valid SSHSIG blobs (sha512 + sha256) and verify all refusal edge cases.
    with pytest.raises(SignatureError, match="unsupported SSHSIG hash algorithm"):
        build_sk_sshsig_blob(
            primary_seed, b"msg", namespace=SSHSIG_KEYS_NAMESPACE, hash_alg="md5"
        )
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
    # Missing User Presence flag (0x00) refused!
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

    # Full 2-level delegation with FIDO2 hardware root key + 1-of-2 backup root anchor!
    unsigned_keys = {
        "schema": 1,
        "version": 1,
        "keys": [DelegatedKey(ci_pub, expires="2099-01-01T00:00:00Z").to_json()],
    }
    keys_sig = build_sk_sshsig_blob(
        backup_seed,
        canonical(unsigned_keys),
        namespace=SSHSIG_KEYS_NAMESPACE,
    )
    # Attaching with wrong key refuses before writing.
    with pytest.raises(SignatureError, match="invalid sk-ssh-ed25519 signature"):
        attach_sk_sshsig(unsigned_keys, primary_sk, keys_sig)
    # Attaching with backup key succeeds (also test appending to existing signatures).
    keys_doc = attach_sk_sshsig(unsigned_keys, backup_sk, keys_sig)
    keys_sig_primary = build_sk_sshsig_blob(
        primary_seed,
        canonical(unsigned_keys),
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
    assert len(dual_keys["signatures"]) == 2

    # 1-of-2 trust anchor accepts backup-signed keys.json even when primary is first!
    now = datetime(2026, 6, 1, tzinfo=UTC)
    active = verify_keys_document(keys_doc, (primary_sk, backup_sk), now=now)
    assert active == {key_id(ci_pub): ci_pub}

    # Pointer signed by delegated CI key verifies against (primary_sk, backup_sk).
    pointer = sign_document(
        {
            "schema": 2,
            "version": 1,
            "expires": "2099-01-01T00:00:00Z",
            "tools": {},
        },
        ci_seed,
    )
    assert verify_pointer(
        pointer, (primary_sk, backup_sk), keys_doc=keys_doc, now=now
    ) == key_id(ci_pub)
    # Also test direct sk-ssh-ed25519 signature on pointer.json + algorithm/key mismatch refusal.
    direct_body = {
        "schema": 2,
        "version": 1,
        "expires": "2099-01-01T00:00:00Z",
        "tools": {},
    }
    direct_sig = build_sk_sshsig_blob(
        backup_seed,
        canonical(direct_body),
        namespace=SSHSIG_POINTER_NAMESPACE,
    )
    direct_ptr = attach_sk_sshsig(
        direct_body,
        backup_sk,
        direct_sig,
        expected_namespace=SSHSIG_POINTER_NAMESPACE,
    )
    assert verify_pointer(direct_ptr, (primary_sk, backup_sk), now=now) == key_id(
        backup_sk
    )
    # Mismatched alg vs key type refuses cleanly (sk-ssh-ed25519 alg with ed25519 key).
    raw_root_pub = encode_public_key(backup_pub_raw)
    mismatched_ptr = {
        "schema": 1,
        "tools": {},
        "signatures": [
            {
                "alg": "sk-ssh-ed25519",
                "keyid": key_id(raw_root_pub),
                "sig": base64.b64encode(direct_sig).decode("ascii"),
            }
        ],
    }
    with pytest.raises(SignatureError, match="invalid sk-ssh-ed25519 signature"):
        verify_pointer(mismatched_ptr, raw_root_pub, now=now)

    # Catalogue.of_index accepts a sequence of root keys (and comma-separated string).
    index = tmp_path / "sk-index"
    ObjectStore.create(index)
    (index / "pointer.json").write_text(json.dumps(pointer), encoding="utf-8")
    (index / KEYS_FILE).write_text(json.dumps(keys_doc), encoding="utf-8")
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
    """Pure-stdlib ssh-ed25519 SSHSIG (1Password / ssh-agent) verification and refusals."""
    import base64
    from datetime import UTC, datetime

    from livery.toolroom import (
        SSH_SIGNATURE_ALG,
        SSHSIG_KEYS_NAMESPACE,
        SSHSIG_POINTER_NAMESPACE,
        attach_sshsig,
        build_ssh_sshsig_blob,
        verify_ssh_sshsig,
    )
    from livery.toolroom._signing import (
        SSH_ED25519_KEY_TYPE,
        _ssh_pack_string,
    )
    from livery.toolroom._signing import _canonical_json as canonical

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

    with pytest.raises(SignatureError, match="unsupported SSHSIG hash algorithm"):
        build_ssh_sshsig_blob(
            root_seed, b"msg", namespace=SSHSIG_KEYS_NAMESPACE, hash_alg="md5"
        )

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

    # Two-level delegation: ssh-ed25519 SSHSIG root signs keys.json, CI key signs pointer.
    unsigned_keys = {
        "schema": 1,
        "version": 1,
        "keys": [DelegatedKey(ci_pub, expires="2099-01-01T00:00:00Z").to_json()],
    }
    keys_sig = build_ssh_sshsig_blob(
        root_seed, canonical(unsigned_keys), namespace=SSHSIG_KEYS_NAMESPACE
    )
    with pytest.raises(SignatureError, match="invalid ssh-ed25519 signature"):
        attach_sshsig(unsigned_keys, other_pub, keys_sig)
    keys_doc = attach_sshsig(unsigned_keys, root_pub, keys_sig)
    assert keys_doc["signatures"][0]["alg"] == SSH_SIGNATURE_ALG

    now = datetime(2026, 6, 1, tzinfo=UTC)
    assert verify_keys_document(keys_doc, root_pub, now=now) == {key_id(ci_pub): ci_pub}
    pointer = sign_document(
        {
            "schema": 2,
            "version": 1,
            "expires": "2099-01-01T00:00:00Z",
            "tools": {},
        },
        ci_seed,
    )
    assert verify_pointer(pointer, root_pub, keys_doc=keys_doc, now=now) == key_id(
        ci_pub
    )

    # Direct ssh-ed25519 SSHSIG on pointer.json + invalid signature refusal in _verify_envelope.
    direct_body = {
        "schema": 2,
        "version": 1,
        "expires": "2099-01-01T00:00:00Z",
        "tools": {},
    }
    direct_sig = build_ssh_sshsig_blob(
        root_seed,
        canonical(direct_body),
        namespace=SSHSIG_POINTER_NAMESPACE,
    )
    direct_ptr = attach_sshsig(
        direct_body,
        root_pub,
        direct_sig,
        expected_namespace=SSHSIG_POINTER_NAMESPACE,
    )
    assert verify_pointer(direct_ptr, root_pub, now=now) == key_id(root_pub)
    bad_direct = {
        "schema": 1,
        "tools": {"x": "tampered"},
        "signatures": [
            {
                "alg": SSH_SIGNATURE_ALG,
                "keyid": key_id(root_pub),
                "sig": base64.b64encode(direct_sig).decode("ascii"),
            }
        ],
    }
    with pytest.raises(SignatureError, match="invalid ssh-ed25519 signature"):
        verify_pointer(bad_direct, root_pub, now=now)


def test_catalogue_from_table_and_at_enforce_index_key_with_custom_readers(
    tmp_path: Path,
) -> None:
    """`Catalogue.from_table` forwards `index_key` and refuses readers that drop it."""
    from livery.toolroom import Record, RecordDelta, Surface

    root_seed, root_pub = generate_keypair()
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
    signed_ptr = sign_document(
        {
            "schema": 2,
            "version": 1,
            "expires": "2099-01-01T00:00:00Z",
            "tools": {"ruff": {"core": str(core), "record": "x"}},
        },
        root_seed,
    )
    (index / "pointer.json").write_text(json.dumps(signed_ptr), encoding="utf-8")
    home = Home(tmp_path / "home")

    # A 1-arg reader refuses when [toolroom] index-key is configured.
    with pytest.raises(CatalogueError, match="does not accept index_key"):
        Catalogue.from_table(
            tmp_path,
            {"index": "index", "index-key": root_pub},
            home=home,
            read_catalogue=lambda src: Catalogue.at(src, home=home),
        )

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
    with pytest.raises(CatalogueError, match="requires a signed index"):
        Catalogue.at(str(raw_dir), home=home, index_key=root_pub)


def test_signed_index_rollback_expiry_offline_cache_and_keys_fetch_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Version rollback, expiry, offline pointer cache, ssh-ed25519 keys lookup, and 5xx errors."""
    from livery.toolroom import (
        SSHSIG_POINTER_NAMESPACE,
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
    with pytest.raises(SignatureError, match="positive integer"):
        sign_keys_document(root_seed, [], version=0)
    with pytest.raises(SignatureError, match="positive integer"):
        sign_keys_document(root_seed, [], version=True)

    bad_ver_keys = sign_document({"schema": 1, "version": 0, "keys": []}, root_seed)
    with pytest.raises(SignatureError, match="positive integer"):
        verify_keys_document(bad_ver_keys, root_pub, now=now)

    keys_v1 = sign_keys_document(
        root_seed,
        [DelegatedKey(ci1_pub, expires="2099-01-01T00:00:00Z")],
        version=1,
    )
    keys_v2 = sign_keys_document(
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
    assert verify_keys_document(keys_v2, root_pub, now=now, min_version=2) == {
        key_id(ci2_pub): ci2_pub
    }
    with pytest.raises(SignatureError, match="version rollback refused"):
        verify_keys_document(keys_v1, root_pub, now=now, min_version=2)
    with pytest.raises(SignatureError, match="unversioned keys document refused"):
        verify_keys_document(keys_unversioned, root_pub, now=now)

    # Distinct expired delegated key error.
    expired_keys = sign_keys_document(
        root_seed,
        [DelegatedKey(ci1_pub, expires="2025-01-01T00:00:00Z")],
        version=1,
    )
    ptr_by_expired = sign_document(
        {"schema": 1, "version": 1, "expires": "2099-01-01T00:00:00Z", "tools": {}},
        ci1_seed,
    )
    with pytest.raises(SignatureError, match=r"delegated signing key .* expired at"):
        verify_pointer(ptr_by_expired, root_pub, keys_doc=expired_keys, now=now)

    # Pointer expiry and rollback refusals.
    expired_ptr = sign_document(
        {"schema": 1, "version": 1, "expires": "2026-06-01T00:00:00Z", "tools": {}},
        root_seed,
    )
    with pytest.raises(SignatureError, match="pointer expired at"):
        verify_pointer(expired_ptr, root_pub, now=now)

    non_str_exp = sign_document(
        {"schema": 1, "version": 1, "expires": 12345, "tools": {}},
        root_seed,
    )
    with pytest.raises(SignatureError, match="RFC 3339 UTC timestamp string"):
        verify_pointer(non_str_exp, root_pub, now=now)

    unversioned_ptr = sign_document(
        {"schema": 2, "expires": "2099-01-01T00:00:00Z", "tools": {}}, root_seed
    )
    with pytest.raises(SignatureError, match="unversioned pointer refused"):
        verify_pointer(unversioned_ptr, root_pub, now=now)

    missing_exp_ptr = sign_document({"schema": 2, "version": 1, "tools": {}}, root_seed)
    with pytest.raises(SignatureError, match="missing required expires timestamp"):
        verify_pointer(missing_exp_ptr, root_pub, now=now)

    ptr_v1 = sign_document(
        {"schema": 2, "version": 1, "expires": "2099-01-01T00:00:00Z", "tools": {}},
        root_seed,
    )
    with pytest.raises(SignatureError, match="version rollback refused"):
        verify_pointer(ptr_v1, root_pub, now=now, min_version=2)

    # First-contact refusal through Catalogue.at on a fresh empty Home.
    fc_dir = tmp_path / "first-contact"
    ObjectStore.create(fc_dir)
    fc_home = Home(tmp_path / "first-contact-home")
    (fc_dir / "pointer.json").write_text(json.dumps(unversioned_ptr), encoding="utf-8")
    with pytest.raises(CatalogueError, match="unversioned pointer refused"):
        Catalogue.at(str(fc_dir), home=fc_home, index_key=root_pub)
    (fc_dir / "pointer.json").write_text(json.dumps(missing_exp_ptr), encoding="utf-8")
    with pytest.raises(CatalogueError, match="missing required expires timestamp"):
        Catalogue.at(str(fc_dir), home=fc_home, index_key=root_pub)
    delegated_fc_ptr = sign_document(
        {"schema": 2, "version": 1, "expires": "2099-01-01T00:00:00Z", "tools": {}},
        ci2_seed,
    )
    (fc_dir / "pointer.json").write_text(json.dumps(delegated_fc_ptr), encoding="utf-8")
    (fc_dir / KEYS_FILE).write_text(json.dumps(keys_unversioned), encoding="utf-8")
    with pytest.raises(CatalogueError, match="unversioned keys document refused"):
        Catalogue.at(str(fc_dir), home=fc_home, index_key=root_pub)

    # _needs_keys_doc recognizes delegated ssh-ed25519 (SSH_SIGNATURE_ALG) signatures.
    delegated_ssh_sig = build_ssh_sshsig_blob(
        ci1_seed,
        canonical({"schema": 1, "tools": {}}),
        namespace=SSHSIG_POINTER_NAMESPACE,
    )
    delegated_ssh_ptr = attach_sshsig(
        {"schema": 1, "tools": {}},
        ci1_pub,
        delegated_ssh_sig,
        expected_namespace=SSHSIG_POINTER_NAMESPACE,
    )
    assert _needs_keys_doc(delegated_ssh_ptr, (root_pub,)) is True

    # End-to-end HTTP index caching, rollback enforcement, HTTP 503 reporting, and --offline.
    origin = tmp_path / "origin"
    store = ObjectStore.create(origin)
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
    base_tools = {"ruff": {"core": str(core), "record": "x"}}
    ptr_http_v1 = sign_document(
        {
            "schema": 2,
            "version": 1,
            "expires": "2099-01-01T00:00:00Z",
            "tools": base_tools,
        },
        ci1_seed,
    )
    ptr_http_v2 = sign_document(
        {
            "schema": 2,
            "version": 2,
            "expires": "2099-01-01T00:00:00Z",
            "tools": base_tools,
        },
        ci2_seed,
    )
    ptr_revoked_v3 = sign_document(
        {
            "schema": 2,
            "version": 3,
            "expires": "2099-01-01T00:00:00Z",
            "tools": base_tools,
        },
        ci1_seed,
    )

    url = "https://rollback.test"
    served: dict[str, bytes] = {
        f"{url}/pointer.json": json.dumps(ptr_http_v2).encode("utf-8"),
        f"{url}/keys.json": json.dumps(keys_v2).encode("utf-8"),
    }
    fail_keys_503 = [False]
    download_calls: list[str] = []

    def fake_download(target_url: str) -> bytes:
        download_calls.append(target_url)
        if fail_keys_503[0] and target_url.endswith("/keys.json"):
            raise FetchError(f"{target_url}: HTTP 503", status=503)
        if target_url not in served:
            raise FetchError(f"{target_url}: HTTP 404", status=404)
        return served[target_url]

    monkeypatch.setattr(_engine, "download", fake_download)
    home = Home(tmp_path / "home")

    # Offline before any online read refuses cleanly without calling download().
    with pytest.raises(CatalogueError, match=r"no cached verified pointer\.json"):
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    assert download_calls == []

    # HTTP 503 fetching keys.json surfaces fetch failure rather than key mismatch.
    fail_keys_503[0] = True
    with pytest.raises(CatalogueError, match=r"keys\.json fetch failed"):
        Catalogue.at(url, home=home, index_key=root_pub)
    fail_keys_503[0] = False

    # Online read verifies v2 pointer + v2 keys and caches them under home.index_dir(url).
    cat_online = Catalogue.at(url, home=home, index_key=root_pub)
    assert list(cat_online.tools) == ["ruff"]
    idx_dir = home.index_dir(url)
    assert (idx_dir / "pointer.json").is_file()
    assert (idx_dir / KEYS_FILE).is_file()
    assert json.loads((idx_dir / _INDEX_STATE_FILE).read_text(encoding="utf-8")) == {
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

    # Replaying older pointer v1 after observing v2 is refused.
    served[f"{url}/pointer.json"] = json.dumps(ptr_http_v1).encode("utf-8")
    served[f"{url}/keys.json"] = json.dumps(
        sign_keys_document(
            root_seed,
            [
                DelegatedKey(ci1_pub, expires="2099-01-01T00:00:00Z"),
                DelegatedKey(ci2_pub, expires="2099-01-01T00:00:00Z"),
            ],
            version=2,
        )
    ).encode("utf-8")
    with pytest.raises(CatalogueError, match="version rollback refused"):
        Catalogue.at(url, home=home, index_key=root_pub)

    # Replaying older keys.json v1 (revoked ci1 key signing pointer v3) is refused.
    served[f"{url}/pointer.json"] = json.dumps(ptr_revoked_v3).encode("utf-8")
    served[f"{url}/keys.json"] = json.dumps(keys_v1).encode("utf-8")
    with pytest.raises(CatalogueError, match=r"keys\.json: version rollback refused"):
        Catalogue.at(url, home=home, index_key=root_pub)

    # Corrupt cached files and invalid root key error paths under offline / online reads.
    (idx_dir / "pointer.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(CatalogueError, match=r"cached pointer\.json cannot be read"):
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    (idx_dir / "pointer.json").write_text("[]", encoding="utf-8")
    with pytest.raises(CatalogueError, match=r"not a pointer document"):
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    (idx_dir / "pointer.json").write_text(json.dumps(ptr_http_v2), encoding="utf-8")
    (idx_dir / KEYS_FILE).write_text("{broken", encoding="utf-8")
    with pytest.raises(CatalogueError, match=r"cached keys\.json cannot be read"):
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    (idx_dir / KEYS_FILE).write_text("[]", encoding="utf-8")
    with pytest.raises(CatalogueError, match=r"cached keys\.json is not a JSON object"):
        Catalogue.at(url, home=home, offline=True, index_key=root_pub)
    (idx_dir / KEYS_FILE).write_text(json.dumps(keys_v2), encoding="utf-8")
    with pytest.raises(CatalogueError, match="no signature matches"):
        Catalogue.at(url, home=home, offline=True, index_key=ci1_pub)
    with pytest.raises(CatalogueError, match="unsupported public key format"):
        Catalogue.at(url, home=home, index_key="rsa:invalid")

    # Corrupt state.json resets gracefully to (1, 1) on fresh verification.
    (idx_dir / _INDEX_STATE_FILE).write_text("{broken", encoding="utf-8")
    served[f"{url}/pointer.json"] = json.dumps(ptr_http_v2).encode("utf-8")
    served[f"{url}/keys.json"] = json.dumps(keys_v2).encode("utf-8")
    assert list(Catalogue.at(url, home=home, index_key=root_pub).tools) == ["ruff"]
    (idx_dir / _INDEX_STATE_FILE).write_text("[]", encoding="utf-8")
    assert list(Catalogue.at(url, home=home, index_key=root_pub).tools) == ["ruff"]

    # Root-signed HTTP index without keys.json also caches and reads cleanly offline.
    direct_url = "https://direct-root.test"
    direct_ptr = sign_document(
        {
            "schema": 2,
            "version": 1,
            "expires": "2099-01-01T00:00:00Z",
            "tools": base_tools,
        },
        root_seed,
    )
    served[f"{direct_url}/pointer.json"] = json.dumps(direct_ptr).encode("utf-8")
    assert list(Catalogue.at(direct_url, home=home, index_key=root_pub).tools) == [
        "ruff"
    ]
    download_calls.clear()
    assert list(
        Catalogue.at(direct_url, home=home, offline=True, index_key=root_pub).tools
    ) == ["ruff"]
    assert download_calls == []
