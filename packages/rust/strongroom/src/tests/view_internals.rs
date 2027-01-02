//! View behaviour that needs a hand on the stat cache or a count of the work done.

use super::*;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, UNIX_EPOCH};

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        let path =
            std::env::temp_dir().join(format!("livery-sr-vi-{label}-{}", std::process::id()));
        let _ = livery_os::remove_sealed_all(&path);
        fs::create_dir_all(&path).unwrap();
        Self(fs::canonicalize(path).unwrap())
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = livery_os::remove_sealed_all(&self.0);
    }
}

fn new_store(tmp: &TempDir) -> Store {
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    Store::create(tmp.0.join("store"), Algorithm::Sha256, &opts).unwrap()
}

fn put_files(store: &Store, files: &[(String, &str)]) -> Digest {
    let mut batch = store.batch().unwrap();
    let mut entries: Vec<TreeEntry> = files
        .iter()
        .map(|(name, text)| {
            let d = batch.put(text.as_bytes()).unwrap();
            TreeEntry::blob(name.clone(), text.len() as u64, *d.as_bytes()).unwrap()
        })
        .collect();
    entries.sort_by(|a, b| a.name().cmp(b.name()));
    let root = batch.put_tree(&Tree::new(entries).unwrap()).unwrap();
    batch.commit().unwrap();
    root
}

fn cache_file(store: &Store) -> PathBuf {
    let dir = store.root().join("index").join("stat");
    let mut found = fs::read_dir(dir).unwrap();
    let path = found.next().unwrap().unwrap().path();
    assert!(found.next().is_none(), "one stat cache expected");
    path
}

/// Edit `file` the way a file system with one-second timestamps records it when the edit
/// falls into the second of the last one: no timestamp changes.
fn edit_within_one_timestamp_step(store: &Store, file: &Path, name: &str, text: &str) {
    fs::write(file, text).unwrap();
    let handle = fs::OpenOptions::new().write(true).open(file).unwrap();
    let now = handle.metadata().unwrap().modified().unwrap();
    let whole = now.duration_since(UNIX_EPOCH).unwrap().as_secs();
    handle
        .set_modified(UNIX_EPOCH + Duration::from_secs(whole))
        .unwrap();
    drop(handle);

    let path = cache_file(store);
    let mut cache = StatCache::decode_lossy(&fs::read(&path).unwrap()).unwrap();
    let entry = cache.entries.get_mut(name).unwrap();
    let (digest, size) = (entry.digest, entry.size);
    *entry = make_stat_entry(&fs::symlink_metadata(file).unwrap(), digest, false, false);
    assert_eq!(entry.size, size);
    fs::write(&path, cache.encode()).unwrap();
}

#[test]
fn an_edit_within_one_timestamp_step_is_found() {
    let tmp = TempDir::new("coarse");
    let store = new_store(&tmp);
    let root = put_files(&store, &[("a".to_owned(), "version = 1")]);
    let at = tmp.0.join("v");
    let (mut view, _) = store.view(root, &at, &ViewOptions::new()).unwrap();

    edit_within_one_timestamp_step(&store, &at.join("a"), "a", "version = 2");
    assert_eq!(
        view.status(&mut StatusOptions::new()).unwrap().modified,
        ["a"]
    );

    // An update that does not touch the file leaves it just as unproven.
    let more = put_files(
        &store,
        &[("a".to_owned(), "version = 1"), ("b".to_owned(), "b")],
    );
    view.update(more, None, false).unwrap();
    assert_eq!(
        view.status(&mut StatusOptions::new()).unwrap().modified,
        ["a"]
    );

    let collect = || {
        let mut batch = store.batch().unwrap();
        let got = batch.collect(&at, &mut CollectOptions::new()).unwrap();
        batch.commit().unwrap();
        got.digest
    };
    let second = collect();
    assert_ne!(second, more);
    edit_within_one_timestamp_step(&store, &at.join("a"), "a", "version = 3");
    assert_ne!(collect(), second);
}

#[test]
fn a_stat_entry_proves_a_file_older_than_one_timestamp_step() {
    // The part of the modification time below a second, and the step it can come from.
    for (subsecond_ns, step_ns) in [
        (0, 2_000_000_000),
        (120_000_000, 10_000_000),
        (123_456_700, 0),
    ] {
        check_margin(subsecond_ns, step_ns);
    }
}

