//! Content-addressed storage engine, sorted `ProllyMap`s, wait-free MVCC ref namespaces,
//! commit-graph Bloom indexing, wire-only thin packs, and zero-copy views (`layout = 1`).
//!
//! `livery-strongroom` exposes a compact 5-handle API built on [`livery_cbor`] and (when
//! the default-on `fs` feature is enabled) `livery_os`:
//! - [`Store`]: open (`create_in` / `open_in` on any [`Tier`], or `create` / `open` on
//!   host paths under `fs`), inspect, query refs/DAG/maps, transfer packs, and run
//!   `sweep` / `compact` / `scrub`.
//! - [`WriteBatch`]: private-staging transaction handle with `.roots` deduplication leases
//!   for all object, directory, map, and single-namespace ref writes.
//! - [`ObjectReader`]: verified random-offset reads (`SRR1` chunk recipes via
//!   [`Store::open_recipe`] and `blake3` Bao slices) plus direct loose file passthrough via
//!   `BackingSlice` under `fs`.
//! - [`Map`]: read-only `SRP1` sorted map cursor (`get`, `range`, `rank`, `diff`, `edit`).
//! - `View` (`#[cfg(feature = "fs")]`): zero-copy checkout handle (`status`, `update`,
//!   `resolve_conflict`, `remove`).

#![forbid(unsafe_code)]
#![deny(missing_docs)]

mod annotation;
mod batch;
mod bundle;
mod casefold;
mod cbor_util;
mod chunkers;
mod compact;
mod compression;
mod dag;
mod diff;
mod digest;
mod error;
mod escape;
#[cfg(feature = "http")]
mod http;
mod manifest;
mod map;
mod merge;
mod midx;
mod midx_store;
mod objects;
mod pack;
mod policy;
mod prolly;
mod prolly_map;
mod recipe;
mod records;
mod refs;
mod store;
mod sweep;
mod tier;
mod tree;
mod version;
#[cfg(feature = "fs")]
mod views;

pub use annotation::{
    Annotation, AnnotationRule, MAGIC_ANNOTATION, resolve_annotation_claims, validate_prefix,
};
pub use batch::WriteBatch;
pub use bundle::{DEFAULT_MAX_DELTA_BASE_BYTES, ExportOptions, ImportReport};
pub use chunkers::{
    DEFAULT_FASTCDC_AVG, DEFAULT_FASTCDC_MAX, DEFAULT_FASTCDC_MIN, DEFAULT_FIXED_CHUNK,
    FastCdcStream, MIN_FIXED_CHUNK, fastcdc_chunks, fixed_chunks,
};
pub use compact::{CompactOptions, CompactReport, DEFAULT_DELTA_WINDOW, DEFAULT_DICT_SIZE};
pub use compression::{
    DEFAULT_MAX_PACK_ENTRY_BYTES, Encoding, MAX_DELTA_WINDOW_BYTES, clear_compression_caches,
    compress_default_bypass, compress_with_bypass, decompress_zstd, decompress_zstd_delta,
    decompress_zstd_dict,
};
#[cfg(feature = "zstd")]
pub use compression::{compress_zstd, compress_zstd_delta, compress_zstd_dict, train_dictionary};
pub use diff::{TreeDiffEntry, normalize_sparse_paths};
pub use digest::{
    Algorithm, BAO_CHUNK_LEN, DIGEST_SIZE, Digest, STORE_ID_SIZE, compute_digest_bytes, crc32_ieee,
    crc32c, digest_stream,
};

