//! How much memory each kind of work needs, and how often it asks for some.
//!
//! This is not a Criterion benchmark: it runs each piece of work once and counts. The counts
//! are nearly the same in every run. The time is there for the sizes that take too long for
//! the other benchmarks, and counting makes it longer.

use std::alloc::{GlobalAlloc, Layout, System};
use std::collections::BTreeMap;
use std::fs;
use std::io::{Read, Write};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Instant;

use livery_strongroom::{
    Algorithm, CollectOptions, CompactOptions, MapKind, MapMutation, NamespaceConfig,
    RefCommitOptions, RefExpect, StoragePolicy, Store, SweepOptions, Value, ViewOptions,
};

mod support;
use support::{KIB, MIB, SPACE, Scratch, fill, new_store, options, random, settle, text};

struct Counting;

static LIVE: AtomicUsize = AtomicUsize::new(0);
static PEAK: AtomicUsize = AtomicUsize::new(0);
static CALLS: AtomicUsize = AtomicUsize::new(0);

#[expect(unsafe_code)]
// SAFETY: Every call goes to `std::alloc::System` with the arguments it came with.
unsafe impl GlobalAlloc for Counting {
    #[expect(unsafe_code)]
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        CALLS.fetch_add(1, Ordering::Relaxed);
        let live = LIVE.fetch_add(layout.size(), Ordering::Relaxed) + layout.size();
        PEAK.fetch_max(live, Ordering::Relaxed);
        // SAFETY: `layout` is the caller's.
        unsafe { System.alloc(layout) }
    }

    #[expect(unsafe_code)]
    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        LIVE.fetch_sub(layout.size(), Ordering::Relaxed);
        // SAFETY: `ptr` came from `System.alloc` with the same `layout`.
        unsafe { System.dealloc(ptr, layout) }
    }
}

#[global_allocator]
static GLOBAL: Counting = Counting;

/// Run `work` and print one line: its name, peak memory, number of allocations and time.
///
/// The memory and the allocations also go to the file that `fm bench` names.
fn measure<T>(name: &str, work: impl FnOnce() -> T) -> T {
    let before = LIVE.load(Ordering::SeqCst);
    PEAK.store(before, Ordering::SeqCst);
    let calls = CALLS.load(Ordering::SeqCst);
    let started = Instant::now();
    let out = work();
    let time = started.elapsed();
    let peak = PEAK.load(Ordering::SeqCst) - before;
    let calls = CALLS.load(Ordering::SeqCst) - calls;
    if let Some(at) = std::env::var_os("WORKSHOP_BENCH_RESULTS") {
        let mut file = fs::File::options()
            .append(true)
            .create(true)
            .open(at)
            .unwrap();
        for (metric, unit, value) in [("memory", "bytes", peak), ("allocations", "count", calls)] {
            let row = serde_json::json!({
                "name": name, "metric": metric, "unit": unit, "value": value
            });
            writeln!(file, "{row}").unwrap();
        }
    }
    println!(
        "{name:<44} {:>10.2} MiB {calls:>10} allocations {:>10.1} ms",
        peak as f64 / MIB as f64,
        time.as_secs_f64() * 1000.0
    );
    out
}

/// A reader of bytes that do not compress, which keeps none of them.
struct Noise {
    left: usize,
    seed: u64,
}

impl Read for Noise {
    fn read(&mut self, buffer: &mut [u8]) -> std::io::Result<usize> {
        let count = buffer.len().min(self.left);
        self.seed += 1;
        buffer[..count].copy_from_slice(&random(count, self.seed));
        self.left -= count;
        Ok(count)
    }
}

