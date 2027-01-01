//! Unit tests for the limits on work and memory that bytes from another machine can cause.

use std::cell::{Cell, RefCell};
use std::collections::BTreeMap;
use std::sync::Arc;

use super::*;
use crate::compression::{
    DictCache, check_zstd_frame_window, decompress_zstd_dict_pure_bounded,
    decompress_zstd_pure_bounded,
};
use crate::digest::hex_encode;

const SHA: Algorithm = Algorithm::Sha256;

fn sha(data: &[u8]) -> [u8; DIGEST_SIZE] {
    compute_digest_bytes(data, SHA).unwrap()
}

/// Bytes that differ for every `seed` and compress well.
fn block(seed: u8, len: usize) -> Vec<u8> {
    let mut out = vec![seed; len];
    out[0] = !seed;
    out
}

fn whole(data: &[u8]) -> PackInputEntry {
    let payload = compress_zstd(data, 1).unwrap();
    let len = data.len() as u64;
    PackInputEntry::new(sha(data), payload, len, 0, Encoding::Zstd, None, 0).unwrap()
}

fn delta(data: &[u8], base: &[u8]) -> PackInputEntry {
    let payload = compress_zstd_delta(data, base, 1).unwrap();
    let len = data.len() as u64;
    let base = Some(sha(base));
    PackInputEntry::new(sha(data), payload, len, 0, Encoding::ZstdDelta, base, 0).unwrap()
}

#[test]
fn external_bases_are_read_one_at_a_time() {
    let bases: BTreeMap<_, _> = (0..5u8)
        .map(|i| block(i, 1000))
        .map(|b| (sha(&b), b))
        .collect();
    let mut entries = Vec::new();
    for (i, base) in bases.values().enumerate() {
        entries.push(delta(format!("{i} first").as_bytes(), base));
    }
    for (i, base) in bases.values().enumerate() {
        entries.push(delta(format!("{i} second").as_bytes(), base));
    }
    let (pack, _, _) = build_wire_pack_with_rows(&entries, PACK_FLAG_THIN, SHA).unwrap();

    let log: RefCell<Vec<String>> = RefCell::default();
    let mut resolver = |digest: &[u8; DIGEST_SIZE]| {
        log.borrow_mut().push("read".to_owned());
        Ok(bases[digest].clone())
    };
    let summary = stream_wire_pack(&pack, SHA, 1 << 20, Some(&mut resolver), |entry| {
        log.borrow_mut()
            .push(String::from_utf8(entry.plain.clone()).unwrap());
        Ok(())
    })
    .unwrap();
    assert_eq!(summary.peak_base_bytes, 1000);
    let expected: Vec<String> = (0..5)
        .flat_map(|i| {
            [
                "read".to_owned(),
                format!("{i} first"),
                format!("{i} second"),
            ]
        })
        .collect();
    assert_eq!(*log.borrow(), expected);
}

#[test]
fn an_external_base_that_only_another_external_base_produces_still_resolves() {
    let outer = block(1, 100);
    let inner = block(2, 100);
    let last = block(3, 100);
    // `last` comes first, and its base is in the pack behind a base that is not.
    let entries = [delta(&last, &inner), delta(&inner, &outer)];
    let (pack, _, _) = build_wire_pack_with_rows(&entries, PACK_FLAG_THIN, SHA).unwrap();
    let missing = |digest: &[u8; DIGEST_SIZE]| StoreError::MissingObject {
        message: hex_encode(digest),
    };
    let mut knows_outer = |digest: &[u8; DIGEST_SIZE]| {
        if digest == &sha(&outer) {
            Ok(outer.clone())
        } else {
            Err(missing(digest))
        }
    };
    let decoded = decode_wire_pack(&pack, SHA, Some(&mut knows_outer)).unwrap();
    assert_eq!(decoded.entries.len(), 2);

    let mut knows_none = |digest: &[u8; DIGEST_SIZE]| Err(missing(digest));
    let err = decode_wire_pack(&pack, SHA, Some(&mut knows_none))
        .err()
        .unwrap();
    assert_eq!(err.code(), "object_missing");
}