/// Compute the content [`Digest`] of `data` under `algorithm`.
#[inline]
pub fn digest_of(data: &[u8], algorithm: Algorithm) -> Result<Digest> {
    digest::digest_of(data, algorithm)
}
#[cfg(feature = "blake3")]
pub use digest::{Blake3OutboardState, build_bao_outboard, verify_bao_slice};
pub use error::{FormatErrorKind, Result, StoreError};
pub use escape::{
    NAME_BUDGET, Profile, escape_name, escape_name_bytes, escape_siblings, unescape_name,
    validate_name,
};
#[cfg(feature = "http")]
pub use http::{
    DEFAULT_HTTP_TIER_TIMEOUT, FetchedResponse, HttpMethod, HttpTier, MAX_HTTP_REDIRECTS, fetch_url,
};
pub use manifest::{LAYOUT_VERSION, MANIFEST_NAME, Manifest};
pub use map::Map;
pub use merge::{DirKind, MAX_TEXT_MERGE_BYTES, MergeResult, diff3_text_merge};
#[cfg(feature = "fs")]
pub use objects::BackingSlice;
pub use objects::{
    ClockFn, EvictScope, KIND_HINT_BLOB, KIND_HINT_STRUCTURED, ObjectLocation, ObjectReader,
    ObjectStat, STREAM_CHUNK_SIZE,
};
pub use pack::{
    ENTRY_ALIGN, FANOUT_BYTES, FANOUT_SIZE, IDX_ROW_SIZE, MAGIC_IDX, MAGIC_PACK,
    MAX_PACK_REF_DEPTH, PACK_FLAG_THIN, PACK_HEADER_SIZE, pad_len_8,
};
pub use policy::{
    DEFAULT_CHUNK_THRESHOLD, DEFAULT_MIN_SAVINGS_PCT, DEFAULT_PACK_TARGET, DEFAULT_PACK_THRESHOLD,
    DEFAULT_ZSTD_LEVEL, DurabilityMode, HistoryMode, MergeMode, MutationMode, NamespaceConfig,
    StoragePolicy,
};
pub use prolly::{
    DEFAULT_BOUNDARY_MASK, MAGIC_PROLLY, MAX_PROLLY_LEVEL, MapKind, ProllyChildRef, ProllyNodeRef,
    is_prolly_boundary, validate_ref_key,
};
pub use prolly_map::{DiffEntry, DiffKind, MapMutation};
pub use records::{
    Subject, SubjectKind, TierListing, Tombstone, ViewConflict, ViewMarker, ViewRecord,
};
pub use refs::{
    DEFAULT_REF_LOCK_TIMEOUT, NamespaceOp, RefCandidate, RefCommitOptions, RefEntry, RefExpect,
};
pub use store::{Landed, Namespace, ObjectState, ProgressSink, ScrubReport, Store, StoreOptions};
pub use sweep::{DEFAULT_GRACE_NS, LEASE_CLOCK_SKEW_NS, SweepOptions, SweepReport};
pub use tier::{
    DEFAULT_COALESCE_GAP, DEFAULT_CONNECT_TIMEOUT, DEFAULT_TRANSFER_TIMEOUT, FakeTier,
    FakeTierStats, Grant, HttpSource, InjectedFault, MemoryTier, ObjectMeta, OriginHint, Source,
    Tier, TierCapabilities, TierReadRequest, TierWrite, coalesce_ranges, validate_tier_key,
};
#[cfg(feature = "fs")]
pub use tier::{FillPolicy, FolderSource, LocalTier};
pub use tree::{
    ConflictTerm, EntryKind, EntryRef, MAGIC_TREE, MAX_FLAT_TREE_BYTES, MAX_FLAT_TREE_ENTRIES,
    SimplifiedConflict, Tree, TreeEntry, TreeRef, check_symlink_target, simplify_conflict_terms,
    validate_conflict_terms,
};
pub use version::{MAGIC_VERSION, Version};
#[cfg(feature = "fs")]
pub use views::{
    CollectOptions, CollectedTree, ConflictChoice, DiskEntryKind, FilterDecision, GlobWalkFilter,
    QuarantinedPath, StatusOptions, UnescapeMode, VIEW_MARKER_NAME, View, ViewOptions, ViewStats,
    ViewStatus, WINDOWS_MAX_PATH, WalkFilter,
};

