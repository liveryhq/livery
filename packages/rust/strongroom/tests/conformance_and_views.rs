#![cfg(feature = "fs")]

//! Integration tests for MVCC ref namespaces, `diff_trees` & 3-way `merge_trees` /
//! `merge_versions` (`spec/vectors/merge.json`), all 5 `spec/conformance/*.json` suites,
//! zero-copy `View` materialiser invariants, wire-only thin packs (`PACK_FLAG_THIN =
//! 0x0002`) thickened on landing, disposable `index/dag` (`SRDAG\x00\x00\x01`,
//! `first_parent_may_touch`, shallow `generation = 0` cuts, multi-parent frontier
//! `missing_objects`), and lockstep `BaseDirCursor` + `WalkFilter` +
//! `FilterDecision::Quarantine` + `StatCache` alias carry-forward.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use livery_cbor::Value;
use livery_os::{LockFile, LockOptions, remove_sealed_all};
use livery_strongroom::internals::{
    DEFAULT_MIN_SAVINGS_PCT, DEFAULT_PACK_TARGET, DEFAULT_PACK_THRESHOLD, DEFAULT_ZSTD_LEVEL,
    PACK_FLAG_THIN, SimplifiedConflict, simplify_conflict_terms,
};
use livery_strongroom::{
    Algorithm, Annotation, AnnotationRule, CollectOptions, ConflictTerm, DiffKind, DiffOptions,
    Digest, DirKind, DiskEntryKind, DurabilityMode, EntryKind, ExportOptions, FillPolicy,
    FilterDecision, FolderSource, GlobWalkFilter, HistoryMode, MapKind, MergeMode, MergeOptions,
    MutationMode, Namespace, NamespaceConfig, ObjectState, Profile, RefCommitOptions, RefExpect,
    Source, StatusOptions, StoragePolicy, Store, StoreOptions, SweepOptions, Tree, TreeEntry,
    TreeRef, Version, ViewOptions, WalkFilter,
};
use serde_json::Value as JsonValue;

static TMP_COUNTER: AtomicU64 = AtomicU64::new(1);

struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        let id = TMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "livery-sr-conf-{label}-{}-{id}",
            std::process::id()
        ));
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

fn spec_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("spec")
}

fn json_to_cbor(v: &JsonValue) -> Value {
    match v {
        JsonValue::Null => Value::Null,
        JsonValue::Bool(b) => Value::Bool(*b),
        JsonValue::Number(n) => {
            if let Some(i) = n.as_i64() {
                Value::Int(i128::from(i))
            } else if let Some(u) = n.as_u64() {
                Value::Int(i128::from(u))
            } else {
                Value::Float(n.as_f64().unwrap())
            }
        }
        JsonValue::String(s) => Value::Text(s.clone()),
        JsonValue::Array(items) => Value::Array(items.iter().map(json_to_cbor).collect()),
        JsonValue::Object(obj) => {
            let mut map = livery_cbor::Map::new();
            for (k, val) in obj {
                map.insert(k.clone(), json_to_cbor(val));
            }
            Value::Map(map)
        }
    }
}

fn parse_meta_map(step: &JsonValue, field: &str) -> BTreeMap<String, Value> {
    let Some(obj) = step.get(field).and_then(JsonValue::as_object) else {
        return BTreeMap::new();
    };
    obj.iter()
        .map(|(k, v)| (k.clone(), json_to_cbor(v)))
        .collect()
}

fn parse_term_spec(batch: &mut livery_strongroom::WriteBatch<'_>, obj: &JsonValue) -> ConflictTerm {
    let kind_str = obj["kind"].as_str().expect("term kind");
    match kind_str {
        "blob" => {
            let content = obj["content"].as_str().expect("blob content").as_bytes();
            let d = batch.put(content).expect("put blob");
            ConflictTerm::sized(EntryKind::Blob, content.len() as u64, *d.as_bytes())
                .expect("blob term")
        }
        "executable" => {
            let content = obj["content"].as_str().expect("exec content").as_bytes();
            let d = batch.put(content).expect("put exec");
            ConflictTerm::sized(EntryKind::Executable, content.len() as u64, *d.as_bytes())
                .expect("exec term")
        }
        "symlink" => {
            let target = obj["target"].as_str().expect("symlink target");
            ConflictTerm::symlink(target).expect("symlink term")
        }
        other => panic!("unexpected vector term kind {other}"),
    }
}

fn build_tree_from_spec(store: &Store, map_obj: &JsonValue) -> Digest {
    let map = map_obj.as_object().expect("tree spec map");
    let mut batch = store.batch().expect("batch");
    let mut entries = Vec::new();
    for (name, spec) in map {
        let kind_str = spec["kind"].as_str().expect("entry kind");
        match kind_str {
            "blob" => {
                let content = spec["content"].as_str().expect("blob content").as_bytes();
                let d = batch.put(content).expect("put blob");
                entries.push(
                    TreeEntry::blob(name.clone(), content.len() as u64, *d.as_bytes())
                        .expect("blob entry"),
                );
            }
            "executable" => {
                let content = spec["content"].as_str().expect("exec content").as_bytes();
                let d = batch.put(content).expect("put exec");
                entries.push(
                    TreeEntry::executable(name.clone(), content.len() as u64, *d.as_bytes())
                        .expect("exec entry"),
                );
            }
            "symlink" => {
                let target = spec["target"].as_str().expect("symlink target");
                entries.push(TreeEntry::symlink(name.clone(), target).expect("symlink entry"));
            }
            "conflict" => {
                let raw_removes: Vec<ConflictTerm> = spec["removes"]
                    .as_array()
                    .expect("removes array")
                    .iter()
                    .map(|t| parse_term_spec(&mut batch, t))
                    .collect();
                let raw_adds: Vec<ConflictTerm> = spec["adds"]
                    .as_array()
                    .expect("adds array")
                    .iter()
                    .map(|t| parse_term_spec(&mut batch, t))
                    .collect();
                let SimplifiedConflict::Conflict { removes, adds } =
                    simplify_conflict_terms(&raw_removes, &raw_adds)
                else {
                    panic!("expected unresolved conflict terms");
                };
                entries.push(
                    TreeEntry::conflict(name.clone(), removes, adds).expect("conflict entry"),
                );
            }
            other => panic!("unexpected vector entry kind {other}"),
        }
    }
    let tree_bytes = Tree::new(entries).expect("Tree::new").encode().unwrap();
    let tree_digest = batch.put(&tree_bytes).expect("put tree");
    batch.commit().expect("commit tree");
    tree_digest
}