#[test]
fn bases_dropped_for_the_memory_budget_are_decoded_again() {
    const SIZE: usize = 12 * 1024;
    const CHAIN: u8 = 12;
    const BUDGET: usize = 64 * 1024;
    // Each block is the base of the next one and, later in the pack, of a small entry.
    let blocks: Vec<Vec<u8>> = (0..CHAIN).map(|i| block(i, SIZE)).collect();
    let mut entries = vec![whole(&blocks[0])];
    for pair in blocks.windows(2) {
        entries.push(delta(&pair[1], &pair[0]));
    }
    for (i, base) in blocks.iter().enumerate() {
        entries.push(delta(format!("leaf {i}").as_bytes(), base));
    }
    let (pack, _, _) = build_wire_pack_with_rows(&entries, 0, SHA).unwrap();
    let count = Cell::new(0);
    let summary = stream_wire_pack_retaining(&pack, SHA, SIZE as u64, BUDGET, None, |_| {
        count.set(count.get() + 1);
        Ok(())
    })
    .unwrap();
    assert_eq!(count.get(), 2 * usize::from(CHAIN));
    assert!(summary.peak_base_bytes > SIZE);
    assert!(summary.peak_base_bytes <= BUDGET + SIZE);
    assert!(blocks.len() * SIZE > BUDGET + SIZE);
}

#[test]
fn index_rebuild_uses_the_limit_it_is_given() {
    let (pack, idx, _) = build_pack_and_idx(&[whole(&block(1, 1000))], SHA).unwrap();
    assert_eq!(
        rebuild_idx_from_pack(&pack, SHA, 999).unwrap_err().code(),
        "out_of_range"
    );
    assert_eq!(rebuild_idx_from_pack(&pack, SHA, 1000).unwrap(), idx);
}

#[test]
fn delta_pairs_are_cut_without_recursion_at_cycles_and_at_the_depth_limit() {
    let id = |n: u32| {
        let mut d = [0u8; DIGEST_SIZE];
        d[..4].copy_from_slice(&n.to_be_bytes());
        d
    };
    // 1 -> 2 -> 3 -> 1 is a cycle, 9 leads into it, and 5 names itself.
    let pairs = BTreeMap::from([
        (id(1), id(2)),
        (id(2), id(3)),
        (id(3), id(1)),
        (id(5), id(5)),
        (id(9), id(1)),
    ]);
    assert_eq!(
        sanitize_delta_pairs(&pairs, 16),
        BTreeMap::from([(id(1), id(2)), (id(2), id(3)), (id(9), id(1))])
    );

    std::thread::Builder::new()
        .stack_size(256 * 1024)
        .spawn(move || {
            const LEN: u32 = 200_000;
            let chain: BTreeMap<_, _> = (0..LEN).map(|n| (id(n), id(n + 1))).collect();
            let kept = sanitize_delta_pairs(&chain, 15);
            // One object in sixteen is stored whole.
            assert_eq!(kept.len(), (LEN - LEN / 16) as usize);
            let longest = (0..1000)
                .map(|n| std::iter::successors(Some(id(n)), |d| kept.get(d).copied()).count() - 1)
                .max();
            assert_eq!(longest, Some(15));
        })
        .unwrap()
        .join()
        .unwrap();
}

#[test]
fn compiled_dictionary_cache_drops_the_dictionary_used_longest_ago() {
    let mut cache: DictCache<u32, u32> = DictCache::new();
    for key in 0..32 {
        cache.insert(key, Arc::new(key), 1);
    }
    assert_eq!(cache.get(&0).as_deref(), Some(&0));
    cache.insert(32, Arc::new(32), 1);
    assert_eq!(cache.len(), 32);
    assert!(cache.get(&1).is_none());
    assert!(cache.get(&0).is_some());

    // The byte limit drops as many as it needs, and a value above it is not kept.
    cache.insert(33, Arc::new(33), 16 * 1024 * 1024);
    assert_eq!((cache.len(), cache.bytes()), (1, 16 * 1024 * 1024));
    cache.insert(34, Arc::new(34), 16 * 1024 * 1024 + 1);
    assert!(cache.get(&34).is_none());
    assert!(cache.get(&33).is_some());
}