const _: () = {
    struct AssertSendSync<T: Send + Sync>(core::marker::PhantomData<T>);
    let _ = (
        AssertSendSync::<StoreError>(core::marker::PhantomData),
        AssertSendSync::<FormatErrorKind>(core::marker::PhantomData),
        AssertSendSync::<Algorithm>(core::marker::PhantomData),
        AssertSendSync::<Digest>(core::marker::PhantomData),
        AssertSendSync::<Profile>(core::marker::PhantomData),
        AssertSendSync::<Manifest>(core::marker::PhantomData),
        AssertSendSync::<NamespaceConfig>(core::marker::PhantomData),
        AssertSendSync::<StoragePolicy>(core::marker::PhantomData),
        AssertSendSync::<Tree>(core::marker::PhantomData),
        AssertSendSync::<TreeRef<'static>>(core::marker::PhantomData),
        AssertSendSync::<ProllyNodeRef<'static>>(core::marker::PhantomData),
        AssertSendSync::<MemoryTier>(core::marker::PhantomData),
        AssertSendSync::<FakeTier>(core::marker::PhantomData),
        AssertSendSync::<ObjectReader>(core::marker::PhantomData),
        AssertSendSync::<Store>(core::marker::PhantomData),
        AssertSendSync::<Map<'static>>(core::marker::PhantomData),
    );
    #[cfg(feature = "fs")]
    let _ = (
        AssertSendSync::<LocalTier>(core::marker::PhantomData),
        AssertSendSync::<BackingSlice>(core::marker::PhantomData),
        AssertSendSync::<View<'static>>(core::marker::PhantomData),
    );
};

#[cfg(test)]
mod tests;

#[cfg(kani)]
mod kani_proofs {
    use super::*;
    use crate::dag::{
        DAG_BLOOM_HASHES, DAG_HEADER_SIZE, DAG_LOOKUP_SIZE, DAG_MAX_BLOOM_KEYS, DAG_ROW_SIZE,
        bloom_bit_index, bloom_byte_len, dag_section_offsets,
    };
    use crate::digest::{
        CRC32_IEEE_POLY, CRC32C_POLY, crc32_bitwise_step, crc32_ieee_table_step, crc32c_table_step,
    };
    use crate::midx::{decode_verified_log_record, encode_verified_log_entry};
    use crate::pack::{build_fanout_from_first_bytes, fanout_bucket_bounds};
    use crate::prolly::is_prolly_boundary_hash;

    #[kani::proof]
    #[kani::unwind(10)]
    fn proof_crc32_table_steps_match_bitwise_gf2() {
        let crc: u32 = kani::any();
        let byte: u8 = kani::any();
        assert!(crc32c_table_step(crc, byte) == crc32_bitwise_step(crc, byte, CRC32C_POLY));
        assert!(crc32_ieee_table_step(crc, byte) == crc32_bitwise_step(crc, byte, CRC32_IEEE_POLY));
    }

    #[kani::proof]
    #[kani::unwind(47)]
    fn proof_crc32c_and_vlog_framing() {
        let digest: [u8; DIGEST_SIZE] = kani::any();
        let size: u64 = kani::any();
        let kind_hint: u8 = kani::any();
        let record = encode_verified_log_entry(&digest, size, kind_hint);
        let decoded = decode_verified_log_record(&record);
        assert!(decoded == Some((digest, size, kind_hint)));

        let crc_delta: u32 = kani::any();
        kani::assume(crc_delta != 0);
        let delta_bytes = crc_delta.to_be_bytes();
        let mut corrupted = record;
        corrupted[41] ^= delta_bytes[0];
        corrupted[42] ^= delta_bytes[1];
        corrupted[43] ^= delta_bytes[2];
        corrupted[44] ^= delta_bytes[3];
        assert!(decode_verified_log_record(&corrupted).is_none());
    }

    #[kani::proof]
    #[kani::unwind(260)]
    fn proof_pack_padding_and_fanout() {
        let raw_len: usize = kani::any();
        kani::assume(raw_len <= usize::MAX - 8);
        let pad = pad_len_8(raw_len);
        assert!(pad < ENTRY_ALIGN);
        assert!((raw_len + pad) % ENTRY_ALIGN == 0);

        let b0: u8 = kani::any();
        let b1: u8 = kani::any();
        let b2: u8 = kani::any();
        kani::assume(b0 <= b1 && b1 <= b2);
        let sorted = [b0, b1, b2];
        let fanout = build_fanout_from_first_bytes(sorted);
        assert!(fanout[255] == 3);

        let probe: u8 = kani::any();
        let (lo, hi) = fanout_bucket_bounds(&fanout, probe);
        assert!(lo <= hi && hi <= 3);
        let mut idx = 0usize;
        while idx < 3 {
            let in_bucket = lo <= idx && idx < hi;
            assert!((sorted[idx] == probe) == in_bucket);
            idx += 1;
        }
    }

