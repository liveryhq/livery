//! A checkout that fetches the missing chunks of a file from a source.

use std::fs;
use std::io::Cursor;
use std::path::{Path, PathBuf};
use std::time::Duration;

use super::staging::{
    MIB, TempDir, loose_count, noise, pack_files, put_chunked, small_packs, store_at,
};
use super::*;
use crate::recipe::{Recipe, RecipeSegment};
use crate::views::materialize_blob;

/// Options of a store that reads through to `origin`.
fn reading_from(origin: &Store, options: StoreOptions) -> StoreOptions {
    let folder = FolderSource::new(origin.root(), FillPolicy::Copy);
    StoreOptions {
        sources: vec![Source::Folder(folder)],
        ..options
    }
}

/// Write the chunked file `root` to a new file and return its content.
fn write_out(store: &Store, root: Digest, size: usize, to: PathBuf) -> Result<Vec<u8>> {
    let size = Some(size as u64);
    materialize_blob(
        store.engine(),
        root.as_bytes(),
        &to,
        false,
        size,
        true,
        true,
    )?;
    Ok(fs::read(to).unwrap())
}

fn store_chunked(store: &Store, data: &[u8]) -> Digest {
    let mut batch = store.batch().unwrap();
    let root = put_chunked(&mut batch, data).unwrap();
    batch.commit().unwrap();
    root
}

fn store_recipe(store: &Store, segments: Vec<RecipeSegment>) -> Digest {
    let size = segments.iter().map(RecipeSegment::span_len).sum();
    let recipe = Recipe::new(size, segments, None).unwrap();
    let mut batch = store.batch().unwrap();
    let root = batch
        .put_raw(&recipe.encode(), None, KIND_HINT_STRUCTURED)
        .unwrap();
    batch.commit().unwrap();
    store.engine().wrap_digest(root)
}

fn recipe_of(store: &Store, root: Digest) -> Recipe {
    Recipe::decode(&store.get(root).unwrap()).unwrap()
}

fn total_size(files: &[PathBuf]) -> u64 {
    files
        .iter()
        .map(|path| fs::metadata(path).unwrap().len())
        .sum()
}

fn writers_left(store: &Store) -> usize {
    fs::read_dir(store.root().join("index/writers"))
        .unwrap()
        .count()
}

#[test]
fn the_fetched_chunks_of_a_file_share_packs() {
    let tmp = TempDir::new("fetch");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(21, 5 * MIB);
    let root = store_chunked(&origin, &data);
    let far = store_at(&tmp, "far", &reading_from(&origin, small_packs()));

    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    assert_eq!(loose_count(&far), 0);
    // One pack has the first recipe alone.
    assert!(pack_files(&far).len() <= pack_files(&origin).len() + 2);
    assert_eq!(writers_left(&far), 0);

    // The store has everything now.
    drop(far);
    let alone = Store::open(tmp.0.join("far"), &small_packs()).unwrap();
    assert!(write_out(&alone, root, data.len(), tmp.0.join("again")).unwrap() == data);
}

#[test]
fn every_kind_of_segment_is_fetched() {
    let tmp = TempDir::new("fetch-kinds");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(22, 8 * MIB);
    let mut batch = origin.batch().unwrap();
    let (nested, _) = batch
        .put_chunked_stream(&mut Cursor::new(&data), 4096, 8192, 16_384)
        .unwrap();
    let part = batch.put(b"0123456789").unwrap();
    batch.commit().unwrap();
    let is_span = |segment: &RecipeSegment| matches!(segment, RecipeSegment::Span { .. });
    assert!(recipe_of(&origin, nested).segments().iter().all(is_span));

    let span = || RecipeSegment::span(*nested.as_bytes(), data.len() as u64).unwrap();
    let root = store_recipe(
        &origin,
        vec![
            span(),
            RecipeSegment::slice(*part.as_bytes(), 2, 3).unwrap(),
            RecipeSegment::hole(4).unwrap(),
            RecipeSegment::literal(b"literal".to_vec()).unwrap(),
            span(),
        ],
    );
    let expected = [&data[..], b"234\0\0\0\0literal", &data[..]].concat();
    let far = store_at(&tmp, "far", &reading_from(&origin, small_packs()));
    // This recipe is here already, and what it names is not.
    far.get(nested).unwrap();
    assert!(write_out(&far, root, expected.len(), tmp.0.join("out")).unwrap() == expected);
    assert!(pack_files(&far).len() <= 12);
}

