# Verification

`src/lib.rs` has seven proofs for the Kani model checker. Each one checks a function for
every possible input within the stated bounds, where a test checks a few. Run them with
`fm lint.kani`.

- `proof_crc32_table_steps_match_bitwise_gf2`: proves single-byte equivalence between the
  256-entry lookup tables and branchless GF(2) polynomial division for both CRC32C
  (Castagnoli) and IEEE CRC32 across all `2^40` `(u32, u8)` states (`#[kani::unwind(10)]`).
- `proof_crc32c_and_vlog_framing`: proves exact 45-byte `verified.log` round-trip encoding
  across all `2^328` `([u8; 32], u64, u8)` inputs and proves any non-zero 32-bit XOR mask on
  the trailing CRC32C field is rejected (`#[kani::unwind(47)]`).
- `proof_pack_padding_and_fanout`: proves 8-byte pack entry alignment (`pad < 8` and
  `(raw_len + pad) % 8 == 0`) across all non-overflowing `usize` lengths and calls the crate's
  `build_fanout_from_first_bytes` and `fanout_bucket_bounds` helpers over symbolic sorted
  first-byte sequences (`#[kani::unwind(260)]`).
- `proof_fastcdc_pair_step_matches_two_single_steps`: proves that the chunker's two-byte
  step judges and returns the same hashes as two one-byte steps, across all
  `(u64, u64, u64)` hash and gear values and every mask that leaves bit 63 clear.
- `proof_prolly_boundary_hierarchy`: proves `SRP1` content-defined boundary hierarchy
  (`is_prolly_boundary_hash(level, h, mask) => is_prolly_boundary_hash(level - 1, h, mask)`)
  and `MAX_PROLLY_LEVEL` / zero-mask termination across all `(u32, u8, u32)` inputs.
- `proof_hex_decode_bijection`: proves exact round-trip and canonical lowercase rejection
  bijection of `hex_decode_exact::<2>` across all `2^16` byte pairs and all `2^32` 4-byte
  candidate strings (`#[kani::unwind(6)]`).
- `proof_dag_framing_and_bloom`: proves `SRDAG\x00\x00\x01` section offset overflow safety
  across all `(u32, u32, usize)` header counts and proves changed-path Bloom byte sizing and
  double-hashed bit indexing (`k = 7`, `10` bits/key) never overflow or index out of bounds.