#[test]
fn merge_and_diff_golden_vectors() {
    let raw =
        fs::read_to_string(spec_dir().join("vectors").join("merge.json")).expect("read merge.json");
    let doc: JsonValue = serde_json::from_str(&raw).expect("parse merge.json");

    for dc in doc["diff_cases"].as_array().expect("diff_cases") {
        let tmp = TempDir::new("diff-vec");
        let mut opts = StoreOptions::default();
        opts.durability = Some(DurabilityMode::Os);
        let store =
            Store::create(tmp.path().join("store"), Algorithm::Sha256, &opts).expect("store");

        let old_count = dc["old_count"].as_u64().expect("old_count") as usize;
        let new_count = dc["new_count"].as_u64().expect("new_count") as usize;
        let modified_name = dc["modified"].as_str().expect("modified");
        let removed_name = dc["removed"].as_str().expect("removed");
        let added_prefix = dc["added_prefix"].as_str().expect("added_prefix");

        let old_dir = tmp.path().join("old_dir");
        fs::create_dir_all(&old_dir).unwrap();
        for i in 0..old_count {
            fs::write(old_dir.join(format!("item-{i:03}.txt")), format!("old-{i}")).unwrap();
        }
        let mut b_old = store.batch().unwrap();
        let old_col = b_old
            .collect(&old_dir, &mut CollectOptions::default())
            .unwrap();
        b_old.commit().unwrap();
        assert_eq!(old_col.kind, DirKind::Flat);

        let new_dir = tmp.path().join("new_dir");
        fs::create_dir_all(&new_dir).unwrap();
        for i in 0..new_count {
            let name = format!("item-{i:03}.txt");
            if name == removed_name {
                continue;
            }
            let body = if name == modified_name {
                format!("modified-{i}")
            } else if i < old_count {
                format!("old-{i}")
            } else {
                format!("new-{i}")
            };
            fs::write(new_dir.join(name), body).unwrap();
        }
        let mut b_new = store.batch().unwrap();
        let new_col = b_new
            .collect(&new_dir, &mut CollectOptions::default())
            .unwrap();
        b_new.commit().unwrap();
        assert_eq!(new_col.kind, DirKind::Large);

        let diffs = store
            .diff_trees(
                Some(old_col.digest),
                Some(new_col.digest),
                &DiffOptions::default(),
            )
            .expect("diff_trees");
        assert!(
            diffs
                .iter()
                .any(|e| e.path == removed_name && e.kind == DiffKind::Removed)
        );
        assert!(
            diffs
                .iter()
                .any(|e| e.path == modified_name && e.kind == DiffKind::Modified)
        );
        assert!(
            diffs
                .iter()
                .any(|e| e.path == added_prefix && e.kind == DiffKind::Added)
        );
    }

    for mc in doc["merge_cases"].as_array().expect("merge_cases") {
        let name = mc["name"].as_str().expect("case name");
        let tmp = TempDir::new("merge-vec");
        let mut opts = StoreOptions::default();
        opts.durability = Some(DurabilityMode::Os);
        let store =
            Store::create(tmp.path().join("store"), Algorithm::Sha256, &opts).expect("store");

        let base_map = mc["base"].as_object().expect("base map");
        let base_root = (!base_map.is_empty()).then(|| build_tree_from_spec(&store, &mc["base"]));
        let ours_root = build_tree_from_spec(&store, &mc["ours"]);
        let theirs_root = build_tree_from_spec(&store, &mc["theirs"]);
        let expected_root = build_tree_from_spec(&store, &mc["expected"]);
        let text_merge = mc["text_merge"].as_bool().expect("text_merge");

        let report = store
            .merge_trees(
                base_root,
                ours_root,
                theirs_root,
                &MergeOptions::new().with_text_merge(text_merge),
            )
            .unwrap_or_else(|e| panic!("merge case {name} failed: {e}"));

        let expected_conflicts: Vec<String> = mc["conflicts"]
            .as_array()
            .expect("conflicts")
            .iter()
            .map(|v| v.as_str().expect("conflict path").to_owned())
            .collect();
        assert_eq!(
            report.conflicts, expected_conflicts,
            "case {name} conflicts"
        );
        assert_eq!(report.tree, expected_root, "case {name} merged root digest");
    }
}

