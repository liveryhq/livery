//! Wait-free MVCC ref namespaces, uniform `[+ [digest, ?meta]]` `MapKind::Refs` values,
//! orthogonal mutation/merge/history policies, cross-process `livery_os::LockFile` (or
//! `Tier::cas` + in-process mutex) head locking, and single-namespace atomic
//! [`WriteBatch::commit_refs`](crate::WriteBatch::commit_refs) (`spec/refs.md`).

use std::collections::{BTreeMap, BTreeSet, HashSet, VecDeque};
use std::fmt;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;

use livery_cbor::Value;
#[cfg(feature = "fs")]
use livery_os::{LockFile, LockOptions};

use crate::annotation::Annotation;
use crate::batch::{BatchBlockStore, WriteBatch};
use crate::dag::{is_ancestor_with_cuts, load_pruned_cuts_for_namespace};
use crate::diff::check_required_annotations_blocks;
use crate::digest::{DIGEST_SIZE, Digest, hex_encode};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::{Profile, validate_name};
use crate::objects::{KIND_HINT_STRUCTURED, ObjectEngine};
use crate::policy::{HistoryMode, MergeMode, MutationMode, NamespaceConfig};
use crate::prolly::{
    DEFAULT_BOUNDARY_MASK, MapKind, RawRefCandidate, decode_prolly_node, decode_ref_candidates_raw,
    encode_ref_candidates_value, validate_ref_key,
};
use crate::prolly_map::{
    BlockStore, MapMutation, ProllyMergePolicy, ReadOnlyBlockStore, prolly_apply_mutations,
    prolly_empty_root, prolly_get, prolly_merge, prolly_range,
};
use crate::records::PrunedCut;
use crate::version::Version;

/// Default namespace lock acquisition timeout (`5` seconds).
pub const DEFAULT_REF_LOCK_TIMEOUT: Duration = Duration::from_secs(5);

/// One metadata-preserving candidate `[digest: bstr(32), ?meta: non_empty_map]` stored
/// under a ref key in an `SRP1` [`MapKind::Refs`] namespace map.
#[derive(Clone, Debug, PartialEq)]
pub struct RefCandidate {
    /// 33-byte content [`Digest`] targeted by this candidate.
    pub target: Digest,
    /// Optional sorted metadata map attached to this candidate (empty when omitted on wire).
    pub meta: BTreeMap<String, Value>,
}

impl RefCandidate {
    /// Construct a [`RefCandidate`] with no metadata.
    pub fn new(target: Digest) -> Self {
        Self {
            target,
            meta: BTreeMap::new(),
        }
    }

    /// Construct a [`RefCandidate`] with explicit metadata.
    pub fn with_meta(target: Digest, meta: BTreeMap<String, Value>) -> Self {
        Self { target, meta }
    }
}

/// Stored value of a single ref key inside an `SRP1` [`MapKind::Refs`] namespace tree.
///
/// Clean refs carry exactly one candidate (`len == 1`); concurrent conflicting updates
/// under `merge = "conflict"` preserve all sorted unique candidates (`len >= 2`) along
/// with their per-candidate metadata.
#[derive(Clone, Debug, PartialEq)]
pub struct RefEntry {
    namespace: String,
    key: String,
    candidates: Vec<RefCandidate>,
}

impl RefEntry {
    pub(crate) fn new(
        namespace: impl Into<String>,
        key: impl Into<String>,
        candidates: Vec<RefCandidate>,
    ) -> Self {
        Self {
            namespace: namespace.into(),
            key: key.into(),
            candidates,
        }
    }

    /// Borrow the ref key name within its namespace.
    #[inline]
    pub fn key(&self) -> &str {
        &self.key
    }

    /// Borrow the sorted non-empty candidate slice (`len == 1` when clean, `len >= 2` when
    /// conflicted).
    #[inline]
    pub fn candidates(&self) -> &[RefCandidate] {
        &self.candidates
    }

    /// Return `true` when this ref holds two or more unresolved conflict candidates.
    #[inline]
    pub fn is_conflict(&self) -> bool {
        self.candidates.len() >= 2
    }

    /// Return the unambiguous target [`Digest`], or [`StoreError::RefConflict`] when
    /// [`RefEntry::is_conflict`] is `true`.
    pub fn target(&self) -> Result<Digest> {
        if self.is_conflict() {
            return Err(StoreError::RefConflict {
                message: format!(
                    "ref {}/{} has {} conflict candidates",
                    self.namespace,
                    self.key,
                    self.candidates.len()
                ),
            });
        }
        Ok(self.candidates[0].target)
    }

    /// Borrow the unambiguous candidate metadata map, or [`StoreError::RefConflict`] when
    /// [`RefEntry::is_conflict`] is `true`.
    pub fn meta(&self) -> Result<&BTreeMap<String, Value>> {
        if self.is_conflict() {
            return Err(StoreError::RefConflict {
                message: format!(
                    "ref {}/{} has {} conflict candidates",
                    self.namespace,
                    self.key,
                    self.candidates.len()
                ),
            });
        }
        Ok(&self.candidates[0].meta)
    }
}

