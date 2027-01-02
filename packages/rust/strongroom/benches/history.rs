//! Versions, merges and comparisons of trees.

use std::collections::BTreeMap;
use std::fmt::Write as _;

use criterion::{BenchmarkId, Criterion, criterion_group, criterion_main};
use livery_strongroom::internals::diff3_text_merge;
use livery_strongroom::{
    DiffOptions, Digest, MergeOptions, Store, Tree, TreeEntry, Version, WriteBatch,
};

mod support;
use support::{Scratch, new_store, slow};

const FOLDERS: usize = 100;
const FILES: usize = 50;

/// Save a tree of 100 folders with 50 files each. `changed` names the files whose contents
/// are of `edition`, as folder and file.
fn tree(batch: &mut WriteBatch<'_>, changed: &[(usize, usize)], edition: u8) -> Digest {
    let folders = (0..FOLDERS)
        .map(|folder| {
            let files = (0..FILES)
                .map(|file| {
                    let edition = if changed.contains(&(folder, file)) {
                        edition
                    } else {
                        0
                    };
                    let data = format!("file {folder} {file} {edition}");
                    let digest = batch.put(data.as_bytes()).unwrap();
                    TreeEntry::blob(
                        format!("file-{file:03}"),
                        data.len() as u64,
                        *digest.as_bytes(),
                    )
                    .unwrap()
                })
                .collect();
            let files = Tree::new(files).unwrap();
            let size = files.encode().unwrap().len() as u64;
            let digest = batch.put_tree(&files).unwrap();
            TreeEntry::sized(
                livery_strongroom::EntryKind::Tree,
                format!("folder-{folder:03}"),
                size,
                *digest.as_bytes(),
            )
            .unwrap()
        })
        .collect();
    batch.put_tree(&Tree::new(folders).unwrap()).unwrap()
}

/// Return `count` files that are spread over the folders, starting at folder `first`.
fn spread(count: usize, first: usize) -> Vec<(usize, usize)> {
    (0..count)
        .map(|index| ((first + index * 7) % FOLDERS, index % FILES))
        .collect()
}

fn trees(c: &mut Criterion) {
    let scratch = Scratch::new();
    let store = new_store(&scratch.fresh("store"));
    let mut group = c.benchmark_group("tree-of-5000-files");
    for count in [1, 100] {
        let mut batch = store.batch().unwrap();
        let base = tree(&mut batch, &[], 0);
        let ours = tree(&mut batch, &spread(count, 0), 1);
        let theirs = tree(&mut batch, &spread(count, 3), 2);
        let clash = tree(&mut batch, &spread(count, 0), 2);
        batch.commit().unwrap();
        group.bench_function(BenchmarkId::new("compare", count), |b| {
            b.iter(|| {
                store
                    .diff_trees(Some(base), Some(ours), &DiffOptions::default())
                    .unwrap()
            });
        });
        group.bench_function(BenchmarkId::new("merge", count), |b| {
            b.iter(|| {
                store
                    .merge_trees(Some(base), ours, theirs, &MergeOptions::new())
                    .unwrap()
            });
        });
        group.bench_function(BenchmarkId::new("merge-with-conflicts", count), |b| {
            b.iter(|| {
                store
                    .merge_trees(Some(base), ours, clash, &MergeOptions::new())
                    .unwrap()
            });
        });
        let whole = MergeOptions::new();
        group.bench_function(BenchmarkId::new("merge-without-saving", count), |b| {
            b.iter(|| {
                let mut batch = store.batch().unwrap();
                batch.merge_trees(Some(base), ours, theirs, &whole).unwrap();
                batch.abort();
            });
        });
    }
    group.finish();
}

/// Save `count` versions, each after the last, and return the newest.
fn line(store: &Store, tree: Digest, from: Option<Digest>, count: usize, name: &str) -> Digest {
    let mut batch = store.batch().unwrap();
    let mut newest = from;
    for index in 0..count {
        let version = Version::new(
            *tree.as_bytes(),
            newest.iter().map(|parent| *parent.as_bytes()).collect(),
            BTreeMap::new(),
            None,
            vec![(
                "message".to_owned(),
                livery_strongroom::Value::Text(format!("{name} {index}")),
            )],
        )
        .unwrap();
        newest = Some(batch.put_version(&version).unwrap());
    }
    batch.commit().unwrap();
    newest.unwrap()
}

fn versions(c: &mut Criterion) {
    let scratch = Scratch::new();
    let store = new_store(&scratch.fresh("store"));
    let mut batch = store.batch().unwrap();
    let files = tree(&mut batch, &[], 0);
    batch.commit().unwrap();
    let mut group = c.benchmark_group("common-ancestor");
    for length in [10, 1_000, 10_000] {
        let base = line(&store, files, None, 1, &format!("base of {length}"));
        let ours = line(&store, files, Some(base), length, "ours");
        let theirs = line(&store, files, Some(base), length, "theirs");
        group.bench_function(BenchmarkId::from_parameter(length), |b| {
            b.iter(|| {
                let found = store.merge_base(ours, theirs).unwrap();
                assert_eq!(found, [base]);
            });
        });
    }
    group.finish();
}

fn lines(c: &mut Criterion) {
    let mut group = c.benchmark_group("merge-text");
    for count in [100, 10_000] {
        let with = |every: usize, offset: usize, word: &str| {
            let mut out = String::new();
            for line in 0..count {
                let word = if line % every == offset { word } else { "same" };
                writeln!(out, "line {line} {word}").unwrap();
            }
            out.into_bytes()
        };
        let base = with(1, 1, "");
        let (ours, theirs) = (with(20, 0, "ours"), with(20, 10, "theirs"));
        group.bench_function(BenchmarkId::from_parameter(count), |b| {
            b.iter(|| diff3_text_merge(&base, &ours, &theirs).unwrap());
        });
    }
    group.finish();
}

criterion_group! {
    name = benches;
    config = slow();
    targets = trees, versions, lines
}
criterion_main!(benches);
