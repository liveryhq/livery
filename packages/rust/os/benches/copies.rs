//! What it takes to have a file a second time: [`clone_file`] in each mode, a hard link, and
//! a plain copy, for a small, a middle and a large file.
//!
//! The name of a `clone_file` result says what the file system made: a clone, a hard link or
//! a copy. `LIVERY_OS_BENCH_DIR` names a folder on the disk to measure. Without it the
//! temporary folder of the system is used.
//!
//! `set-length` is the time to give an empty file its final size. Cloning on ReFS starts
//! with that step, so it must not take longer for a larger file.

use std::fs::{self, File};
use std::io::Write;
use std::path::PathBuf;
use std::time::Duration;

use criterion::{BatchSize, BenchmarkId, Criterion, criterion_group, criterion_main};
use livery_os::{CloneMode, clone_file, remove_sealed_all};

const SIZES: [(&str, usize); 3] = [
    ("70-KB", 70_000),
    ("5-MB", 5_000_000),
    ("60-MB", 60_000_000),
];

/// A folder that is deleted at the end.
struct Scratch {
    root: PathBuf,
    next: u64,
}

impl Scratch {
    fn new() -> Self {
        let parent =
            std::env::var_os("LIVERY_OS_BENCH_DIR").map_or_else(std::env::temp_dir, PathBuf::from);
        let root = parent.join(format!("livery-os-bench-{}", std::process::id()));
        fs::create_dir_all(&root).unwrap();
        Self { root, next: 0 }
    }

    /// Return a path that no earlier call returned.
    fn fresh(&mut self) -> PathBuf {
        self.next += 1;
        self.root.join(format!("file-{}", self.next))
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.root);
    }
}

/// A file that is deleted after the measurement, so that the copies do not fill the disk.
struct Made(PathBuf);

impl Drop for Made {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.0);
    }
}

fn copies(c: &mut Criterion) {
    let mut scratch = Scratch::new();
    let mut group = c.benchmark_group("second-file");
    for (name, size) in SIZES {
        let source = scratch.fresh();
        let bytes: Vec<u8> = (0..size).map(|at| (at * 31 % 251) as u8).collect();
        let mut file = File::create(&source).unwrap();
        file.write_all(&bytes).unwrap();
        file.sync_all().unwrap();
        drop(file);

        for mode in [CloneMode::ReadOnly, CloneMode::Writable] {
            let first = Made(scratch.fresh());
            let made = clone_file(&source, &first.0, mode).unwrap();
            drop(first);
            group.bench_function(
                BenchmarkId::new(format!("clone_file-{mode}-{made}"), name),
                |b| {
                    b.iter_batched(
                        || Made(scratch.fresh()),
                        |at| {
                            clone_file(&source, &at.0, mode).unwrap();
                            at
                        },
                        BatchSize::PerIteration,
                    );
                },
            );
        }
        group.bench_function(BenchmarkId::new("hard-link", name), |b| {
            b.iter_batched(
                || Made(scratch.fresh()),
                |at| {
                    fs::hard_link(&source, &at.0).unwrap();
                    at
                },
                BatchSize::PerIteration,
            );
        });
        for flushed in [false, true] {
            let way = if flushed { "write-and-flush" } else { "write" };
            group.bench_function(BenchmarkId::new(way, name), |b| {
                b.iter_batched(
                    || Made(scratch.fresh()),
                    |at| {
                        let mut file = File::create(&at.0).unwrap();
                        file.write_all(&bytes).unwrap();
                        if flushed {
                            file.sync_all().unwrap();
                        }
                        at
                    },
                    BatchSize::PerIteration,
                );
            });
        }
        group.bench_function(BenchmarkId::new("set-length", name), |b| {
            b.iter_batched(
                || {
                    let at = Made(scratch.fresh());
                    (File::create(&at.0).unwrap(), at)
                },
                |(file, at)| {
                    file.set_len(size as u64).unwrap();
                    (file, at)
                },
                BatchSize::PerIteration,
            );
        });
    }
    group.finish();
}

criterion_group! {
    name = benches;
    config = Criterion::default()
        .sample_size(20)
        .warm_up_time(Duration::from_millis(300))
        .measurement_time(Duration::from_secs(2));
    targets = copies
}
criterion_main!(benches);