/// Compare-and-swap precondition for [`WriteBatch::set_ref`](crate::WriteBatch::set_ref)
/// and [`WriteBatch::remove_ref`](crate::WriteBatch::remove_ref).
#[derive(Clone, Debug, Default, PartialEq)]
pub enum RefExpect {
    /// No compare-and-swap precondition.
    #[default]
    Any,
    /// Require the ref key to be currently absent.
    Absent,
    /// Require the ref key to be clean (`len == 1`) and point to this [`Digest`]
    /// regardless of its metadata.
    Target(Digest),
    /// Require the ref key to be clean (`len == 1`) with this exact `(target, meta)` pair.
    Exact {
        /// Expected target [`Digest`].
        target: Digest,
        /// Expected metadata map.
        meta: BTreeMap<String, Value>,
    },
}

impl RefExpect {
    pub(crate) fn matches(&self, current: Option<&[RawRefCandidate]>) -> bool {
        match (self, current) {
            (Self::Any, _) => true,
            (Self::Absent, None) => true,
            (Self::Target(exp), Some([cand])) => &cand.target == exp.as_bytes(),
            (Self::Exact { target, meta }, Some([cand])) => {
                &cand.target == target.as_bytes() && &cand.meta == meta
            }
            _ => false,
        }
    }
}

/// Options governing [`WriteBatch::commit_refs`](crate::WriteBatch::commit_refs).
#[derive(Clone, Debug, Default, PartialEq)]
#[non_exhaustive]
pub struct RefCommitOptions {
    /// Optional base `SRV1` head [`Digest`] against which concurrent namespace advances
    /// are 3-way merged according to the namespace's [`MergeMode`].
    pub base_version: Option<Digest>,
    /// Ordered `(key, value)` commit headers recorded on the new `SRV1` [`Version`].
    pub headers: Vec<(String, Value)>,
    /// Named attachment object [`Digest`]s recorded on the new `SRV1` [`Version`].
    pub attachments: BTreeMap<String, Digest>,
    /// Optional receipt object [`Digest`] recorded on the new `SRV1` [`Version`].
    pub receipt: Option<Digest>,
    /// When `Some`, perform a forward-committing undo restoring `namespace` to the
    /// `Version.tree` and `attachments` of this historical `SRV1` [`Digest`] with the
    /// current head as parent.
    pub restore_version: Option<Digest>,
}

impl RefCommitOptions {
    /// Construct default [`RefCommitOptions`].
    pub fn new() -> Self {
        Self::default()
    }
}

/// One `SRV1` operation entry returned by [`Store::namespace_history`](crate::Store::namespace_history).
#[derive(Clone, Debug, PartialEq)]
pub struct NamespaceOp {
    /// Digest of the `SRV1` [`Version`] object.
    pub version: Digest,
    /// Ordered parent `SRV1` version digests.
    pub parents: Vec<Digest>,
    /// Root `SRP1` [`MapKind::Refs`] tree digest captured by this operation.
    pub refs_root: Digest,
    /// Named attachment object digests on this `SRV1` record.
    pub attachments: BTreeMap<String, Digest>,
    /// Optional receipt object digest.
    pub receipt: Option<Digest>,
    /// Ordered `(key, value)` operation headers.
    pub headers: Vec<(String, Value)>,
}

#[derive(Clone, Debug)]
pub(crate) enum StagedRefOp {
    Set {
        target: [u8; DIGEST_SIZE],
        meta: BTreeMap<String, Value>,
        expect: RefExpect,
    },
    Remove {
        expect: RefExpect,
    },
    Resolve {
        target: [u8; DIGEST_SIZE],
        meta: BTreeMap<String, Value>,
    },
}

fn decode_value_candidates(val: &Value) -> Result<Vec<RawRefCandidate>> {
    let raw = livery_cbor::encode(val).expect("decoded prolly value re-encodes");
    decode_ref_candidates_raw(&raw)
}

fn merge_mode_to_prolly(mode: MergeMode) -> ProllyMergePolicy {
    match mode {
        MergeMode::Lww => ProllyMergePolicy::Lww,
        MergeMode::Conflict => ProllyMergePolicy::Conflict,
        MergeMode::MapUnion => ProllyMergePolicy::MapUnion,
    }
}

pub(crate) struct RefLockGuard<'a> {
    _guard: MutexGuard<'a, ()>,
    #[cfg(feature = "fs")]
    lock: Option<LockFile>,
}

impl RefLockGuard<'_> {
    pub(crate) fn release(self) -> Result<()> {
        #[cfg(feature = "fs")]
        if let Some(lock) = self.lock {
            lock.release()?;
        }
        Ok(())
    }
}

/// Internal single-head MVCC ref manager for a [`Store`](crate::Store).
pub(crate) struct RefEngine {
    engine: Arc<ObjectEngine>,
    lock_timeout: Duration,
    namespaces: BTreeMap<String, NamespaceConfig>,
    ns_locks: BTreeMap<String, Mutex<()>>,
}

