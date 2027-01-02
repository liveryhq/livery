//! Several threads, or several programs, that use one store at the same time.
//!
//! Each of them does the same amount of work, so the time stays the same as long as they do
//! not wait for each other and there is a processor for each.

use std::path::Path;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use criterion::{BatchSize, BenchmarkId, Criterion, Throughput, criterion_group};
use livery_strongroom::{Digest, Store};

mod support;
use support::{KIB, Scratch, fill, new_store, options, random, slow};

const WORKERS: [usize; 5] = [1, 2, 4, 8, 16];
const OBJECTS: usize = 200;

fn read(store: &Store, digests: &[Digest]) {
    for digest in digests {
        store.get(*digest).unwrap();
    }
}

/// Save 200 objects in batches of 50.
fn write(store: &Store, seed: u64) {
    for part in 0..OBJECTS / 50 {
        let mut batch = store.batch().unwrap();
        for index in 0..50 {
            let data = random(4 * KIB, seed + (part * 50 + index) as u64);
            batch.put(&data).unwrap();
        }
        batch.commit().unwrap();
    }
}

fn threads(c: &mut Criterion) {
    let mut group = c.benchmark_group("threads");
    let scratch = Scratch::new();
    let store = new_store(&scratch.fresh("store"));
    let digests = fill(&store, OBJECTS, 4 * KIB, 1);
    let mut seed = 1_000_000;
    for workers in WORKERS {
        group.throughput(Throughput::Elements((workers * OBJECTS) as u64));
        group.bench_function(BenchmarkId::new("read-200-objects", workers), |b| {
            b.iter(|| {
                thread::scope(|scope| {
                    for _ in 0..workers {
                        scope.spawn(|| read(&store, &digests));
                    }
                });
            });
        });
        group.bench_function(BenchmarkId::new("write-200-objects", workers), |b| {
            b.iter_batched(
                || new_store(&scratch.fresh("written")),
                |store| {
                    seed += 1_000_000;
                    thread::scope(|scope| {
                        for worker in 0..workers {
                            let store = &store;
                            let seed = seed + (worker * OBJECTS) as u64;
                            scope.spawn(move || write(store, seed));
                        }
                    });
                    store
                },
                BatchSize::PerIteration,
            );
        });
    }
    group.finish();
}

/// The name of the setting that makes this program a worker of `programs`.
const WORKER: &str = "STRONGROOM_BENCH_WORKER";

/// Run `workers` copies of this program, which each write 200 objects.
fn run_programs(store: &Path, workers: usize, seed: u64) {
    let programs: Vec<_> = (0..workers)
        .map(|worker| {
            Command::new(std::env::current_exe().unwrap())
                .env(WORKER, store)
                .arg((seed + (worker * OBJECTS) as u64).to_string())
                .stdout(Stdio::null())
                .spawn()
                .unwrap()
        })
        .collect();
    for mut program in programs {
        assert!(program.wait().unwrap().success());
    }
}

fn programs(c: &mut Criterion) {
    let mut group = c.benchmark_group("programs");
    let scratch = Scratch::new();
    let mut seed = 1_000_000_000;
    for workers in WORKERS {
        group.throughput(Throughput::Elements((workers * OBJECTS) as u64));
        group.bench_function(BenchmarkId::new("write-200-objects", workers), |b| {
            b.iter_custom(|times| {
                let mut total = Duration::ZERO;
                for _ in 0..times {
                    let root = scratch.fresh("store");
                    drop(new_store(&root));
                    seed += 1_000_000;
                    let started = Instant::now();
                    run_programs(&root, workers, seed);
                    total += started.elapsed();
                }
                total
            });
        });
    }
    group.finish();
}

criterion_group! {
    name = benches;
    config = slow();
    targets = threads, programs
}

fn main() {
    if let Some(root) = std::env::var_os(WORKER) {
        let store = Store::open(root, &options()).unwrap();
        let seed = std::env::args().nth(1).unwrap().parse().unwrap();
        write(&store, seed);
        return;
    }
    benches();
    Criterion::default().configure_from_args().final_summary();
}