#[test]
fn conformance_json_suites_all_five_files() {
    let conf_dir = spec_dir().join("conformance");
    let mut files: Vec<PathBuf> = fs::read_dir(&conf_dir)
        .expect("read conformance dir")
        .map(|e| e.expect("entry").path())
        .filter(|p| p.extension().and_then(|x| x.to_str()) == Some("json"))
        .collect();
    files.sort();
    assert_eq!(files.len(), 5, "expected 5 conformance JSON suites");

    for file in files {
        let raw = fs::read_to_string(&file).expect("read conformance json");
        let doc: JsonValue = serde_json::from_str(&raw).expect("parse conformance json");
        for scenario in doc["scenarios"].as_array().expect("scenarios") {
            let scen_name = scenario["name"].as_str().expect("scenario name");
            let tmp = TempDir::new("conf");

            let pol_obj = &scenario["policy"];
            let mutation = pol_obj["mutation"]
                .as_str()
                .map(|s| MutationMode::parse(s).expect("mutation"))
                .unwrap_or(MutationMode::Monotone);
            let merge = pol_obj["merge"]
                .as_str()
                .map(|s| MergeMode::parse(s).expect("merge"))
                .unwrap_or(MergeMode::Conflict);
            let history = pol_obj["history"]
                .as_str()
                .map(|s| HistoryMode::parse(s).expect("history"))
                .unwrap_or(HistoryMode::Full);
            let history_window = pol_obj.get("history_window").and_then(JsonValue::as_u64);
            let durability = pol_obj
                .get("durability")
                .and_then(JsonValue::as_str)
                .map(|s| DurabilityMode::parse(s).expect("durability"))
                .unwrap_or(DurabilityMode::Os);

            let ns_cfg = NamespaceConfig::new(
                mutation,
                merge,
                history,
                history_window,
                durability,
                Profile::Portable,
                Vec::new(),
            )
            .expect("namespace config");

            let pack_threshold = scenario
                .get("pack_threshold")
                .and_then(JsonValue::as_u64)
                .unwrap_or(DEFAULT_PACK_THRESHOLD);
            let storage_policy = StoragePolicy::new(
                pack_threshold,
                DEFAULT_PACK_TARGET,
                DEFAULT_MIN_SAVINGS_PCT,
                DEFAULT_ZSTD_LEVEL,
                ns_cfg.clone(),
                None,
            )
            .expect("storage policy");

            let mut store_opts = StoreOptions::default();
            store_opts.namespaces = vec![Namespace::new("ns", ns_cfg).expect("ns")];
            store_opts.policy = storage_policy;
            store_opts.durability = Some(durability);
            store_opts.ref_lock_timeout = Duration::from_millis(60);

            let store = Store::create(tmp.path().join("store"), Algorithm::Sha256, &store_opts)
                .expect("create store");
            let mut saved_base: Option<Digest> = None;

            for step in scenario["steps"].as_array().expect("steps") {
                let op = step["op"].as_str().expect("step op");
                let expect_code = step.get("expect_code").and_then(JsonValue::as_str);

                match op {
                    "set" => {
                        let key = step["key"].as_str().expect("key");
                        let blob = step["blob"].as_str().expect("blob").as_bytes();
                        let meta = parse_meta_map(step, "meta");
                        let mut batch = store.batch().unwrap();
                        let d = batch.put(blob).unwrap();
                        batch.set_ref(key, d, meta, RefExpect::Any).unwrap();
                        let res = batch.commit_refs("ns", &RefCommitOptions::default());
                        if let Some(code) = expect_code {
                            let err =
                                res.expect_err(&format!("{scen_name}: expected error {code}"));
                            assert_eq!(err.code(), code, "{scen_name}: error code");
                        } else {
                            let ver_d = res.expect("commit_refs ok");
                            if step.get("save_base").and_then(JsonValue::as_bool) == Some(true) {
                                saved_base = Some(ver_d);
                            }
                        }
                    }
                    "set_same_target_meta" => {
                        let key = step["key"].as_str().expect("key");
                        let current = store
                            .ref_entry("ns", key)
                            .unwrap()
                            .unwrap()
                            .target()
                            .unwrap();
                        let meta = parse_meta_map(step, "meta");
                        let mut batch = store.batch().unwrap();
                        batch.set_ref(key, current, meta, RefExpect::Any).unwrap();
                        batch
                            .commit_refs("ns", &RefCommitOptions::default())
                            .unwrap();
                    }
                    "set_exact" => {
                        let key = step["key"].as_str().expect("key");
                        let blob = step["blob"].as_str().expect("blob").as_bytes();
                        let exp_blob = step["expect_blob"]
                            .as_str()
                            .expect("expect_blob")
                            .as_bytes();
                        let exp_meta = parse_meta_map(step, "expect_meta");
                        let meta = parse_meta_map(step, "meta");
                        let exp_d =
                            livery_strongroom::digest_of(exp_blob, Algorithm::Sha256).unwrap();
                        let mut batch = store.batch().unwrap();
                        let d = batch.put(blob).unwrap();
                        batch
                            .set_ref(
                                key,
                                d,
                                meta,
                                RefExpect::Exact {
                                    target: exp_d,
                                    meta: exp_meta,
                                },
                            )
                            .unwrap();
                        let res = batch.commit_refs("ns", &RefCommitOptions::default());
                        if let Some(code) = expect_code {
                            let err = res.expect_err(&format!("{scen_name}: expected {code}"));
                            assert_eq!(err.code(), code, "{scen_name}: error code");
                        } else {
                            res.expect("set_exact ok");
                        }
                    }
                    "set_from_base" => {
                        let key = step["key"].as_str().expect("key");
                        let blob = step["blob"].as_str().expect("blob").as_bytes();
                        let meta = parse_meta_map(step, "meta");
                        let mut batch = store.batch().unwrap();
                        let d = batch.put(blob).unwrap();
                        batch.set_ref(key, d, meta, RefExpect::Any).unwrap();
                        let mut ropts = RefCommitOptions::default();
                        ropts.base_version = Some(saved_base.expect("saved base"));
                        batch.commit_refs("ns", &ropts).expect("set_from_base");
                    }
                    "set_version" => {
                        let key = step["key"].as_str().expect("key");
                        let tree_blob = step["tree_blob"].as_str().expect("tree_blob").as_bytes();
                        let meta = parse_meta_map(step, "meta");
                        let parents = if let Some(parent_key) =
                            step.get("parent_of").and_then(JsonValue::as_str)
                        {
                            vec![
                                *store
                                    .ref_entry("ns", parent_key)
                                    .unwrap()
                                    .unwrap()
                                    .target()
                                    .unwrap()
                                    .as_bytes(),
                            ]
                        } else {
                            Vec::new()
                        };
                        let mut batch = store.batch().unwrap();
                        let blob_d = batch.put(tree_blob).unwrap();
                        let tree_bytes = Tree::new(vec![
                            TreeEntry::blob("f", tree_blob.len() as u64, *blob_d.as_bytes())
                                .unwrap(),
                        ])
                        .unwrap()
                        .encode()
                        .unwrap();
                        let tree_d = batch.put_structured(&tree_bytes).unwrap();
                        let ver = Version::new(
                            *tree_d.as_bytes(),
                            parents,
                            BTreeMap::new(),
                            None,
                            Vec::new(),
                        )
                        .unwrap();
                        let ver_d = batch.put_version(&ver).unwrap();
                        batch.set_ref(key, ver_d, meta, RefExpect::Any).unwrap();
                        let res = batch.commit_refs("ns", &RefCommitOptions::default());
                        if let Some(code) = expect_code {
                            let err = res.expect_err(&format!("{scen_name}: expected {code}"));
                            assert_eq!(err.code(), code, "{scen_name}: error code");
                        } else {
                            res.expect("set_version ok");
                        }
                    }
                    "set_map" | "set_map_from_base" => {
                        let key = step["key"].as_str().expect("key");
                        let meta = parse_meta_map(step, "meta");
                        let mut items = Vec::new();
                        for (mk, mv) in step["entries"].as_object().expect("entries") {
                            items.push((
                                mk.as_bytes().to_vec(),
                                Value::Text(mv.as_str().unwrap().to_owned()),
                            ));
                        }
                        let mut batch = store.batch().unwrap();
                        let map_root = batch.build_map(MapKind::Generic, items).unwrap();
                        batch.set_ref(key, map_root, meta, RefExpect::Any).unwrap();
                        let mut ropts = RefCommitOptions::default();
                        if op == "set_map_from_base" {
                            ropts.base_version = Some(saved_base.expect("saved base"));
                        }
                        let res = batch.commit_refs("ns", &ropts);
                        if let Some(code) = expect_code {
                            let err = res.expect_err(&format!("{scen_name}: expected {code}"));
                            assert_eq!(err.code(), code, "{scen_name}: error code");
                        } else {
                            let ver_d = res.expect("set_map ok");
                            if step.get("save_base").and_then(JsonValue::as_bool) == Some(true) {
                                saved_base = Some(ver_d);
                            }
                        }
                    }
                    "get_map" => {
                        let key = step["key"].as_str().expect("key");
                        let map_d = store
                            .ref_entry("ns", key)
                            .unwrap()
                            .unwrap()
                            .target()
                            .unwrap();
                        let map = store.map(map_d).unwrap();
                        let actual: BTreeMap<String, String> = map
                            .range(None, None)
                            .unwrap()
                            .into_iter()
                            .map(|(k, v)| match v {
                                Value::Text(ref s) => (String::from_utf8(k).unwrap(), s.clone()),
                                other => panic!("expected text value, got {other:?}"),
                            })
                            .collect();
                        let expected: BTreeMap<String, String> = step["expect_entries"]
                            .as_object()
                            .unwrap()
                            .iter()
                            .map(|(k, v)| (k.clone(), v.as_str().unwrap().to_owned()))
                            .collect();
                        assert_eq!(actual, expected, "{scen_name}: get_map entries");
                    }
                    "set_refs" => {
                        let mut batch = store.batch().unwrap();
                        for (k, v) in step["updates"].as_object().expect("updates map") {
                            let d = batch.put(v.as_str().expect("val").as_bytes()).unwrap();
                            batch
                                .set_ref(k.clone(), d, BTreeMap::new(), RefExpect::Any)
                                .unwrap();
                        }
                        batch
                            .commit_refs("ns", &RefCommitOptions::default())
                            .expect("set_refs");
                    }
                    "delete" => {
                        let key = step["key"].as_str().expect("key");
                        let mut batch = store.batch().unwrap();
                        batch.remove_ref(key, RefExpect::Any).unwrap();
                        let res = batch.commit_refs("ns", &RefCommitOptions::default());
                        if let Some(code) = expect_code {
                            let err = res.expect_err(&format!("{scen_name}: expected {code}"));
                            assert_eq!(err.code(), code, "{scen_name}: error code");
                        } else {
                            res.expect("remove_ref ok");
                        }
                    }
                    "resolve" => {
                        let key = step["key"].as_str().expect("key");
                        let blob = step["blob"].as_str().expect("blob").as_bytes();
                        let meta = parse_meta_map(step, "meta");
                        let mut batch = store.batch().unwrap();
                        let d = batch.put(blob).unwrap();
                        batch.resolve_ref(key, d, meta).unwrap();
                        batch
                            .commit_refs("ns", &RefCommitOptions::default())
                            .expect("resolve_ref");
                    }
                    "get" => {
                        let key = step["key"].as_str().expect("key");
                        let entry_opt = store.ref_entry("ns", key).expect("ref_entry");
                        if let Some(code) = expect_code {
                            let entry = entry_opt.expect("conflicted ref entry exists");
                            let err = entry.target().expect_err(&format!("expected {code}"));
                            assert_eq!(err.code(), code);
                            if let Some(exp_cands) =
                                step.get("expect_candidates").and_then(JsonValue::as_u64)
                            {
                                assert_eq!(entry.candidates().len(), exp_cands as usize);
                            }
                        } else if step.get("expect_none").and_then(JsonValue::as_bool) == Some(true)
                        {
                            assert_eq!(entry_opt, None);
                        } else {
                            let entry = entry_opt.expect("present");
                            let d = entry.target().expect("unambiguous target");
                            let actual = store.get(d).expect("get bytes");
                            let expected = step["expect_blob"]
                                .as_str()
                                .expect("expect_blob")
                                .as_bytes();
                            assert_eq!(actual, expected);
                            if step.get("expect_meta").is_some() {
                                let exp_meta = parse_meta_map(step, "expect_meta");
                                assert_eq!(entry.meta().unwrap(), &exp_meta);
                            }
                        }
                    }
                    "contend_lock" => {
                        let key = step["key"].as_str().expect("key");
                        let blob = step["blob"].as_str().expect("blob").as_bytes();
                        let lock_path = store.root().join("refs").join("ns.lock");
                        fs::create_dir_all(lock_path.parent().unwrap()).unwrap();
                        let held = LockFile::acquire(&lock_path, &LockOptions::default()).unwrap();
                        let mut batch = store.batch().unwrap();
                        let d = batch.put(blob).unwrap();
                        batch
                            .set_ref(key, d, BTreeMap::new(), RefExpect::Any)
                            .unwrap();
                        let err = batch
                            .commit_refs("ns", &RefCommitOptions::default())
                            .expect_err("expected lock timeout");
                        assert_eq!(err.code(), expect_code.unwrap());
                        let _ = held.release();
                    }
                    "sweep" => {
                        let mut sw = SweepOptions::default();
                        sw.grace_ns = -1_000_000_000_000;
                        let report = store.sweep(&sw).expect("sweep");
                        let min_del = step["expect_deleted_loose_min"]
                            .as_u64()
                            .expect("min deleted") as usize;
                        assert!(
                            report.deleted_loose >= min_del,
                            "{scen_name}: deleted_loose {} < {min_del}",
                            report.deleted_loose
                        );
                    }
                    "expect_pruned_cuts_min" => {
                        let min_cuts = step["count"].as_u64().expect("count") as usize;
                        let pruned_dir = store.root().join("index").join("pruned");
                        let actual = fs::read_dir(&pruned_dir)
                            .expect("read pruned dir")
                            .filter_map(Result::ok)
                            .filter(|e| {
                                e.path().extension().and_then(|s| s.to_str()) == Some("cbor")
                            })
                            .count();
                        assert!(
                            actual >= min_cuts,
                            "{scen_name}: pruned cuts {actual} < {min_cuts}"
                        );
                    }
                    other => panic!("unknown conformance op {other}"),
                }
            }
        }
    }
}