impl fmt::Debug for RefEngine {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RefEngine")
            .field("lock_timeout", &self.lock_timeout)
            .field("namespaces", &self.namespaces.keys().collect::<Vec<_>>())
            .finish_non_exhaustive()
    }
}

impl RefEngine {
    pub(crate) fn with_lock_timeout(
        engine: Arc<ObjectEngine>,
        namespaces: BTreeMap<String, NamespaceConfig>,
        lock_timeout: Duration,
    ) -> Result<Self> {
        let mut ns_locks = BTreeMap::new();
        for name in namespaces.keys() {
            validate_name(name, Profile::Portable)?;
            ns_locks.insert(name.clone(), Mutex::new(()));
        }
        Ok(Self {
            engine,
            lock_timeout,
            namespaces,
            ns_locks,
        })
    }

    #[inline]
    pub(crate) const fn namespaces(&self) -> &BTreeMap<String, NamespaceConfig> {
        &self.namespaces
    }

    pub(crate) fn config(&self, namespace: &str) -> Result<&NamespaceConfig> {
        self.namespaces
            .get(namespace)
            .ok_or_else(|| StoreError::UnknownNamespace {
                namespace: namespace.to_owned(),
            })
    }

    #[inline]
    pub(crate) fn head_key(namespace: &str) -> String {
        format!("refs/{namespace}")
    }

