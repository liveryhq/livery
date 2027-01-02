//! Saving a folder, writing it somewhere else, and looking for changes.
//!
//! The name of each way to place a folder says how the files get there: as a clone or a hard
//! link where the file system has those, and as a copy otherwise. Files in packs are always
//! written out.

use std::fs;
use std::path::{Path, PathBuf};

use criterion::{BatchSize, BenchmarkId, Criterion, Throughput, criterion_group, criterion_main};
use livery_strongroom::{CollectOptions, Digest, StatusOptions, Store, View, ViewOptions};

mod support;
use support::{KIB, MIB, Scratch, new_store, random, settle, slow, text};

/// Make one of the folders and return its path and its size.
fn folder(scratch: &Scratch, kind: &str) -> (PathBuf, usize) {
    let root = scratch.fresh(kind);
    let (folders, files, size) = match kind {
        "2000-small" => (100, 20, 2 * KIB),
        "8-large" => (1, 8, 16 * MIB),
        "deep" => (40, 2, 2 * KIB),
        _ => unreachable!("no folder {kind}"),
    };
    let mut at = root.clone();
    for index in 0..folders {
        at = if kind == "deep" {
            at.join("down")
        } else {
            root.join(format!("part-{index}"))
        };
        fs::create_dir_all(&at).unwrap();
        for file in 0..files {
            let seed = (index * files + file) as u64;
            let data = if size > MIB {
                random(size, seed)
            } else {
                text(size, seed)
            };
            fs::write(at.join(format!("file-{file}")), data).unwrap();
        }
    }
    (root, folders * files * size)
}

const KINDS: [&str; 3] = ["2000-small", "8-large", "deep"];

fn save(store: &Store, from: &Path) -> Digest {
    let mut batch = store.batch().unwrap();
    let tree = batch.collect(from, &mut CollectOptions::default()).unwrap();
    batch.commit().unwrap();
    tree.digest
}

fn saving(c: &mut Criterion) {
    let mut group = c.benchmark_group("save-folder");
    for kind in KINDS {
        let scratch = Scratch::new();
        let (from, size) = folder(&scratch, kind);
        group.throughput(Throughput::Bytes(size as u64));
        group.bench_function(BenchmarkId::new("new", kind), |b| {
            b.iter_batched(
                || new_store(&scratch.fresh("store")),
                |store| save(&store, &from),
                BatchSize::PerIteration,
            );
        });
        let store = new_store(&scratch.fresh("store"));
        settle();
        save(&store, &from);
        group.bench_function(BenchmarkId::new("unchanged", kind), |b| {
            b.iter(|| save(&store, &from));
        });
        let mut edit = 0_u32;
        group.bench_function(BenchmarkId::new("one-file-changed", kind), |b| {
            b.iter_batched(
                || {
                    edit += 1;
                    let first = if kind == "deep" { "down" } else { "part-0" };
                    fs::write(from.join(first).join("file-0"), edit.to_le_bytes()).unwrap();
                },
                |()| save(&store, &from),
                BatchSize::PerIteration,
            );
        });
    }
    group.finish();
}

fn placing(c: &mut Criterion) {
    let mut group = c.benchmark_group("place-folder");
    for kind in KINDS {
        let scratch = Scratch::new();
        let (from, size) = folder(&scratch, kind);
        let store = new_store(&scratch.fresh("store"));
        let tree = save(&store, &from);
        group.throughput(Throughput::Bytes(size as u64));
        for writable in [false, true] {
            let mut with = ViewOptions::default();
            with.writable = writable;
            let (view, stats) = store.view(tree, scratch.fresh("view"), &with).unwrap();
            let way = if stats.cloned > 0 {
                "clone"
            } else if stats.hardlinked > 0 {
                "hard-link"
            } else {
                "copy"
            };
            view.remove().unwrap();
            let access = if writable { "writable" } else { "read-only" };
            group.bench_function(BenchmarkId::new(format!("{access}-{way}"), kind), |b| {
                b.iter_batched(
                    || scratch.fresh("view"),
                    |at| {
                        store.view(tree, &at, &with).unwrap();
                    },
                    BatchSize::PerIteration,
                );
            });
        }
    }
    group.finish();
}

fn checking(c: &mut Criterion) {
    let mut group = c.benchmark_group("check-folder");
    for kind in KINDS {
        let scratch = Scratch::new();
        let (from, size) = folder(&scratch, kind);
        let store = new_store(&scratch.fresh("store"));
        let tree = save(&store, &from);
        group.throughput(Throughput::Bytes(size as u64));
        for writable in [false, true] {
            let mut with = ViewOptions::default();
            with.writable = writable;
            let (view, _) = store.view(tree, scratch.fresh("view"), &with).unwrap();
            let access = if writable { "writable" } else { "read-only" };
            let check = |view: &View| {
                let status = view.status(&mut StatusOptions::default()).unwrap();
                assert!(status.is_clean());
            };
            settle();
            check(&view);
            group.bench_function(BenchmarkId::new(format!("{access}-again"), kind), |b| {
                b.iter(|| check(&view));
            });
            group.bench_function(
                BenchmarkId::new(format!("{access}-just-placed"), kind),
                |b| {
                    b.iter_batched(
                        || store.view(tree, scratch.fresh("view"), &with).unwrap().0,
                        |view| {
                            check(&view);
                            view
                        },
                        BatchSize::PerIteration,
                    );
                },
            );
        }
    }
    group.finish();
}

/// Change a placed folder to a tree in which one file differs, and back.
fn updating(c: &mut Criterion) {
    let mut group = c.benchmark_group("update-folder");
    for kind in ["2000-small", "deep"] {
        let scratch = Scratch::new();
        let (from, _) = folder(&scratch, kind);
        let store = new_store(&scratch.fresh("store"));
        let before = save(&store, &from);
        let first = if kind == "deep" { "down" } else { "part-0" };
        fs::write(from.join(first).join("file-0"), b"changed").unwrap();
        let after = save(&store, &from);
        let (mut view, _) = store
            .view(before, scratch.fresh("view"), &ViewOptions::default())
            .unwrap();
        let mut next = [after, before].into_iter().cycle();
        group.bench_function(BenchmarkId::new("one-file", kind), |b| {
            b.iter(|| view.update(next.next().unwrap(), None, false).unwrap());
        });
    }
    group.finish();
}

criterion_group! {
    name = benches;
    config = slow();
    targets = saving, placing, checking, updating
}
criterion_main!(benches);