fn large_files(scratch: &Scratch) {
    for (name, chunks) in [("whole", None), ("in chunks", Some(4 * MIB as u64))] {
        let mut with = options();
        with.policy = StoragePolicy::new(
            64 * KIB as u64,
            64 * MIB as u64,
            5,
            3,
            NamespaceConfig::default(),
            chunks,
        )
        .unwrap();
        let store = Store::create(scratch.fresh("store"), Algorithm::Sha256, &with).unwrap();
        let folder = scratch.fresh("folder");
        fs::create_dir(&folder).unwrap();
        let mut file = fs::File::create(folder.join("large")).unwrap();
        let mut noise = Noise {
            left: 1024 * MIB,
            seed: 1,
        };
        let mut block = vec![0; MIB];
        while let count @ 1.. = noise.read(&mut block).unwrap() {
            file.write_all(&block[..count]).unwrap();
        }
        drop((file, block));
        let tree = measure(&format!("save a file of 1 GiB, {name}"), || {
            let mut batch = store.batch().unwrap();
            let tree = batch
                .collect(&folder, &mut CollectOptions::default())
                .unwrap();
            batch.commit().unwrap();
            tree.digest
        });
        measure(&format!("place a file of 1 GiB, {name}"), || {
            store
                .view(tree, scratch.fresh("view"), &ViewOptions::default())
                .unwrap();
        });
    }
}

fn many_objects(scratch: &Scratch) {
    let root = scratch.fresh("store");
    let store = new_store(&root);
    let digests = measure("save 100,000 objects of 64 bytes", || {
        fill(&store, 100_000, 64, 1)
    });
    drop(store);
    let store = measure("open a store of 100,000 objects, read one", || {
        let store = Store::open(&root, &options()).unwrap();
        store.get(digests[0]).unwrap();
        store
    });
    measure("read one object of 64 bytes", || {
        store.get(digests[1]).unwrap()
    });
    let data = text(KIB, 1);
    measure("save one object of 1 KiB", || {
        let mut batch = store.batch().unwrap();
        batch.put(&data).unwrap();
        batch.commit().unwrap();
    });
    measure("list 100,000 objects", || store.objects().unwrap().len());
    let mut batch = store.batch().unwrap();
    let entries = (0..100_000_usize)
        .map(|index| {
            (
                format!("{index:08}"),
                Value::Bytes(digests[index].as_bytes().to_vec()),
            )
        })
        .collect::<Vec<_>>();
    let map = measure("build a map of 100,000 keys", || {
        batch.build_map(MapKind::BlobMap, entries).unwrap()
    });
    batch
        .set_ref("all", map, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    batch.commit_refs(SPACE, &RefCommitOptions::new()).unwrap();
    let opened = store.map(map).unwrap();
    measure("read one key of 100,000", || {
        opened.get("00050000").unwrap()
    });
    let half: Vec<_> = (0..50_000)
        .map(|index| MapMutation::remove(format!("{:08}", index * 2)))
        .collect();
    let mut batch = store.batch().unwrap();
    let map = measure("remove 50,000 keys of 100,000", || {
        opened.edit(&mut batch, &half).unwrap()
    });
    batch
        .set_ref("all", map, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    batch.commit_refs(SPACE, &RefCommitOptions::new()).unwrap();
    let live = measure("sweep 50,000 objects of 100,000", || {
        store.sweep(&SweepOptions::new()).unwrap().live_digests
    });
    let mut with = CompactOptions::default();
    with.live_digests = Some(live);
    measure("compact 50,000 objects", || store.compact(&with).unwrap());
}

fn many_files(scratch: &Scratch) {
    let folder = scratch.fresh("folder");
    for part in 0..100 {
        let at = folder.join(format!("part-{part}"));
        fs::create_dir_all(&at).unwrap();
        for file in 0..100 {
            fs::write(at.join(format!("{file}")), text(KIB, part * 100 + file)).unwrap();
        }
    }
    let store = new_store(&scratch.fresh("store"));
    let save = || {
        let mut batch = store.batch().unwrap();
        let tree = batch
            .collect(&folder, &mut CollectOptions::default())
            .unwrap();
        batch.commit().unwrap();
        tree.digest
    };
    settle();
    let tree = measure("save 10,000 files of 1 KiB", save);
    measure("save them again, unchanged", save);
    measure("place 10,000 files of 1 KiB", || {
        store
            .view(tree, scratch.fresh("view"), &ViewOptions::default())
            .unwrap();
    });
}

fn main() {
    // `cargo test --benches` and `cargo bench -- --test` only ask whether this starts.
    if std::env::args().any(|argument| argument == "--test" || argument == "--list") {
        return;
    }
    let scratch = Scratch::new();
    many_objects(&scratch);
    many_files(&scratch);
    large_files(&scratch);
}
