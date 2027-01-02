//! What the benchmarks share: folders, test data and stores.

// Every benchmark is a program of its own and uses a part of this.
#![allow(dead_code)]

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use criterion::Criterion;
use livery_strongroom::{
    Algorithm, Digest, DurabilityMode, HistoryMode, MergeMode, MutationMode, Namespace,
    NamespaceConfig, Profile, Store, StoreOptions,
};

pub(crate) const KIB: usize = 1 << 10;
pub(crate) const MIB: usize = 1 << 20;

/// The namespace of the benchmarks that use refs.
pub(crate) const SPACE: &str = "bench";

static NEXT: AtomicU64 = AtomicU64::new(0);

/// A new folder that is deleted at the end.
///
/// It is in the folder that `STRONGROOM_BENCH_DIR` names, so that a run can measure another
/// disk, or else in the temporary folder of the system.
pub(crate) struct Scratch(PathBuf);

impl Scratch {
    pub(crate) fn new() -> Self {
        let parent =
            std::env::var_os("STRONGROOM_BENCH_DIR").map_or_else(std::env::temp_dir, PathBuf::from);
        let id = NEXT.fetch_add(1, Ordering::Relaxed);
        let path = parent.join(format!("strongroom-bench-{}-{id}", std::process::id()));
        fs::create_dir_all(&path).unwrap();
        Self(path)
    }

    pub(crate) fn path(&self) -> &Path {
        &self.0
    }

    /// Return a path in the folder that no earlier call returned.
    pub(crate) fn fresh(&self, name: &str) -> PathBuf {
        self.0
            .join(format!("{name}-{}", NEXT.fetch_add(1, Ordering::Relaxed)))
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        // A placed folder is read-only, and the standard library cannot delete it.
        let _ = livery_os::remove_sealed_all(&self.0);
    }
}

/// Return `len` bytes that do not compress. Another `seed` gives other bytes.
pub(crate) fn random(len: usize, seed: u64) -> Vec<u8> {
    let mut state = seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1;
    let mut out = Vec::with_capacity(len + 8);
    while out.len() < len {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        out.extend_from_slice(&state.to_le_bytes());
    }
    out.truncate(len);
    out
}

/// Return `len` bytes of text that compresses about as well as source code.
pub(crate) fn text(len: usize, seed: u64) -> Vec<u8> {
    const WORDS: [&str; 16] = [
        "store", "digest", "let", "return", "self", "Result", "path", "match", "file", "tree",
        "if", "None", "batch", "error", "index", "pub fn",
    ];
    let mut out = Vec::with_capacity(len + 32);
    for (line, noise) in random(len, seed).chunks(8).enumerate() {
        for byte in noise {
            out.extend_from_slice(WORDS[usize::from(byte % 16)].as_bytes());
            out.push(b' ');
        }
        out.extend_from_slice(format!("{line}\n").as_bytes());
        if out.len() >= len {
            break;
        }
    }
    out.truncate(len);
    out
}

/// Return the settings of most benchmarks: nothing is flushed to the disk.
///
/// A flush takes the same few milliseconds whatever the crate does. `objects.rs` measures it
/// on its own.
pub(crate) fn options() -> StoreOptions {
    let config = NamespaceConfig::new(
        MutationMode::Volatile,
        MergeMode::Lww,
        HistoryMode::None,
        None,
        DurabilityMode::Os,
        Profile::Portable,
        Vec::new(),
    )
    .unwrap();
    let mut options = StoreOptions::default();
    options.durability = Some(DurabilityMode::Os);
    options.namespaces = vec![Namespace::new(SPACE, config).unwrap()];
    options
}

pub(crate) fn new_store(at: &Path) -> Store {
    Store::create(at, Algorithm::Sha256, &options()).unwrap()
}

/// Save `count` objects of `size` bytes in one batch.
pub(crate) fn fill(store: &Store, count: usize, size: usize, seed: u64) -> Vec<Digest> {
    let bytes = random(count * size + count, seed);
    let mut batch = store.batch().unwrap();
    let digests = (0..count)
        .map(|index| {
            let at = index * size;
            let mut object = bytes[at..at + size].to_vec();
            let stamp = (index as u64).to_le_bytes();
            let stamped = stamp.len().min(size);
            object[..stamped].copy_from_slice(&stamp[..stamped]);
            batch.put(&object).unwrap()
        })
        .collect();
    batch.commit().unwrap();
    digests
}

/// Wait until the store can tell from their times that the files of a new folder are unchanged.
///
/// It reads a file again when the file changed less than two seconds before the save.
pub(crate) fn settle() {
    std::thread::sleep(Duration::from_millis(2_100));
}

/// The settings for work that reads and writes files: fewer repetitions than usual, because
/// one of them takes milliseconds.
pub(crate) fn slow() -> Criterion {
    Criterion::default()
        .sample_size(10)
        .warm_up_time(Duration::from_millis(300))
        .measurement_time(Duration::from_secs(2))
}

/// The settings for short work in memory.
pub(crate) fn quick() -> Criterion {
    Criterion::default()
        .sample_size(30)
        .warm_up_time(Duration::from_millis(300))
        .measurement_time(Duration::from_secs(1))
}