#[test]
fn frames_of_every_level_open_in_the_pure_decoder() {
    let data: Vec<u8> = (0..100_000u32)
        .flat_map(|i| i.wrapping_mul(0x9E37_79B9).to_be_bytes())
        .collect();
    let dict = b"a dictionary of raw content that the entries start with".repeat(4);
    for level in [1, 3, 19, 20, 21, 22] {
        let frame = compress_zstd(&data, level).unwrap();
        assert!(decompress_zstd_pure_bounded(&frame, data.len()).unwrap() == data);
        let frame = compress_zstd_dict(&data, &dict, level).unwrap();
        assert!(decompress_zstd_dict_pure_bounded(&frame, &dict, data.len()).unwrap() == data);
        assert!(decompress_zstd_dict(&frame, &dict).unwrap() == data);
    }
    // Content above 16 MiB is where the default window of level 20 and up is too large.
    let large = vec![7u8; 33 * 1024 * 1024];
    for level in [20, 22] {
        let frame = compress_zstd(&large, level).unwrap();
        check_zstd_frame_window(&frame, MAX_DELTA_WINDOW_BYTES).unwrap();
        let frame = compress_zstd_dict(&large, &dict, level).unwrap();
        check_zstd_frame_window(&frame, MAX_DELTA_WINDOW_BYTES).unwrap();
    }
}

#[test]
fn pure_decoder_applies_a_formatted_dictionary_that_the_frame_does_not_name() {
    let samples: Vec<Vec<u8>> = (0..64)
        .map(|i| {
            format!("{{\"record\":{i},\"kind\":\"entry\",\"shared\":\"abcdef\"}}").into_bytes()
        })
        .collect();
    let mut dict = train_dictionary(&samples, 2048).unwrap();
    // A formatted dictionary with id 0 leaves no id in the frame.
    dict[4..8].fill(0);
    let frame = compress_zstd_dict(&samples[3], &dict, 3).unwrap();
    assert_eq!(zstd_safe::get_dict_id_from_frame(&frame), None);
    assert_eq!(
        decompress_zstd_dict_pure_bounded(&frame, &dict, 1000).unwrap(),
        samples[3]
    );
    assert_eq!(decompress_zstd_dict(&frame, &dict).unwrap(), samples[3]);
}

#[test]
fn path_filter_diff_stops_reading_at_its_key_limit() {
    // A version that adds 200 directories of 100 files each.
    let tier = Arc::new(FakeTier::new(TierCapabilities::default()));
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.policy = StoragePolicy::new(1, 16_384, 5, 3, NamespaceConfig::default(), None).unwrap();
    let store = Store::create_in(tier.clone() as Arc<dyn Tier>, SHA, &opts).unwrap();
    let mut batch = store.batch().unwrap();
    let blob = *batch.put(b"x").unwrap().as_bytes();
    let empty = *batch
        .put_tree(&Tree::new(vec![]).unwrap())
        .unwrap()
        .as_bytes();
    let dirs = (0..200)
        .map(|d| {
            let files = (0..100)
                .map(|f| TreeEntry::blob(format!("{d}-{f:02}"), 1, blob).unwrap())
                .collect();
            let tree = batch.put_tree(&Tree::new(files).unwrap()).unwrap();
            TreeEntry::sized(EntryKind::Tree, format!("d{d:03}"), 0, *tree.as_bytes()).unwrap()
        })
        .collect();
    let full = *batch
        .put_tree(&Tree::new(dirs).unwrap())
        .unwrap()
        .as_bytes();
    let version =
        |tree, parents| Version::new(tree, parents, BTreeMap::new(), None, vec![]).unwrap();
    let first = batch.put_version(&version(empty, vec![])).unwrap();
    batch.commit().unwrap();
    let second = version(full, vec![*first.as_bytes()]);
    let mut batch = store.batch().unwrap();
    let second = batch.put_version(&second).unwrap();
    let before = tier.stats();
    batch.commit().unwrap();
    let after = tier.stats();
    let reads = (after.gets + after.range_gets) - (before.gets + before.range_gets);
    assert!(reads < 100, "{reads} reads for 200 directories");
    assert!(store.first_parent_may_touch(second, "nowhere").unwrap());
}

#[test]
fn the_tree_depth_limit_is_inclusive() {
    check_tree_depth(MAX_TREE_DEPTH).unwrap();
    assert_eq!(
        check_tree_depth(MAX_TREE_DEPTH + 1).unwrap_err().code(),
        "max_depth"
    );
}