    #[kani::proof]
    fn proof_prolly_boundary_hierarchy() {
        let h: u32 = kani::any();
        let level: u8 = kani::any();
        let mask: u32 = kani::any();
        if level >= 1 && level < MAX_PROLLY_LEVEL && mask != 0 {
            if is_prolly_boundary_hash(level, h, mask) {
                assert!(is_prolly_boundary_hash(level - 1, h, mask));
            }
        }
        assert!(!is_prolly_boundary_hash(MAX_PROLLY_LEVEL, h, mask));
        assert!(!is_prolly_boundary_hash(level, h, 0));
    }

    #[kani::proof]
    #[kani::unwind(6)]
    fn proof_hex_decode_bijection() {
        let bytes: [u8; 2] = kani::any();
        const HEX_LOWER: &[u8; 16] = b"0123456789abcdef";
        let encoded = [
            HEX_LOWER[(bytes[0] >> 4) as usize],
            HEX_LOWER[(bytes[0] & 0x0F) as usize],
            HEX_LOWER[(bytes[1] >> 4) as usize],
            HEX_LOWER[(bytes[1] & 0x0F) as usize],
        ];
        let s = core::str::from_utf8(&encoded).expect("ascii hex");
        assert!(digest::hex_decode_exact::<2>(s, false) == Some(bytes));

        let arbitrary: [u8; 4] = kani::any();
        if let Ok(arb_str) = core::str::from_utf8(&arbitrary)
            && let Some(decoded) = digest::hex_decode_exact::<2>(arb_str, false)
        {
            let reencoded = [
                HEX_LOWER[(decoded[0] >> 4) as usize],
                HEX_LOWER[(decoded[0] & 0x0F) as usize],
                HEX_LOWER[(decoded[1] >> 4) as usize],
                HEX_LOWER[(decoded[1] & 0x0F) as usize],
            ];
            assert!(reencoded == arbitrary);
        }
    }

    #[kani::proof]
    fn proof_dag_framing_and_bloom() {
        // 1. Exhaustive verification of `SRDAG\x00\x01` section offset bounds across all
        // `u32` entry/octopus counts and `usize` Bloom slab sizes.
        let entry_count: u32 = kani::any();
        let extra_u32_count: u32 = kani::any();
        let bloom_slab_len: usize = kani::any();
        if let Some((lookup_off, rows_off, extra_off, bloom_off, body_len)) =
            dag_section_offsets(entry_count, extra_u32_count, bloom_slab_len)
        {
            assert!(lookup_off == DAG_HEADER_SIZE + FANOUT_BYTES);
            assert!(rows_off >= lookup_off);
            assert!(rows_off - lookup_off == (entry_count as usize) * DAG_LOOKUP_SIZE);
            assert!(extra_off >= rows_off);
            assert!(extra_off - rows_off == (entry_count as usize) * DAG_ROW_SIZE);
            assert!(bloom_off >= extra_off + 4);
            assert!(bloom_off - (extra_off + 4) == (extra_u32_count as usize) * 4);
            assert!(body_len >= bloom_off);
            assert!(body_len - bloom_off == bloom_slab_len);
        }

        // 2. Exhaustive verification of Bloom byte sizing and bit/byte indexing across all
        // valid key counts (`0..=DAG_MAX_BLOOM_KEYS`), hash pairs, and probe indices.
        let key_count: usize = kani::any();
        kani::assume(key_count <= DAG_MAX_BLOOM_KEYS);
        let byte_len = bloom_byte_len(key_count);
        if key_count == 0 {
            assert!(byte_len == 0);
        } else {
            assert!(byte_len >= 8 && byte_len <= 640);
            let bit_count = (byte_len * 8) as u32;
            let h1: u32 = kani::any();
            let h2: u32 = kani::any();
            let k_idx: u32 = kani::any();
            kani::assume(k_idx < DAG_BLOOM_HASHES);
            let bit = bloom_bit_index(h1, h2, k_idx, bit_count) as usize;
            assert!((bit >> 3) < byte_len);
            assert!((bit & 7) < 8);
        }
    }
}
