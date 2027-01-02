//! Writing, reading and finding objects.

use std::fs;

use criterion::{BatchSize, BenchmarkId, Criterion, Throughput, criterion_group, criterion_main};
use livery_strongroom::{
    Algorithm, CollectOptions, DurabilityMode, NamespaceConfig, StoragePolicy, Store, digest_of,
};

mod support;
use support::{KIB, MIB, Scratch, fill, new_store, options, random, slow, text};

fn writing(c: &mut Criterion) {
    let mut group = c.benchmark_group("write");
    let scratch = Scratch::new();
    let store = new_store(&scratch.fresh("store"));
    let mut seed = 0;
    for size in [100, 10 * KIB, MIB, 64 * MIB] {
        group.throughput(Throughput::Bytes(size as u64));
        group.bench_function(BenchmarkId::new("one", size), |b| {
            b.iter_batched(
                || {
                    seed += 1;
                    (new_store(&scratch.fresh("store")), random(size, seed))
                },
                |(store, data)| {
                    write_one(&store, &data);
                    store
                },
                BatchSize::PerIteration,
            );
        });
    }
    // Every save adds a pack, and a store that is used for a while has many.
    for saves in [100, 1_000] {
        let store = new_store(&scratch.fresh("store"));
        for _ in 0..saves {
            seed += 1;
            write_one(&store, &random(KIB, seed));
        }
        group.throughput(Throughput::Bytes(KIB as u64));
        group.bench_function(BenchmarkId::new("one-of-1-KiB-after-saves", saves), |b| {
            b.iter_batched(
                || {
                    seed += 1;
                    random(KIB, seed)
                },
                |data| write_one(&store, &data),
                BatchSize::PerIteration,
            );
        });
    }
    group.throughput(Throughput::Elements(1000));
    for (kind, make) in [
        ("random", random as fn(usize, u64) -> Vec<u8>),
        ("text", text),
    ] {
        group.bench_function(BenchmarkId::new("thousand-of-1-KiB", kind), |b| {
            b.iter_batched(
                || {
                    seed += 1000;
                    let objects: Vec<_> = (0..1000).map(|index| make(KIB, seed + index)).collect();
                    (new_store(&scratch.fresh("store")), objects)
                },
                |(store, objects)| {
                    let mut batch = store.batch().unwrap();
                    for object in &objects {
                        batch.put(object).unwrap();
                    }
                    batch.commit().unwrap();
                    store
                },
                BatchSize::PerIteration,
            );
        });
    }
    let known = random(MIB, 0);
    let mut batch = store.batch().unwrap();
    batch.put(&known).unwrap();
    batch.commit().unwrap();
    group.throughput(Throughput::Bytes(MIB as u64));
    group.bench_function("one-the-store-has/1048576", |b| {
        b.iter(|| {
            let mut batch = store.batch().unwrap();
            batch.put(&known).unwrap();
            batch.commit().unwrap();
        });
    });
    group.finish();
}

/// Save one object in a batch of its own.
fn write_one(store: &Store, data: &[u8]) {
    let mut batch = store.batch().unwrap();
    batch.put(data).unwrap();
    batch.commit().unwrap();
}

/// What a flush to the disk costs, for each setting.
fn flushing(c: &mut Criterion) {
    let mut group = c.benchmark_group("write-one-of-10-KiB-flushed");
    let scratch = Scratch::new();
    let mut seed = 0;
    for mode in [
        DurabilityMode::None,
        DurabilityMode::Os,
        DurabilityMode::Full,
    ] {
        let mut with = options();
        with.durability = Some(mode);
        group.bench_function(format!("{mode:?}"), |b| {
            b.iter_batched(
                || {
                    seed += 1;
                    let at = scratch.fresh("store");
                    let store = Store::create(at, Algorithm::Sha256, &with).unwrap();
                    (store, random(10 * KIB, seed))
                },
                |(store, data)| {
                    write_one(&store, &data);
                    store
                },
                BatchSize::PerIteration,
            );
        });
    }
    group.finish();
}

