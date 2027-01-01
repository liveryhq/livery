//! What a view must never do: write outside itself, lose a file of the user, or report a
//! state the disk does not have.

#![cfg(feature = "fs")]

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use livery_cbor::{Reader, Value, Writer};
use livery_os::remove_sealed_all;

use livery_strongroom::{
    Algorithm, CollectOptions, CollectedTree, ConflictChoice, ConflictTerm, Digest, DurabilityMode,
    EntryKind, GlobWalkFilter, HistoryMode, MergeMode, MutationMode, Namespace, NamespaceConfig,
    ObjectState, Profile, RefCommitOptions, RefExpect, StatusOptions, Store, StoreOptions,
    SweepOptions, Tree, TreeEntry, View, ViewOptions, ViewStatus, WriteBatch, unescape_name,
};

const MARKER: &str = ".strongroom-view";
const STAGE_PREFIX: &str = ".strongroom-view-stage-";

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        static SEQ: AtomicU64 = AtomicU64::new(0);
        let n = SEQ.fetch_add(1, Ordering::Relaxed);
        let path =
            std::env::temp_dir().join(format!("livery-sr-vr-{label}-{}-{n}", std::process::id()));
        let _ = remove_sealed_all(&path);
        fs::create_dir_all(&path).unwrap();
        Self(fs::canonicalize(path).unwrap())
    }

    fn at(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.0);
    }
}

fn new_store(tmp: &TempDir, profile: Profile) -> Store {
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.profile = Some(profile);
    Store::create(tmp.at("store"), Algorithm::Sha256, &opts).unwrap()
}

