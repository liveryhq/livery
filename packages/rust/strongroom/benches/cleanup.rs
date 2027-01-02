//! Deleting what nothing needs, and packing the rest again.

use std::collections::BTreeMap;

use criterion::{BatchSize, BenchmarkId, Criterion, criterion_group, criterion_main};
use livery_strongroom::{
    CompactOptions, MapKind, RefCommitOptions, RefExpect, Store, SweepOptions, Value,
};

mod support;
use support::{KIB, SPACE, Scratch, new_store, slow, text};

const OBJECTS: usize = 5_000;

/// Make a store with 5,000 objects of 1 KiB, of which `garbage` percent have no ref.
fn store(scratch: &Scratch, garbage: usize) -> Store {
    let store = new_store(&scratch.fresh("store"));
    // Ten packs, because a store that is used for some time has more than one.
    let mut kept = Vec::new();
    for part in 0..10 {
        let mut batch = store.batch().unwrap();
        for index in 0..OBJECTS / 10 {
            let digest = batch
                .put(&text(KIB, (part * OBJECTS + index) as u64))
                .unwrap();
            if index % 100 >= garbage {
                kept.push((
                    format!("{part}/{index:05}").into_bytes(),
                    Value::Bytes(digest.as_bytes().to_vec()),
                ));
            }
        }
        batch.commit().unwrap();
    }
    let mut batch = store.batch().unwrap();
    let root = batch.build_map(MapKind::BlobMap, kept).unwrap();
    batch
        .set_ref("kept", root, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    batch.commit_refs(SPACE, &RefCommitOptions::new()).unwrap();
    store
}

fn cleaning(c: &mut Criterion) {
    let mut group = c.benchmark_group("clean-5000-objects");
    for garbage in [0, 50, 90] {
        let scratch = Scratch::new();
        group.bench_function(BenchmarkId::new("sweep", garbage), |b| {
            b.iter_batched(
                || store(&scratch, garbage),
                |store| {
                    store.sweep(&SweepOptions::new()).unwrap();
                    store
                },
                BatchSize::PerIteration,
            );
        });
        for (name, small) in [("compact", false), ("compact-as-small-as-possible", true)] {
            let mut with = CompactOptions::default();
            with.train_dict = small;
            with.auto_delta = small;
            group.bench_function(BenchmarkId::new(name, garbage), |b| {
                b.iter_batched(
                    || {
                        let store = store(&scratch, garbage);
                        let live = store.sweep(&SweepOptions::new()).unwrap().live_digests;
                        let mut with = with.clone();
                        with.live_digests = Some(live);
                        (store, with)
                    },
                    |(store, with)| {
                        store.compact(&with).unwrap();
                        store
                    },
                    BatchSize::PerIteration,
                );
            });
        }
    }
    let scratch = Scratch::new();
    let whole = store(&scratch, 0);
    group.bench_function("check-every-object", |b| b.iter(|| whole.scrub().unwrap()));
    group.finish();
}

criterion_group! {
    name = benches;
    config = slow();
    targets = cleaning
}
criterion_main!(benches);
