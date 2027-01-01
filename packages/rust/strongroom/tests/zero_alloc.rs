//! Counting `#[global_allocator]` integration test proving zero heap allocations during
//! `TreeRef` and `ProllyNodeRef` construction, sequential cursor iteration, and early-exit
//! lookups.

use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use livery_cbor::Value;
use livery_strongroom::internals::ProllyNodeRef;
use livery_strongroom::{
    Algorithm, EntryKind, MapKind, MemoryTier, Profile, Store, StoreOptions, Tree, TreeEntry,
    TreeRef,
};

struct CountingAlloc;

static ALLOC_COUNT: AtomicUsize = AtomicUsize::new(0);

#[expect(unsafe_code)]
// SAFETY: Thin delegating wrapper over `std::alloc::System` incrementing an atomic counter.
unsafe impl GlobalAlloc for CountingAlloc {
    #[expect(unsafe_code)]
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        ALLOC_COUNT.fetch_add(1, Ordering::Relaxed);
        // SAFETY: Forwards exact `layout` to `System::alloc`.
        unsafe { System.alloc(layout) }
    }

    #[expect(unsafe_code)]
    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        // SAFETY: Forwards exact `(ptr, layout)` allocated by `System::alloc`.
        unsafe { System.dealloc(ptr, layout) }
    }
}

#[global_allocator]
static GLOBAL: CountingAlloc = CountingAlloc;

fn measure_allocs<T>(f: impl FnOnce() -> T) -> (T, usize) {
    let before = ALLOC_COUNT.load(Ordering::SeqCst);
    let out = f();
    let after = ALLOC_COUNT.load(Ordering::SeqCst);
    (out, after - before)
}

#[test]
fn tree_ref_and_prolly_node_ref_perform_zero_heap_allocations() {
    let entries: Vec<TreeEntry> = (0..64u8)
        .map(|i| TreeEntry::blob(format!("file-{i:03}.txt"), u64::from(i), [i; 32]).unwrap())
        .collect();
    let encoded_tree = Tree::new(entries).unwrap().encode().unwrap();

    // Build a multi-level `SRP1` map via `Store` + `WriteBatch::build_map` so both a level-0
    // leaf block and a level >= 1 internal block are exercised strictly through the public API.
    let store = Store::create_in(
        Arc::new(MemoryTier::new()),
        Algorithm::Sha256,
        &StoreOptions::default(),
    )
    .unwrap();
    let mut batch = store.batch().unwrap();
    let prolly_items: Vec<(Vec<u8>, Value)> = (0..600u16)
        .map(|i| {
            (
                format!("key-{i:04}").into_bytes(),
                Value::Bytes(vec![(i & 0xFF) as u8; 48]),
            )
        })
        .collect();
    let root_digest = batch.build_map(MapKind::Generic, prolly_items).unwrap();
    batch.commit().unwrap();

    let encoded_internal = store.get(root_digest).unwrap();
    let root_check = ProllyNodeRef::new(&encoded_internal).unwrap();
    assert!(
        root_check.level() >= 1,
        "expected multi-level SRP1 tree root"
    );
    let first_child = root_check.iter_children().next().unwrap();
    let mut cur_bytes = store
        .get(livery_strongroom::Digest::from_bytes(Algorithm::Sha256, first_child.child).unwrap())
        .unwrap();
    while ProllyNodeRef::new(&cur_bytes).unwrap().level() > 0 {
        let nref = ProllyNodeRef::new(&cur_bytes).unwrap();
        let ch = nref.iter_children().next().unwrap();
        cur_bytes = store
            .get(livery_strongroom::Digest::from_bytes(Algorithm::Sha256, ch.child).unwrap())
            .unwrap();
    }
    let encoded_leaf = cur_bytes;
    let first_leaf_key = ProllyNodeRef::new(&encoded_leaf)
        .unwrap()
        .iter_leaf()
        .next()
        .unwrap()
        .0
        .to_vec();
    store.remove().unwrap();

    // Warm up any one-time lazy statics outside the measured region.
    let _ = TreeRef::new(&encoded_tree, Profile::Portable).unwrap();

    let (tref, tree_new_allocs) =
        measure_allocs(|| TreeRef::new(&encoded_tree, Profile::Portable).unwrap());
    assert_eq!(tree_new_allocs, 0, "TreeRef::new allocated on the heap");

    let (hit, tree_lookup_allocs) = measure_allocs(|| {
        let a = tref.lookup("file-000.txt").unwrap();
        let b = tref.lookup("file-037.txt").unwrap();
        let c = tref.lookup("file-063.txt").unwrap();
        let miss = tref.lookup("file-999.txt");
        assert!(miss.is_none());
        assert_eq!(a.kind(), EntryKind::Blob);
        let count = tref.iter().count();
        assert_eq!(count, 64);
        (a.size(), b.size(), c.size())
    });
    assert_eq!(hit, (0, 37, 63));
    assert_eq!(
        tree_lookup_allocs, 0,
        "TreeRef::lookup or iter allocated on the heap"
    );

    let (leaf_ref, leaf_new_allocs) = measure_allocs(|| ProllyNodeRef::new(&encoded_leaf).unwrap());
    assert_eq!(
        leaf_new_allocs, 0,
        "ProllyNodeRef::new (leaf) allocated on the heap"
    );

    let (leaf_val, leaf_lookup_allocs) = measure_allocs(|| {
        let v = leaf_ref.lookup_leaf(&first_leaf_key).unwrap();
        assert!(leaf_ref.lookup_leaf(b"key-9999").is_none());
        assert!(leaf_ref.iter_leaf().count() >= 1);
        v
    });
    assert!(!leaf_val.is_empty());
    assert_eq!(
        leaf_lookup_allocs, 0,
        "ProllyNodeRef::lookup_leaf or iter_leaf allocated on the heap"
    );

    let (int_ref, int_new_allocs) =
        measure_allocs(|| ProllyNodeRef::new(&encoded_internal).unwrap());
    assert_eq!(
        int_new_allocs, 0,
        "ProllyNodeRef::new (internal) allocated on the heap"
    );

    let (child_hit_len, int_lookup_allocs) = measure_allocs(|| {
        let c = int_ref.lookup_child(&first_leaf_key).unwrap();
        assert!(int_ref.lookup_child(b"key-9999").is_none());
        assert!(int_ref.iter_children().count() >= 2);
        c.max_key.len()
    });
    assert_eq!(child_hit_len, 8);
    assert_eq!(
        int_lookup_allocs, 0,
        "ProllyNodeRef::lookup_child or iter_children allocated on the heap"
    );
}