#[test]
fn materialiser_zero_extracted_on_packed_views_and_sweep_pruning() {
    let tmp = TempDir::new("mat-invariants");
    let ns = Namespace::new("refs", NamespaceConfig::default()).expect("ns");
    let policy = StoragePolicy::new(
        128, // <= 128 bytes packed, > 128 bytes loose
        DEFAULT_PACK_TARGET,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        NamespaceConfig::default(),
        Some(8192),
    )
    .expect("policy");
    let mut opts = StoreOptions::default();
    opts.namespaces = vec![ns];
    opts.policy = policy;
    opts.durability = Some(DurabilityMode::Os);

    let store =
        Store::create(tmp.path().join("store"), Algorithm::Sha256, &opts).expect("create store");

    let small_blob = b"small-packed-blob-content";
    let small_exec = b"#!/bin/sh\necho small-packed\n";
    let large_blob = vec![b'L'; 512];
    let large_exec = {
        let mut v = b"#!/bin/sh\n".to_vec();
        v.extend(vec![b'#'; 512]);
        v
    };

    let mut b1 = store.batch().unwrap();
    let d_small = b1.put(small_blob).unwrap();
    let d_small_exec = b1.put(small_exec).unwrap();
    let d_large = b1.put(&large_blob).unwrap();
    let d_large_exec = b1.put(&large_exec).unwrap();
    let tree1_bytes = Tree::new(vec![
        TreeEntry::blob("large.bin", large_blob.len() as u64, *d_large.as_bytes()).unwrap(),
        TreeEntry::executable(
            "large_run.sh",
            large_exec.len() as u64,
            *d_large_exec.as_bytes(),
        )
        .unwrap(),
        TreeEntry::blob("small.txt", small_blob.len() as u64, *d_small.as_bytes()).unwrap(),
        TreeEntry::executable(
            "small_run.sh",
            small_exec.len() as u64,
            *d_small_exec.as_bytes(),
        )
        .unwrap(),
    ])
    .unwrap()
    .encode()
    .unwrap();
    let tree1 = b1.put(&tree1_bytes).unwrap();
    b1.commit().unwrap();

    // 1. Materialise read-only view: `index/extracted/` must remain completely empty.
    let ro_view_dir = tmp.path().join("ro-view");
    let (mut ro_view, stats_ro) = store
        .view(tree1, &ro_view_dir, &ViewOptions::read_only())
        .expect("view ro");
    assert_eq!(stats_ro.entries, 4);

    let extracted_dir = store.root().join("index").join("extracted");
    let extracted_count = if extracted_dir.is_dir() {
        fs::read_dir(&extracted_dir).unwrap().count()
    } else {
        0
    };
    assert_eq!(
        extracted_count, 0,
        "view() must never populate index/extracted/ for packed blobs"
    );

    assert_eq!(fs::read(ro_view_dir.join("small.txt")).unwrap(), small_blob);
    assert_eq!(fs::read(ro_view_dir.join("large.bin")).unwrap(), large_blob);

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let m_small_exec = fs::metadata(ro_view_dir.join("small_run.sh")).unwrap();
        let m_large_exec = fs::metadata(ro_view_dir.join("large_run.sh")).unwrap();
        let m_small_ro = fs::metadata(ro_view_dir.join("small.txt")).unwrap();
        let m_large_store = fs::metadata(store.path(d_large_exec).unwrap()).unwrap();
        assert_eq!(m_small_exec.permissions().mode() & 0o777, 0o555);
        assert_eq!(m_large_exec.permissions().mode() & 0o777, 0o555);
        assert_eq!(m_small_ro.permissions().mode() & 0o777, 0o444);
        assert_eq!(m_large_store.permissions().mode() & 0o777, 0o444);
    }

    assert!(
        ro_view
            .status(&mut StatusOptions::default())
            .unwrap()
            .is_clean()
    );

    // 2. `View::update()` with a new packed blob must ALSO keep `index/extracted/` empty.
    let updated_small = b"updated-small-packed";
    let mut b2 = store.batch().unwrap();
    let d_updated_small = b2.put(updated_small).unwrap();
    let tree2_bytes = Tree::new(vec![
        TreeEntry::blob("large.bin", large_blob.len() as u64, *d_large.as_bytes()).unwrap(),
        TreeEntry::blob(
            "small.txt",
            updated_small.len() as u64,
            *d_updated_small.as_bytes(),
        )
        .unwrap(),
    ])
    .unwrap()
    .encode()
    .unwrap();
    let tree2 = b2.put(&tree2_bytes).unwrap();
    b2.commit().unwrap();

    ro_view.update(tree2, None, false).expect("View::update");
    assert_eq!(
        fs::read(ro_view_dir.join("small.txt")).unwrap(),
        updated_small
    );
    assert!(!ro_view_dir.join("small_run.sh").exists());

    let extracted_after_update = if extracted_dir.is_dir() {
        fs::read_dir(&extracted_dir).unwrap().count()
    } else {
        0
    };
    assert_eq!(
        extracted_after_update, 0,
        "View::update() must never populate index/extracted/"
    );

    // 3. Explicit `store.path()` on packed objects creates `index/extracted/<hex>` with
    //    zero `.x` suffix.
    let p_live = store.path(d_updated_small).expect("path live packed");
    let p_unreferenced = store.path(d_small).expect("path unreferenced packed");
    assert_eq!(
        p_live.file_name().unwrap().to_str().unwrap(),
        d_updated_small.to_hex()
    );
    assert!(!p_live.to_string_lossy().ends_with(".x"));
    assert!(p_live.is_file());
    assert!(p_unreferenced.is_file());

    // 4. `sweep()` prunes unreferenced `index/extracted/<hex>` while keeping live ones.
    let mut sw = SweepOptions::default();
    sw.grace_ns = -1_000_000_000_000;
    let sweep_rep = store.sweep(&sw).expect("sweep");
    assert!(sweep_rep.reachable_objects >= 3);
    assert!(p_live.is_file());
    assert!(!p_unreferenced.exists());

    // 5. Writable view + FastCDC `SRR1` recipe + `View::remove` + `Store::remove`.
    let rw_view_dir = tmp.path().join("rw-view");
    let (rw_view, _) = store
        .view(tree2, &rw_view_dir, &ViewOptions::default())
        .expect("view rw");
    let big_file: Vec<u8> = (0..20_480u32).map(|i| (i % 251) as u8).collect();
    fs::write(rw_view_dir.join("chunked.bin"), &big_file).unwrap();
    fs::write(rw_view_dir.join("small.txt"), b"edited-in-rw").unwrap();

    let st = rw_view.status(&mut StatusOptions::default()).unwrap();
    assert_eq!(st.modified, vec!["small.txt".to_owned()]);
    assert_eq!(st.added, vec!["chunked.bin".to_owned()]);

    let mut b3 = store.batch().unwrap();
    let collected = b3
        .collect(&rw_view_dir, &mut CollectOptions::default())
        .unwrap();
    b3.commit().unwrap();

    let verify_dir = tmp.path().join("verify-view");
    let (verify_view, _) = store
        .view(collected.digest, &verify_dir, &ViewOptions::read_only())
        .unwrap();
    assert_eq!(fs::read(verify_dir.join("chunked.bin")).unwrap(), big_file);
    assert_eq!(
        fs::read(verify_dir.join("small.txt")).unwrap(),
        b"edited-in-rw"
    );

    ro_view.remove().unwrap();
    rw_view.remove().unwrap();
    verify_view.remove().unwrap();
    assert!(!ro_view_dir.exists());
    assert!(!rw_view_dir.exists());
    assert!(!verify_dir.exists());

    let store_root = store.root().to_path_buf();
    store.remove().unwrap();
    assert!(!store_root.exists());
}

