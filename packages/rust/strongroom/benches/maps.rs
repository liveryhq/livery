//! Maps and refs of several sizes.

use std::collections::BTreeMap;

use criterion::{BatchSize, BenchmarkId, Criterion, criterion_group, criterion_main};
use livery_strongroom::{Digest, MapKind, MapMutation, RefCommitOptions, RefExpect, Store, Value};

mod support;
use support::{SPACE, Scratch, fill, new_store, slow};

fn key(index: usize) -> Vec<u8> {
    format!("package/{:02}/test/{index:08}", index % 97).into_bytes()
}

fn entries(count: usize) -> Vec<(Vec<u8>, Value)> {
    let mut out: Vec<_> = (0..count)
        .map(|index| (key(index), Value::Bytes(vec![(index % 251) as u8; 32])))
        .collect();
    out.sort_by(|a, b| a.0.cmp(&b.0));
    out
}

fn build(store: &Store, count: usize) -> Digest {
    let mut batch = store.batch().unwrap();
    let root = batch.build_map(MapKind::Generic, entries(count)).unwrap();
    batch.commit().unwrap();
    root
}

/// Return changes of `count` keys that are spread over a map of `size` keys.
fn changes(count: usize, size: usize, value: u8) -> Vec<MapMutation> {
    (0..count)
        .map(|index| MapMutation::set(key(index * size / count), Value::Bytes(vec![value; 32])))
        .collect()
}

fn maps(c: &mut Criterion) {
    let mut group = c.benchmark_group("map");
    for size in [100, 10_000, 1_000_000] {
        let scratch = Scratch::new();
        let store = new_store(&scratch.fresh("store"));
        let root = build(&store, size);
        let map = store.map(root).unwrap();
        if size < 1_000_000 {
            group.bench_function(BenchmarkId::new("build", size), |b| {
                b.iter_batched(
                    || (new_store(&scratch.fresh("store")), entries(size)),
                    |(store, entries)| {
                        let mut batch = store.batch().unwrap();
                        batch.build_map(MapKind::Generic, entries).unwrap();
                        batch.commit().unwrap();
                    },
                    BatchSize::PerIteration,
                );
            });
        }
        let mut next = 0;
        group.bench_function(BenchmarkId::new("get", size), |b| {
            b.iter(|| {
                next = (next + 7_919) % size;
                map.get(key(next)).unwrap().unwrap()
            });
        });
        group.bench_function(BenchmarkId::new("get-absent", size), |b| {
            b.iter(|| map.get(b"package/50/nothing").unwrap());
        });
        group.bench_function(BenchmarkId::new("list-one-package", size), |b| {
            b.iter(|| {
                map.range(Some(b"package/50/"), Some(b"package/50/~"))
                    .unwrap()
            });
        });
        group.bench_function(BenchmarkId::new("count", size), |b| {
            b.iter(|| map.len().unwrap());
        });
        let mut value = 0_u8;
        for count in [1, 100] {
            group.bench_function(BenchmarkId::new(format!("change-{count}"), size), |b| {
                b.iter_batched(
                    || {
                        value = value.wrapping_add(1);
                        changes(count, size, value)
                    },
                    |changes| {
                        let mut batch = store.batch().unwrap();
                        map.edit(&mut batch, &changes).unwrap();
                        batch.commit().unwrap();
                    },
                    BatchSize::PerIteration,
                );
            });
            let mut batch = store.batch().unwrap();
            let edited = map.edit(&mut batch, &changes(count, size, 255)).unwrap();
            batch.commit().unwrap();
            let other = store.map(edited).unwrap();
            group.bench_function(BenchmarkId::new(format!("compare-{count}"), size), |b| {
                b.iter(|| map.diff(&other).unwrap());
            });
        }
    }
    group.finish();
}

fn refs(c: &mut Criterion) {
    let mut group = c.benchmark_group("refs");
    for size in [1, 1_000, 10_000] {
        let scratch = Scratch::new();
        let store = new_store(&scratch.fresh("store"));
        let targets = fill(&store, 2, 64, 1);
        let mut batch = store.batch().unwrap();
        for index in 0..size {
            batch
                .set_ref(
                    format!("branch/{index}"),
                    targets[0],
                    BTreeMap::new(),
                    RefExpect::Any,
                )
                .unwrap();
        }
        batch.commit_refs(SPACE, &RefCommitOptions::new()).unwrap();
        let name = format!("branch/{}", size / 2);
        group.bench_function(BenchmarkId::new("read-one", size), |b| {
            b.iter(|| store.ref_entry(SPACE, &name).unwrap().unwrap());
        });
        group.bench_function(BenchmarkId::new("list", size), |b| {
            b.iter(|| store.refs(SPACE, None).unwrap());
        });
        let mut next = targets.iter().copied().cycle();
        group.bench_function(BenchmarkId::new("move-one", size), |b| {
            b.iter(|| {
                let mut batch = store.batch().unwrap();
                batch
                    .set_ref(&name, next.next().unwrap(), BTreeMap::new(), RefExpect::Any)
                    .unwrap();
                batch.commit_refs(SPACE, &RefCommitOptions::new()).unwrap()
            });
        });
    }
    group.finish();
}

criterion_group! {
    name = benches;
    config = slow();
    targets = maps, refs
}
criterion_main!(benches);
