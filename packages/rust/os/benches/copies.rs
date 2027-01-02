//! What it takes to have a file a second time: [`clone_file`] in each mode, a hard link, and
//! a plain copy, for a small, a middle and a large file.
//!
//! The name of a `clone_file` result says what the file system made: a clone, a hard link or
//! a copy. `LIVERY_OS_BENCH_DIR` names a folder on the disk to measure. Without it the
//! temporary folder of the system is used.
//!
//! The 1 MiB file has a whole number of the disk's clusters, and the one with 4 bytes more
//! does not. A clone covers whole clusters only, so the second needs one more step.
//!
//! When `WORKSHOP_BENCH_DISK` names the file of a virtual disk, each way also reports how
//! much that file grows for a new file, and how long the ones took that made it grow. What
//! is written without a flush can make it grow later, while another file is made.
//!
//! `set-length` is the time to give an empty file its final size. Cloning on ReFS starts
//! with that step, so it must not take longer for a larger file.

use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use criterion::{BatchSize, BenchmarkId, Criterion, criterion_group, criterion_main};
use livery_os::{CloneMode, clone_file, remove_sealed_all};

const SIZES: [(&str, usize); 5] = [
    ("70-KB", 70_000),
    ("1-MiB", 1 << 20),
    ("1-MiB-and-4", (1 << 20) + 4),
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

/// How many files each way makes to see how much the virtual disk grows.
const GROWTH_FILES: usize = 12;

/// Append one result to the file that `WORKSHOP_BENCH_RESULTS` names.
fn report(name: &str, metric: &str, unit: &str, mut values: Vec<u64>) {
    let Some(at) = std::env::var_os("WORKSHOP_BENCH_RESULTS") else {
        return;
    };
    values.sort_unstable();
    let (Some(low), Some(high)) = (values.first(), values.last()) else {
        return;
    };
    let mut file = File::options().create(true).append(true).open(at).unwrap();
    writeln!(
        file,
        "{{\"name\": \"{name}\", \"metric\": \"{metric}\", \"unit\": \"{unit}\", \
         \"value\": {}, \"low\": {low}, \"high\": {high}, \"samples\": {}}}",
        values[values.len() / 2],
        values.len()
    )
    .unwrap();
}

/// Make files in one way, and report how much the virtual disk grew for each.
///
/// The files stay until the end, because a deleted file leaves blocks that the next one
/// can use.
fn growth(scratch: &mut Scratch, name: &str, make: impl Fn(&Path)) {
    let Some(disk) = std::env::var_os("WORKSHOP_BENCH_DISK").map(PathBuf::from) else {
        return;
    };
    let size = || fs::metadata(&disk).unwrap().len();
    let (mut grown, mut with, mut without) = (Vec::new(), Vec::new(), Vec::new());
    let mut made = Vec::new();
    for _ in 0..GROWTH_FILES {
        let at = Made(scratch.fresh());
        let (before, start) = (size(), Instant::now());
        make(&at.0);
        let took = u64::try_from(start.elapsed().as_nanos()).unwrap();
        let more = size().saturating_sub(before);
        grown.push(more);
        if more > 0 { &mut with } else { &mut without }.push(took);
        made.push(at);
    }
    report(name, "disk growth", "bytes", grown);
    report(name, "time when the disk grew", "ns", with);
    report(name, "time when it did not", "ns", without);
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
        let write = |at: &Path, flushed: bool| {
            let mut file = File::create(at).unwrap();
            file.write_all(&bytes).unwrap();
            if flushed {
                file.sync_all().unwrap();
            }
        };

        for mode in [CloneMode::ReadOnly, CloneMode::Writable] {
            let first = Made(scratch.fresh());
            let made = clone_file(&source, &first.0, mode).unwrap();
            drop(first);
            let way = format!("clone_file-{mode}-{made}");
            growth(&mut scratch, &format!("second-file/{way}/{name}"), |at| {
                clone_file(&source, at, mode).unwrap();
            });
            group.bench_function(BenchmarkId::new(way, name), |b| {
                b.iter_batched(
                    || Made(scratch.fresh()),
                    |at| {
                        clone_file(&source, &at.0, mode).unwrap();
                        at
                    },
                    BatchSize::PerIteration,
                );
            });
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
            growth(&mut scratch, &format!("second-file/{way}/{name}"), |at| {
                write(at, flushed);
            });
            group.bench_function(BenchmarkId::new(way, name), |b| {
                b.iter_batched(
                    || Made(scratch.fresh()),
                    |at| {
                        write(&at.0, flushed);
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