fn check_margin(subsecond_ns: u32, step_ns: u64) {
    let tmp = TempDir::new(&format!("margin-{step_ns}"));
    let store = new_store(&tmp);
    let root = put_files(&store, &[("a".to_owned(), "aaaa")]);
    let at = tmp.0.join("v");
    let (view, _) = store.view(root, &at, &ViewOptions::new()).unwrap();
    fs::write(at.join("a"), "bbbb").unwrap();
    let handle = fs::OpenOptions::new()
        .write(true)
        .open(at.join("a"))
        .unwrap();
    let whole = handle.metadata().unwrap().modified().unwrap();
    let whole = whole.duration_since(UNIX_EPOCH).unwrap().as_secs() - 1;
    handle
        .set_modified(UNIX_EPOCH + Duration::new(whole, subsecond_ns))
        .unwrap();
    drop(handle);
    let meta = fs::symlink_metadata(at.join("a")).unwrap();

    // The cache claims the old content for the file as it is now, so a clean status shows
    // that the entry was trusted.
    let path = cache_file(&store);
    let mut cache = StatCache::decode_lossy(&fs::read(&path).unwrap()).unwrap();
    let digest = cache.entries["a"].digest;
    let entry = make_stat_entry(&meta, digest, false, false);
    let last_touched = u64::try_from(entry.mtime_ns.max(entry.ctime_ns)).unwrap();
    cache.entries.insert("a".to_owned(), entry);
    for (synced_at_ns, trusted) in [
        (0, false),
        (last_touched, false),
        (last_touched + step_ns, false),
        (last_touched + step_ns + 1, true),
    ] {
        cache.synced_at_ns = synced_at_ns;
        fs::write(&path, cache.encode()).unwrap();
        let clean = view.status(&mut StatusOptions::new()).unwrap().is_clean();
        assert_eq!(
            clean,
            trusted,
            "{}",
            synced_at_ns.saturating_sub(last_touched)
        );
    }
}

/// Return how many files of the view at `at` the stat cache proves unchanged.
fn proven(store: &Store, at: &Path) -> usize {
    let cache = StatCache::decode_lossy(&fs::read(cache_file(store)).unwrap()).unwrap();
    let is_proven = |(name, entry): &(&String, &StatCacheEntry)| {
        let meta = fs::symlink_metadata(at.join(name)).unwrap();
        stat_entry_matches(&meta, entry, entry.executable, cache.synced_at_ns)
    };
    cache.entries.iter().filter(is_proven).count()
}

#[test]
fn a_placed_file_is_proven_unchanged_from_the_start() {
    for writable in [false, true] {
        let tmp = TempDir::new(&format!("proven-{writable}"));
        let store = new_store(&tmp);
        let big = "x".repeat(17 * 1024 * 1024);
        let root = put_files(
            &store,
            &[("big".to_owned(), &big), ("small".to_owned(), "x")],
        );
        let at = tmp.0.join("v");
        let mut options = ViewOptions::new();
        options.writable = writable;
        let (mut view, _) = store.view(root, &at, &options).unwrap();
        // The small file may have been placed in the last step of the clock.
        assert!(proven(&store, &at) >= 1, "writable: {writable}");

        let more = put_files(
            &store,
            &[
                ("big".to_owned(), &big),
                ("new".to_owned(), "y"),
                ("small".to_owned(), "x"),
            ],
        );
        view.update(more, None, false).unwrap();
        // An update proves the files that it found unchanged.
        assert!(proven(&store, &at) >= 2, "writable: {writable}");
    }
}

#[test]
fn an_update_lists_each_directory_a_fixed_number_of_times() {
    let tmp = TempDir::new("listings");
    let store = new_store(&tmp);
    let empty = put_files(&store, &[]);
    let listings = |count: usize| {
        let files: Vec<(String, &str)> = (0..count).map(|i| (format!("F{i:04}"), "x")).collect();
        let tree = put_files(&store, &files);
        let at = tmp.0.join(format!("v{count}"));
        let (mut view, _) = store.view(empty, &at, &ViewOptions::new()).unwrap();
        DIR_LISTINGS.with(|n| n.set(0));
        view.update(tree, None, false).unwrap();
        DIR_LISTINGS.with(std::cell::Cell::get)
    };
    assert_eq!(listings(3), listings(150));
}