    pub(crate) fn acquire_head_lock(&self, namespace: &str) -> Result<RefLockGuard<'_>> {
        let mu = self
            .ns_locks
            .get(namespace)
            .ok_or_else(|| StoreError::UnknownNamespace {
                namespace: namespace.to_owned(),
            })?;
        let guard = mu.lock().unwrap_or_else(|e| e.into_inner());
        #[cfg(feature = "fs")]
        let lock = if let Some(lt) = self.engine.local_tier() {
            let opts = LockOptions {
                timeout: self.lock_timeout,
                ..LockOptions::default()
            };
            let lock_path = lt.root().join("refs").join(format!("{namespace}.lock"));
            Some(LockFile::acquire(lock_path, &opts)?)
        } else {
            None
        };
        Ok(RefLockGuard {
            _guard: guard,
            #[cfg(feature = "fs")]
            lock,
        })
    }

    pub(crate) fn write_head(
        &self,
        namespace: &str,
        expected_prev: Option<&[u8; DIGEST_SIZE]>,
        version_digest: &[u8; DIGEST_SIZE],
    ) -> Result<()> {
        if !self.engine.tier().capabilities().cas {
            return Err(StoreError::PolicyDenied {
                status: None,
                message: format!(
                    "tier backing refs/{namespace} does not support atomic compare-and-swap"
                ),
            });
        }
        let head_key = Self::head_key(namespace);
        let expected_slice = expected_prev.map(|d| d.as_slice());
        let swapped = self
            .engine
            .tier()
            .cas(&head_key, expected_slice, version_digest, None)?;
        if !swapped {
            return Err(StoreError::RefConflict {
                message: format!("refs/{namespace} head moved concurrently during commit"),
            });
        }
        Ok(())
    }

    /// Read the current 32-byte raw `SRV1` head digest of `namespace` wait-free.
    pub(crate) fn head_version_digest(&self, namespace: &str) -> Result<Option<[u8; DIGEST_SIZE]>> {
        let _ = self.config(namespace)?;
        let Some(raw) = self.engine.tier_get_optional(&Self::head_key(namespace))? else {
            return Ok(None);
        };
        let arr = <[u8; DIGEST_SIZE]>::try_from(raw.as_slice()).map_err(|_| {
            StoreError::format(
                FormatErrorKind::InvalidDigest,
                format!(
                    "refs/{namespace} holds {} bytes, expected {DIGEST_SIZE}-byte raw version digest",
                    raw.len()
                ),
            )
        })?;
        Ok(Some(arr))
    }

    /// Load and decode the current head `SRV1` [`Version`] of `namespace` wait-free.
    pub(crate) fn head_version(&self, namespace: &str) -> Result<Option<Version>> {
        let Some(d) = self.head_version_digest(namespace)? else {
            return Ok(None);
        };
        let raw = self.engine.get(&d, None)?;
        Ok(Some(Version::decode(&raw)?))
    }

    fn wrap_candidates(
        &self,
        namespace: &str,
        key: &str,
        raw_cands: Vec<RawRefCandidate>,
    ) -> RefEntry {
        let candidates = raw_cands
            .into_iter()
            .map(|c| RefCandidate {
                target: self.engine.wrap_digest(c.target),
                meta: c.meta,
            })
            .collect();
        RefEntry::new(namespace, key, candidates)
    }

    /// Read one [`RefEntry`] from `(namespace, key)` wait-free.
    pub(crate) fn ref_entry(&self, namespace: &str, key: &str) -> Result<Option<RefEntry>> {
        let _ = self.config(namespace)?;
        validate_ref_key(key.as_bytes())?;
        let Some(ver) = self.head_version(namespace)? else {
            return Ok(None);
        };
        let blocks = ReadOnlyBlockStore::new(&self.engine);
        let Some(val) = prolly_get(&blocks, ver.tree(), key.as_bytes())? else {
            return Ok(None);
        };
        let raw_cands = decode_value_candidates(&val)?;
        Ok(Some(self.wrap_candidates(namespace, key, raw_cands)))
    }

    /// List all [`RefEntry`] items in `namespace` matching optional `prefix` wait-free.
    pub(crate) fn list_refs(
        &self,
        namespace: &str,
        prefix: Option<&str>,
    ) -> Result<BTreeMap<String, RefEntry>> {
        let _ = self.config(namespace)?;
        let Some(ver) = self.head_version(namespace)? else {
            return Ok(BTreeMap::new());
        };
        let pfx = prefix.unwrap_or("");
        let blocks = ReadOnlyBlockStore::new(&self.engine);
        let start = (!pfx.is_empty()).then_some(pfx.as_bytes());
        let rows = prolly_range(&blocks, ver.tree(), start, None)?;
        let mut out = BTreeMap::new();
        for (k_bytes, v_val) in rows {
            let key = String::from_utf8(k_bytes).expect("pre-validated MapKind::Refs UTF-8 key");
            if !pfx.is_empty() && !key.starts_with(pfx) {
                break;
            }
            let raw_cands = decode_value_candidates(&v_val)?;
            let entry = self.wrap_candidates(namespace, &key, raw_cands);
            out.insert(key, entry);
        }
        Ok(out)
    }

    /// Walk `namespace` operation history backwards in deduplicated BFS order over
    /// `Version.parents`, stopping cleanly at per-namespace `index/pruned/*.cbor` cuts,
    /// erased ancestors, and missing parents.
    pub(crate) fn namespace_history(
        &self,
        namespace: &str,
        limit: Option<usize>,
    ) -> Result<Vec<NamespaceOp>> {
        let _ = self.config(namespace)?;
        if limit == Some(0) {
            return Ok(Vec::new());
        }
        let Some(head) = self.head_version_digest(namespace)? else {
            return Ok(Vec::new());
        };
        let pruned = load_pruned_cuts_for_namespace(&self.engine, namespace)?;
        let mut seen = HashSet::new();
        let mut queue = VecDeque::new();
        queue.push_back(head);
        let mut out = Vec::new();

        while let Some(cur) = queue.pop_front() {
            if pruned.contains(&cur) || !seen.insert(cur) {
                continue;
            }
            let raw = match self.engine.get(&cur, None) {
                Ok(b) => b,
                Err(StoreError::MissingObject { .. } | StoreError::ErasedObject { .. }) => continue,
                Err(other) => return Err(other),
            };
            let ver = Version::decode(&raw)?;
            let parents_raw = ver.parents().to_vec();
            let attachments = ver
                .attachments()
                .iter()
                .map(|(k, d)| (k.clone(), self.engine.wrap_digest(*d)))
                .collect();
            out.push(NamespaceOp {
                version: self.engine.wrap_digest(cur),
                parents: parents_raw
                    .iter()
                    .map(|p| self.engine.wrap_digest(*p))
                    .collect(),
                refs_root: self.engine.wrap_digest(*ver.tree()),
                attachments,
                receipt: ver.receipt().map(|r| self.engine.wrap_digest(*r)),
                headers: ver.headers().to_vec(),
            });
            if let Some(max) = limit
                && out.len() >= max
            {
                break;
            }
            for parent in parents_raw {
                if !seen.contains(&parent) && !pruned.contains(&parent) {
                    queue.push_back(parent);
                }
            }
        }
        Ok(out)
    }

    /// Record the history-window cut for a head that has already moved.
    ///
    /// A failure is dropped on purpose. The commit is durable, so returning an error would
    /// make the caller retry it. Without this cut, sweep keeps older versions for longer,
    /// and the namespace's next commit records a newer cut.
    fn record_window_cut_after_commit(
        &self,
        namespace: &str,
        steps: u64,
        head_digest: &[u8; DIGEST_SIZE],
    ) {
        let _ = self.record_window_cut(namespace, steps, head_digest);
    }

    pub(crate) fn record_window_cut(
        &self,
        namespace: &str,
        steps: u64,
        head_digest: &[u8; DIGEST_SIZE],
    ) -> Result<()> {
        let mut cur = *head_digest;
        for _ in 0..steps {
            let raw = match self.engine.get_local(&cur) {
                Ok(b) => b,
                Err(StoreError::MissingObject { .. } | StoreError::ErasedObject { .. }) => {
                    return Ok(());
                }
                Err(err) => return Err(err),
            };
            let ver = Version::decode(&raw)?;
            let Some(&first_parent) = ver.parents().first() else {
                return Ok(());
            };
            cur = first_parent;
        }
        let cut = PrunedCut::new(cur, namespace, self.engine.now_ns())?;
        let rel_key = format!(
            "index/pruned/{}--{}.cbor",
            hex_encode(namespace.as_bytes()),
            hex_encode(&cur)
        );
        self.engine
            .tier()
            .put(&rel_key, &cut.encode(), false, None)?;
        Ok(())
    }
}

