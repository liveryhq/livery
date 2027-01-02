//! Counts heap bytes to prove that storing and compacting a file does not take memory for the
//! whole file.

#![cfg(feature = "fs")]

use std::alloc::{GlobalAlloc, Layout, System};
use std::fs;
use std::sync::atomic::{AtomicUsize, Ordering};

use livery_strongroom::{
    Algorithm, CollectOptions, CompactOptions, DurabilityMode, FillPolicy, FolderSource,
    NamespaceConfig, Source, StoragePolicy, Store, StoreOptions, SweepOptions, ViewOptions,
};

struct PeakAlloc;

static LIVE: AtomicUsize = AtomicUsize::new(0);
static PEAK: AtomicUsize = AtomicUsize::new(0);

#[expect(unsafe_code)]
// SAFETY: Thin delegating wrapper over `std::alloc::System` that counts live bytes.
unsafe impl GlobalAlloc for PeakAlloc {
    #[expect(unsafe_code)]
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let live = LIVE.fetch_add(layout.size(), Ordering::Relaxed) + layout.size();
        PEAK.fetch_max(live, Ordering::Relaxed);
        // SAFETY: Forwards exact `layout` to `System::alloc`.
        unsafe { System.alloc(layout) }
    }

    #[expect(unsafe_code)]
    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        LIVE.fetch_sub(layout.size(), Ordering::Relaxed);
        // SAFETY: Forwards exact `(ptr, layout)` allocated by `System::alloc`.
        unsafe { System.dealloc(ptr, layout) }
    }
}

#[global_allocator]
static GLOBAL: PeakAlloc = PeakAlloc;

const MIB: usize = 1 << 20;

/// Return the most heap bytes that `work` had at once, above those before it.
fn peak_of(work: impl FnOnce()) -> usize {
    let before = LIVE.load(Ordering::SeqCst);
    PEAK.store(before, Ordering::SeqCst);
    work();
    PEAK.load(Ordering::SeqCst) - before
}

#[test]
fn a_large_file_takes_memory_for_a_pack_or_two() {
    let dir = std::env::temp_dir().join(format!("livery-sr-memory-{}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    let source = dir.join("source");
    fs::create_dir_all(&source).unwrap();
    let mut state = 1u64;
    let data: Vec<u8> = (0..4 * MIB)
        .flat_map(|_| {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state.to_le_bytes()
        })
        .collect();
    fs::write(source.join("large.bin"), &data).unwrap();
    let file_size = data.len();
    drop(data);

    let target = 2 * MIB;
    let mut options = StoreOptions::default();
    options.durability = Some(DurabilityMode::Os);
    options.policy = StoragePolicy::new(
        65_536,
        target as u64,
        5,
        3,
        NamespaceConfig::default(),
        Some(MIB as u64),
    )
    .unwrap();
    let store = Store::create(dir.join("store"), Algorithm::Sha256, &options).unwrap();
    let store_it = || {
        let mut batch = store.batch().unwrap();
        let mut collect = CollectOptions::new();
        collect.use_stat_cache = false;
        batch.collect(&source, &mut collect).unwrap();
        batch.commit().unwrap();
    };
    // One pack, and 3 MiB for the chunker, a write buffer and the index. The second run
    // finds every chunk already stored.
    for run in ["new", "stored"] {
        let peak = peak_of(store_it);
        assert!(
            peak < target + 3 * MIB,
            "{run}: {peak} bytes for a file of {file_size}"
        );
    }
    // Every pack has the chunks of the first version, which nothing needs now.
    let file = source.join("large.bin");
    let mut data = fs::read(&file).unwrap();
    for at in (0..data.len()).step_by(MIB) {
        data[at] ^= 1;
    }
    fs::write(&file, &data).unwrap();
    drop(data);
    let mut batch = store.batch().unwrap();
    let mut collect = CollectOptions::new();
    collect.use_stat_cache = false;
    let tree = batch.collect(&source, &mut collect).unwrap().digest;
    batch.commit().unwrap();
    let mut sweep = SweepOptions::default();
    sweep.extra_roots = vec![tree];
    let mut compact = CompactOptions::default();
    compact.live_digests = Some(store.sweep(&sweep).unwrap().live_digests);
    compact.cutoff_ns = Some(i128::MAX);
    let mut rewritten = false;
    let peak = peak_of(|| {
        let report = store.compact(&compact).unwrap();
        rewritten = report.bytes_after < report.bytes_before;
    });
    assert!(rewritten);
    // The pack it reads, the pack it makes, and the same 3 MiB.
    assert!(
        peak < 2 * target + 3 * MIB,
        "compact: {peak} bytes for a file of {file_size}"
    );

    store.write_listing("listing.cbor", true).unwrap();
    options.sources = vec![Source::Folder(FolderSource::new(
        store.root(),
        FillPolicy::Copy,
    ))];
    let far = Store::create(dir.join("far"), Algorithm::Sha256, &options).unwrap();
    let peak = peak_of(|| {
        far.view(tree, dir.join("view"), &ViewOptions::default())
            .unwrap();
    });
    // Each of four workers has a part of a pack, and the packs are as large as above. One more
    // pack is about to be saved.
    assert!(
        peak < 7 * target,
        "checkout: {peak} bytes for a file of {file_size}"
    );
    drop(far);
    drop(store);
    livery_os::remove_sealed_all(&dir).unwrap();
}