#[test]
fn thin_packs_dag_bloom_frontier_and_lockstep_walk_filter_quarantine() {
    let tmp = TempDir::new("tally-refinements");
    let ns_cfg = NamespaceConfig::new(
        MutationMode::Volatile,
        MergeMode::Conflict,
        HistoryMode::Full,
        None,
        DurabilityMode::Os,
        Profile::Portable,
        Vec::new(),
    )
    .unwrap();
    let policy = StoragePolicy::new(
        4096, // > 4096 bytes -> loose whole object
        DEFAULT_PACK_TARGET,
        DEFAULT_MIN_SAVINGS_PCT,
        DEFAULT_ZSTD_LEVEL,
        ns_cfg.clone(),
        Some(512 * 1024),
    )
    .unwrap();
    let mut opts = StoreOptions::default();
    opts.namespaces = vec![Namespace::new("repo", ns_cfg).unwrap()];
    opts.policy = policy;
    opts.durability = Some(DurabilityMode::Os);

    let sender = Store::create(tmp.path().join("sender"), Algorithm::Sha256, &opts).unwrap();
    let receiver = Store::create(tmp.path().join("receiver"), Algorithm::Sha256, &opts).unwrap();

    // ---- 1. Commit `v1` with a 120 KiB loose file (`src/engine.rs`) + untouched subtree (`vendor/`) ----
    let base_code: Vec<u8> = (0..120_000u32)
        .map(|i| b"abcdefghijklmnopqrstuvwxyz012345\n"[(i as usize) % 33])
        .collect();
    let work = tmp.path().join("work");
    fs::create_dir_all(work.join("src")).unwrap();
    fs::create_dir_all(work.join("vendor")).unwrap();
    fs::write(work.join("src").join("engine.rs"), &base_code).unwrap();
    fs::write(work.join("vendor").join("dep.rs"), b"pub fn dep() {}\n").unwrap();

    let mut b_v1 = sender.batch().unwrap();
    let t_v1 = b_v1.collect(&work, &mut CollectOptions::default()).unwrap();
    let v1_obj = Version::new(
        *t_v1.digest.as_bytes(),
        Vec::new(),
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    let v1 = b_v1.put_version(&v1_obj).unwrap();
    b_v1.set_ref("heads/main", v1, BTreeMap::new(), RefExpect::Absent)
        .unwrap();
    b_v1.commit_refs("repo", &RefCommitOptions::default())
        .unwrap();

    // Sync `v1` to `receiver` via normal self-contained (`flags == 0`) pack.
    let full_v1_pack = sender
        .export_pack(&[v1], &[], &ExportOptions::default())
        .unwrap();
    assert_eq!(u16::from_be_bytes([full_v1_pack[8], full_v1_pack[9]]), 0);
    let imp_v1 = receiver.import_pack(&full_v1_pack).unwrap();
    assert!(imp_v1.imported >= 4);

    // ---- 2. Commit `v2` (editing 32 bytes inside 120 KiB `src/engine.rs`) and `v_side` (branching from `v1` adding `docs/guide.md`), then merge commit `v3` (`parents = [v2, v_side]`) ----
    let mut edited_code = base_code.clone();
    edited_code[60_000..60_028].copy_from_slice(b"// patched line in v2 commit");
    fs::write(work.join("src").join("engine.rs"), &edited_code).unwrap();
    let mut b_v2 = sender.batch().unwrap();
    let t_v2 = b_v2.collect(&work, &mut CollectOptions::default()).unwrap();
    let v2_obj = Version::new(
        *t_v2.digest.as_bytes(),
        vec![*v1.as_bytes()],
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    let v2 = b_v2.put_version(&v2_obj).unwrap();
    b_v2.set_ref("heads/main", v2, BTreeMap::new(), RefExpect::Target(v1))
        .unwrap();
    b_v2.commit_refs("repo", &RefCommitOptions::default())
        .unwrap();

    // Verify `index/dag` exists and `first_parent_may_touch` filters files + ancestor dirs!
    assert!(sender.root().join("index").join("dag").is_file());
    assert!(
        sender
            .first_parent_may_touch(v1, "anything/root.txt")
            .unwrap()
    );
    assert!(sender.first_parent_may_touch(v2, "src/engine.rs").unwrap());
    assert!(sender.first_parent_may_touch(v2, "src").unwrap());
    assert!(!sender.first_parent_may_touch(v2, "vendor/dep.rs").unwrap());

    // Delete `index/dag` and verify automatic transparent rebuild on next query!
    fs::remove_file(sender.root().join("index").join("dag")).unwrap();
    assert_eq!(sender.merge_base(v1, v2).unwrap(), vec![v1]);
    assert!(sender.root().join("index").join("dag").is_file());

    // Export wire-only thin pack for `v2` given `have = [v1]`.
    let thin_v2_pack = sender
        .export_pack(&[v2], &[v1], &ExportOptions::thin())
        .unwrap();
    assert_eq!(
        u16::from_be_bytes([thin_v2_pack[8], thin_v2_pack[9]]),
        PACK_FLAG_THIN
    );
    assert!(
        thin_v2_pack.len() < 4_000,
        "120 KiB edited file must delta-compress < 4 KiB in thin pack, got {} bytes",
        thin_v2_pack.len()
    );

    // Importing `thin_v2_pack` into a fresh empty store lacking `v1`'s base blob MUST fail
    // closed with `MissingObject` (`object_missing`).
    let empty_peer =
        Store::create(tmp.path().join("empty-peer"), Algorithm::Sha256, &opts).unwrap();
    assert_eq!(
        empty_peer.import_pack(&thin_v2_pack).unwrap_err().code(),
        "object_missing"
    );

    // Also test a loose-only thin pack (`ImportReport { imported: 1, pack_name: None }`).
    let new_code_digest = {
        let src_tree_digest = {
            let root_raw = sender.get(t_v2.digest).unwrap();
            let root_ref = TreeRef::new(&root_raw, Profile::Portable).unwrap();
            Digest::from_bytes(
                Algorithm::Sha256,
                root_ref.lookup("src").unwrap().digest().unwrap(),
            )
            .unwrap()
        };
        let src_raw = sender.get(src_tree_digest).unwrap();
        let src_ref = TreeRef::new(&src_raw, Profile::Portable).unwrap();
        Digest::from_bytes(
            Algorithm::Sha256,
            src_ref.lookup("engine.rs").unwrap().digest().unwrap(),
        )
        .unwrap()
    };
    let loose_only_thin = sender
        .export_pack(&[new_code_digest], &[], &ExportOptions::thin())
        .unwrap();
    let loose_rep = empty_peer.import_pack(&loose_only_thin).unwrap();
    assert_eq!(loose_rep.imported, 1);
    assert_eq!(
        loose_rep.pack_name, None,
        "thin pack whose entries all thicken to loose files must report pack_name: None"
    );

    // Importing `thin_v2_pack` into `receiver` (which has `v1`) thickens `new_code_digest`
    // to a verified loose file and re-encodes `<= pack_threshold` metadata into a `flags == 0`
    // self-contained local `.pack`!
    let imp_v2 = receiver.import_pack(&thin_v2_pack).unwrap();
    assert!(imp_v2.imported >= 3);
    assert!(imp_v2.pack_name.is_some());
    assert_eq!(receiver.get(new_code_digest).unwrap(), edited_code);
    for entry in fs::read_dir(receiver.root().join("objects").join("pack")).unwrap() {
        let p = entry.unwrap().path();
        if p.extension().and_then(|s| s.to_str()) == Some("pack") {
            let hdr = fs::read(&p).unwrap();
            assert_eq!(
                u16::from_be_bytes([hdr[8], hdr[9]]),
                0,
                "every persisted on-disk .pack must have flags == 0"
            );
        }
    }

    // Multi-parent merge frontier test: create `v_side` from `v1` adding `docs/guide.md`,
    // land `v_side` on `receiver`, then create merge `v3` (`parents = [v2, v_side]`) on
    // `sender` and verify `missing_objects(&[v3], &[v1, v_side])` when `receiver` has
    // `v_side` does NOT re-emit `docs/` or `docs/guide.md`!
    let side_work = tmp.path().join("side-work");
    fs::create_dir_all(side_work.join("src")).unwrap();
    fs::create_dir_all(side_work.join("vendor")).unwrap();
    fs::create_dir_all(side_work.join("docs")).unwrap();
    fs::write(side_work.join("src").join("engine.rs"), &base_code).unwrap();
    fs::write(
        side_work.join("vendor").join("dep.rs"),
        b"pub fn dep() {}\n",
    )
    .unwrap();
    let guide_bytes = b"# Architecture Guide\nMulti-parent subtree test.\n";
    fs::write(side_work.join("docs").join("guide.md"), guide_bytes).unwrap();
    let mut b_side = sender.batch().unwrap();
    let d_guide = b_side.put(guide_bytes).unwrap();
    let t_side = b_side
        .collect(&side_work, &mut CollectOptions::default())
        .unwrap();
    let v_side_obj = Version::new(
        *t_side.digest.as_bytes(),
        vec![*v1.as_bytes()],
        BTreeMap::new(),
        None,
        Vec::new(),
    )
    .unwrap();
    let v_side = b_side.put_version(&v_side_obj).unwrap();
    b_side.commit().unwrap();

    let mut b_merge = sender.batch().unwrap();
    let merged_tree = b_merge
        .merge_trees(
            Some(t_v1.digest),
            t_v2.digest,
            t_side.digest,
            &MergeOptions::new().with_text_merge(true),
        )
        .unwrap();
    assert!(merged_tree.conflicts.is_empty());
    let receipt_d = b_merge.put(b"signed-merge-receipt").unwrap();
    let v3_obj = Version::new(
        *merged_tree.tree.as_bytes(),
        vec![*v2.as_bytes(), *v_side.as_bytes()],
        BTreeMap::new(),
        Some(*receipt_d.as_bytes()),
        Vec::new(),
    )
    .unwrap();
    let v3 = b_merge.put_version(&v3_obj).unwrap();
    b_merge.commit().unwrap();

    let delta_for_v3 = sender.missing_objects(&[v3], &[v2, v_side]).unwrap();
    assert!(delta_for_v3.contains(&v3));
    assert!(
        delta_for_v3.contains(&receipt_d),
        "SRV1 non-tree receipt/attachment children must be included in missing closure"
    );
    assert!(
        !delta_for_v3.contains(&d_guide),
        "unchanged subtree merged from second parent v_side in HAVE must be pruned in O(1)"
    );

    // ---- 3. Lockstep base-tree cursor (`%XX` logical sort), tracked-over-ignore precedence, directory pruning, quarantine, and unconditional `StatCache` alias carry-forward ----
    let mut b_alias = sender.batch().unwrap();
    let d_tracked_env = b_alias.put(b"TRACKED_CONFIG=1\n").unwrap();
    let d_aux = b_alias.put(b"windows-reserved-aux\n").unwrap();
    let d_tracked_in_ignored_dir = b_alias.put(b"kept-inside-build\n").unwrap();
    let mut aliases = BTreeMap::new();
    aliases.insert("tenant-oid".to_owned(), vec![0x42u8; 32]);

    let build_sub_bytes = Tree::new(vec![
        TreeEntry::blob("keep.txt", 18, *d_tracked_in_ignored_dir.as_bytes()).unwrap(),
    ])
    .unwrap()
    .encode()
    .unwrap();
    let d_build_sub = b_alias.put(&build_sub_bytes).unwrap();

    let root_entries = vec![
        TreeEntry::new_non_conflict(
            EntryKind::Blob,
            ".env.example".to_owned(),
            17,
            Some(*d_tracked_env.as_bytes()),
            None,
            0,
            0,
            aliases.clone(),
        )
        .unwrap(),
        // `aux.txt` escapes to `%61ux.txt` on disk (`'%' < '.'`), whereas logically
        // `".env.example" < "aux.txt" < "build"`!
        TreeEntry::blob("aux.txt", 21, *d_aux.as_bytes()).unwrap(),
        TreeEntry::sized(EntryKind::Tree, "build", 0, *d_build_sub.as_bytes()).unwrap(),
    ];
    let alias_tree_bytes = Tree::new(root_entries).unwrap().encode().unwrap();
    let alias_tree = b_alias.put(&alias_tree_bytes).unwrap();
    b_alias.commit().unwrap();

    let checkout_dir = tmp.path().join("checkout");
    let (checkout_view, vstats) = sender
        .view(alias_tree, &checkout_dir, &ViewOptions::default())
        .unwrap();
    assert_eq!(vstats.escaped.get("aux.txt").unwrap(), "%61ux.txt");
    assert!(checkout_dir.join("%61ux.txt").is_file());

    // Add:
    // - `node_modules/pkg/index.js` (untracked ignored dir -> must prune before `readdir`!)
    // - `build/generated.o` (untracked sibling inside tracked ignored dir `build/` -> ignored, while `build/keep.txt` stays tracked!)
    // - `.env.secret` (untracked quarantined secret)
    // - `dump.core` (untracked > 100-byte quarantined oversized file)
    fs::create_dir_all(checkout_dir.join("node_modules").join("pkg")).unwrap();
    fs::write(
        checkout_dir
            .join("node_modules")
            .join("pkg")
            .join("index.js"),
        b"module.exports = {};\n",
    )
    .unwrap();
    fs::write(checkout_dir.join("build").join("generated.o"), b"obj").unwrap();
    fs::write(checkout_dir.join(".env.secret"), b"API_KEY=hunter2\n").unwrap();
    fs::write(checkout_dir.join("dump.core"), vec![0xEEu8; 256]).unwrap();

    // Custom wrapper over `GlobWalkFilter` recording every `enter_dir` call to prove
    // `node_modules` is pruned BEFORE `enter_dir("node_modules")` / `readdir`!
    struct RecordingFilter {
        inner: GlobWalkFilter,
        entered: Vec<String>,
    }
    impl WalkFilter for RecordingFilter {
        fn enter_dir(&mut self, rel_dir: &str, _dir_path: &Path) -> livery_strongroom::Result<()> {
            self.entered.push(rel_dir.to_owned());
            Ok(())
        }
        fn classify(
            &self,
            rel_path: &str,
            name: &str,
            kind: DiskEntryKind,
            size: u64,
        ) -> FilterDecision {
            self.inner.classify(rel_path, name, kind, size)
        }
    }

    // Note: `.env*` matches BOTH tracked `.env.example` AND untracked `.env.secret`!
    // Tracked `.env.example` MUST win over the filter (never reported removed, never
    // quarantined, and preserved with its `aliases` on `collect`), while untracked
    // `.env.secret` is quarantined!
    let base_glob = GlobWalkFilter::new(["node_modules", "build", "*.o"])
        .with_quarantine_glob(".env*", "secret file pattern")
        .with_max_blob_bytes(100, "exceeds 100-byte cap");
    let mut rec_filter = RecordingFilter {
        inner: base_glob.clone(),
        entered: Vec::new(),
    };

    let st = checkout_view
        .status(&mut StatusOptions::with_filter(&mut rec_filter))
        .unwrap();
    assert!(st.added.is_empty(), "unexpected added: {:?}", st.added);
    assert!(
        st.modified.is_empty(),
        "unexpected modified: {:?}",
        st.modified
    );
    assert!(
        st.removed.is_empty(),
        "tracked .env.example, aux.txt (%61ux.txt), and build/keep.txt must win over ignore rules: {:?}",
        st.removed
    );
    assert!(
        !rec_filter
            .entered
            .iter()
            .any(|d| d.starts_with("node_modules")),
        "ignored untracked node_modules/ must prune before enter_dir/readdir, entered: {:?}",
        rec_filter.entered
    );
    let quarantined: Vec<_> = st
        .quarantined
        .iter()
        .map(|q| (q.path.as_str(), q.reason.as_str()))
        .collect();
    assert_eq!(
        quarantined,
        [
            (".env.secret", "secret file pattern"),
            ("dump.core", "exceeds 100-byte cap"),
        ]
    );

    // Collect the unchanged tracked view with the same filter:
    // - `quarantined` reports `.env.secret` and `dump.core` without ingesting either into `objects/`!
    // - `StatCache` hit on `.env.example` unconditionally carries forward `aliases["tenant-oid"]`,
    //   producing the EXACT same `alias_tree` root digest!
    let secret_digest =
        livery_strongroom::digest_of(b"API_KEY=hunter2\n", Algorithm::Sha256).unwrap();
    let mut col_filter = base_glob;
    let mut b_recol = sender.batch().unwrap();
    let recol = b_recol
        .collect(
            &checkout_dir,
            &mut CollectOptions::with_filter(&mut col_filter),
        )
        .unwrap();
    b_recol.commit().unwrap();

    assert_eq!(
        recol.digest, alias_tree,
        "StatCache hit must unconditionally preserve TreeEntry.aliases and keep root digest identical"
    );
    assert_eq!(recol.quarantined.len(), 2);
    assert_eq!(
        sender.state(secret_digest).unwrap(),
        ObjectState::Absent,
        "quarantined secret file must never enter store objects"
    );

    // Also verify `Annotation` validation, `Store::scrub`, and `FolderSource(Reference)`.
    let ann = Annotation::new(
        *alias_tree.as_bytes(),
        vec![
            AnnotationRule::new("", {
                let mut m = BTreeMap::new();
                m.insert("license".to_owned(), Value::Text("MIT".to_owned()));
                m
            })
            .unwrap(),
        ],
    )
    .unwrap();
    sender
        .check_required_annotations(alias_tree, &ann, &["license".to_owned()])
        .unwrap();
    let scrub_rep = sender.scrub().unwrap();
    assert!(scrub_rep.corrupt.is_empty());

    let mut s3_opts = StoreOptions::default();
    s3_opts.sources = vec![Source::Folder(FolderSource::new(
        sender.root(),
        FillPolicy::Reference,
    ))];
    s3_opts.durability = Some(DurabilityMode::Os);
    let ref_consumer =
        Store::create(tmp.path().join("ref-consumer"), Algorithm::Sha256, &s3_opts).unwrap();
    let ref_p = ref_consumer.fetch(new_code_digest, None).unwrap();
    assert_eq!(ref_p, sender.path(new_code_digest).unwrap());
    assert_eq!(
        ref_consumer.state(new_code_digest).unwrap(),
        ObjectState::Absent
    );
}