fn read_raw_candidates_in_batch(
    batch: &mut WriteBatch<'_>,
    tree_digest: &[u8; DIGEST_SIZE],
    key: &str,
) -> Result<Option<Vec<RawRefCandidate>>> {
    let bs = BatchBlockStore::new(batch);
    let Some(val) = prolly_get(&bs, tree_digest, key.as_bytes())? else {
        return Ok(None);
    };
    Ok(Some(decode_value_candidates(&val)?))
}

/// Check whether committed `ancestor` is an `SRV1` ancestor of `descendant` within
/// `namespace`, supporting both committed `descendant` commits (via `index/dag`) and
/// privately staged `SRV1` commits inside `batch`.
fn is_ancestor_in_batch(
    batch: &WriteBatch<'_>,
    namespace: &str,
    ancestor: &[u8; DIGEST_SIZE],
    descendant: &[u8; DIGEST_SIZE],
) -> Result<bool> {
    let pruned = load_pruned_cuts_for_namespace(batch.engine(), namespace)?;
    if !batch.is_privately_staged(descendant) {
        return is_ancestor_with_cuts(batch.engine(), ancestor, descendant, &pruned);
    }

    if pruned.contains(ancestor) || pruned.contains(descendant) {
        return Ok(false);
    }
    let mut seen = HashSet::new();
    let mut stack = vec![*descendant];
    let mut committed_frontier = Vec::new();
    while let Some(cur) = stack.pop() {
        if pruned.contains(&cur) || !seen.insert(cur) {
            continue;
        }
        if !batch.is_privately_staged(&cur) {
            committed_frontier.push(cur);
            continue;
        }
        let raw = batch.get_visible(&cur)?;
        let Ok(ver) = Version::decode(&raw) else {
            continue;
        };
        for p in ver.parents() {
            if p == ancestor {
                return Ok(true);
            }
            stack.push(*p);
        }
    }
    for cf in committed_frontier {
        if is_ancestor_with_cuts(batch.engine(), ancestor, &cf, &pruned)? {
            return Ok(true);
        }
    }
    Ok(false)
}

fn check_target_required_annotations(
    batch: &mut WriteBatch<'_>,
    target: &[u8; DIGEST_SIZE],
    opts_attachments: &BTreeMap<String, [u8; DIGEST_SIZE]>,
    required_keys: &[String],
) -> Result<()> {
    let raw_target = batch.get_visible(target)?;
    let (tree_digest, ann_digest) = if raw_target.starts_with(b"\x86\x44SRV1")
        && let Ok(ver) = Version::decode(&raw_target)
    {
        let ann_d = ver
            .attachments()
            .get("annotations")
            .or_else(|| opts_attachments.get("annotations"))
            .copied()
            .ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::MissingAnnotation,
                    "namespace requires an \"annotations\" attachment covering target tree",
                )
            })?;
        (*ver.tree(), ann_d)
    } else {
        let ann_d = opts_attachments
            .get("annotations")
            .copied()
            .ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::MissingAnnotation,
                    "namespace requires an \"annotations\" attachment covering target tree",
                )
            })?;
        (*target, ann_d)
    };
    let raw_ann = batch.get_visible(&ann_digest)?;
    let ann = Annotation::decode(&raw_ann)?;
    let bs = BatchBlockStore::new(batch);
    check_required_annotations_blocks(&bs, &tree_digest, &ann, required_keys)
}

fn extract_map_union_digest(val: &Value, ctx: &str) -> Result<[u8; DIGEST_SIZE]> {
    let cands = decode_value_candidates(val)?;
    if cands.len() != 1 || !cands[0].meta.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPolicy,
            format!("map-union ref {ctx} must carry a single metadata-free SRP1 digest"),
        ));
    }
    Ok(cands[0].target)
}

fn merge_ref_conflict_values(
    bs: &mut dyn BlockStore,
    key: &[u8],
    old_val: Option<&Value>,
    left_val: &Value,
    right_val: &Value,
    is_map_union: bool,
) -> Result<Option<Value>> {
    let key_str = core::str::from_utf8(key).unwrap_or("<non-utf8>");
    if !is_map_union {
        let mut combined = decode_value_candidates(left_val)?;
        combined.extend(decode_value_candidates(right_val)?);
        return Ok(Some(encode_ref_candidates_value(&combined)?));
    }
    let left_d = extract_map_union_digest(left_val, key_str)?;
    let right_d = extract_map_union_digest(right_val, key_str)?;
    let child_kind = decode_prolly_node(&bs.get_block(&left_d)?)?.map_kind();
    let right_kind = decode_prolly_node(&bs.get_block(&right_d)?)?.map_kind();
    if child_kind != right_kind {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("map-union ref {key_str:?} left MapKind {child_kind} != right {right_kind}"),
        ));
    }
    let base_d = match old_val {
        Some(ov) => extract_map_union_digest(ov, key_str)?,
        None => prolly_empty_root(bs, child_kind)?,
    };
    let merged_sub = prolly_merge(
        bs,
        &base_d,
        &left_d,
        &right_d,
        child_kind,
        ProllyMergePolicy::MapUnion,
        None,
        DEFAULT_BOUNDARY_MASK,
    )?;
    let merged_cand = RawRefCandidate {
        target: merged_sub,
        meta: BTreeMap::new(),
    };
    Ok(Some(encode_ref_candidates_value(&[merged_cand])?))
}

