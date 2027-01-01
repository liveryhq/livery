#![cfg(feature = "fs")]

//! Named behavioral regression tests for data-safety, concurrency, self-healing, and
//! bounded-memory invariants across `View`, `sweep`, `compact`, `erase`, `scrub`,
//! `index/midx` + `index/midx.log`, `index/dag` + `index/dag.log`, thin packs, remote
//! fetches, HTTP redirects, and linear-space 3-way text merge.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Barrier};
use std::thread;
use std::time::{Duration, SystemTime};

use livery_cbor::{Value, Writer};
use livery_os::remove_sealed_all;
use livery_strongroom::internals::pad_len_8;
use livery_strongroom::{
    Algorithm, CollectOptions, CompactOptions, Digest, DurabilityMode, Encoding, EntryKind,
    ExportOptions, FillPolicy, FolderSource, HistoryMode, KIND_HINT_BLOB, MAGIC_PACK, MergeMode,
    MergeOptions, MutationMode, Namespace, NamespaceConfig, ObjectState, PACK_HEADER_SIZE, Profile,
    RefCommitOptions, RefExpect, Source, StatusOptions, StoragePolicy, Store, StoreOptions,
    Subject, SubjectKind, SweepOptions, Tree, TreeEntry, Version, ViewOptions, WriteBatch,
    compute_digest_bytes, diff3_text_merge,
};

static TMP_COUNTER: AtomicU64 = AtomicU64::new(1);

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        let id = TMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        let dir =
            std::env::temp_dir().join(format!("livery-sr-reg-{label}-{}-{id}", std::process::id()));
        let _ = remove_sealed_all(&dir);
        fs::create_dir_all(&dir).expect("create temp dir");
        Self(dir)
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = remove_sealed_all(&self.0);
    }
}

fn new_store(root: PathBuf, namespaces: Vec<Namespace>) -> Store {
    let mut opts = StoreOptions::new();
    opts.namespaces = namespaces;
    opts.durability = Some(DurabilityMode::None);
    opts.policy = StoragePolicy::new(256, 16_384, 5, 3, NamespaceConfig::default(), Some(4096))
        .expect("policy");
    Store::create(root, Algorithm::Sha256, &opts).expect("create store")
}