#[test]
fn what_was_fetched_before_a_failure_is_kept() {
    let tmp = TempDir::new("fetch-missing");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(23, 6 * MIB);
    let root = store_chunked(&origin, &data);
    let chunks = recipe_of(&origin, root);
    let middle = chunks.segments()[chunks.segments().len() / 2].clone();
    let pack = origin
        .engine()
        .lookup_midx(middle.referenced_digest().unwrap())
        .unwrap()
        .1
        .unwrap();
    let pack = origin.root().join("objects/pack").join(pack);
    let aside = tmp.0.join("aside.pack");
    fs::rename(&pack, &aside).unwrap();

    let options = reading_from(&origin, small_packs());
    let far = store_at(&tmp, "far", &options);
    let failure = write_out(&far, root, data.len(), tmp.0.join("out")).unwrap_err();
    assert!(
        !matches!(failure, StoreError::ErasedObject { .. }),
        "{failure}"
    );
    let kept = total_size(&pack_files(&far));
    assert!(kept > MIB as u64);

    // A later checkout fetches only the rest.
    drop(far);
    fs::rename(&aside, &pack).unwrap();
    let far = Store::open(tmp.0.join("far"), &options).unwrap();
    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    assert!(total_size(&pack_files(&far)) < (data.len() + data.len() / 20) as u64);
}

#[test]
fn a_store_that_cannot_save_still_checks_out() {
    let tmp = TempDir::new("fetch-locked");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(24, 3 * MIB);
    let root = store_chunked(&origin, &data);
    let options = StoreOptions {
        index_lock_timeout: Duration::from_millis(1),
        ..reading_from(&origin, small_packs())
    };
    let far = store_at(&tmp, "far", &options);
    let other = Store::open(far.root(), &small_packs()).unwrap();
    let lock = other.engine().acquire_seal_lock().unwrap();
    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    lock.release();
    assert!(pack_files(&far).is_empty());
    assert_eq!(loose_count(&far), 0);
    assert_eq!(writers_left(&far), 0);
}

#[test]
fn an_erased_chunk_is_not_fetched_again() {
    let tmp = TempDir::new("fetch-erased");
    let origin = store_at(&tmp, "origin", &small_packs());
    let data = noise(25, 2 * MIB);
    let root = store_chunked(&origin, &data);
    let far = store_at(&tmp, "far", &reading_from(&origin, small_packs()));
    write_out(&far, root, data.len(), tmp.0.join("out")).unwrap();
    let first = *recipe_of(&origin, root).segments()[0]
        .referenced_digest()
        .unwrap();
    let person = Subject::new(SubjectKind::Person, "tester").unwrap();
    far.erase(far.engine().wrap_digest(first), &person, "a test")
        .unwrap();
    let failure = write_out(&far, root, data.len(), tmp.0.join("again")).unwrap_err();
    assert!(
        matches!(failure, StoreError::ErasedObject { .. }),
        "{failure}"
    );
    assert!(!far.engine().has_local(&first));
}

#[test]
fn a_fetched_chunk_above_the_entry_limit_is_a_loose_file() {
    let tmp = TempDir::new("fetch-limit");
    let options = StoreOptions {
        max_pack_entry_bytes: 65_536,
        ..small_packs()
    };
    let origin = store_at(&tmp, "origin", &options);
    let data = noise(26, MIB);
    let root = store_chunked(&origin, &data);
    let far = store_at(&tmp, "far", &reading_from(&origin, options));
    assert!(write_out(&far, root, data.len(), tmp.0.join("out")).unwrap() == data);
    assert_eq!(loose_count(&far), loose_count(&origin));
}

#[test]
fn a_fetched_chunk_of_another_length_is_refused() {
    let tmp = TempDir::new("fetch-length");
    let origin = store_at(&tmp, "origin", &small_packs());
    let mut batch = origin.batch().unwrap();
    let chunk = batch.put(b"five!").unwrap();
    batch.commit().unwrap();
    let root = store_recipe(
        &origin,
        vec![RecipeSegment::chunk(*chunk.as_bytes(), 6).unwrap()],
    );
    let far = store_at(&tmp, "far", &reading_from(&origin, small_packs()));
    let out: &Path = &tmp.0.join("out");
    let failure = write_out(&far, root, 6, out.to_path_buf()).unwrap_err();
    assert_eq!(failure.code(), FormatErrorKind::SizeMismatch.as_str());
    assert!(!out.exists());
}