fn reading(c: &mut Criterion) {
    let mut group = c.benchmark_group("read");
    let scratch = Scratch::new();
    let store = new_store(&scratch.fresh("store"));
    for (place, size) in [
        ("packed", 100),
        ("packed", 10 * KIB),
        ("loose", MIB),
        ("loose", 64 * MIB),
    ] {
        let digest = fill(&store, 1, size, size as u64)[0];
        group.throughput(Throughput::Bytes(size as u64));
        group.bench_function(BenchmarkId::new(place, size), |b| {
            b.iter(|| store.get(digest).unwrap());
        });
    }
    let large = fill(&store, 1, 64 * MIB, 3)[0];
    let mut block = vec![0; 4 * KIB];
    group.throughput(Throughput::Bytes(4 * KIB as u64));
    group.bench_function("part-of-an-open-object/4096", |b| {
        let object = store.open_object(large).unwrap();
        let mut at = 0;
        b.iter(|| {
            at = (at + 7_919 * 4096) % (63 * MIB as u64);
            object.read_at(at, &mut block).unwrap()
        });
    });
    group.bench_function("open-and-read-a-part/4096", |b| {
        b.iter(|| {
            let object = store.open_object(large).unwrap();
            object.read_at(32 * MIB as u64, &mut block).unwrap()
        });
    });
    group.finish();
}

/// A file of 64 MiB in chunks: first as a whole, then again after an edit in the middle.
fn chunked_files(c: &mut Criterion) {
    let mut group = c.benchmark_group("large-file-in-chunks");
    group.throughput(Throughput::Bytes(64 * MIB as u64));
    let scratch = Scratch::new();
    let mut with = options();
    with.policy = StoragePolicy::new(
        64 * KIB as u64,
        64 * MIB as u64,
        5,
        3,
        NamespaceConfig::default(),
        Some(4 * MIB as u64),
    )
    .unwrap();
    let folder = scratch.fresh("folder");
    fs::create_dir(&folder).unwrap();
    let mut data = random(64 * MIB, 5);
    let save = |store: &Store| {
        let mut batch = store.batch().unwrap();
        let tree = batch
            .collect(&folder, &mut CollectOptions::default())
            .unwrap();
        batch.commit().unwrap();
        tree.digest
    };
    fs::write(folder.join("large"), &data).unwrap();
    group.bench_function("save", |b| {
        b.iter_batched(
            || Store::create(scratch.fresh("store"), Algorithm::Sha256, &with).unwrap(),
            |store| save(&store),
            BatchSize::PerIteration,
        );
    });
    let store = Store::create(scratch.fresh("store"), Algorithm::Sha256, &with).unwrap();
    save(&store);
    let mut edit = 0_u8;
    group.bench_function("save-after-a-small-edit", |b| {
        b.iter_batched(
            || {
                edit = edit.wrapping_add(1);
                data[32 * MIB] = edit;
                fs::write(folder.join("large"), &data).unwrap();
            },
            |()| save(&store),
            BatchSize::PerIteration,
        );
    });
    group.finish();
}

fn finding(c: &mut Criterion) {
    let mut group = c.benchmark_group("find");
    for count in [1_000, 100_000, 1_000_000] {
        let scratch = Scratch::new();
        let root = scratch.fresh("store");
        let store = new_store(&root);
        let mut digests = Vec::new();
        for part in 0..count / 1_000 / 100 + 1 {
            let left = (count - digests.len()).min(100_000);
            digests.extend(fill(&store, left, 64, part as u64));
        }
        let absent = digest_of(b"not in the store", Algorithm::Sha256).unwrap();
        let mut next = 0;
        group.bench_function(BenchmarkId::new("present", count), |b| {
            b.iter(|| {
                next = (next + 7_919) % digests.len();
                store.stat(digests[next]).unwrap()
            });
        });
        group.bench_function(BenchmarkId::new("absent", count), |b| {
            b.iter(|| store.stat(absent).unwrap());
        });
        group.bench_function(BenchmarkId::new("read-64-bytes", count), |b| {
            b.iter(|| {
                next = (next + 7_919) % digests.len();
                store.get(digests[next]).unwrap()
            });
        });
        group.bench_function(BenchmarkId::new("open-store-and-read-one", count), |b| {
            b.iter(|| {
                let store = Store::open(&root, &options()).unwrap();
                store.get(digests[count / 2]).unwrap()
            });
        });
    }
    group.finish();
}

criterion_group! {
    name = benches;
    config = slow();
    targets = writing, flushing, reading, chunked_files, finding
}
criterion_main!(benches);