enum Node {
    File(&'static str),
    Link(&'static str),
    Dir(Vec<(&'static str, Node)>),
    Entry(fn(&str) -> TreeEntry),
}
use Node::{Dir, Entry, File, Link};

fn put_dir(batch: &mut WriteBatch<'_>, nodes: &[(&'static str, Node)]) -> Digest {
    let mut entries: Vec<TreeEntry> = nodes
        .iter()
        .map(|(name, node)| match node {
            File(text) => {
                let d = batch.put(text.as_bytes()).unwrap();
                TreeEntry::blob(*name, text.len() as u64, *d.as_bytes()).unwrap()
            }
            Link(target) => TreeEntry::symlink(*name, *target).unwrap(),
            Dir(children) => {
                let d = put_dir(batch, children);
                TreeEntry::sized(EntryKind::Tree, *name, 0, *d.as_bytes()).unwrap()
            }
            Entry(make) => make(name),
        })
        .collect();
    entries.sort_by(|a, b| a.name().as_bytes().cmp(b.name().as_bytes()));
    batch.put_tree(&Tree::new(entries).unwrap()).unwrap()
}

fn put(store: &Store, nodes: &[(&'static str, Node)]) -> Digest {
    let mut batch = store.batch().unwrap();
    let digest = put_dir(&mut batch, nodes);
    batch.commit().unwrap();
    digest
}

fn status(view: &View<'_>) -> ViewStatus {
    view.status(&mut StatusOptions::new()).unwrap()
}

fn collect(store: &Store, at: &Path) -> Digest {
    let mut batch = store.batch().unwrap();
    let collected = batch.collect(at, &mut CollectOptions::new()).unwrap();
    batch.commit().unwrap();
    collected.digest
}

/// Collect `at` without the names that cannot be stored.
fn collect_storable(store: &Store, at: &Path) -> CollectedTree {
    let mut batch = store.batch().unwrap();
    assert_eq!(
        batch
            .collect(at, &mut CollectOptions::new())
            .unwrap_err()
            .code(),
        "invalid_name"
    );
    let mut skip = CollectOptions::new();
    skip.skip_unstorable = true;
    let collected = batch.collect(at, &mut skip).unwrap();
    batch.commit().unwrap();
    collected
}

/// Every entry below `dir` except the marker: path to content, `-> target` or `/`.
fn disk(dir: &Path) -> BTreeMap<String, String> {
    fn walk(root: &Path, dir: &Path, out: &mut BTreeMap<String, String>) {
        for entry in fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            let rel = path.strip_prefix(root).unwrap().to_str().unwrap();
            let rel = rel.replace('\\', "/");
            if rel == MARKER {
                continue;
            }
            let kind = fs::symlink_metadata(&path).unwrap().file_type();
            if kind.is_symlink() {
                let target = fs::read_link(&path).unwrap();
                out.insert(rel, format!("-> {}", target.to_str().unwrap()));
            } else if kind.is_dir() {
                out.insert(rel, "/".to_owned());
                walk(root, &path, out);
            } else {
                out.insert(rel, fs::read_to_string(&path).unwrap());
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(dir, dir, &mut out);
    out
}

fn listing(items: &[(&str, &str)]) -> BTreeMap<String, String> {
    items
        .iter()
        .map(|(k, v)| ((*k).to_owned(), (*v).to_owned()))
        .collect()
}

/// Check that the view shows its tree and nothing else.
fn assert_shows_tree(store: &Store, view: &View<'_>) {
    assert_eq!(status(view), ViewStatus::default());
    assert_eq!(collect(store, view.path()), view.tree());
}

/// Return whether the file system of `dir` finds a file under another case.
fn ignores_case(dir: &Path) -> bool {
    fs::write(dir.join("case-probe"), b"").unwrap();
    let found = dir.join("CASE-PROBE").exists();
    fs::remove_file(dir.join("case-probe")).unwrap();
    found
}

// ---- Containment ----

#[cfg(unix)]
#[test]
fn a_symlink_that_leaves_the_view_through_another_symlink_is_refused() {
    let tmp = TempDir::new("escape");
    let store = new_store(&tmp, Profile::Portable);
    fs::write(tmp.at("secret"), "SECRET").unwrap();
    // `e/f/up` leads to the view root, so `..` after it is the directory above the view.
    let up = || Dir(vec![("f", Dir(vec![("up", Link("../.."))]))]);
    let hostile = put(
        &store,
        &[
            ("e", up()),
            ("peek", Link("e/f/up/../secret")),
            ("z", File("new")),
        ],
    );
    let base = put(&store, &[("z", File("old"))]);

    let err = store
        .view(hostile, tmp.at("v"), &ViewOptions::new())
        .unwrap_err();
    assert_eq!(err.code(), "symlink_escape");
    assert!(!tmp.at("v").exists());

    let (mut view, _) = store.view(base, tmp.at("w"), &ViewOptions::new()).unwrap();
    for force in [false, true] {
        let err = view.update(hostile, None, force).unwrap_err();
        assert_eq!(err.code(), "symlink_escape");
        assert_eq!(disk(view.path()), listing(&[("z", "old")]));
        assert_shows_tree(&store, &view);
    }
}

#[cfg(unix)]
#[test]
fn an_update_that_turns_an_unchanged_symlink_outward_is_refused() {
    let tmp = TempDir::new("redirect");
    let store = new_store(&tmp, Profile::Portable);
    let deep = || Dir(vec![("f", Dir(vec![("g", Dir(vec![("x", File("x"))]))]))]);
    // `s` leads three levels down, so `s/../..` is `e`.
    let base = put(
        &store,
        &[("e", deep()), ("p", Link("s/../..")), ("s", Link("e/f/g"))],
    );
    // With `s` a plain directory, the same `p` leads above the view.
    let target = put(
        &store,
        &[
            ("e", deep()),
            ("p", Link("s/../..")),
            ("s", Dir(vec![("y", File("y"))])),
        ],
    );
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    let before = disk(view.path());
    assert_eq!(
        view.update(target, None, false).unwrap_err().code(),
        "symlink_escape"
    );
    assert_eq!(disk(view.path()), before);
    assert_shows_tree(&store, &view);
}

#[cfg(unix)]
#[test]
fn a_symlink_through_another_symlink_that_stays_inside_is_accepted() {
    let tmp = TempDir::new("inside");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(
        &store,
        &[
            ("a", File("a")),
            ("e", Dir(vec![("f", Dir(vec![("up", Link("../.."))]))])),
            ("ok", Link("e/f/up/a")),
        ],
    );
    let empty = put(&store, &[]);
    let (view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    assert_eq!(fs::read_to_string(view.path().join("ok")).unwrap(), "a");
    let (mut view, _) = store.view(empty, tmp.at("w"), &ViewOptions::new()).unwrap();
    view.update(tree, None, false).unwrap();
    assert_eq!(fs::read_to_string(view.path().join("ok")).unwrap(), "a");
    assert_shows_tree(&store, &view);
}

#[cfg(unix)]
#[test]
fn a_conflict_side_that_leaves_the_view_is_refused_and_the_file_stays() {
    let tmp = TempDir::new("conflict-escape");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(
        &store,
        &[
            ("e", Dir(vec![("f", Dir(vec![("up", Link("../.."))]))])),
            (
                "c",
                Entry(|name| {
                    let mut adds = vec![
                        ConflictTerm::symlink("e/f/up/../secret").unwrap(),
                        ConflictTerm::symlink("inside").unwrap(),
                    ];
                    adds.sort_by_key(ConflictTerm::canonical_key);
                    TreeEntry::conflict(name, vec![], adds).unwrap()
                }),
            ),
        ],
    );
    let (mut view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    fs::write(view.path().join("c"), "my resolution").unwrap();
    let side = view.conflicts()["c"]
        .adds()
        .iter()
        .position(|t| t.target() == Some("e/f/up/../secret"))
        .unwrap();
    let err = view
        .resolve_conflict("c", ConflictChoice::Side(side))
        .unwrap_err();
    assert_eq!(err.code(), "symlink_escape");
    assert_eq!(
        fs::read_to_string(view.path().join("c")).unwrap(),
        "my resolution"
    );
    assert!(view.conflicts().contains_key("c"));
    view.resolve_conflict("c", ConflictChoice::Side(1 - side))
        .unwrap();
    assert_eq!(
        fs::read_link(view.path().join("c")).unwrap(),
        Path::new("inside")
    );
}

#[test]
fn a_root_entry_with_a_name_the_view_needs_is_refused() {
    let tmp = TempDir::new("marker-name");
    let store = new_store(&tmp, Profile::Portable);
    fs::write(tmp.at("victim"), "PRECIOUS").unwrap();
    let base = put(&store, &[("a", File("a"))]);
    let (mut view, _) = store.view(base, tmp.at("w"), &ViewOptions::new()).unwrap();
    let up = || Dir(vec![("f", Dir(vec![("up", Link("../.."))]))]);
    for tree in [
        put(&store, &[(MARKER, Link("e/f/up/../victim")), ("e", up())]),
        put(&store, &[(MARKER, File("user"))]),
        put(&store, &[(".Strongroom-View", File("user"))]),
        put(&store, &[(".strongroom-view-stage-1", File("user"))]),
    ] {
        let err = store
            .view(tree, tmp.at("v"), &ViewOptions::new())
            .unwrap_err();
        assert_eq!(err.code(), "reserved_name");
        assert!(!tmp.at("v").exists());
        assert_eq!(
            view.update(tree, None, true).unwrap_err().code(),
            "reserved_name"
        );
    }
    assert_eq!(fs::read_to_string(tmp.at("victim")).unwrap(), "PRECIOUS");
    assert_shows_tree(&store, &view);

    // Below the root the name means nothing.
    let nested = put(&store, &[("d", Dir(vec![(MARKER, File("user"))]))]);
    view.update(nested, None, false).unwrap();
    assert_shows_tree(&store, &view);
}

#[cfg(unix)]
#[test]
fn a_marker_that_is_a_symlink_is_never_followed() {
    let tmp = TempDir::new("marker-link");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("a"))]);
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    fs::rename(view.path().join(MARKER), tmp.at("elsewhere")).unwrap();
    let outside = fs::read(tmp.at("elsewhere")).unwrap();
    std::os::unix::fs::symlink(tmp.at("elsewhere"), view.path().join(MARKER)).unwrap();
    let empty = put(&store, &[]);
    assert_eq!(
        view.update(empty, None, true).unwrap_err().code(),
        "view_missing"
    );
    assert_eq!(view.clone().remove().unwrap_err().code(), "view_missing");
    assert_eq!(fs::read(tmp.at("elsewhere")).unwrap(), outside);
    assert!(view.path().join("a").exists());
}

// ---- Names that differ only by case, and escaped names ----

#[test]
fn an_update_keeps_names_apart_that_differ_only_by_case() {
    let tmp = TempDir::new("case");
    let store = new_store(&tmp, Profile::Portable);
    let both = put(
        &store,
        &[
            ("Foo", File("upper")),
            ("foo", File("lower")),
            ("z", File("z")),
        ],
    );
    let lower = put(&store, &[("foo", File("lower")), ("z", File("z"))]);
    let upper = put(&store, &[("Foo", File("upper")), ("z", File("z"))]);

    let (mut view, _) = store.view(both, tmp.at("v"), &ViewOptions::new()).unwrap();
    for (tree, want) in [
        (lower, listing(&[("foo", "lower"), ("z", "z")])),
        (
            both,
            listing(&[("%46oo", "upper"), ("foo", "lower"), ("z", "z")]),
        ),
        (upper, listing(&[("Foo", "upper"), ("z", "z")])),
        (
            both,
            listing(&[("%46oo", "upper"), ("foo", "lower"), ("z", "z")]),
        ),
        (upper, listing(&[("Foo", "upper"), ("z", "z")])),
        (lower, listing(&[("foo", "lower"), ("z", "z")])),
        (upper, listing(&[("Foo", "upper"), ("z", "z")])),
    ] {
        view.update(tree, None, false).unwrap();
        assert_eq!(disk(view.path()), want);
        assert_shows_tree(&store, &view);
    }
}

#[test]
fn an_update_keeps_directories_apart_that_differ_only_by_case() {
    let tmp = TempDir::new("case-dir");
    let store = new_store(&tmp, Profile::Portable);
    let upper = put(&store, &[("Src", Dir(vec![("a", File("A"))]))]);
    let both = put(
        &store,
        &[
            ("Src", Dir(vec![("a", File("A")), ("b", File("B"))])),
            ("src", Dir(vec![("a", File("other"))])),
        ],
    );
    let (mut view, _) = store.view(upper, tmp.at("v"), &ViewOptions::new()).unwrap();
    // An edit the update does not touch goes along when its directory is renamed.
    view.update(both, None, false).unwrap();
    assert_shows_tree(&store, &view);
    fs::write(view.path().join("%53rc/a"), "edited").unwrap();
    let less = put(
        &store,
        &[("Src", Dir(vec![("a", File("A")), ("b", File("B"))]))],
    );
    view.update(less, None, false).unwrap();
    assert_eq!(
        disk(view.path()),
        listing(&[("Src", "/"), ("Src/a", "edited"), ("Src/b", "B")])
    );
    assert_eq!(status(&view).modified, ["Src/a"]);
}

#[test]
fn a_name_that_looks_escaped_does_not_overwrite_another_file() {
    let tmp = TempDir::new("percent");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("A", File("upper")), ("a", File("lower"))]);
    let more = put(
        &store,
        &[
            ("%41", File("percent")),
            ("A", File("upper")),
            ("a", File("lower")),
        ],
    );
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    view.update(more, None, false).unwrap();
    assert_eq!(
        disk(view.path()),
        listing(&[("%2541", "percent"), ("%41", "upper"), ("a", "lower")])
    );
    assert_shows_tree(&store, &view);
}

#[test]
fn an_update_never_replaces_an_untracked_file_whose_name_differs_by_case() {
    let tmp = TempDir::new("case-untracked");
    let store = new_store(&tmp, Profile::Portable);
    let folds = ignores_case(&tmp.0);
    let empty = put(&store, &[]);
    let lower = put(&store, &[("foo", File("lower"))]);
    let upper = put(&store, &[("Foo", File("upper"))]);

    let (mut view, _) = store.view(empty, tmp.at("v"), &ViewOptions::new()).unwrap();
    fs::write(view.path().join("Foo"), "mine").unwrap();
    let first = view.update(lower, None, false);
    if folds {
        assert_eq!(first.unwrap_err().code(), "dirty_view");
        assert_eq!(disk(view.path()), listing(&[("Foo", "mine")]));
        view.update(lower, None, true).unwrap();
        assert_eq!(
            disk(view.path()),
            listing(&[("%46oo", "mine"), ("foo", "lower")])
        );
    } else {
        first.unwrap();
        assert_eq!(
            disk(view.path()),
            listing(&[("Foo", "mine"), ("foo", "lower")])
        );
    }
    assert_eq!(status(&view).added, ["Foo"]);

    let (mut view, _) = store.view(empty, tmp.at("w"), &ViewOptions::new()).unwrap();
    fs::write(view.path().join("foo"), "mine").unwrap();
    view.update(upper, None, false).unwrap();
    assert_eq!(fs::read_to_string(view.path().join("foo")).unwrap(), "mine");
    assert_eq!(status(&view).added, ["foo"]);
}

#[test]
fn the_permissive_profile_refuses_names_the_file_system_cannot_keep_apart() {
    let tmp = TempDir::new("case-permissive");
    let store = new_store(&tmp, Profile::Permissive);
    let both = put(&store, &[("Foo", File("upper")), ("foo", File("lower"))]);
    let upper = put(&store, &[("Foo", File("upper"))]);
    let lower = put(&store, &[("foo", File("lower"))]);
    let (mut view, _) = store.view(upper, tmp.at("v"), &ViewOptions::new()).unwrap();
    if ignores_case(&tmp.0) {
        let err = store
            .view(both, tmp.at("w"), &ViewOptions::new())
            .unwrap_err();
        assert_eq!(err.code(), "duplicate_entry");
        assert_eq!(
            view.update(both, None, true).unwrap_err().code(),
            "duplicate_entry"
        );
        assert_eq!(disk(view.path()), listing(&[("Foo", "upper")]));
    } else {
        view.update(both, None, false).unwrap();
    }
    view.update(lower, None, false).unwrap();
    assert_eq!(disk(view.path()), listing(&[("foo", "lower")]));
    assert_shows_tree(&store, &view);
}

// ---- Copied and moved views ----

fn copy_dir(from: &Path, to: &Path) {
    fs::create_dir(to).unwrap();
    for entry in fs::read_dir(from).unwrap() {
        let entry = entry.unwrap();
        fs::copy(entry.path(), to.join(entry.file_name())).unwrap();
    }
}

#[test]
fn a_copy_of_a_view_does_not_open_as_the_original() {
    let tmp = TempDir::new("copied");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    store
        .view(tree, tmp.at("work"), &ViewOptions::new())
        .unwrap();
    fs::write(tmp.at("work").join("unsaved"), "hours of work").unwrap();
    copy_dir(&tmp.at("work"), &tmp.at("backup"));

    assert_eq!(
        store.open_view(tmp.at("backup")).unwrap_err().code(),
        "view_mismatch"
    );
    let view = store.open_view(tmp.at("work")).unwrap();
    assert_eq!(view.path(), tmp.at("work"));
    view.remove().unwrap();
    assert!(!tmp.at("work").exists());
    assert_eq!(
        fs::read_to_string(tmp.at("backup").join("unsaved")).unwrap(),
        "hours of work"
    );
}

#[test]
fn a_moved_view_opens_at_its_new_path() {
    let tmp = TempDir::new("moved");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    let (old, _) = store.view(tree, tmp.at("m1"), &ViewOptions::new()).unwrap();
    fs::rename(tmp.at("m1"), tmp.at("m2")).unwrap();
    // Another directory takes the old path, without being that view.
    fs::create_dir(tmp.at("m1")).unwrap();
    fs::write(tmp.at("m1").join("other"), "other").unwrap();

    let view = store.open_view(tmp.at("m2")).unwrap();
    assert_eq!(view.path(), tmp.at("m2"));
    assert_eq!(view.id(), old.id());
    assert_shows_tree(&store, &view);
    let records = store.views().unwrap();
    assert_eq!(records.len(), 1);
    assert_eq!(Path::new(records[0].at()), tmp.at("m2"));

    assert_eq!(old.remove().unwrap_err().code(), "view_missing");
    view.remove().unwrap();
    assert!(!tmp.at("m2").exists());
    assert!(tmp.at("m1").join("other").exists());
    assert!(store.views().unwrap().is_empty());
}

#[cfg(unix)]
#[test]
fn a_view_that_moved_behind_a_symlink_keeps_its_directory_on_remove() {
    let tmp = TempDir::new("relinked");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    let (old, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    fs::rename(tmp.at("v"), tmp.at("big-disk")).unwrap();
    std::os::unix::fs::symlink(tmp.at("big-disk"), tmp.at("v")).unwrap();
    assert_eq!(old.remove().unwrap_err().code(), "view_mismatch");
    let view = store.open_view(tmp.at("v")).unwrap();
    assert_eq!(view.path(), tmp.at("big-disk"));
    view.remove().unwrap();
    assert!(!tmp.at("big-disk").exists());
}

// ---- Failed and forced updates ----

#[test]
fn an_update_that_cannot_read_an_object_changes_nothing() {
    let tmp = TempDir::new("missing-object");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(
        &store,
        &[("a", File("one")), ("b", File("bee")), ("c", File("sea"))],
    );
    let broken = put(
        &store,
        &[
            ("a", File("two")),
            (
                "b",
                Entry(|name| TreeEntry::blob(name, 3, [7; 32]).unwrap()),
            ),
        ],
    );
    for writable in [true, false] {
        let mut opts = ViewOptions::new();
        opts.writable = writable;
        let at = tmp.at(if writable { "v" } else { "ro" });
        let (mut view, _) = store.view(base, at, &opts).unwrap();
        for force in [false, true] {
            assert_eq!(
                view.update(broken, None, force).unwrap_err().code(),
                "object_missing"
            );
            assert_eq!(view.tree(), base);
            assert_eq!(
                disk(view.path()),
                listing(&[("a", "one"), ("b", "bee"), ("c", "sea")])
            );
            assert_shows_tree(&store, &view);
        }
    }
}

#[cfg(unix)]
#[test]
fn an_update_that_fails_after_moving_files_moves_them_back() {
    let tmp = TempDir::new("roll-back");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(
        &store,
        &[
            ("Case", File("case")),
            ("d", Dir(vec![("x", File("x"))])),
            ("empty", Dir(vec![])),
            ("f", File("f")),
            ("l", Link("f")),
        ],
    );
    // The last check of the update refuses `out`.
    let target = put(
        &store,
        &[
            ("Case", File("case")),
            ("case", File("new")),
            ("d", File("now a file")),
            ("f", Dir(vec![("y", File("y"))])),
            ("out", Link("../elsewhere")),
        ],
    );
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    fs::write(view.path().join("untracked"), "mine").unwrap();
    let before = disk(view.path());
    for force in [false, true] {
        assert_eq!(
            view.update(target, None, force).unwrap_err().code(),
            "symlink_escape"
        );
        assert_eq!(disk(view.path()), before);
    }
}

#[test]
fn a_forced_update_restores_every_path_of_the_tree() {
    let tmp = TempDir::new("force");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(
        &store,
        &[
            ("d", Dir(vec![("x", File("x")), ("y", File("y"))])),
            ("empty", Dir(vec![])),
            ("file", File("file")),
            ("gone", File("gone")),
            ("was-file", File("was")),
        ],
    );
    let other = put(&store, &[("file", File("other"))]);
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    let fresh = disk(view.path());
    let damage = |at: &Path| {
        fs::write(at.join("file"), "edited").unwrap();
        fs::remove_file(at.join("gone")).unwrap();
        fs::remove_dir(at.join("empty")).unwrap();
        remove_sealed_all(at.join("d")).unwrap();
        fs::write(at.join("d"), "a file now").unwrap();
        fs::remove_file(at.join("was-file")).unwrap();
        fs::create_dir(at.join("was-file")).unwrap();
        fs::write(at.join("was-file").join("in"), "in").unwrap();
    };
    damage(view.path());
    // Without force nothing of the user's is touched.
    let edited = disk(view.path());
    view.update(base, None, false).unwrap();
    assert_eq!(disk(view.path()), edited);

    view.update(base, None, true).unwrap();
    assert_eq!(disk(view.path()), fresh);
    assert_shows_tree(&store, &view);

    damage(view.path());
    fs::write(view.path().join("note"), "untracked").unwrap();
    // Files the tree does not have stay where they do not stand in the way.
    view.update(other, None, true).unwrap();
    assert_eq!(
        disk(view.path()),
        listing(&[
            ("d", "a file now"),
            ("file", "other"),
            ("note", "untracked")
        ])
    );
}

#[test]
fn a_forced_update_restores_a_resolved_conflict() {
    let tmp = TempDir::new("force-conflict");
    let store = new_store(&tmp, Profile::Portable);
    let mut b = store.batch().unwrap();
    let mut adds: Vec<ConflictTerm> = ["ours\n", "them\n"]
        .iter()
        .map(|text| {
            let d = b.put(text.as_bytes()).unwrap();
            ConflictTerm::sized(EntryKind::Blob, 5, *d.as_bytes()).unwrap()
        })
        .collect();
    adds.sort_by_key(ConflictTerm::canonical_key);
    let entry = TreeEntry::conflict("c", vec![], adds).unwrap();
    let tree = b.put_tree(&Tree::new(vec![entry]).unwrap()).unwrap();
    b.commit().unwrap();
    let (mut view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    let fresh = disk(view.path());
    view.resolve_conflict("c", ConflictChoice::Side(0)).unwrap();
    assert!(view.conflicts().is_empty());
    view.update(tree, None, true).unwrap();
    assert_eq!(disk(view.path()), fresh);
    assert_eq!(status(&view).conflicts, ["c"]);
}

#[test]
fn what_an_interrupted_update_left_is_reported_and_removed_by_force() {
    let tmp = TempDir::new("leftover");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one"))]);
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    let left = view.path().join(format!("{STAGE_PREFIX}dead"));
    fs::create_dir(&left).unwrap();
    fs::write(left.join("old-0"), "the only copy").unwrap();
    view.update(base, None, false).unwrap();
    assert!(left.exists());
    let st = status(&view);
    assert_eq!(st.quarantined.len(), 1);
    assert!(st.added.is_empty());
    assert_eq!(collect_storable(&store, view.path()).digest, base);
    view.update(base, None, true).unwrap();
    assert!(!left.exists());
    assert_shows_tree(&store, &view);
}

// ---- Empty directories ----

#[test]
fn empty_directories_are_part_of_update_and_status() {
    let tmp = TempDir::new("empty-dirs");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(
        &store,
        &[("a", File("a")), ("d", Dir(vec![("x", File("x"))]))],
    );
    let target = put(
        &store,
        &[
            ("a", File("a")),
            ("d", Dir(vec![])),
            ("logs", Dir(vec![("old", Dir(vec![]))])),
        ],
    );
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    view.update(target, None, false).unwrap();
    assert_eq!(
        disk(view.path()),
        listing(&[("a", "a"), ("d", "/"), ("logs", "/"), ("logs/old", "/")])
    );
    assert_shows_tree(&store, &view);

    fs::create_dir_all(view.path().join("new/deep")).unwrap();
    fs::remove_dir(view.path().join("d")).unwrap();
    let st = status(&view);
    assert_eq!(st.added, ["new/deep"]);
    assert_eq!(st.removed, ["d"]);
    assert_ne!(collect(&store, view.path()), view.tree());
    fs::create_dir(view.path().join("d")).unwrap();
    remove_sealed_all(view.path().join("new")).unwrap();

    view.update(base, None, false).unwrap();
    assert_eq!(
        disk(view.path()),
        listing(&[("a", "a"), ("d", "/"), ("d/x", "x")])
    );
    assert_shows_tree(&store, &view);
}

#[test]
fn a_sparse_view_reports_no_directory_outside_its_paths() {
    let tmp = TempDir::new("empty-sparse");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(
        &store,
        &[
            ("out", Dir(vec![])),
            ("sub", Dir(vec![("in", Dir(vec![])), ("out", Dir(vec![]))])),
        ],
    );
    let mut opts = ViewOptions::new();
    opts.paths = Some(vec!["sub/in".to_owned()]);
    let (mut view, _) = store.view(base, tmp.at("v"), &opts).unwrap();
    assert_eq!(disk(view.path()), listing(&[("sub", "/"), ("sub/in", "/")]));
    assert_shows_tree(&store, &view);
    view.update(base, Some(&["out".to_owned()]), false).unwrap();
    assert_eq!(disk(view.path()), listing(&[("out", "/")]));
    assert_shows_tree(&store, &view);
}

// ---- Updating to what is already on disk ----

#[test]
fn an_edit_that_differs_from_the_target_is_still_refused() {
    let tmp = TempDir::new("still-dirty");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one")), ("f", File("file"))]);
    let target = put(
        &store,
        &[
            ("a", File("two")),
            ("f", Dir(vec![("x", File("x"))])),
            ("n", File("new")),
        ],
    );
    let refused = |edit: &dyn Fn(&Path)| {
        let _ = remove_sealed_all(tmp.at("v"));
        let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
        edit(view.path());
        let before = disk(view.path());
        assert_eq!(
            view.update(target, None, false).unwrap_err().code(),
            "dirty_view"
        );
        assert_eq!(disk(view.path()), before);
    };
    refused(&|at| fs::write(at.join("a"), "my").unwrap());
    refused(&|at| fs::remove_file(at.join("a")).unwrap());
    refused(&|at| fs::write(at.join("n"), "mine").unwrap());
    refused(&|at| {
        fs::create_dir(at.join("n")).unwrap();
        fs::write(at.join("n").join("x"), "mine").unwrap();
    });
    // The user made `f` a directory too, but its `x` is another file.
    refused(&|at| {
        fs::remove_file(at.join("f")).unwrap();
        fs::create_dir(at.join("f")).unwrap();
        fs::write(at.join("f").join("x"), "mine").unwrap();
    });
}

#[test]
fn updating_to_the_tree_just_collected_needs_no_force() {
    let tmp = TempDir::new("collect-update");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(
        &store,
        &[
            ("a", File("one")),
            ("d", Dir(vec![("x", File("x"))])),
            ("f", File("file")),
            ("gone", File("gone")),
        ],
    );
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    let at = view.path().to_path_buf();
    fs::write(at.join("a"), "two").unwrap();
    fs::write(at.join("added"), "added").unwrap();
    fs::create_dir(at.join("empty")).unwrap();
    fs::remove_file(at.join("gone")).unwrap();
    remove_sealed_all(at.join("d")).unwrap();
    fs::write(at.join("d"), "a file now").unwrap();
    fs::remove_file(at.join("f")).unwrap();
    fs::create_dir(at.join("f")).unwrap();
    fs::write(at.join("f").join("y"), "y").unwrap();

    let collected = collect(&store, &at);
    // Edits after the collect, which the update must not lose.
    fs::write(at.join("f").join("later"), "later").unwrap();
    let before = disk(&at);
    let stats = view.update(collected, None, false).unwrap();
    assert_eq!(stats.entries, 0);
    assert_eq!(disk(&at), before);
    assert_eq!(status(&view).added, ["f/later"]);
    fs::remove_file(at.join("f").join("later")).unwrap();
    assert_shows_tree(&store, &view);
}

// ---- View identifiers ----

#[test]
fn a_view_id_that_is_malformed_or_in_use_is_refused_before_anything_is_written() {
    let tmp = TempDir::new("ids");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    let view = |id: &str, name: &str| {
        let mut opts = ViewOptions::new();
        opts.id = Some(id.to_owned());
        let made = store.view(tree, tmp.at(name), &opts).map(|_| ());
        made.map_err(|e| (e.code().to_owned(), tmp.at(name).exists()))
    };
    let refused = |code: &str| Err((code.to_owned(), false));
    let long = "x".repeat(65);
    for id in ["", "x/y", "../../x", "a.b", "a b", "é", &long] {
        assert_eq!(view(id, "bad"), refused("invalid_format"), "{id:?}");
    }
    assert!(store.views().unwrap().is_empty());

    view("same-Id_1", "v1").unwrap();
    assert_eq!(view("same-Id_1", "v2"), refused("view_exists"));
    assert_eq!(store.views().unwrap().len(), 1);
    assert_eq!(Path::new(store.views().unwrap()[0].at()), tmp.at("v1"));
    // The directory was deleted by hand, so the id can be used at the same path again.
    remove_sealed_all(tmp.at("v1")).unwrap();
    assert_eq!(view("same-Id_1", "v2"), refused("view_exists"));
    view("same-Id_1", "v1").unwrap();
    view(&long[..64], "v3").unwrap();
}

// ---- Names that cannot be stored ----

#[test]
fn an_untracked_file_with_an_odd_name_is_reported_and_blocks_nothing() {
    let tmp = TempDir::new("odd-names");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(
        &store,
        &[("a", File("one")), ("d", Dir(vec![("x", File("x"))]))],
    );
    let target = put(
        &store,
        &[("a", File("two")), ("d", Dir(vec![("x", File("x"))]))],
    );
    let mut names = vec!["100%.txt", "%2Estrongroom-view"];
    if cfg!(unix) {
        names.extend(["12:30.log", "Icon\r", "aux.c", "dot."]);
    }
    for (i, name) in names.iter().enumerate() {
        let (mut view, _) = store
            .view(base, tmp.at(&format!("v{i}")), &ViewOptions::new())
            .unwrap();
        fs::write(view.path().join(name), "x").unwrap();
        let st = status(&view);
        assert_eq!(st.quarantined.len(), 1, "{name:?}");
        assert_eq!(st.quarantined[0].path, *name);
        assert!(!st.quarantined[0].reason.is_empty());
        assert!(st.added.is_empty() && st.modified.is_empty() && st.removed.is_empty());

        // The filter sees the name on disk.
        let mut ignore = GlobWalkFilter::new([*name]);
        let ignored = view.status(&mut StatusOptions::with_filter(&mut ignore));
        assert!(ignored.unwrap().is_clean());

        let got = collect_storable(&store, view.path());
        assert_eq!(got.digest, base);
        assert_eq!(got.quarantined, st.quarantined);

        view.update(target, None, false).unwrap();
        assert!(view.path().join(name).exists());
        assert_eq!(fs::read_to_string(view.path().join("a")).unwrap(), "two");
    }
}

#[test]
fn a_second_spelling_of_a_tracked_name_is_reported() {
    let tmp = TempDir::new("two-spellings");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one"))]);
    let target = put(&store, &[("a", File("two"))]);
    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    fs::write(view.path().join("%61"), "mine").unwrap();
    let st = status(&view);
    assert_eq!(st.quarantined[0].path, "%61");
    assert!(st.modified.is_empty());
    assert_eq!(collect_storable(&store, view.path()).digest, base);
    view.update(target, None, false).unwrap();
    assert_eq!(disk(view.path()), listing(&[("%61", "mine"), ("a", "two")]));
}

#[cfg(target_os = "linux")]
#[test]
fn a_file_name_that_is_not_utf8_is_reported() {
    use std::os::unix::ffi::OsStrExt;

    let tmp = TempDir::new("not-utf8");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one"))]);
    let (view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    let name = std::ffi::OsStr::from_bytes(b"bad\xff");
    fs::write(view.path().join(name), "x").unwrap();
    assert_eq!(status(&view).quarantined[0].path, "bad\u{fffd}");
}

// ---- Chunked files ----

/// A tree whose only file `f` has `size` bytes, as its entry says, and the recipe `raw`.
fn put_recipe_file(store: &Store, size: u64, raw: &[u8]) -> Digest {
    let mut batch = store.batch().unwrap();
    let recipe = batch.put(raw).unwrap();
    let entry = TreeEntry::sized(EntryKind::ChunkedBlob, "f", size, *recipe.as_bytes()).unwrap();
    let tree = batch.put_tree(&Tree::new(vec![entry]).unwrap()).unwrap();
    batch.commit().unwrap();
    tree
}

/// An `SRR1` recipe of `total` bytes with the one encoded segment `segment`.
fn recipe(total: u32, segment: &[u8]) -> Vec<u8> {
    let mut raw = b"\x84\x44SRR1".to_vec();
    if total < 24 {
        raw.push(total as u8);
    } else {
        raw.push(0x1a);
        raw.extend(total.to_be_bytes());
    }
    raw.extend(b"\xf6\x81");
    raw.extend(segment);
    raw
}

/// The encoded segment for a hole of `size` bytes.
fn hole(size: u32) -> Vec<u8> {
    let mut raw = b"\x82\x03\x1a".to_vec();
    raw.extend(size.to_be_bytes());
    raw
}

#[test]
fn a_recipe_that_disagrees_with_its_entry_about_the_size_is_refused() {
    const CLAIMED: u32 = 1 << 20;
    let tmp = TempDir::new("recipe-size");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one"))]);
    let hole = recipe(CLAIMED, &hole(CLAIMED));
    let bad = put_recipe_file(&store, 3, &hole);

    let err = store
        .view(bad, tmp.at("new"), &ViewOptions::new())
        .unwrap_err();
    assert_eq!(err.code(), "size_mismatch");
    assert!(!tmp.at("new").exists());

    let (mut view, _) = store.view(base, tmp.at("v"), &ViewOptions::new()).unwrap();
    for force in [false, true] {
        let err = view.update(bad, None, force).unwrap_err();
        assert_eq!(err.code(), "size_mismatch");
        assert_shows_tree(&store, &view);
    }

    let good = put_recipe_file(&store, u64::from(CLAIMED), &hole);
    view.update(good, None, false).unwrap();
    let written = fs::metadata(view.path().join("f")).unwrap().len();
    assert_eq!(written, u64::from(CLAIMED));
}

#[test]
fn a_recipe_part_that_is_larger_than_it_says_is_refused() {
    const CLAIMED: u32 = 1 << 20;
    let tmp = TempDir::new("recipe-part");
    let store = new_store(&tmp, Profile::Portable);
    let mut batch = store.batch().unwrap();
    let inner = batch.put(&recipe(CLAIMED, &hole(CLAIMED))).unwrap();
    let chunk = batch.put(&[7; 4096]).unwrap();
    batch.commit().unwrap();
    // A span of another recipe and a whole object, each with the length 3.
    for (i, (kind, part)) in [(4u8, inner), (0u8, chunk)].into_iter().enumerate() {
        let mut segment = vec![0x83, kind, 0x58, 0x20];
        segment.extend(part.as_bytes());
        segment.push(3);
        let tree = put_recipe_file(&store, 3, &recipe(3, &segment));
        let err = store
            .view(tree, tmp.at(&format!("v{i}")), &ViewOptions::new())
            .unwrap_err();
        assert_eq!(err.code(), "size_mismatch", "segment kind {kind}");
    }
}

// ---- Sidecar files of conflicts ----

/// A term for each text, in the order a conflict entry needs.
fn sides(batch: &mut WriteBatch<'_>, texts: &[&str]) -> Vec<ConflictTerm> {
    let mut terms: Vec<ConflictTerm> = texts
        .iter()
        .map(|text| {
            let d = batch.put(text.as_bytes()).unwrap();
            ConflictTerm::sized(EntryKind::Blob, text.len() as u64, *d.as_bytes()).unwrap()
        })
        .collect();
    terms.sort_by_key(ConflictTerm::canonical_key);
    terms
}

/// A tree with the file `a` and the binary conflict `foo`, which has no form on disk but its
/// sides, and the files `extra`.
fn put_binary_conflict(store: &Store, texts: &[&str], extra: &[(&str, &str)]) -> Digest {
    let mut batch = store.batch().unwrap();
    let a = batch.put(b"one").unwrap();
    let mut entries = vec![
        TreeEntry::blob("a", 3, *a.as_bytes()).unwrap(),
        TreeEntry::conflict("foo", vec![], sides(&mut batch, texts)).unwrap(),
    ];
    for (name, text) in extra {
        let d = batch.put(text.as_bytes()).unwrap();
        entries.push(TreeEntry::blob(*name, text.len() as u64, *d.as_bytes()).unwrap());
    }
    entries.sort_by(|a, b| a.name().as_bytes().cmp(b.name().as_bytes()));
    let tree = batch.put_tree(&Tree::new(entries).unwrap()).unwrap();
    batch.commit().unwrap();
    tree
}

fn with_sides() -> ViewOptions {
    let mut opts = ViewOptions::new();
    opts.materialize_sides = true;
    opts
}

#[test]
fn an_update_never_replaces_an_untracked_file_with_a_sidecar() {
    let tmp = TempDir::new("sidecar");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one"))]);
    let target = put_binary_conflict(&store, &["\0left", "\0right"], &[]);
    let (mut view, _) = store.view(base, tmp.at("v"), &with_sides()).unwrap();
    fs::write(view.path().join("foo.conflict-2"), "my notes").unwrap();
    let before = disk(view.path());

    let err = view.update(target, None, false).unwrap_err();
    assert_eq!(err.code(), "dirty_view");
    assert!(err.to_string().contains("foo.conflict-2"), "{err}");
    assert_eq!(disk(view.path()), before);
    assert_eq!(view.tree(), base);

    view.update(target, None, true).unwrap();
    assert!(disk(view.path())["foo.conflict-2"].starts_with('\0'));
}

#[test]
fn sidecar_files_that_an_update_left_do_not_block_the_next_one() {
    let tmp = TempDir::new("own-sidecar");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one"))]);
    let conflict = put_binary_conflict(&store, &["\0left", "\0right"], &[]);
    let (mut view, _) = store.view(conflict, tmp.at("v"), &with_sides()).unwrap();
    let fresh = disk(view.path());
    view.update(base, None, true).unwrap();
    assert_eq!(
        status(&view).added,
        ["foo.conflict-1", "foo.conflict-2"],
        "sidecar files are untracked"
    );
    view.update(conflict, None, false).unwrap();
    assert_eq!(disk(view.path()), fresh);

    view.update(base, None, true).unwrap();
    fs::write(view.path().join("foo.conflict-1"), "my notes").unwrap();
    let err = view.update(conflict, None, false).unwrap_err();
    assert_eq!(err.code(), "dirty_view");
    assert_eq!(disk(view.path())["foo.conflict-1"], "my notes");
}

#[test]
fn sides_written_on_demand_never_replace_a_file_of_the_user() {
    let tmp = TempDir::new("sides-on-demand");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put_binary_conflict(&store, &["\0left", "\0right"], &[]);
    let (view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    let side = view.path().join("foo.conflict-1");
    fs::write(&side, "my notes").unwrap();
    let before = disk(view.path());
    let err = view.materialize_conflict_sides("foo").unwrap_err();
    assert_eq!(err.code(), "dirty_view");
    assert_eq!(disk(view.path()), before);

    fs::remove_file(&side).unwrap();
    for _ in 0..2 {
        view.materialize_conflict_sides("foo").unwrap();
        assert_eq!(disk(view.path()).len(), 3);
    }
}

#[test]
fn a_sidecar_never_takes_the_name_of_an_entry_of_the_tree() {
    let tmp = TempDir::new("sidecar-tracked");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one"))]);
    for (i, name) in ["foo.conflict-1", "FOO.conflict-1"].into_iter().enumerate() {
        let tree = put_binary_conflict(&store, &["\0left", "\0right"], &[(name, "tracked")]);
        let (fresh, _) = store
            .view(tree, tmp.at(&format!("fresh{i}")), &with_sides())
            .unwrap();
        let (mut moved, _) = store
            .view(base, tmp.at(&format!("moved{i}")), &with_sides())
            .unwrap();
        moved.update(tree, None, false).unwrap();
        for view in [&fresh, &moved] {
            let found = disk(view.path());
            let names: Vec<&str> = found.keys().map(String::as_str).collect();
            let mut expected = vec!["a", "foo.conflict-2", name];
            expected.sort_unstable();
            assert_eq!(names, expected);
            assert_eq!(found[name], "tracked");
            let st = status(view);
            assert_eq!(st.added, ["foo.conflict-2"]);
            assert!(st.modified.is_empty() && st.removed.is_empty());
        }
        moved.update(tree, None, true).unwrap();
        assert_eq!(disk(moved.path())[name], "tracked");
    }
}

/// Names that are valid on the file system of the test and that the portable profile refuses.
fn unstorable_names() -> Vec<&'static str> {
    let mut names = vec!["cafe\u{301}.txt"];
    if cfg!(unix) {
        names.extend(["aux.c", "what?.md", "12:30.log"]);
    }
    names
}

#[test]
fn collect_refuses_a_directory_with_names_it_cannot_store() {
    let tmp = TempDir::new("unstorable");
    let store = new_store(&tmp, Profile::Portable);
    let src = tmp.at("src");
    fs::create_dir_all(src.join("logs")).unwrap();
    fs::write(src.join("ok"), "ok").unwrap();
    let names = unstorable_names();
    for name in &names {
        fs::write(src.join(name), "x").unwrap();
        fs::write(src.join("logs").join(name), "x").unwrap();
    }

    let mut batch = store.batch().unwrap();
    let err = batch.collect(&src, &mut CollectOptions::new()).unwrap_err();
    assert_eq!(err.code(), "invalid_name");
    let text = err.to_string();
    for name in &names {
        assert!(text.contains(&format!("{name:?}")), "{name:?} in {text}");
        let below = format!("logs/{name}");
        assert!(text.contains(&format!("{below:?}")), "{below:?} in {text}");
    }
    assert!(!text.contains("\"ok\""), "{text}");

    // Nothing of the failed walk is in the batch.
    batch.commit().unwrap();
    assert!(store.objects().unwrap().is_empty());

    // The same names are left out and reported when the caller asks for that.
    let mut batch = store.batch().unwrap();
    let mut skip = CollectOptions::new();
    skip.skip_unstorable = true;
    let got = batch.collect(&src, &mut skip).unwrap();
    batch.commit().unwrap();
    let skipped: Vec<&str> = got.quarantined.iter().map(|q| q.path.as_str()).collect();
    let mut expected: Vec<String> = names.iter().map(|n| (*n).to_owned()).collect();
    expected.extend(names.iter().map(|n| format!("logs/{n}")));
    expected.sort_unstable();
    assert_eq!(skipped, expected);
    let (view, _) = store
        .view(got.digest, tmp.at("v"), &ViewOptions::new())
        .unwrap();
    assert_eq!(disk(view.path()), listing(&[("logs", "/"), ("ok", "ok")]));
}

#[test]
fn a_filter_decides_about_a_name_that_cannot_be_stored() {
    let tmp = TempDir::new("unstorable-filter");
    let store = new_store(&tmp, Profile::Portable);
    let src = tmp.at("src");
    fs::create_dir(&src).unwrap();
    fs::write(src.join("ok"), "ok").unwrap();
    fs::write(src.join("cafe\u{301}.txt"), "x").unwrap();
    let mut batch = store.batch().unwrap();
    let mut ignore = GlobWalkFilter::new(["*.txt"]);
    let ignored = batch
        .collect(&src, &mut CollectOptions::with_filter(&mut ignore))
        .unwrap();
    assert!(ignored.quarantined.is_empty());
    let mut set_apart = GlobWalkFilter::default().with_quarantine_glob("*.txt", "not ours");
    let apart = batch
        .collect(&src, &mut CollectOptions::with_filter(&mut set_apart))
        .unwrap();
    assert_eq!(apart.quarantined.len(), 1);
    assert_eq!(apart.quarantined[0].reason, "not ours");
    assert_eq!(apart.digest, ignored.digest);
}

#[test]
fn the_error_about_names_lists_a_limited_number_of_them() {
    let tmp = TempDir::new("unstorable-many");
    let store = new_store(&tmp, Profile::Portable);
    let src = tmp.at("src");
    fs::create_dir(&src).unwrap();
    for i in 0..25 {
        fs::write(src.join(format!("{i:02}-cafe\u{301}")), "x").unwrap();
    }
    let mut batch = store.batch().unwrap();
    let err = batch.collect(&src, &mut CollectOptions::new()).unwrap_err();
    assert!(err.to_string().contains("and 5 more"), "{err}");
}

// ---- What a view remembers ----

#[test]
fn a_view_keeps_the_profile_it_was_made_with() {
    let tmp = TempDir::new("own-profile");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("100%41.txt", File("x"))]);
    let target = put(&store, &[("100%41.txt", File("y")), ("%42", File("z"))]);
    let mut opts = ViewOptions::new();
    opts.profile = Some(Profile::Permissive);
    let (view, _) = store.view(tree, tmp.at("v"), &opts).unwrap();
    assert_shows_tree(&store, &view);

    let mut view = store.open_view(tmp.at("v")).unwrap();
    assert_shows_tree(&store, &view);
    view.update(target, None, false).unwrap();
    assert_eq!(
        disk(view.path()),
        listing(&[("%42", "z"), ("100%41.txt", "y")])
    );
    assert_shows_tree(&store, &view);

    let by_id = store.open_view(view.id()).unwrap();
    assert_shows_tree(&store, &by_id);
}

#[test]
fn an_opened_view_still_writes_the_sides_of_conflicts() {
    let tmp = TempDir::new("own-sides");
    let store = new_store(&tmp, Profile::Portable);
    let base = put(&store, &[("a", File("one"))]);
    let target = put_binary_conflict(&store, &["\0left", "\0right"], &[]);
    store.view(base, tmp.at("v"), &with_sides()).unwrap();
    let mut view = store.open_view(tmp.at("v")).unwrap();
    view.update(target, None, false).unwrap();
    assert!(view.path().join("foo.conflict-1").exists());
    assert!(view.path().join("foo.conflict-2").exists());
}

// ---- Records of views ----

/// Sweep options under which the age of an object protects nothing.
fn sweep_ignoring_age() -> SweepOptions {
    let mut opts = SweepOptions::default();
    opts.grace_ns = -60_000_000_000;
    opts
}

#[test]
fn a_moved_view_keeps_its_objects_when_something_else_takes_its_path() {
    type Taker = fn(&Store, Digest, &Path);
    let takers: [(&str, Taker); 3] = [
        ("view", |store, tree, at| {
            store.view(tree, at, &ViewOptions::new()).unwrap();
        }),
        ("directory", |_, _, at| fs::create_dir(at).unwrap()),
        ("file", |_, _, at| fs::write(at, "a file").unwrap()),
    ];
    for (what, take) in takers {
        let tmp = TempDir::new("path-taken");
        let store = new_store(&tmp, Profile::Portable);
        let tree = put(&store, &[("a", File("one"))]);
        let other = put(&store, &[("a", File("two"))]);
        let (view, _) = store.view(tree, tmp.at("p"), &ViewOptions::new()).unwrap();
        let id = view.id().to_owned();
        fs::rename(tmp.at("p"), tmp.at("q")).unwrap();
        take(&store, other, &tmp.at("p"));

        let report = store.sweep(&sweep_ignoring_age()).unwrap();
        assert_eq!(report.missing_views, [id.as_str()], "{what}");
        assert_eq!(store.state(tree).unwrap(), ObjectState::Present, "{what}");

        let view = store.open_view(tmp.at("q")).unwrap();
        assert_eq!(view.id(), id, "{what}");
        assert_shows_tree(&store, &view);
        let report = store.sweep(&sweep_ignoring_age()).unwrap();
        assert!(report.missing_views.is_empty(), "{what}");
        assert_eq!(store.state(tree).unwrap(), ObjectState::Present, "{what}");
    }
}

#[test]
fn opening_a_view_without_a_record_records_it_again() {
    let tmp = TempDir::new("no-record");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    let (view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    let record = view.record().clone();
    remove_sealed_all(store.root().join("index/views")).unwrap();
    assert!(store.views().unwrap().is_empty());

    let view = store.open_view(tmp.at("v")).unwrap();
    assert_eq!(store.views().unwrap(), [record]);
    store.sweep(&sweep_ignoring_age()).unwrap();
    assert_shows_tree(&store, &view);
}

#[test]
fn a_view_without_a_record_whose_objects_are_gone_does_not_open() {
    let tmp = TempDir::new("objects-gone");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(
        &store,
        &[("a", File("one")), ("d", Dir(vec![("b", File("b"))]))],
    );
    store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    remove_sealed_all(store.root().join("index/views")).unwrap();
    // A sweep that keeps the root directory alone is not possible, so everything goes.
    store.sweep(&sweep_ignoring_age()).unwrap();
    assert_eq!(store.state(tree).unwrap(), ObjectState::Absent);

    let err = store.open_view(tmp.at("v")).unwrap_err();
    assert_eq!(err.code(), "object_missing");
    assert!(err.to_string().contains("no record"), "{err}");
    assert!(store.views().unwrap().is_empty());
    assert_eq!(
        disk(&tmp.at("v")),
        listing(&[("a", "one"), ("d", "/"), ("d/b", "b")])
    );
}

#[test]
fn collect_refuses_a_sparse_view_whose_tree_is_gone() {
    let tmp = TempDir::new("sparse-gone");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one")), ("b", File("two"))]);
    let mut opts = ViewOptions::new();
    opts.paths = Some(vec!["a".to_owned()]);
    let (view, _) = store.view(tree, tmp.at("v"), &opts).unwrap();
    store.forget_view(view.id()).unwrap();
    store.sweep(&sweep_ignoring_age()).unwrap();

    // Nothing else knows that `b` exists.
    let mut batch = store.batch().unwrap();
    let err = batch
        .collect(tmp.at("v"), &mut CollectOptions::new())
        .unwrap_err();
    assert_eq!(err.code(), "object_missing");
    let mut named = CollectOptions::new();
    named.names = Some(vec!["a".to_owned()]);
    batch.collect(tmp.at("v"), &mut named).unwrap();
}

#[test]
fn several_views_recorded_at_one_path_open_by_id_alone() {
    let tmp = TempDir::new("same-path");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    let mut ids = Vec::new();
    for _ in 0..2 {
        let (view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
        ids.push(view.id().to_owned());
        remove_sealed_all(tmp.at("v")).unwrap();
    }

    let err = store.open_view(tmp.at("v")).unwrap_err();
    assert_eq!(err.code(), "view_mismatch");
    for id in &ids {
        assert!(err.to_string().contains(id.as_str()), "{err}");
    }
    // By id it opens, and is removed without its directory.
    store.open_view(&ids[0]).unwrap().remove().unwrap();
    assert_eq!(store.open_view(tmp.at("v")).unwrap().id(), ids[1]);
}

#[test]
fn a_handle_never_acts_on_the_view_that_took_its_path() {
    let tmp = TempDir::new("taken-handle");
    let store = new_store(&tmp, Profile::Portable);
    let one = put(&store, &[("a", File("one"))]);
    let two = put(&store, &[("a", File("two"))]);
    let (mut old, _) = store.view(one, tmp.at("p"), &ViewOptions::new()).unwrap();
    fs::rename(tmp.at("p"), tmp.at("q")).unwrap();
    let (new, _) = store.view(two, tmp.at("p"), &ViewOptions::new()).unwrap();

    let err = old.status(&mut StatusOptions::new()).unwrap_err();
    assert_eq!(err.code(), "view_mismatch");
    let err = old.update(two, None, true).unwrap_err();
    assert_eq!(err.code(), "view_mismatch");
    let err = old.clone().remove().unwrap_err();
    assert_eq!(err.code(), "view_mismatch");
    assert_shows_tree(&store, &new);

    assert!(store.forget_view(old.id()).unwrap());
    assert!(tmp.at("q").join("a").exists());
    assert_eq!(store.views().unwrap(), [new.record().clone()]);
}

#[test]
fn forgetting_a_view_needs_its_exact_id() {
    let tmp = TempDir::new("forget");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    let mut opts = ViewOptions::new();
    opts.id = Some("work".to_owned());
    store.view(tree, tmp.at("v"), &opts).unwrap();

    let err = store.forget_view("../work").unwrap_err();
    assert_eq!(err.code(), "invalid_format");
    assert!(!store.forget_view("WORK").unwrap());
    assert_eq!(store.views().unwrap().len(), 1);
    assert!(store.forget_view("work").unwrap());
    assert!(store.views().unwrap().is_empty());
}

#[test]
fn opening_a_view_brings_an_older_record_up_to_date() {
    let tmp = TempDir::new("older-record");
    let store = new_store(&tmp, Profile::Portable);
    let one = put(&store, &[("a", File("one"))]);
    let two = put(&store, &[("a", File("two"))]);
    let (mut view, _) = store.view(one, tmp.at("v"), &ViewOptions::new()).unwrap();
    let record = record_path(&store, view.id());
    let older = fs::read(&record).unwrap();
    view.update(two, None, false).unwrap();
    // What a process leaves that ends between the marker and the record.
    fs::write(&record, older).unwrap();
    assert_eq!(store.views().unwrap()[0].tree(), one);

    assert_eq!(store.open_view(tmp.at("v")).unwrap().tree(), two);
    assert_eq!(store.views().unwrap(), [view.record().clone()]);
}

#[test]
fn a_lost_index_costs_nothing_once_its_views_are_open_again() {
    let tmp = TempDir::new("lost-index");
    let window = NamespaceConfig::new(
        MutationMode::Volatile,
        MergeMode::Conflict,
        HistoryMode::Window,
        Some(2),
        DurabilityMode::None,
        Profile::Portable,
        Vec::new(),
    )
    .unwrap();
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.namespaces = vec![Namespace::new("live", window).unwrap()];
    let root = tmp.at("store");
    let store = Store::create(&root, Algorithm::Sha256, &opts).unwrap();
    let commit = |store: &Store, data: &[u8]| {
        let mut batch = store.batch().unwrap();
        let digest = batch.put(data).unwrap();
        batch
            .set_ref("k", digest, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        batch
            .commit_refs("live", &RefCommitOptions::default())
            .unwrap();
    };
    for n in 0..5u8 {
        commit(&store, &[n; 20]);
    }
    let tree = put(&store, &[("a", File("one"))]);
    store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    store.sweep(&sweep_ignoring_age()).unwrap();
    drop(store);
    remove_sealed_all(root.join("index")).unwrap();

    let store = Store::open(&root, &opts).unwrap();
    let view = store.open_view(tmp.at("v")).unwrap();
    // The start of the history is unknown, so a sweep deletes nothing.
    let err = store.sweep(&sweep_ignoring_age()).unwrap_err();
    assert_eq!(err.code(), "object_missing");
    assert_eq!(store.state(tree).unwrap(), ObjectState::Present);
    commit(&store, b"more");
    store.sweep(&sweep_ignoring_age()).unwrap();
    assert_eq!(store.namespace_history("live", None).unwrap().len(), 2);
    assert_shows_tree(&store, &view);
}

// ---- Markers and records of other versions ----

fn record_path(store: &Store, id: &str) -> PathBuf {
    store.root().join(format!("index/views/{id}.cbor"))
}

/// Rewrite the map in `file` with `key` added, as a version would that knows more keys.
fn add_key(file: &Path, key: &str) {
    let raw = fs::read(file).unwrap();
    let value = Reader::new(&raw).read_value().unwrap();
    let mut map = value.into_map().unwrap();
    map.insert(key, Value::Bool(true));
    let mut out = Vec::new();
    Writer::new(&mut out).write_value(&Value::Map(map)).unwrap();
    fs::write(file, out).unwrap();
}

#[test]
fn a_key_that_must_be_known_stops_every_operation() {
    for in_record in [true, false] {
        let tmp = TempDir::new("must-know");
        let store = new_store(&tmp, Profile::Portable);
        let tree = put(&store, &[("a", File("one"))]);
        let next = put(&store, &[("a", File("two"))]);
        let (mut view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
        let file = if in_record {
            record_path(&store, view.id())
        } else {
            tmp.at("v").join(".strongroom-view")
        };
        add_key(&file, "layers");
        let before = fs::read(&file).unwrap();

        let codes = [
            store.sweep(&sweep_ignoring_age()).unwrap_err().code(),
            store.open_view(tmp.at("v")).unwrap_err().code(),
            view.status(&mut StatusOptions::new()).unwrap_err().code(),
            view.update(next, None, true).unwrap_err().code(),
            view.resolve_conflict("a", ConflictChoice::Working)
                .unwrap_err()
                .code(),
            store
                .batch()
                .unwrap()
                .collect(tmp.at("v"), &mut CollectOptions::new())
                .unwrap_err()
                .code(),
            view.clone().remove().unwrap_err().code(),
        ];
        assert_eq!(codes, ["invalid_key"; 7], "in_record: {in_record}");
        assert_eq!(fs::read(&file).unwrap(), before);
        assert_eq!(disk(&tmp.at("v")), listing(&[("a", "one")]));
        assert_eq!(store.state(tree).unwrap(), ObjectState::Present);
        assert!(store.forget_view(view.id()).unwrap());
    }
}

#[test]
fn a_key_that_is_optional_changes_nothing() {
    let tmp = TempDir::new("may-know");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    let (view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    add_key(&record_path(&store, view.id()), "opt_note");
    add_key(&tmp.at("v").join(".strongroom-view"), "opt_note");

    let report = store.sweep(&sweep_ignoring_age()).unwrap();
    assert!(report.missing_views.is_empty());
    assert_eq!(store.state(tree).unwrap(), ObjectState::Present);
    let mut view = store.open_view(tmp.at("v")).unwrap();
    assert_shows_tree(&store, &view);
    let next = put(&store, &[("a", File("two"))]);
    view.update(next, None, false).unwrap();
    assert_shows_tree(&store, &view);
    view.remove().unwrap();
}

#[test]
fn a_marker_with_other_settings_than_the_record_is_refused() {
    let tmp = TempDir::new("settings-differ");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("a", File("one"))]);
    let mut opts = ViewOptions::new();
    opts.id = Some("same".to_owned());
    store.view(tree, tmp.at("a"), &opts).unwrap();
    type Change = fn(&mut ViewOptions);
    let changes: [(&str, Change); 3] = [
        ("profile", |o| o.profile = Some(Profile::Permissive)),
        ("writable", |o| o.writable = false),
        ("materialize_sides", |o| o.materialize_sides = true),
    ];
    for (n, (what, change)) in changes.into_iter().enumerate() {
        // A second view with the same id, under the record of the first.
        let twin = tmp.at(&format!("twin-{n}"));
        let mut other = opts.clone();
        change(&mut other);
        let record = record_path(&store, "same");
        let saved = fs::read(&record).unwrap();
        fs::remove_file(&record).unwrap();
        store.view(tree, &twin, &other).unwrap();
        fs::write(&record, saved).unwrap();

        let err = store.open_view(&twin).unwrap_err();
        assert_eq!(err.code(), "view_mismatch", "{what}");
        assert!(err.to_string().contains(what), "{err}");
    }
}

#[test]
fn collect_refuses_another_profile_than_the_view_has() {
    let tmp = TempDir::new("other-profile");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("100%41.txt", File("x"))]);
    store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    let mut opts = CollectOptions::new();
    opts.profile = Some(Profile::Permissive);
    let mut batch = store.batch().unwrap();
    let err = batch.collect(tmp.at("v"), &mut opts).unwrap_err();
    assert_eq!(err.code(), "view_mismatch");
    opts.profile = Some(Profile::Portable);
    assert_eq!(batch.collect(tmp.at("v"), &mut opts).unwrap().digest, tree);
}

#[test]
fn collect_refuses_a_view_whose_marker_is_damaged() {
    let tmp = TempDir::new("bad-marker");
    let store = new_store(&tmp, Profile::Portable);
    let tree = put(&store, &[("what?.md", File("x"))]);
    let (view, _) = store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    fs::write(view.path().join(".strongroom-view"), b"\xff").unwrap();
    let mut batch = store.batch().unwrap();
    let err = batch
        .collect(view.path(), &mut CollectOptions::new())
        .unwrap_err();
    assert_eq!(err.code(), "invalid_cbor");
}

#[test]
fn a_view_of_another_store_is_read_under_its_own_profile() {
    let tmp = TempDir::new("foreign-view");
    let store = new_store(&tmp, Profile::Portable);
    let second = TempDir::new("foreign-store");
    let other = new_store(&second, Profile::Permissive);
    let tree = put(&store, &[("what?.md", File("x")), ("100%41", File("y"))]);
    store.view(tree, tmp.at("v"), &ViewOptions::new()).unwrap();
    let mut batch = other.batch().unwrap();
    let collected = batch
        .collect(tmp.at("v"), &mut CollectOptions::new())
        .unwrap();
    assert_eq!(collected.digest, tree);
}

// ---- Any sequence of updates ----

/// A small xorshift generator, so that every run sees the same trees.
struct Rng(u64);

impl Rng {
    fn below(&mut self, n: usize) -> usize {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        usize::try_from(self.0 % n as u64).unwrap()
    }
}

const NAMES: [&str; 8] = ["foo", "Foo", "FOO", "%46oo", "aux", "b", "B", "z"];

fn random_dir(rng: &mut Rng, depth: usize) -> Vec<(&'static str, Node)> {
    let mut nodes = Vec::new();
    for name in NAMES {
        let node = match rng.below(6) {
            0 | 1 => File(["one", "two", "three"][rng.below(3)]),
            2 if depth > 0 => Dir(random_dir(rng, depth - 1)),
            3 if cfg!(unix) => Link(["foo", "z/b", "nowhere"][rng.below(3)]),
            _ => continue,
        };
        nodes.push((name, node));
    }
    nodes
}

fn logical_path(disk_path: &str) -> String {
    let names: Vec<String> = disk_path
        .split('/')
        .map(|name| unescape_name(name).unwrap())
        .collect();
    names.join("/")
}

/// [`disk`] by logical path: a file keeps an escaped name that an untracked neighbour made
/// necessary until an update changes its directory.
fn logical_disk(dir: &Path) -> BTreeMap<String, String> {
    let nodes = disk(dir).into_iter();
    nodes
        .map(|(path, node)| (logical_path(&path), node))
        .collect()
}

/// Edit, delete or replace a few entries below `dir`.
fn random_damage(rng: &mut Rng, dir: &Path) {
    let mut paths: Vec<PathBuf> = disk(dir).keys().map(|rel| dir.join(rel)).collect();
    for _ in 0..3.min(paths.len()) {
        let path = paths.swap_remove(rng.below(paths.len()));
        if fs::symlink_metadata(&path).is_err() {
            continue;
        }
        match rng.below(3) {
            0 => remove_sealed_all(&path).unwrap(),
            1 => {
                remove_sealed_all(&path).unwrap();
                fs::write(&path, "damaged").unwrap();
            }
            _ => {
                remove_sealed_all(&path).unwrap();
                fs::create_dir(&path).unwrap();
            }
        }
    }
}

#[test]
fn any_sequence_of_updates_ends_like_a_fresh_checkout() {
    let tmp = TempDir::new("sequence");
    let store = new_store(&tmp, Profile::Portable);
    let empty = put(&store, &[]);
    let mut rng = Rng(0x5eed_1234_5678_9abc);
    let (mut view, _) = store.view(empty, tmp.at("v"), &ViewOptions::new()).unwrap();
    let mut done = 0;
    for round in 0..120 {
        let nodes = random_dir(&mut rng, 2);
        let tree = put(&store, &nodes);
        // Random symlinks can form a loop, which a checkout refuses.
        let Ok((fresh, _)) = store.view(tree, tmp.at("fresh"), &ViewOptions::new()) else {
            let before = disk(view.path());
            assert!(view.update(tree, None, true).is_err());
            assert_eq!(disk(view.path()), before, "round {round}");
            continue;
        };
        let want = logical_disk(fresh.path());
        fresh.remove().unwrap();
        done += 1;

        let damaged = round % 2 == 1;
        if damaged {
            random_damage(&mut rng, view.path());
            // What is on disk may be lost only under force.
            let before = disk(view.path());
            if let Err(err) = view.update(tree, None, false) {
                assert_eq!(err.code(), "dirty_view", "round {round}");
                assert_eq!(disk(view.path()), before, "round {round}");
            }
            view.update(tree, None, true).unwrap();
            // Files the user put where the tree has nothing stay.
            loop {
                // A directory is reported once the last file in it is gone.
                let added = status(&view).added;
                if added.is_empty() {
                    break;
                }
                for path in disk(view.path()).into_keys() {
                    if added.contains(&logical_path(&path)) {
                        remove_sealed_all(view.path().join(path)).unwrap();
                    }
                }
            }
            view.update(tree, None, true).unwrap();
        } else {
            view.update(tree, None, false).unwrap();
        }
        assert_eq!(logical_disk(view.path()), want, "round {round}");
        assert_shows_tree(&store, &view);
    }
    assert!(done > 40, "only {done} rounds had a tree without loops");
}