fn ensure_raw_digest_stored(
    batch: &mut WriteBatch<'_>,
    raw: &[u8; DIGEST_SIZE],
    ctx: &str,
) -> Result<()> {
    if batch.engine().is_erased(raw) {
        return Err(StoreError::ErasedObject {
            message: format!("{ctx} references erased object {}", hex_encode(raw)),
        });
    }
    if !batch.has_visible(raw) {
        return Err(StoreError::MissingObject {
            message: format!("{ctx} references unstored object {}", hex_encode(raw)),
        });
    }
    if !batch.is_privately_staged(raw) {
        batch.record_root_raw(*raw)?;
    }
    Ok(())
}

fn verify_digest(batch: &mut WriteBatch<'_>, d: Digest, ctx: &str) -> Result<[u8; DIGEST_SIZE]> {
    let alg = batch.engine().algorithm();
    if d.algorithm() != alg {
        return Err(StoreError::format(
            FormatErrorKind::InvalidDigest,
            format!(
                "{ctx} digest algorithm {} != store algorithm {alg}",
                d.algorithm()
            ),
        ));
    }
    let raw = *d.as_bytes();
    ensure_raw_digest_stored(batch, &raw, ctx)?;
    Ok(raw)
}

fn verify_opt_digest(
    batch: &mut WriteBatch<'_>,
    opt: Option<Digest>,
    ctx: &str,
) -> Result<Option<[u8; DIGEST_SIZE]>> {
    opt.map(|d| verify_digest(batch, d, ctx)).transpose()
}