#[test]
fn view_update_preserves_untracked_files_under_replaced_directory() {
    let tmp = TempDir::new("untracked-dir-to-file");
    let store = new_store(tmp.path().join("store"), Vec::new());

    let mut b = store.batch().unwrap();
    let readme = b.put(b"hello\n").unwrap();
    let foo_blob = b.put(b"foo-is-now-a-file\n").unwrap();
    let t1 = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("README.md", 6, *readme.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let t2 = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("README.md", 6, *readme.as_bytes()).unwrap(),
                TreeEntry::blob("foo", 18, *foo_blob.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    b.commit().unwrap();

    let checkout = tmp.path().join("work");
    let (mut view, _) = store.view(t1, &checkout, &ViewOptions::default()).unwrap();

    // User creates untracked `foo/notes.txt` inside the checkout.
    fs::create_dir_all(checkout.join("foo")).unwrap();
    fs::write(
        checkout.join("foo").join("notes.txt"),
        b"precious user notes",
    )
    .unwrap();

    let err = view.update(t2, None, false).unwrap_err();
    assert_eq!(err.code(), "dirty_view");
    assert_eq!(
        fs::read(checkout.join("foo").join("notes.txt")).unwrap(),
        b"precious user notes",
        "View::update without force must never delete untracked files inside a directory replaced by a file"
    );
}

#[cfg(unix)]
#[test]
fn view_update_refuses_symlink_directory_escape() {
    let tmp = TempDir::new("symlink-escape");
    let store = new_store(tmp.path().join("store"), Vec::new());

    let outside_dir = tmp.path().join("outside");
    fs::create_dir_all(&outside_dir).unwrap();
    let victim = outside_dir.join("pwn.txt");
    fs::write(&victim, b"untouched-outside-secret").unwrap();

    let mut b = store.batch().unwrap();
    let d_old = b.put(b"old\n").unwrap();
    let d_new = b.put(b"overwritten!\n").unwrap();
    let sub1 = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("old.txt", 4, *d_old.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let sub2 = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("old.txt", 4, *d_old.as_bytes()).unwrap(),
                TreeEntry::blob("pwn.txt", 13, *d_new.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let t1 = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::sized(EntryKind::Tree, "sub", 0, *sub1.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let t2 = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::sized(EntryKind::Tree, "sub", 0, *sub2.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    b.commit().unwrap();

    let checkout = tmp.path().join("work");
    let (mut view, _) = store.view(t1, &checkout, &ViewOptions::default()).unwrap();

    // Replace tracked directory `sub` on disk with a symlink pointing outside the checkout.
    remove_sealed_all(checkout.join("sub")).unwrap();
    std::os::unix::fs::symlink(&outside_dir, checkout.join("sub")).unwrap();

    assert!(view.update(t2, None, false).is_err());
    assert_eq!(
        fs::read(&victim).unwrap(),
        b"untouched-outside-secret",
        "View::update without force must never traverse a symlinked parent directory"
    );

    // Even with `force = true`, `View::update` must unlink the rogue symlink and create a
    // real directory inside the checkout, leaving `outside_dir/pwn.txt` untouched!
    view.update(t2, None, true).unwrap();
    assert_eq!(
        fs::read(&victim).unwrap(),
        b"untouched-outside-secret",
        "View::update with force must replace the symlink rather than writing through it"
    );
    assert!(
        !fs::symlink_metadata(checkout.join("sub"))
            .unwrap()
            .file_type()
            .is_symlink()
    );
    assert_eq!(
        fs::read(checkout.join("sub").join("pwn.txt")).unwrap(),
        b"overwritten!\n"
    );
}

#[test]
fn pruning_windowed_namespace_preserves_shared_commit_in_full_namespace() {
    let tmp = TempDir::new("per-ns-prune");
    let win_ns = Namespace::new(
        "windowed",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Conflict,
            HistoryMode::Window,
            Some(1),
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let full_ns = Namespace::new(
        "full",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Conflict,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();

    let store = new_store(tmp.path().join("store"), vec![win_ns, full_ns]);

    // Commit identical root payload in both `"full"` and `"windowed"`, producing the exact
    // same `SRV1` namespace commit digest on both heads.
    let mut b0 = store.batch().unwrap();
    let shared_blob = b0.put(b"shared-genesis-payload").unwrap();
    let shared_tree = b0
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("f.txt", 22, *shared_blob.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    b0.set_ref("trunk", shared_tree, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let full_head = b0
        .commit_refs("full", &RefCommitOptions::default())
        .unwrap();

    let mut b1 = store.batch().unwrap();
    b1.set_ref("trunk", shared_tree, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let win_head_0 = b1
        .commit_refs("windowed", &RefCommitOptions::default())
        .unwrap();
    assert_eq!(
        full_head, win_head_0,
        "identical initial namespace commits share the same SRV1 digest"
    );

    // Advance `"windowed"` twice (`window = 1`), recording a `PrunedCut` on `win_head_0`
    // scoped strictly to `"windowed"`.
    for step in 1..=2u32 {
        let mut bn = store.batch().unwrap();
        let next_blob = bn.put(format!("win-step-{step}").as_bytes()).unwrap();
        let next_tree = bn
            .put_tree(
                &Tree::new(vec![
                    TreeEntry::blob("f.txt", 10, *next_blob.as_bytes()).unwrap(),
                ])
                .unwrap(),
            )
            .unwrap();
        bn.set_ref("trunk", next_tree, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        bn.commit_refs("windowed", &RefCommitOptions::default())
            .unwrap();
    }

    // Run `sweep()` and verify `"full"` retains its head, tree, and blob!
    store.sweep(&SweepOptions::default()).unwrap();
    assert_eq!(store.head_version("full").unwrap(), Some(full_head));
    assert_eq!(store.state(full_head).unwrap(), ObjectState::Present);
    assert_eq!(store.state(shared_tree).unwrap(), ObjectState::Present);
    assert_eq!(store.state(shared_blob).unwrap(), ObjectState::Present);
    assert_eq!(
        store
            .ref_entry("full", "trunk")
            .unwrap()
            .unwrap()
            .target()
            .unwrap(),
        shared_tree
    );
}

#[cfg(unix)]
#[test]
fn sweep_fails_closed_on_unreadable_or_corrupt_ref_heads_and_writer_leases() {
    use std::os::unix::fs::PermissionsExt;

    // On root containers mode 000 remains readable by UID 0, so also verify corrupt bytes.
    let is_root = fs::metadata("/").is_ok() && {
        let probe = TempDir::new("uid-probe");
        let p = probe.path().join("f");
        fs::write(&p, b"x").unwrap();
        fs::set_permissions(&p, fs::Permissions::from_mode(0o000)).unwrap();
        let readable = fs::read(&p).is_ok();
        fs::set_permissions(&p, fs::Permissions::from_mode(0o600)).unwrap();
        readable
    };

    let tmp = TempDir::new("sweep-fail-closed");
    let store_root = tmp.path().join("store");
    let secret_ns = Namespace::new("secret", NamespaceConfig::default()).unwrap();
    let store = new_store(store_root.clone(), vec![secret_ns]);

    let mut b = store.batch().unwrap();
    let live_blob = b.put(&vec![b'S'; 1024]).unwrap();
    let live_tree = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("s.bin", 1024, *live_blob.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    b.set_ref("head", live_tree, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    b.commit_refs("secret", &RefCommitOptions::default())
        .unwrap();
    drop(store);

    // Reopen WITHOUT declaring `"secret"` and make `refs/secret` unreadable (`0o000`).
    let reopened = Store::open(&store_root, &StoreOptions::default()).unwrap();
    let secret_ref_path = store_root.join("refs").join("secret");
    if !is_root {
        fs::set_permissions(&secret_ref_path, fs::Permissions::from_mode(0o000)).unwrap();
        assert!(
            reopened.sweep(&SweepOptions::default()).is_err(),
            "sweep must fail closed when an undeclared ref head is unreadable"
        );
        fs::set_permissions(&secret_ref_path, fs::Permissions::from_mode(0o644)).unwrap();
        assert_eq!(reopened.state(live_blob).unwrap(), ObjectState::Present);
    }

    // Make an active writer lease unreadable / corrupt and verify `sweep` fails closed.
    let mut active_batch = reopened.batch().unwrap();
    let staged_orphan = reopened
        .batch()
        .and_then(|mut ob| {
            let d = ob.put(&vec![b'U'; 1024])?;
            ob.commit()?;
            Ok(d)
        })
        .unwrap();
    let _ = active_batch.put(&vec![b'U'; 1024]).unwrap();

    let writers_dir = store_root.join("index").join("writers");
    let bogus_roots = writers_dir.join("unaligned.roots");
    fs::write(&bogus_roots, b"not-a-multiple-of-32").unwrap();
    assert!(
        reopened.sweep(&SweepOptions::default()).is_err(),
        "sweep must fail closed on a truncated/corrupt .roots lease file"
    );
    fs::remove_file(&bogus_roots).unwrap();
    assert_eq!(reopened.state(staged_orphan).unwrap(), ObjectState::Present);
    active_batch.abort();
}

#[test]
fn relative_view_path_survives_working_directory_change_during_sweep() {
    let tmp = TempDir::new("rel-view-path");
    let store_root = tmp.path().join("store");
    let store = new_store(store_root.clone(), Vec::new());

    let mut b = store.batch().unwrap();
    let payload = b.put(&vec![b'V'; 1024]).unwrap();
    let tree = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("data.bin", 1024, *payload.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    b.commit().unwrap();

    // Pass a non-normalized relative-segment path (`./sub/../relview`) to `store.view(...)`.
    let non_canonical = tmp.path().join("sub").join("..").join("relview");
    fs::create_dir_all(tmp.path().join("sub")).unwrap();
    let (view, _) = store
        .view(tree, &non_canonical, &ViewOptions::default())
        .unwrap();

    let canonical_expected = fs::canonicalize(tmp.path().join("relview")).unwrap();
    assert_eq!(
        Path::new(view.record().at()),
        canonical_expected.as_path(),
        "ViewRecord.at must record the canonical absolute path"
    );

    store.sweep(&SweepOptions::default()).unwrap();
    assert_eq!(store.state(tree).unwrap(), ObjectState::Present);
    assert_eq!(store.state(payload).unwrap(), ObjectState::Present);
}

#[test]
fn compact_caps_deep_delta_chains_and_breaks_cycles() {
    let tmp = TempDir::new("compact-delta-depth-cycles");
    let store = new_store(tmp.path().join("store"), Vec::new());

    // Store 25 similar small objects (`< pack_threshold = 256`? Use policy threshold 4096 so they pack!).
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.policy = StoragePolicy::new(4096, 65_536, 5, 3, NamespaceConfig::default(), None).unwrap();
    let pack_store = Store::create(tmp.path().join("pstore"), Algorithm::Sha256, &opts).unwrap();
    drop(store);

    let mut digests = Vec::new();
    let mut payloads = Vec::new();
    let mut cur = (0..512u32)
        .map(|i| ((i * 17 + 3) & 0xFF) as u8)
        .collect::<Vec<u8>>();
    for step in 0..25usize {
        cur[step * 8] ^= 0x5A;
        cur[step * 8 + 1] = step as u8;
        let mut b = pack_store.batch().unwrap();
        let d = b.put(&cur).unwrap();
        b.commit().unwrap();
        digests.push(d);
        payloads.push(cur.clone());
    }

    // 1. 25-deep chain in `delta_pairs` (exceeding `MAX_PACK_REF_DEPTH = 8`) must cap cleanly
    // so every single object remains readable after old packs are deleted!
    let mut chain_pairs = BTreeMap::new();
    for i in 1..25 {
        chain_pairs.insert(digests[i], digests[i - 1]);
    }
    let mut copts_chain = CompactOptions::default();
    copts_chain.delta_pairs = chain_pairs;
    pack_store.compact(&copts_chain).unwrap();
    for (d, expected) in digests.iter().zip(payloads.iter()) {
        assert_eq!(&pack_store.get(*d).unwrap(), expected);
    }

    // 2. Cyclic `delta_pairs` (`0 -> 1 -> 2 -> 0` and self-loop `3 -> 3`) must terminate
    // immediately without hanging and leave all objects readable!
    let mut cyclic_pairs = BTreeMap::new();
    cyclic_pairs.insert(digests[0], digests[1]);
    cyclic_pairs.insert(digests[1], digests[2]);
    cyclic_pairs.insert(digests[2], digests[0]);
    cyclic_pairs.insert(digests[3], digests[3]);
    let mut copts_cyclic = CompactOptions::default();
    copts_cyclic.delta_pairs = cyclic_pairs;
    pack_store.compact(&copts_cyclic).unwrap();
    for (d, expected) in digests.iter().zip(payloads.iter()) {
        assert_eq!(&pack_store.get(*d).unwrap(), expected);
    }
}

#[test]
fn erase_prevents_resurrection_by_open_batch_compact_and_import_pack() {
    let tmp = TempDir::new("erase-no-resurrect");
    let sender = new_store(tmp.path().join("sender"), Vec::new());
    let target = new_store(tmp.path().join("target"), Vec::new());
    let actor = Subject::new(SubjectKind::Person, "dpo").unwrap();

    let secret_loose = vec![b'X'; 1024];
    let secret_packed = b"packed-erased-secret-bytes".to_vec();

    // Seed `sender` with a version referencing `secret_loose` and `secret_packed` so we can
    // export a pack containing them before erasing them in `target`.
    let (d_loose, d_packed, export_bytes) = {
        let mut sb = sender.batch().unwrap();
        let dl = sb.put(&secret_loose).unwrap();
        let dp = sb.put(&secret_packed).unwrap();
        let t = sb
            .put_tree(
                &Tree::new(vec![
                    TreeEntry::blob("loose.bin", 1024, *dl.as_bytes()).unwrap(),
                    TreeEntry::blob("packed.txt", 26, *dp.as_bytes()).unwrap(),
                ])
                .unwrap(),
            )
            .unwrap();
        sb.commit().unwrap();
        let pack = sender
            .export_pack(&[t], &[], &ExportOptions::default())
            .unwrap();
        (dl, dp, pack)
    };

    // 1. Open a `WriteBatch` on `target` staging BOTH `secret_loose` and `secret_packed`
    // BEFORE `erase()` runs, then run `erase()`, then try to `commit()` that batch!
    let mut in_flight = target.batch().unwrap();
    assert_eq!(in_flight.put(&secret_loose).unwrap(), d_loose);
    assert_eq!(in_flight.put(&secret_packed).unwrap(), d_packed);

    target.erase(d_loose, &actor, "gdpr").unwrap();
    target.erase(d_packed, &actor, "gdpr").unwrap();

    assert_eq!(in_flight.commit().unwrap_err().code(), "object_erased");
    assert_eq!(target.state(d_loose).unwrap(), ObjectState::Erased);
    assert_eq!(target.state(d_packed).unwrap(), ObjectState::Erased);

    // Verify the loose payload file was NEVER placed back on disk!
    let (alg, fan, rest) = d_loose.path_parts();
    let loose_on_disk = target.root().join("objects").join(alg).join(fan).join(rest);
    assert!(
        !loose_on_disk.exists(),
        "committing an in-flight batch after erase must never recreate the erased loose file"
    );

    // 2. `import_pack` containing an erased object must fail closed with `object_erased`
    // and never persist the erased bytes on disk!
    assert_eq!(
        target.import_pack(&export_bytes).unwrap_err().code(),
        "object_erased"
    );
    assert!(!loose_on_disk.exists());
    assert!(target.scrub().unwrap().corrupt.is_empty());
}

#[test]
fn raw_files_with_srr1_recipe_or_srt1_magic_bytes_roundtrip_unchanged() {
    let tmp = TempDir::new("no-magic-guessing");
    let store = new_store(tmp.path().join("store"), Vec::new());

    // 1. Craft a valid 180+-byte `SRR1` CBOR recipe payload (`\x84\x44SRR1...`) referencing a
    // 300,000-byte zero hole, and store it as a normal user file on disk!
    let mut fake_srr1 = Vec::new();
    let mut w = Writer::new(&mut fake_srr1);
    w.write_array(4, |a| {
        a.write_bytes(b"SRR1")?;
        a.write_u64(300_000)?;
        a.write_array(1, |segs| {
            segs.write_array(2, |seg| {
                seg.write_u64(4)?; // Hole segment tag
                seg.write_u64(300_000)
            })
        })?;
        a.write_map(0, |_| Ok(()))
    })
    .unwrap();
    w.finish().unwrap();
    let raw_srr1_len = fake_srr1.len();
    assert!(raw_srr1_len < 100);

    // 2. Craft a raw blob starting with `\x84\x44SRT1` followed by arbitrary user bytes
    // (invalid CBOR `Tree`) and stage it via `WriteBatch::put`.
    let mut fake_srt1 = b"\x84\x44SRT1-not-a-tree-just-a-user-binary-blob".to_vec();
    fake_srt1.extend_from_slice(&[0xFF; 64]);

    let src_dir = tmp.path().join("src");
    fs::create_dir_all(&src_dir).unwrap();
    fs::write(src_dir.join("fixture.srr1"), &fake_srr1).unwrap();
    fs::write(src_dir.join("fixture.srt1"), &fake_srt1).unwrap();

    let mut b = store.batch().unwrap();
    let d_raw_srt1 = b.put(&fake_srt1).unwrap();
    let collected = b.collect(&src_dir, &mut CollectOptions::default()).unwrap();
    b.commit().unwrap();

    // `Store::get` and `Store::open_object` must return the exact raw bytes unexpanded.
    assert_eq!(store.get(d_raw_srt1).unwrap(), fake_srt1);

    // Materialising `collected.digest` into a `View` must write the exact `raw_srr1_len` bytes,
    // NOT 300,000 expanded hole bytes!
    let out_dir = tmp.path().join("view");
    let (view, _) = store
        .view(collected.digest, &out_dir, &ViewOptions::default())
        .unwrap();
    assert_eq!(
        fs::read(out_dir.join("fixture.srr1")).unwrap(),
        fake_srr1,
        "raw user file whose bytes match SRR1 magic must never expand to 300,000 bytes"
    );
    assert_eq!(fs::read(out_dir.join("fixture.srt1")).unwrap(), fake_srt1);
    assert!(
        view.status(&mut StatusOptions::default())
            .unwrap()
            .is_clean()
    );

    // `sweep()` must succeed cleanly without attempting to decode `fake_srt1` as a `Tree`!
    store.sweep(&SweepOptions::default()).unwrap();
    assert_eq!(store.state(collected.digest).unwrap(), ObjectState::Present);
}

#[test]
fn view_then_collect_preserves_parked_fifo_device_and_version_entries() {
    let tmp = TempDir::new("parked-roundtrip");
    let store = new_store(tmp.path().join("store"), Vec::new());

    let mut b = store.batch().unwrap();
    let file_d = b.put(b"tracked-file\n").unwrap();
    let sub_tree = b.put_tree(&Tree::new(Vec::new()).unwrap()).unwrap();
    let sub_ver = b
        .put_version(
            &Version::new(
                *sub_tree.as_bytes(),
                Vec::new(),
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();

    let root_tree = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::device(EntryKind::CharDev, "console", 5, 1).unwrap(),
                TreeEntry::blob("hello.txt", 13, *file_d.as_bytes()).unwrap(),
                TreeEntry::marker(EntryKind::Fifo, "jobs.pipe").unwrap(),
                TreeEntry::sized(EntryKind::Version, "submod", 0, *sub_ver.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    b.commit().unwrap();

    let checkout = tmp.path().join("work");
    let (view, _) = store
        .view(root_tree, &checkout, &ViewOptions::default())
        .unwrap();
    assert!(
        view.status(&mut StatusOptions::default())
            .unwrap()
            .is_clean()
    );

    let mut cb = store.batch().unwrap();
    let recollected = cb
        .collect(&checkout, &mut CollectOptions::default())
        .unwrap();
    cb.commit().unwrap();

    assert_eq!(
        recollected.digest, root_tree,
        "collecting an unmodified view must preserve parked Fifo, Device, and Version entries"
    );
}

#[test]
fn collect_stat_cache_clears_aliases_on_edited_file_and_preserves_on_unchanged() {
    let tmp = TempDir::new("alias-digest-guard");
    let store = new_store(tmp.path().join("store"), Vec::new());

    let mut aliases_a = BTreeMap::new();
    aliases_a.insert("sha256".to_owned(), vec![0xAA; 32]);
    let mut aliases_b = BTreeMap::new();
    aliases_b.insert("sha256".to_owned(), vec![0xBB; 32]);

    let mut b0 = store.batch().unwrap();
    let da = b0.put(b"original-a\n").unwrap();
    let db = b0.put(b"untouched-b\n").unwrap();
    let base_tree = b0
        .put_tree(
            &Tree::new(vec![
                TreeEntry::new_non_conflict(
                    EntryKind::Blob,
                    "a.txt".to_owned(),
                    11,
                    Some(*da.as_bytes()),
                    None,
                    0,
                    0,
                    aliases_a.clone(),
                )
                .unwrap(),
                TreeEntry::new_non_conflict(
                    EntryKind::Blob,
                    "b.txt".to_owned(),
                    12,
                    Some(*db.as_bytes()),
                    None,
                    0,
                    0,
                    aliases_b.clone(),
                )
                .unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    b0.commit().unwrap();

    let checkout = tmp.path().join("work");
    let (_view, _) = store
        .view(base_tree, &checkout, &ViewOptions::default())
        .unwrap();

    // Edit `a.txt` on disk while leaving `b.txt` untouched, then `collect()` twice without
    // updating `.strongroom-view`. Both collects must produce the exact same tree digest,
    // with `a.txt` stripped of stale `aliases_a` and `b.txt` retaining `aliases_b`!
    fs::write(checkout.join("a.txt"), b"edited-content-for-a\n").unwrap();

    let mut b1 = store.batch().unwrap();
    let c1 = b1
        .collect(&checkout, &mut CollectOptions::default())
        .unwrap();
    b1.commit().unwrap();

    let mut b2 = store.batch().unwrap();
    let c2 = b2
        .collect(&checkout, &mut CollectOptions::default())
        .unwrap();
    b2.commit().unwrap();

    assert_eq!(
        c1.digest, c2.digest,
        "collecting an edited file twice must produce identical trees without stale base aliases"
    );
    let decoded = Tree::decode(&store.get(c2.digest).unwrap(), Profile::Portable).unwrap();
    assert!(decoded.entries()[0].aliases().is_empty());
    assert_eq!(decoded.entries()[1].aliases(), &aliases_b);
}

#[test]
fn fetching_remote_version_with_remote_parent_does_not_deadlock() {
    let tmp = TempDir::new("remote-ver-no-deadlock");
    let remote_root = tmp.path().join("remote");
    let remote = new_store(remote_root.clone(), Vec::new());

    let mut rb = remote.batch().unwrap();
    let blob = rb.put(b"v1-data").unwrap();
    let t1 = rb
        .put_tree(&Tree::new(vec![TreeEntry::blob("a.txt", 7, *blob.as_bytes()).unwrap()]).unwrap())
        .unwrap();
    let v1 = rb
        .put_version(
            &Version::new(
                *t1.as_bytes(),
                Vec::new(),
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();
    let v2 = rb
        .put_version(
            &Version::new(
                *t1.as_bytes(),
                vec![*v1.as_bytes()],
                BTreeMap::new(),
                None,
                vec![("step".to_owned(), Value::Int(2))],
            )
            .unwrap(),
        )
        .unwrap();
    rb.commit().unwrap();

    let mut local_opts = StoreOptions::new();
    local_opts.durability = Some(DurabilityMode::None);
    local_opts.sources = vec![Source::Folder(FolderSource::new(
        &remote_root,
        FillPolicy::Copy,
    ))];
    let local = Store::create(tmp.path().join("local"), Algorithm::Sha256, &local_opts).unwrap();

    // `v1` is NOT local when `local.get(v2)` runs; `persist_fetched_object` must index `v2`
    // locally without recursively re-entering `seal.lock` to fetch `v1`!
    let v2_bytes = local.get(v2).unwrap();
    assert_eq!(v2_bytes, remote.get(v2).unwrap());
}

#[test]
fn iterative_dag_and_l0_logs_handle_deep_linear_history_without_stack_overflow() {
    let tmp = TempDir::new("deep-dag-and-l0-fold");
    let store_root = tmp.path().join("store");
    let heads_ns = Namespace::new("heads", NamespaceConfig::default()).unwrap();
    let store = new_store(store_root.clone(), vec![heads_ns]);

    // Commit 1,200 sequential versions (crossing the `1,024` L0 `midx.log` and `dag.log`
    // streaming fold threshold!), then delete `index/dag` + `index/dag.log` and rebuild the
    // 1,200-deep ancestor chain on a 512 KiB stack thread to prove O(1) stack usage!
    let mut b_init = store.batch().unwrap();
    let empty_tree = b_init.put_tree(&Tree::new(Vec::new()).unwrap()).unwrap();
    b_init.commit().unwrap();

    let mut prev: Option<Digest> = None;
    let mut first_ver = None;
    for seq in 0..1_200u32 {
        let mut b = store.batch().unwrap();
        let parents = prev.map(|d| vec![*d.as_bytes()]).unwrap_or_default();
        let v = b
            .put_version(
                &Version::new(
                    *empty_tree.as_bytes(),
                    parents,
                    BTreeMap::new(),
                    None,
                    vec![("seq".to_owned(), Value::Int(i128::from(seq)))],
                )
                .unwrap(),
            )
            .unwrap();
        b.commit().unwrap();
        if seq == 0 {
            first_ver = Some(v);
        }
        prev = Some(v);
    }
    let root_v = first_ver.unwrap();
    let tip_v = prev.unwrap();

    // Remove `index/dag` and `index/dag.log` to force a full unindexed 1,200-commit rebuild
    // on a constrained 512 KiB stack thread.
    let _ = fs::remove_file(store_root.join("index").join("dag"));
    let _ = fs::remove_file(store_root.join("index").join("dag.log"));

    let store_arc = Arc::new(store);
    let store_thread = Arc::clone(&store_arc);
    let lca = thread::Builder::new()
        .name("tiny-stack-dag-rebuild".to_owned())
        .stack_size(512 * 1024)
        .spawn(move || store_thread.merge_base(root_v, tip_v).unwrap())
        .unwrap()
        .join()
        .unwrap();
    assert_eq!(lca, vec![root_v]);
}

#[test]
fn corrupt_dag_file_self_heals_across_all_sections_and_trailer() {
    let tmp = TempDir::new("dag-bitflip-self-heal");
    let store = new_store(tmp.path().join("store"), Vec::new());

    let mut b = store.batch().unwrap();
    let da = b.put(b"a").unwrap();
    let db = b.put(b"b").unwrap();
    let dc = b.put(b"c").unwrap();
    let t0 = b.put_tree(&Tree::new(Vec::new()).unwrap()).unwrap();
    let ta = b
        .put_tree(&Tree::new(vec![TreeEntry::blob("a.txt", 1, *da.as_bytes()).unwrap()]).unwrap())
        .unwrap();
    let tb = b
        .put_tree(&Tree::new(vec![TreeEntry::blob("b.txt", 1, *db.as_bytes()).unwrap()]).unwrap())
        .unwrap();
    let tc = b
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("a.txt", 1, *da.as_bytes()).unwrap(),
                TreeEntry::blob("c.txt", 1, *dc.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let v0 = b
        .put_version(&Version::new(*t0.as_bytes(), vec![], BTreeMap::new(), None, vec![]).unwrap())
        .unwrap();
    let va = b
        .put_version(
            &Version::new(
                *ta.as_bytes(),
                vec![*v0.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let vb = b
        .put_version(
            &Version::new(
                *tb.as_bytes(),
                vec![*v0.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    let vc = b
        .put_version(
            &Version::new(
                *tc.as_bytes(),
                vec![*va.as_bytes()],
                BTreeMap::new(),
                None,
                vec![],
            )
            .unwrap(),
        )
        .unwrap();
    b.commit().unwrap();

    // Fold any `dag.log` into base `index/dag` via `sweep` with extra_roots keeping all 4 commits.
    let mut sopts = SweepOptions::default();
    sopts.extra_roots = vec![vc, vb];
    store.sweep(&sopts).unwrap();

    let dag_path = store.root().join("index").join("dag");
    let pristine_dag = fs::read(&dag_path).unwrap();
    assert!(pristine_dag.len() > 1100);

    // Flip 1 bit across 64 evenly spaced positions spanning header, fanout, lookup, rows,
    // bloom slab, and trailer, verifying every query self-heals to exact ground truth!
    let step = (pristine_dag.len() / 64).max(1);
    for pos in (0..pristine_dag.len()).step_by(step) {
        let mut corrupted = pristine_dag.clone();
        corrupted[pos] ^= 0x01;
        fs::write(&dag_path, &corrupted).unwrap();
        // The cached copy is read again when length or modification time change, and two
        // writes can fall into one clock tick on Windows.
        let changed = SystemTime::now() + Duration::from_secs(pos as u64 + 1);
        fs::File::options()
            .write(true)
            .open(&dag_path)
            .and_then(|file| file.set_modified(changed))
            .unwrap();

        assert_eq!(
            store.merge_base(vc, vb).unwrap(),
            vec![v0],
            "corrupt index/dag at byte {pos} must self-heal and return exact merge_base"
        );
        assert!(store.first_parent_may_touch(vc, "c.txt").unwrap());
        assert!(!store.first_parent_may_touch(vc, "b.txt").unwrap());
    }
}

#[test]
fn erasing_reachable_tree_or_historical_version_does_not_block_sweep_or_commits() {
    let tmp = TempDir::new("erase-tree-and-old-ver");
    let mono_ns = Namespace::new(
        "repo",
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Conflict,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let store = new_store(tmp.path().join("store"), vec![mono_ns]);
    let actor = Subject::new(SubjectKind::Person, "secops").unwrap();

    let mut b1 = store.batch().unwrap();
    let sub_blob = b1.put(b"bad-subtree-blob").unwrap();
    let sub_tree = b1
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("bad.txt", 16, *sub_blob.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let good_blob = b1.put(b"good-root-blob").unwrap();
    let root_tree = b1
        .put_tree(
            &Tree::new(vec![
                TreeEntry::blob("good.txt", 14, *good_blob.as_bytes()).unwrap(),
                TreeEntry::sized(EntryKind::Tree, "sub", 0, *sub_tree.as_bytes()).unwrap(),
            ])
            .unwrap(),
        )
        .unwrap();
    let v1 = b1
        .put_version(
            &Version::new(
                *root_tree.as_bytes(),
                Vec::new(),
                BTreeMap::new(),
                None,
                Vec::new(),
            )
            .unwrap(),
        )
        .unwrap();
    let v2 = b1
        .put_version(
            &Version::new(
                *root_tree.as_bytes(),
                vec![*v1.as_bytes()],
                BTreeMap::new(),
                None,
                vec![("step".to_owned(), Value::Int(2))],
            )
            .unwrap(),
        )
        .unwrap();
    b1.set_ref("heads/main", v2, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    b1.commit_refs("repo", &RefCommitOptions::default())
        .unwrap();

    // Erase historical commit `v1` AND reachable directory `sub_tree`!
    store.erase(v1, &actor, "erase old commit").unwrap();
    store
        .erase(sub_tree, &actor, "erase reachable subtree")
        .unwrap();

    // 1. `sweep()` must succeed without failing on the erased reachable subtree or ancestor,
    // and must keep `good_blob` alive!
    store.sweep(&SweepOptions::default()).unwrap();
    assert_eq!(store.state(good_blob).unwrap(), ObjectState::Present);

    // 2. `namespace_history` and a subsequent `Monotone` fast-forward commit `v3 -> v2`
    // must both succeed!
    assert!(!store.namespace_history("repo", None).unwrap().is_empty());
    let mut b3 = store.batch().unwrap();
    let v3 = b3
        .put_version(
            &Version::new(
                *root_tree.as_bytes(),
                vec![*v2.as_bytes()],
                BTreeMap::new(),
                None,
                vec![("step".to_owned(), Value::Int(3))],
            )
            .unwrap(),
        )
        .unwrap();
    b3.set_ref("heads/main", v3, BTreeMap::new(), RefExpect::Target(v2))
        .unwrap();
    b3.commit_refs("repo", &RefCommitOptions::default())
        .unwrap();
    assert_eq!(
        store
            .ref_entry("repo", "heads/main")
            .unwrap()
            .unwrap()
            .target()
            .unwrap(),
        v3
    );
}

#[test]
fn concurrent_threads_read_commit_compact_and_sweep_without_transient_misses() {
    let tmp = TempDir::new("concurrent-compact-reads");
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.namespaces = vec![Namespace::new("live", NamespaceConfig::default()).unwrap()];
    opts.policy = StoragePolicy::new(2048, 32_768, 5, 3, NamespaceConfig::default(), None).unwrap();
    let store =
        Arc::new(Store::create(tmp.path().join("store"), Algorithm::Sha256, &opts).unwrap());

    // Seed 24 live packed objects protected under `refs/live` so neither `compact` nor
    // `sweep` may ever drop them, while multiple packs are continuously created & compacted.
    let mut live_items = Vec::new();
    for i in 0..24u32 {
        let payload = format!("live-concurrent-packed-object-{i:04}-payload").into_bytes();
        let mut b = store.batch().unwrap();
        let d = b.put(&payload).unwrap();
        b.set_ref(format!("k/{i:04}"), d, BTreeMap::new(), RefExpect::Any)
            .unwrap();
        b.commit_refs("live", &RefCommitOptions::default()).unwrap();
        live_items.push((d, payload));
    }
    let live_items = Arc::new(live_items);

    /// Stops the other threads when its thread ends, so a failure in one ends the test.
    struct StopOnExit(Arc<AtomicBool>);
    impl Drop for StopOnExit {
        fn drop(&mut self) {
            self.0.store(true, Ordering::Relaxed);
        }
    }

    let stop = Arc::new(AtomicBool::new(false));
    let barrier = Arc::new(Barrier::new(6));
    let mut handles = Vec::new();

    // 4 concurrent reader threads hammering `store.get` with cleared plain caches so every
    // read hits `index/midx` + on-disk `.pack` files while `compact` deletes old packs!
    for _reader_id in 0..4 {
        let st = Arc::clone(&store);
        let items = Arc::clone(&live_items);
        let bar = Arc::clone(&barrier);
        let done = Arc::clone(&stop);
        handles.push(thread::spawn(move || {
            bar.wait();
            let mut reads = 0usize;
            while !done.load(Ordering::Relaxed) || reads < 400 {
                for (digest, expected) in items.iter() {
                    let got = st.get(*digest).expect(
                        "concurrent get during compact/sweep must never miss a live object",
                    );
                    assert_eq!(&got, expected);
                    reads += 1;
                }
            }
            reads
        }));
    }

    // 1 concurrent writer thread creating new packs & transient garbage.
    {
        let st = Arc::clone(&store);
        let bar = Arc::clone(&barrier);
        let done = StopOnExit(Arc::clone(&stop));
        handles.push(thread::spawn(move || {
            let _done = done;
            bar.wait();
            for seq in 0..30u32 {
                let mut b = st.batch().unwrap();
                let d = b
                    .put(format!("transient-concurrent-pack-item-{seq:04}").as_bytes())
                    .unwrap();
                if seq % 3 == 0 {
                    b.set_ref(
                        format!("extra/{seq:04}"),
                        d,
                        BTreeMap::new(),
                        RefExpect::Any,
                    )
                    .unwrap();
                    b.commit_refs("live", &RefCommitOptions::default()).unwrap();
                } else {
                    b.commit().unwrap();
                }
            }
            30
        }));
    }

    // 1 concurrent compactor + sweeper thread rewriting & unlinking superseded `.pack` files!
    {
        let st = Arc::clone(&store);
        let bar = Arc::clone(&barrier);
        let done = Arc::clone(&stop);
        handles.push(thread::spawn(move || {
            bar.wait();
            let mut cycles = 0usize;
            while !done.load(Ordering::Relaxed) || cycles < 6 {
                let mut copts = CompactOptions::default();
                copts.auto_delta = true;
                st.compact(&copts).unwrap();
                st.sweep(&SweepOptions::default()).unwrap();
                cycles += 1;
            }
            cycles
        }));
    }

    let mut total_ops = 0usize;
    for h in handles {
        total_ops += h.join().expect("worker thread panicked");
    }
    assert!(total_ops >= 1_600);
}

#[test]
fn monotone_namespace_refuses_backward_move_under_base_version_and_lww() {
    let tmp = TempDir::new("monotone-lww-base-version");
    let ns = Namespace::new(
        "mono_lww",
        NamespaceConfig::new(
            MutationMode::Monotone,
            MergeMode::Lww,
            HistoryMode::Full,
            None,
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let store = new_store(tmp.path().join("store"), vec![ns]);

    let mut b0 = store.batch().unwrap();
    let t = b0.put_tree(&Tree::new(Vec::new()).unwrap()).unwrap();
    let v1 = b0
        .put_version(
            &Version::new(
                *t.as_bytes(),
                vec![],
                BTreeMap::new(),
                None,
                vec![("n".to_owned(), Value::Int(1))],
            )
            .unwrap(),
        )
        .unwrap();
    let v2 = b0
        .put_version(
            &Version::new(
                *t.as_bytes(),
                vec![*v1.as_bytes()],
                BTreeMap::new(),
                None,
                vec![("n".to_owned(), Value::Int(2))],
            )
            .unwrap(),
        )
        .unwrap();
    let v3 = b0
        .put_version(
            &Version::new(
                *t.as_bytes(),
                vec![*v2.as_bytes()],
                BTreeMap::new(),
                None,
                vec![("n".to_owned(), Value::Int(3))],
            )
            .unwrap(),
        )
        .unwrap();
    b0.set_ref("main", v1, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let h1 = b0
        .commit_refs("mono_lww", &RefCommitOptions::default())
        .unwrap();

    // Advance `"main"` cleanly to `v3`.
    let mut b1 = store.batch().unwrap();
    b1.set_ref("main", v3, BTreeMap::new(), RefExpect::Target(v1))
        .unwrap();
    b1.commit_refs("mono_lww", &RefCommitOptions::default())
        .unwrap();

    // Now attempt a stale `base_version = Some(h1)` commit setting `"main"` to `v2` (`v2`
    // advances `v1` at `base_version`, so 3-way LWW merge picks `v2`, which would move live
    // head backwards from `v3` to `v2`!). Must fail with `not_fast_forward`!
    let mut b_stale = store.batch().unwrap();
    b_stale
        .set_ref("main", v2, BTreeMap::new(), RefExpect::Any)
        .unwrap();
    let mut stale_opts = RefCommitOptions::new();
    stale_opts.base_version = Some(h1);
    assert_eq!(
        b_stale
            .commit_refs("mono_lww", &stale_opts)
            .unwrap_err()
            .code(),
        "not_fast_forward"
    );
    assert_eq!(
        store
            .ref_entry("mono_lww", "main")
            .unwrap()
            .unwrap()
            .target()
            .unwrap(),
        v3
    );
}

#[test]
fn commit_refs_refuses_unstored_target_attachment_and_receipt_digests() {
    let tmp = TempDir::new("unstored-ref-target");
    let ns = Namespace::new("refs", NamespaceConfig::default()).unwrap();
    let store = new_store(tmp.path().join("store"), vec![ns]);

    let missing_target = Digest::from_bytes(Algorithm::Sha256, &[0x99; 32]).unwrap();
    let mut b1 = store.batch().unwrap();
    b1.set_ref(
        "dangling",
        missing_target,
        BTreeMap::new(),
        RefExpect::Absent,
    )
    .unwrap();
    assert_eq!(
        b1.commit_refs("refs", &RefCommitOptions::default())
            .unwrap_err()
            .code(),
        "object_missing"
    );
    assert!(store.head_version("refs").unwrap().is_none());

    // Valid target, but unstored `receipt` and unstored `attachment` must also be refused!
    let mut b2 = store.batch().unwrap();
    let real = b2.put(b"real-object").unwrap();
    b2.set_ref("ok", real, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let mut bad_rcpt = RefCommitOptions::new();
    bad_rcpt.receipt = Some(missing_target);
    assert_eq!(
        b2.commit_refs("refs", &bad_rcpt).unwrap_err().code(),
        "object_missing"
    );

    let mut b3 = store.batch().unwrap();
    let real2 = b3.put(b"real-object-2").unwrap();
    b3.set_ref("ok", real2, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    let mut bad_att = RefCommitOptions::new();
    bad_att
        .attachments
        .insert("meta".to_owned(), missing_target);
    assert_eq!(
        b3.commit_refs("refs", &bad_att).unwrap_err().code(),
        "object_missing"
    );
}

#[test]
fn thin_pack_with_30_sequential_edits_exports_and_imports_cleanly() {
    let tmp = TempDir::new("thin-30-edits");
    let sender = new_store(tmp.path().join("sender"), Vec::new());
    let receiver = new_store(tmp.path().join("receiver"), Vec::new());

    // Create a 2 KiB file (`> pack_threshold = 256`, `< chunk_threshold = 4096`) and edit it
    // across 30 sequential commits (`>> MAX_PACK_REF_DEPTH = 8`).
    let mut buf: Vec<u8> = (0..2048u32).map(|i| ((i * 29 + 11) & 0xFF) as u8).collect();
    let mut commits = Vec::new();
    let mut prev: Option<Digest> = None;

    for step in 0..30usize {
        buf[step * 32..step * 32 + 16]
            .copy_from_slice(&format!("edit-step-{step:06}").into_bytes());
        let mut b = sender.batch().unwrap();
        let blob_d = b.put(&buf).unwrap();
        let tree_d = b
            .put_tree(
                &Tree::new(vec![
                    TreeEntry::blob("app.rs", buf.len() as u64, *blob_d.as_bytes()).unwrap(),
                ])
                .unwrap(),
            )
            .unwrap();
        let parents = prev.map(|p| vec![*p.as_bytes()]).unwrap_or_default();
        let ver_d = b
            .put_version(
                &Version::new(
                    *tree_d.as_bytes(),
                    parents,
                    BTreeMap::new(),
                    None,
                    vec![("step".to_owned(), Value::Int(step as i128))],
                )
                .unwrap(),
            )
            .unwrap();
        b.commit().unwrap();
        commits.push(ver_d);
        prev = Some(ver_d);
    }

    // Seed `receiver` only with `commits[0]`, then export `commits[29]` thin against `[commits[0]]`.
    let base_pack = sender
        .export_pack(&[commits[0]], &[], &ExportOptions::default())
        .unwrap();
    receiver.import_pack(&base_pack).unwrap();

    let thin_pack = sender
        .export_pack(&[commits[29]], &[commits[0]], &ExportOptions::thin())
        .unwrap();
    let imp = receiver.import_pack(&thin_pack).unwrap();
    assert!(imp.imported >= 29 * 2);
    assert_eq!(
        receiver.get(commits[29]).unwrap(),
        sender.get(commits[29]).unwrap()
    );
}

#[test]
fn scrub_bypasses_plain_cache_and_reports_multiple_corrupt_packs() {
    let tmp = TempDir::new("scrub-uncached-multi-pack");
    let store = new_store(tmp.path().join("store"), Vec::new());

    // Create two separate packs on disk (`d1` in pack 1, `d2` in pack 2) and warm `plain_cache`
    // via `store.get(d1)` and `store.get(d2)`.
    let d1 = {
        let mut b = store.batch().unwrap();
        let d = b.put(b"pack-one-payload").unwrap();
        b.commit().unwrap();
        d
    };
    let d2 = {
        let mut b = store.batch().unwrap();
        let d = b.put(b"pack-two-payload").unwrap();
        b.commit().unwrap();
        d
    };
    assert_eq!(store.get(d1).unwrap(), b"pack-one-payload");
    assert_eq!(store.get(d2).unwrap(), b"pack-two-payload");

    // Corrupt BOTH `.pack` files on disk underneath the live `store` handle!
    let pack_dir = store.root().join("objects").join("pack");
    let mut corrupted_packs = 0usize;
    for ent in fs::read_dir(&pack_dir).unwrap() {
        let p = ent.unwrap().path();
        if p.extension().and_then(|s| s.to_str()) == Some("pack") {
            let mut perms = fs::metadata(&p).unwrap().permissions();
            #[cfg(unix)]
            std::os::unix::fs::PermissionsExt::set_mode(&mut perms, 0o644);
            #[cfg(not(unix))]
            #[expect(clippy::permissions_set_readonly_false)]
            {
                perms.set_readonly(false);
            }
            fs::set_permissions(&p, perms).unwrap();
            let mut bytes = fs::read(&p).unwrap();
            let mid = bytes.len() / 2;
            bytes[mid] ^= 0xFF;
            fs::write(&p, &bytes).unwrap();
            corrupted_packs += 1;
        }
    }
    assert_eq!(corrupted_packs, 2);

    // Calling `store.scrub()` on the SAME warm handle must bypass `plain_cache` and report
    // BOTH `d1` and `d2` without aborting at the first corrupt pack!
    let report = store.scrub().unwrap();
    let corrupt_set: BTreeSet<Digest> = report.corrupt.into_iter().collect();
    assert!(corrupt_set.contains(&d1));
    assert!(corrupt_set.contains(&d2));
}

#[cfg(feature = "http")]
#[test]
fn http_relative_redirect_with_url_in_query_string_resolves_to_same_origin() {
    use livery_strongroom::{HttpMethod, fetch_url};
    use std::io::{Read, Write};
    use std::net::TcpListener;

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();

    let server = thread::spawn(move || {
        for _ in 0..2 {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 2048];
            let n = stream.read(&mut buf).unwrap_or(0);
            let req = String::from_utf8_lossy(&buf[..n]);
            let first_line = req.lines().next().unwrap_or("");
            if first_line.contains("GET /start ") {
                let _ = write!(
                    stream,
                    "HTTP/1.1 302 Found\r\nLocation: /objects/blob?callback=https://sso.example.invalid/auth\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                );
            } else {
                let kept_auth = req
                    .lines()
                    .any(|l| l.eq_ignore_ascii_case("authorization: Bearer secret-tok"));
                let body = if kept_auth {
                    "ok-same-origin-kept-auth"
                } else {
                    "unexpected-stripped-auth"
                };
                let _ = write!(
                    stream,
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                );
            }
            let _ = stream.flush();
        }
    });

    let tmo = Duration::from_secs(3);
    let mut resp = fetch_url(
        &format!("http://{addr}/start"),
        HttpMethod::Get,
        tmo,
        tmo,
        &[("Authorization".to_owned(), "Bearer secret-tok".to_owned())],
    )
    .expect("relative redirect containing :// inside query string must resolve to same origin");
    let mut out = String::new();
    resp.read_to_string(&mut out).unwrap();
    assert_eq!(out, "ok-same-origin-kept-auth");
    server.join().unwrap();
}

#[test]
fn hostile_oversized_pack_and_4000_line_diff3_stay_memory_bounded() {
    // 1. Craft a tiny `.pack` whose single entry claims `plain_size = 2 GiB` (`> max_pack_entry_bytes = 1 MiB`)
    // and verify `import_pack` rejects it immediately (`out_of_range`) before allocating!
    let tmp = TempDir::new("bounded-pack-and-diff3");
    let mut opts = StoreOptions::new();
    opts.durability = Some(DurabilityMode::None);
    opts.max_pack_entry_bytes = 1024 * 1024; // 1 MiB ceiling
    let store = Store::create(tmp.path().join("store"), Algorithm::Sha256, &opts).unwrap();

    #[cfg(feature = "zstd")]
    {
        let bomb_zstd =
            livery_strongroom::internals::compress_zstd(&vec![0u8; 2 * 1024 * 1024], 1).unwrap();
        assert!(bomb_zstd.len() < 1024);

        let mut hostile_pack = Vec::new();
        hostile_pack.extend_from_slice(MAGIC_PACK);
        hostile_pack.extend_from_slice(&0u16.to_be_bytes());
        hostile_pack.extend_from_slice(&0u16.to_be_bytes());
        hostile_pack.extend_from_slice(&1u32.to_be_bytes());
        hostile_pack.extend_from_slice(&[KIND_HINT_BLOB, Encoding::Zstd.to_u8(), 0, 0]);
        hostile_pack.extend_from_slice(&(2 * 1024 * 1024u64).to_be_bytes());
        hostile_pack.extend_from_slice(&(bomb_zstd.len() as u64).to_be_bytes());
        hostile_pack.extend_from_slice(&bomb_zstd);
        let pad = pad_len_8(hostile_pack.len() - PACK_HEADER_SIZE);
        hostile_pack.extend_from_slice(&[0u8; 8][..pad]);
        let trailer = compute_digest_bytes(&hostile_pack, Algorithm::Sha256).unwrap();
        hostile_pack.extend_from_slice(&trailer);

        assert_eq!(
            store.import_pack(&hostile_pack).unwrap_err().code(),
            "out_of_range"
        );

        // Also craft a lying header claiming `plain_size = 64` while the zstd frame actually
        // inflates to `2 MiB` (testing the streaming `plain_size + 1` hard stop!).
        let mut lying_pack = Vec::new();
        lying_pack.extend_from_slice(MAGIC_PACK);
        lying_pack.extend_from_slice(&0u16.to_be_bytes());
        lying_pack.extend_from_slice(&0u16.to_be_bytes());
        lying_pack.extend_from_slice(&1u32.to_be_bytes());
        lying_pack.extend_from_slice(&[KIND_HINT_BLOB, Encoding::Zstd.to_u8(), 0, 0]);
        lying_pack.extend_from_slice(&64u64.to_be_bytes());
        lying_pack.extend_from_slice(&(bomb_zstd.len() as u64).to_be_bytes());
        lying_pack.extend_from_slice(&bomb_zstd);
        let pad2 = pad_len_8(lying_pack.len() - PACK_HEADER_SIZE);
        lying_pack.extend_from_slice(&[0u8; 8][..pad2]);
        let trailer2 = compute_digest_bytes(&lying_pack, Algorithm::Sha256).unwrap();
        lying_pack.extend_from_slice(&trailer2);

        assert_eq!(
            store.import_pack(&lying_pack).unwrap_err().code(),
            "size_mismatch"
        );
    }

    // 2. 4,000-line all-changed 3-way text merge (Myers 1986 Section 4B linear-space divide
    // and conquer: O(N + M) memory instead of 1.06 GB quadratic DP table!).
    let mut base_text = Vec::with_capacity(48_000);
    let mut ours_text = Vec::with_capacity(48_000);
    let mut theirs_text = Vec::with_capacity(48_000);
    for i in 0..4_000u32 {
        base_text.extend_from_slice(format!("base-line-{i:04}\n").as_bytes());
        ours_text.extend_from_slice(format!("ours-line-{i:04}\n").as_bytes());
        theirs_text.extend_from_slice(format!("theirs-line-{i:04}\n").as_bytes());
    }
    let merged = diff3_text_merge(&base_text, &ours_text, &theirs_text);
    assert!(merged.is_none());

    // Also verify a 4,000-line clean merge (ours edits line 0, theirs edits line 3,999).
    let mut clean_ours = base_text.clone();
    clean_ours.splice(0..15, b"ours-head-edit\n".iter().copied());
    let mut clean_theirs = base_text.clone();
    let tail_start = clean_theirs.len() - 15;
    clean_theirs.splice(tail_start.., b"theirs-tail-ed\n".iter().copied());
    let clean_merged = diff3_text_merge(&base_text, &clean_ours, &clean_theirs).unwrap();
    assert!(clean_merged.starts_with(b"ours-head-edit\n"));
    assert!(clean_merged.ends_with(b"theirs-tail-ed\n"));
}

/// Commit one blob in a tree, check it out at `at`, and leave the view as the only thing
/// that keeps the objects.
fn view_as_only_root(store: &Store, at: &Path) -> (String, Digest) {
    let mut b = store.batch().unwrap();
    let blob = b.put(b"kept by a view").unwrap();
    let tree = Tree::new(vec![
        TreeEntry::blob("f.txt", 14, *blob.as_bytes()).unwrap(),
    ])
    .unwrap();
    let root = b.put_tree(&tree).unwrap();
    b.commit().unwrap();
    let (view, _) = store.view(root, at, &ViewOptions::default()).unwrap();
    (view.id().to_owned(), blob)
}

/// Sweep options under which the age of an object protects nothing.
fn sweep_ignoring_age() -> SweepOptions {
    let mut opts = SweepOptions::default();
    opts.grace_ns = -60_000_000_000;
    opts
}

#[cfg(unix)]
#[test]
fn sweep_refuses_when_a_view_directory_cannot_be_read() {
    use std::os::unix::fs::PermissionsExt;

    let tmp = TempDir::new("unreadable-view");
    let store = new_store(tmp.path().join("store"), Vec::new());
    let parent = tmp.path().join("locked");
    fs::create_dir_all(&parent).unwrap();
    let (id, blob) = view_as_only_root(&store, &parent.join("work"));

    fs::set_permissions(&parent, fs::Permissions::from_mode(0o000)).unwrap();
    // The superuser can search every directory, so there is nothing to refuse.
    let locked = fs::symlink_metadata(parent.join("work")).is_err();
    let mut forget = sweep_ignoring_age();
    forget.forget_missing_views = true;
    let plain = store.sweep(&sweep_ignoring_age());
    let forgetting = store.sweep(&forget);
    let removed = store.open_view(&id).unwrap().remove();
    fs::set_permissions(&parent, fs::Permissions::from_mode(0o755)).unwrap();

    if locked {
        assert_eq!(plain.unwrap_err().code(), "io");
        assert_eq!(forgetting.unwrap_err().code(), "io");
        assert_eq!(removed.unwrap_err().code(), "io");
        assert_eq!(store.views().unwrap().len(), 1);
        assert_eq!(store.get(blob).unwrap(), b"kept by a view");
    }
}

#[test]
fn sweep_keeps_a_missing_view_until_told_to_forget_it() {
    let tmp = TempDir::new("missing-view");
    let store = new_store(tmp.path().join("store"), Vec::new());
    let volume = tmp.path().join("volume");
    fs::create_dir_all(&volume).unwrap();
    let (id, blob) = view_as_only_root(&store, &volume.join("work"));

    // The volume goes away and comes back.
    let elsewhere = tmp.path().join("elsewhere");
    fs::rename(&volume, &elsewhere).unwrap();
    let report = store.sweep(&sweep_ignoring_age()).unwrap();
    assert_eq!(report.missing_views, std::slice::from_ref(&id));
    assert!(report.reclaimed_digests.is_empty());
    fs::rename(&elsewhere, &volume).unwrap();

    let report = store.sweep(&sweep_ignoring_age()).unwrap();
    assert!(report.missing_views.is_empty());
    let view = store.open_view(volume.join("work")).unwrap();
    assert!(
        view.status(&mut StatusOptions::default())
            .unwrap()
            .is_clean()
    );
    assert_eq!(store.get(blob).unwrap(), b"kept by a view");

    // Now it is gone for good.
    remove_sealed_all(&volume).unwrap();
    let mut forget = sweep_ignoring_age();
    forget.forget_missing_views = true;
    let report = store.sweep(&forget).unwrap();
    assert_eq!(report.missing_views, [id]);
    assert!(store.views().unwrap().is_empty());
    assert_eq!(store.state(blob).unwrap(), ObjectState::Absent);
}

#[test]
fn a_commit_that_moved_the_head_succeeds_when_its_history_cut_cannot_be_written() {
    let tmp = TempDir::new("cut-fails");
    let ns = Namespace::new(
        "windowed",
        NamespaceConfig::new(
            MutationMode::Volatile,
            MergeMode::Conflict,
            HistoryMode::Window,
            Some(1),
            DurabilityMode::None,
            Profile::Portable,
            Vec::new(),
        )
        .unwrap(),
    )
    .unwrap();
    let store = new_store(tmp.path().join("store"), vec![ns]);
    let commit = |data: &[u8]| {
        let mut b = store.batch().unwrap();
        let d = b.put(data).unwrap();
        b.set_ref("k", d, BTreeMap::new(), RefExpect::Any).unwrap();
        b.commit_refs("windowed", &RefCommitOptions::default())
    };
    let hex = |raw: &[u8]| -> String { raw.iter().map(|b| format!("{b:02x}")).collect() };

    // A directory where the next commit's cut file goes makes that write fail.
    let first = commit(b"one").unwrap();
    let cut = store.root().join("index/pruned").join(format!(
        "{}--{}.cbor",
        hex(b"windowed"),
        hex(first.as_bytes())
    ));
    fs::create_dir_all(cut.join("in-the-way")).unwrap();

    let second = commit(b"two").unwrap();
    assert!(cut.is_dir(), "the cut must have had this name");
    assert_ne!(first, second);
    commit(b"three").unwrap();
}

/// The names and contents of the files of a directory.
type Files<'a> = &'a [(&'a str, &'a str)];

/// Stage a version of a directory with one-line files, and return it.
fn stage_version(batch: &mut WriteBatch<'_>, files: &[(&str, &str)], parents: &[Digest]) -> Digest {
    let entries = files
        .iter()
        .map(|(name, text)| {
            let blob = batch.put(text.as_bytes()).unwrap();
            TreeEntry::blob(*name, text.len() as u64, *blob.as_bytes()).unwrap()
        })
        .collect();
    let tree = batch
        .put_tree(&Tree::from_unsorted(entries).unwrap())
        .unwrap();
    let parents = parents.iter().map(|parent| *parent.as_bytes()).collect();
    let version = Version::new(*tree.as_bytes(), parents, BTreeMap::new(), None, vec![]).unwrap();
    batch.put_version(&version).unwrap()
}

/// The common ancestor of two versions is the same before and after they are committed.
#[test]
fn versions_in_a_batch_merge_from_their_common_ancestor() {
    // How many of the versions are committed before the rest is staged and merged.
    for committed in 0..=5 {
        let dir = TempDir::new("staged-merge");
        let store = new_store(dir.path().join("s"), vec![]);
        let mut batch = store.batch().unwrap();
        let mut made = Vec::new();
        // `root` is an ancestor of `base`, so only `base` may be the ancestor of the merge.
        let plan: [(Files<'_>, &[usize]); 5] = [
            (&[("a", "0"), ("b", "0")], &[]),
            (&[("a", "1"), ("b", "1")], &[0]),
            (&[("a", "2"), ("b", "1")], &[1]),
            (&[("a", "1"), ("b", "1"), ("c", "1")], &[1, 0]),
            (&[("a", "1"), ("b", "2"), ("c", "1")], &[3]),
        ];
        for (index, (files, parents)) in plan.iter().enumerate() {
            if index == committed {
                batch.commit().unwrap();
                batch = store.batch().unwrap();
            }
            let parents: Vec<_> = parents.iter().map(|parent| made[*parent]).collect();
            made.push(stage_version(&mut batch, files, &parents));
        }
        let merged = batch
            .merge_versions(made[2], made[4], &MergeOptions::new())
            .unwrap();
        assert!(merged.conflicts.is_empty(), "{committed}: {merged:?}");
        let forward = batch
            .merge_versions(made[1], made[4], &MergeOptions::new())
            .unwrap();
        batch.commit().unwrap();
        assert_eq!(
            store
                .merge_versions(made[2], made[4], &MergeOptions::new())
                .unwrap(),
            merged,
            "{committed}"
        );
        let tree = Tree::decode(&store.get(merged.tree).unwrap(), Profile::Portable).unwrap();
        let names: Vec<_> = tree.entries().iter().map(|entry| entry.name()).collect();
        assert_eq!(names, ["a", "b", "c"], "{committed}");
        let latest = Version::decode(&store.get(made[4]).unwrap()).unwrap();
        assert_eq!(forward.tree.as_bytes(), latest.tree(), "{committed}");
    }
}

/// A version that another writer commits while it is staged here is an ordinary ancestor of
/// what that writer makes from it.
#[test]
fn a_staged_version_that_was_committed_elsewhere_is_an_ancestor() {
    let dir = TempDir::new("staged-twice");
    let store = new_store(dir.path().join("s"), vec![]);
    let mut batch = store.batch().unwrap();
    let base = stage_version(&mut batch, &[("a", "1"), ("b", "1")], &[]);
    let mut other = store.batch().unwrap();
    assert_eq!(
        stage_version(&mut other, &[("a", "1"), ("b", "1")], &[]),
        base
    );
    let child = stage_version(&mut other, &[("a", "2"), ("b", "1")], &[base]);
    other.commit().unwrap();
    let ours = stage_version(&mut batch, &[("a", "1"), ("b", "2")], &[base]);
    for (one, two) in [(base, child), (ours, child), (child, ours)] {
        let merged = batch
            .merge_versions(one, two, &MergeOptions::new())
            .unwrap();
        assert!(merged.conflicts.is_empty(), "{merged:?}");
    }
}