/// Seal all staged objects in `batch` and atomically publish its queued ref operations to
/// `refs/<namespace>` under the namespace head lock and `Tier::cas`.
pub(crate) fn commit_batch_refs(
    batch: &mut WriteBatch<'_>,
    namespace: &str,
    opts: &RefCommitOptions,
) -> Result<Digest> {
    let store = batch.store();
    let cfg = store.ref_engine().config(namespace)?.clone();

    let raw_base = verify_opt_digest(batch, opts.base_version, "RefCommitOptions::base_version")?;
    let raw_receipt = verify_opt_digest(batch, opts.receipt, "RefCommitOptions::receipt")?;
    let raw_restore = verify_opt_digest(
        batch,
        opts.restore_version,
        "RefCommitOptions::restore_version",
    )?;

    let mut raw_attachments = BTreeMap::new();
    for (ak, ad) in &opts.attachments {
        let raw_ad = verify_digest(batch, *ad, "RefCommitOptions::attachments")?;
        raw_attachments.insert(ak.clone(), raw_ad);
    }

    if let Some(restore_d) = raw_restore {
        if !batch.staged_refs().is_empty() || raw_base.is_some() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPolicy,
                "restore_version cannot be combined with staged ref mutations or base_version",
            ));
        }
        let target_ver = Version::decode(&batch.get_visible(&restore_d)?)?;
        let lock = store.ref_engine().acquire_head_lock(namespace)?;
        let res = (|| -> Result<Digest> {
            let cur_head_d = store.ref_engine().head_version_digest(namespace)?;
            let parents = if cfg.history() != HistoryMode::None
                && let Some(hd) = cur_head_d
            {
                vec![hd]
            } else {
                Vec::new()
            };
            let mut merged_att = target_ver.attachments().clone();
            for (k, v) in &raw_attachments {
                merged_att.insert(k.clone(), *v);
            }
            let restored = Version::new(
                *target_ver.tree(),
                parents,
                merged_att,
                raw_receipt,
                opts.headers.clone(),
            )?;
            let ver_d = batch.put_raw(&restored.encode()?, None, KIND_HINT_STRUCTURED)?;
            let _ = batch.seal_staged_objects()?;
            store
                .ref_engine()
                .write_head(namespace, cur_head_d.as_ref(), &ver_d)?;
            if let Some(steps) = cfg.history_window() {
                store
                    .ref_engine()
                    .record_window_cut_after_commit(namespace, steps, &ver_d);
            }
            Ok(batch.engine().wrap_digest(ver_d))
        })();
        let _ = lock.release();
        return res;
    }

    let staged_ops: Vec<(String, StagedRefOp)> = batch
        .staged_refs()
        .iter()
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();

    for (key, op) in &staged_ops {
        if let StagedRefOp::Set { target, .. } | StagedRefOp::Resolve { target, .. } = op {
            ensure_raw_digest_stored(batch, target, &format!("ref {namespace}/{key}"))?;
        }
    }

    if cfg.merge() == MergeMode::MapUnion {
        for (key, op) in &staged_ops {
            if let StagedRefOp::Set { target, meta, .. } | StagedRefOp::Resolve { target, meta } =
                op
            {
                if !meta.is_empty() {
                    return Err(StoreError::format(
                        FormatErrorKind::InvalidPolicy,
                        format!(
                            "map-union namespace {namespace:?} forbids non-empty metadata on ref {key:?}"
                        ),
                    ));
                }
                let raw_node = batch.get_visible(target)?;
                let _ = decode_prolly_node(&raw_node)?;
            }
        }
    }

    if !cfg.required_annotations().is_empty() {
        for (_, op) in &staged_ops {
            if let StagedRefOp::Set { target, .. } | StagedRefOp::Resolve { target, .. } = op {
                check_target_required_annotations(
                    batch,
                    target,
                    &raw_attachments,
                    cfg.required_annotations(),
                )?;
            }
        }
    }

    let lock = store.ref_engine().acquire_head_lock(namespace)?;
    let res = (|| -> Result<Digest> {
        let cur_head_d = store.ref_engine().head_version_digest(namespace)?;
        let cur_ver = match cur_head_d {
            Some(ref d) => Some(Version::decode(&batch.get_visible(d)?)?),
            None => None,
        };
        let cur_tree = match &cur_ver {
            Some(v) => *v.tree(),
            None => {
                let mut bs = BatchBlockStore::new(batch);
                prolly_empty_root(&mut bs, MapKind::Refs)?
            }
        };

        let base_tree = if let Some(bv) = raw_base
            && Some(bv) != cur_head_d
        {
            Some(*Version::decode(&batch.get_visible(&bv)?)?.tree())
        } else {
            None
        };
        let base_for_edit = base_tree.unwrap_or(cur_tree);

        let mut edit_mutations: Vec<MapMutation> = Vec::with_capacity(staged_ops.len());
        let mut post_merge_resolves: Vec<MapMutation> = Vec::new();
        let mut resolved_keys: BTreeSet<&str> = BTreeSet::new();

        for (key, op) in &staged_ops {
            let cur_cands = read_raw_candidates_in_batch(batch, &cur_tree, key)?;
            let base_cands = if let Some(ref bt) = base_tree {
                read_raw_candidates_in_batch(batch, bt, key)?
            } else {
                cur_cands.clone()
            };

            match op {
                StagedRefOp::Set {
                    target,
                    meta,
                    expect,
                } => {
                    if !matches!(expect, RefExpect::Any) && !expect.matches(cur_cands.as_deref()) {
                        if cfg.mutation() == MutationMode::WriteOnce && cur_cands.is_some() {
                            return Err(StoreError::WriteOnceRefused {
                                message: format!("write-once ref {namespace}/{key} already set"),
                            });
                        }
                        return Err(StoreError::RefConflict {
                            message: format!("ref {namespace}/{key} changed before commit"),
                        });
                    }

                    match cfg.mutation() {
                        MutationMode::WriteOnce => {
                            if let Some(ref cands) = cur_cands
                                && (cands.len() != 1
                                    || cands[0].target != *target
                                    || &cands[0].meta != meta)
                            {
                                return Err(StoreError::WriteOnceRefused {
                                    message: format!(
                                        "write-once ref {namespace}/{key} freezes (digest, meta)"
                                    ),
                                });
                            }
                        }
                        MutationMode::Monotone => {
                            let check_against = if base_tree.is_some() {
                                base_cands.as_ref()
                            } else {
                                cur_cands.as_ref()
                            };
                            if let Some(cands) = check_against {
                                if cands.len() >= 2 {
                                    return Err(StoreError::RefConflict {
                                        message: format!("ref {namespace}/{key} is conflicted"),
                                    });
                                }
                                let cur_d = &cands[0].target;
                                if cur_d != target
                                    && !is_ancestor_in_batch(batch, namespace, cur_d, target)?
                                {
                                    return Err(StoreError::NotFastForward {
                                        message: format!(
                                            "monotone ref {namespace}/{key} does not descend from current target"
                                        ),
                                    });
                                }
                            }
                        }
                        MutationMode::Volatile => {}
                    }

                    let val = encode_ref_candidates_value(&[RawRefCandidate {
                        target: *target,
                        meta: meta.clone(),
                    }])?;
                    edit_mutations.push(MapMutation::set(key.as_bytes(), val));
                }
                StagedRefOp::Remove { expect } => {
                    if !matches!(expect, RefExpect::Any) && !expect.matches(cur_cands.as_deref()) {
                        if cfg.mutation() == MutationMode::WriteOnce && cur_cands.is_some() {
                            return Err(StoreError::WriteOnceRefused {
                                message: format!(
                                    "write-once ref {namespace}/{key} cannot be removed"
                                ),
                            });
                        }
                        return Err(StoreError::RefConflict {
                            message: format!("ref {namespace}/{key} changed before remove"),
                        });
                    }
                    if cur_cands.is_some() {
                        match cfg.mutation() {
                            MutationMode::WriteOnce => {
                                return Err(StoreError::WriteOnceRefused {
                                    message: format!(
                                        "write-once ref {namespace}/{key} cannot be removed"
                                    ),
                                });
                            }
                            MutationMode::Monotone => {
                                return Err(StoreError::RefProtected {
                                    message: format!(
                                        "monotone ref {namespace}/{key} cannot be removed"
                                    ),
                                });
                            }
                            MutationMode::Volatile => {}
                        }
                    }
                    edit_mutations.push(MapMutation::remove(key.as_bytes()));
                }
                StagedRefOp::Resolve { target, meta } => {
                    let Some(ref cands) = cur_cands else {
                        return Err(StoreError::RefConflict {
                            message: format!("ref {namespace}/{key} is not in conflict"),
                        });
                    };
                    if cands.len() < 2 {
                        return Err(StoreError::RefConflict {
                            message: format!("ref {namespace}/{key} is not in conflict"),
                        });
                    }
                    if !cands.iter().any(|c| &c.target == target) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidDigest,
                            format!("chosen digest is not a candidate for {namespace}/{key}"),
                        ));
                    }
                    resolved_keys.insert(key.as_str());
                    let val = encode_ref_candidates_value(&[RawRefCandidate {
                        target: *target,
                        meta: meta.clone(),
                    }])?;
                    if base_tree.is_some() {
                        post_merge_resolves.push(MapMutation::set(key.as_bytes(), val));
                    } else {
                        edit_mutations.push(MapMutation::set(key.as_bytes(), val));
                    }
                }
            }
        }

        let new_tree = {
            let mut bs = BatchBlockStore::new(batch);
            let proposed = prolly_apply_mutations(
                &mut bs,
                Some(&base_for_edit),
                MapKind::Refs,
                &edit_mutations,
                DEFAULT_BOUNDARY_MASK,
            )?;
            let merged = if let Some(ref bt) = base_tree {
                let merge_mode = cfg.merge();
                let is_map_union = merge_mode == MergeMode::MapUnion;
                let mut resolver = |store_bs: &mut dyn BlockStore,
                                    k: &[u8],
                                    old_v: Option<&Value>,
                                    lv: &Value,
                                    rv: &Value| {
                    merge_ref_conflict_values(store_bs, k, old_v, lv, rv, is_map_union)
                };
                let resolver_opt: Option<crate::prolly_map::ConflictResolver<'_>> =
                    if merge_mode == MergeMode::Lww {
                        None
                    } else {
                        Some(&mut resolver)
                    };
                prolly_merge(
                    &mut bs,
                    bt,
                    &cur_tree,
                    &proposed,
                    MapKind::Refs,
                    merge_mode_to_prolly(merge_mode),
                    resolver_opt,
                    DEFAULT_BOUNDARY_MASK,
                )?
            } else {
                proposed
            };
            if post_merge_resolves.is_empty() {
                merged
            } else {
                prolly_apply_mutations(
                    &mut bs,
                    Some(&merged),
                    MapKind::Refs,
                    &post_merge_resolves,
                    DEFAULT_BOUNDARY_MASK,
                )?
            }
        };

        // Post-merge monotonicity guard: when 3-way merging against an older `base_version`
        // (especially under `MergeMode::Lww`), ensure no candidate currently live in
        // `cur_tree` was removed or moved backwards in `new_tree`.
        if base_tree.is_some() && cfg.mutation() == MutationMode::Monotone {
            for (key, _) in &staged_ops {
                if resolved_keys.contains(key.as_str()) {
                    continue;
                }
                let Some(cur_cands) = read_raw_candidates_in_batch(batch, &cur_tree, key)? else {
                    continue;
                };
                let new_cands =
                    read_raw_candidates_in_batch(batch, &new_tree, key)?.unwrap_or_default();
                for old_c in &cur_cands {
                    let mut advances = false;
                    for new_c in &new_cands {
                        if new_c.target == old_c.target
                            || is_ancestor_in_batch(batch, namespace, &old_c.target, &new_c.target)?
                        {
                            advances = true;
                            break;
                        }
                    }
                    if !advances {
                        return Err(StoreError::NotFastForward {
                            message: format!(
                                "monotone ref {namespace}/{key} cannot move backwards from current head under base_version merge"
                            ),
                        });
                    }
                }
            }
        }

        let parents = if cfg.history() != HistoryMode::None
            && let Some(hd) = cur_head_d
        {
            vec![hd]
        } else {
            Vec::new()
        };

        let new_ver = Version::new(
            new_tree,
            parents,
            raw_attachments,
            raw_receipt,
            opts.headers.clone(),
        )?;
        let ver_digest = batch.put_raw(&new_ver.encode()?, None, KIND_HINT_STRUCTURED)?;
        // Seal-before-ref invariant (also updates index/midx and index/dag synchronously).
        let _ = batch.seal_staged_objects()?;
        store
            .ref_engine()
            .write_head(namespace, cur_head_d.as_ref(), &ver_digest)?;
        if let Some(steps) = cfg.history_window() {
            store
                .ref_engine()
                .record_window_cut_after_commit(namespace, steps, &ver_digest);
        }
        Ok(batch.engine().wrap_digest(ver_digest))
    })();
    let _ = lock.release();
    res
}
