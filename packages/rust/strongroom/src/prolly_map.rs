//! Internal `SRP1` `ProllyMap` engine: `BlockStore`, `build_from_sorted`, `verify_tree`,
//! `O(k log N)` `apply_mutations` with seam repair, subtree-skipping `diff`, 3-way
//! `merge`, and `SRT1 <-> SRP1` directory scaling (`spec/prolly.md`).

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::str::FromStr;

use livery_cbor::{Reader, Value};

use crate::digest::{Algorithm, DIGEST_SIZE, compute_digest_bytes, hex_encode};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;
use crate::objects::ObjectEngine;
use crate::prolly::{
    MapKind, ProllyChild, ProllyChildRef, ProllyInternal, ProllyLeaf, ProllyNode, ProllyNodeRef,
    decode_prolly_node, is_prolly_boundary,
};
use crate::tree::{EntryKind, MAX_FLAT_TREE_ENTRIES, Tree, TreeEntry};

/// Internal content-addressed block store backing `ProllyMap` operations.
pub(crate) trait BlockStore {
    /// Fetch and verify encoded node bytes for `digest`.
    fn get_block(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Vec<u8>>;

    /// Stage or persist encoded node bytes and return their 32-byte digest.
    fn put_block(&mut self, data: &[u8]) -> Result<[u8; DIGEST_SIZE]>;
}

/// Read-only [`BlockStore`] adapter backed by a borrowed [`ObjectEngine`].
#[derive(Copy, Clone, Debug)]
pub(crate) struct ReadOnlyBlockStore<'a> {
    engine: &'a ObjectEngine,
}

impl<'a> ReadOnlyBlockStore<'a> {
    pub(crate) const fn new(engine: &'a ObjectEngine) -> Self {
        Self { engine }
    }
}

impl BlockStore for ReadOnlyBlockStore<'_> {
    fn get_block(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Vec<u8>> {
        self.engine.get(digest, None)
    }

    fn put_block(&mut self, _data: &[u8]) -> Result<[u8; DIGEST_SIZE]> {
        Err(StoreError::Store {
            message: "cannot write blocks through a read-only Engine view".to_owned(),
        })
    }
}

/// Local-only read-only [`BlockStore`] adapter that never triggers remote source fetches
/// (safe to use while holding `index/seal.lock`).
#[derive(Copy, Clone, Debug)]
pub(crate) struct ReadOnlyLocalBlockStore<'a> {
    engine: &'a ObjectEngine,
}

impl<'a> ReadOnlyLocalBlockStore<'a> {
    pub(crate) const fn new(engine: &'a ObjectEngine) -> Self {
        Self { engine }
    }
}

impl BlockStore for ReadOnlyLocalBlockStore<'_> {
    fn get_block(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Vec<u8>> {
        self.engine.get_local(digest)
    }

    fn put_block(&mut self, _data: &[u8]) -> Result<[u8; DIGEST_SIZE]> {
        Err(StoreError::Store {
            message: "cannot write blocks through a read-only local Engine view".to_owned(),
        })
    }
}

/// In-memory [`BlockStore`] used by unit tests and pure algorithm checks.
#[allow(dead_code)]
pub(crate) struct MemoryBlockStore {
    algorithm: Algorithm,
    nodes: BTreeMap<[u8; DIGEST_SIZE], Vec<u8>>,
}

#[allow(dead_code)]
impl MemoryBlockStore {
    pub(crate) fn new(algorithm: Algorithm) -> Self {
        Self {
            algorithm,
            nodes: BTreeMap::new(),
        }
    }

    pub(crate) fn len(&self) -> usize {
        self.nodes.len()
    }
}

impl BlockStore for MemoryBlockStore {
    fn get_block(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Vec<u8>> {
        self.nodes.get(digest).cloned().ok_or_else(|| {
            StoreError::format(
                FormatErrorKind::MissingNode,
                format!("prolly node {} not found", hex_encode(digest)),
            )
        })
    }

    fn put_block(&mut self, data: &[u8]) -> Result<[u8; DIGEST_SIZE]> {
        let digest = compute_digest_bytes(data, self.algorithm)?;
        self.nodes.insert(digest, data.to_vec());
        Ok(digest)
    }
}

/// One keyed mutation applied to an `SRP1` [`Map`](crate::Map) via
/// [`WriteBatch::edit_map`](crate::WriteBatch::edit_map) or
/// [`Map::edit`](crate::Map::edit).
#[derive(Clone, Debug, PartialEq)]
#[non_exhaustive]
pub enum MapMutation {
    /// Insert or overwrite `key` with `value`.
    Set {
        /// Raw sorted map key bytes.
        key: Vec<u8>,
        /// Canonical CBOR value.
        value: Value,
    },
    /// Remove `key` if present.
    Remove {
        /// Raw sorted map key bytes.
        key: Vec<u8>,
    },
}

impl MapMutation {
    /// Construct a [`MapMutation::Set`] operation.
    pub fn set(key: impl Into<Vec<u8>>, value: Value) -> Self {
        Self::Set {
            key: key.into(),
            value,
        }
    }

    /// Construct a [`MapMutation::Remove`] operation.
    pub fn remove(key: impl Into<Vec<u8>>) -> Self {
        Self::Remove { key: key.into() }
    }

    /// Borrow the target key bytes.
    #[inline]
    pub fn key(&self) -> &[u8] {
        match self {
            Self::Set { key, .. } | Self::Remove { key } => key,
        }
    }
}

/// Classification of a key-level difference between two maps or directory trees.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum DiffKind {
    /// Key was absent in the old map/tree and added in the new one.
    Added,
    /// Key was present in the old map/tree and removed in the new one.
    Removed,
    /// Key existed in both with differing values.
    Modified,
}

impl DiffKind {
    /// Return the canonical `snake_case` name (`"added"`, `"removed"`, `"modified"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Added => "added",
            Self::Removed => "removed",
            Self::Modified => "modified",
        }
    }

    /// Parse `"added"`, `"removed"`, or `"modified"`.
    pub fn parse(s: &str) -> Result<Self> {
        match s {
            "added" => Ok(Self::Added),
            "removed" => Ok(Self::Removed),
            "modified" => Ok(Self::Modified),
            _ => Err(StoreError::format(
                FormatErrorKind::UnknownKind,
                format!("unknown diff kind {s:?}"),
            )),
        }
    }
}

impl fmt::Display for DiffKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for DiffKind {
    type Err = StoreError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s)
    }
}

/// One key-level difference returned by [`Map::diff`](crate::Map::diff).
#[derive(Clone, Debug, PartialEq)]
#[non_exhaustive]
pub struct DiffEntry {
    /// Raw map key bytes.
    pub key: Vec<u8>,
    /// Change classification (`Added`, `Removed`, or `Modified`).
    pub kind: DiffKind,
    /// Previous value (`None` when `Added`).
    pub old_value: Option<Value>,
    /// New value (`None` when `Removed`).
    pub new_value: Option<Value>,
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub(crate) enum ProllyMergePolicy {
    Lww,
    Conflict,
    MapUnion,
}

pub(crate) type ConflictResolver<'a> = &'a mut dyn FnMut(
    &mut dyn BlockStore,
    &[u8],
    Option<&Value>,
    &Value,
    &Value,
) -> Result<Option<Value>>;

#[inline]
fn encoded_pair_bytes(key: &[u8], val: &Value) -> u64 {
    let val_len = livery_cbor::encode(val).map(|b| b.len()).unwrap_or(0);
    (key.len() + val_len) as u64
}

/// Deepest chain of maps nested as values of other maps that a `map-union` merge follows.
const MAX_NESTED_MAP_DEPTH: usize = 32;

/// Add two entry counts or byte totals that untrusted nodes state.
fn add_totals(left: u64, right: u64) -> Result<u64> {
    left.checked_add(right).ok_or_else(|| {
        StoreError::format(
            FormatErrorKind::OutOfRange,
            "prolly subtree totals add up to more than 64 bits",
        )
    })
}

/// Return the `(entry count, byte total)` that `view` holds or states for its children.
fn node_totals(view: &ProllyNodeRef<'_>) -> Result<(u64, u64)> {
    let mut count = 0u64;
    let mut bytes = 0u64;
    for (k, v) in view.iter_leaf() {
        count += 1;
        bytes += (k.len() + v.len()) as u64;
    }
    for ch in view.iter_children() {
        count = add_totals(count, ch.subtree_count)?;
        bytes = add_totals(bytes, ch.subtree_bytes)?;
    }
    Ok((count, bytes))
}

/// What a parent node states about one of its children.
#[derive(Clone, Debug)]
struct ChildClaim {
    digest: [u8; DIGEST_SIZE],
    map_kind: MapKind,
    level: u8,
    /// Every key below the child sorts after this key. `None` on the leftmost path.
    after: Option<Vec<u8>>,
    max_key: Vec<u8>,
    count: u64,
    bytes: u64,
}

impl ChildClaim {
    /// Record what the internal node `parent` states about `child`, whose keys sort after
    /// `after`.
    fn new(parent: &ProllyNodeRef<'_>, child: &ProllyChildRef<'_>, after: Option<&[u8]>) -> Self {
        Self {
            digest: *child.child,
            map_kind: parent.map_kind(),
            level: parent.level() - 1,
            after: after.map(<[u8]>::to_vec),
            max_key: child.max_key.to_vec(),
            count: child.subtree_count,
            bytes: child.subtree_bytes,
        }
    }

    /// Record what `parent` states about each of its children, given that every key of
    /// `parent` sorts after `after`.
    fn all_of(parent: &ProllyNodeRef<'_>, after: Option<&[u8]>) -> Vec<Self> {
        let mut out = Vec::with_capacity(parent.len());
        let mut after = after;
        for child in parent.iter_children() {
            out.push(Self::new(parent, &child, after));
            after = Some(child.max_key);
        }
        out
    }

    /// Refuse `node` unless it is what the parent states.
    fn check(&self, node: &ProllyNodeRef<'_>) -> Result<()> {
        if node.map_kind() != self.map_kind {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!(
                    "prolly child {} has map_kind {}, its parent has {}",
                    hex_encode(&self.digest),
                    node.map_kind(),
                    self.map_kind
                ),
            ));
        }
        if node.level() != self.level {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!(
                    "prolly child {} has level {}, one below its parent is {}",
                    hex_encode(&self.digest),
                    node.level(),
                    self.level
                ),
            ));
        }
        let mut first: Option<&[u8]> = None;
        let mut last: Option<&[u8]> = None;
        let keys = node
            .iter_leaf()
            .map(|(k, _)| k)
            .chain(node.iter_children().map(|ch| ch.max_key));
        for key in keys {
            first = first.or(Some(key));
            last = Some(key);
        }
        let starts_in_range = match (first, self.after.as_deref()) {
            (Some(f), Some(after)) => f > after,
            _ => true,
        };
        if last != Some(self.max_key.as_slice()) || !starts_in_range {
            return Err(StoreError::format(
                FormatErrorKind::InvalidKey,
                format!(
                    "prolly child {} holds keys outside the range its parent states",
                    hex_encode(&self.digest)
                ),
            ));
        }
        let (count, bytes) = node_totals(node)?;
        if count != self.count || bytes != self.bytes {
            return Err(StoreError::format(
                FormatErrorKind::SizeMismatch,
                format!(
                    "prolly child {} holds {count} entries in {bytes} bytes, its parent states \
                     {} in {}",
                    hex_encode(&self.digest),
                    self.count,
                    self.bytes
                ),
            ));
        }
        Ok(())
    }
}

/// A node to visit: a root, or a child with what its parent states about it.
#[derive(Clone, Debug)]
enum NodeAt {
    Root([u8; DIGEST_SIZE]),
    Child(ChildClaim),
}

impl NodeAt {
    const fn digest(&self) -> &[u8; DIGEST_SIZE] {
        match self {
            Self::Root(digest) => digest,
            Self::Child(claim) => &claim.digest,
        }
    }

    /// Return the key that every key below this node sorts after.
    fn after(&self) -> Option<&[u8]> {
        match self {
            Self::Root(_) => None,
            Self::Child(claim) => claim.after.as_deref(),
        }
    }

    /// Validate `raw` and check it against what the parent states.
    fn open<'r>(&self, raw: &'r [u8]) -> Result<ProllyNodeRef<'r>> {
        let view = ProllyNodeRef::new(raw)?;
        if let Self::Child(claim) = self {
            claim.check(&view)?;
        }
        Ok(view)
    }
}

pub(crate) fn prolly_empty_root(
    store: &mut dyn BlockStore,
    map_kind: MapKind,
) -> Result<[u8; DIGEST_SIZE]> {
    let leaf = ProllyLeaf::new(map_kind, Vec::new())?;
    store.put_block(&leaf.encode()?)
}

fn write_leaf_chunks(
    store: &mut dyn BlockStore,
    map_kind: MapKind,
    entries: Vec<(Vec<u8>, Value)>,
    mask: u32,
) -> Result<Vec<ProllyChild>> {
    let mut children = Vec::new();
    let mut cur_entries: Vec<(Vec<u8>, Value)> = Vec::new();
    let mut cur_bytes = 0u64;

    for (k, v) in entries {
        let pair_sz = encoded_pair_bytes(&k, &v);
        let is_bound = is_prolly_boundary(0, &k, mask);
        cur_bytes += pair_sz;
        cur_entries.push((k, v));
        if is_bound {
            let max_key = cur_entries.last().expect("non-empty chunk").0.clone();
            let count = cur_entries.len() as u64;
            let leaf = ProllyLeaf::new(map_kind, std::mem::take(&mut cur_entries))?;
            let digest = store.put_block(&leaf.encode()?)?;
            children.push(ProllyChild::new(max_key, digest, count, cur_bytes)?);
            cur_bytes = 0;
        }
    }
    if !cur_entries.is_empty() {
        let max_key = cur_entries.last().expect("non-empty tail").0.clone();
        let count = cur_entries.len() as u64;
        let leaf = ProllyLeaf::new(map_kind, cur_entries)?;
        let digest = store.put_block(&leaf.encode()?)?;
        children.push(ProllyChild::new(max_key, digest, count, cur_bytes)?);
    }
    Ok(children)
}

fn build_internal_levels(
    store: &mut dyn BlockStore,
    map_kind: MapKind,
    mut children: Vec<ProllyChild>,
    start_level: u8,
    mask: u32,
) -> Result<[u8; DIGEST_SIZE]> {
    let mut level = start_level;
    loop {
        if children.len() == 1 {
            return Ok(*children[0].child());
        }
        let mut next_children = Vec::new();
        let mut group: Vec<ProllyChild> = Vec::new();
        let mut group_count = 0u64;
        let mut group_bytes = 0u64;

        for ch in children {
            let is_bound = is_prolly_boundary(level, ch.max_key(), mask);
            group_count = add_totals(group_count, ch.subtree_count())?;
            group_bytes = add_totals(group_bytes, ch.subtree_bytes())?;
            group.push(ch);
            if is_bound {
                let max_key = group.last().expect("non-empty group").max_key().to_vec();
                let node = ProllyInternal::new(map_kind, level, std::mem::take(&mut group))?;
                let d = store.put_block(&node.encode())?;
                next_children.push(ProllyChild::new(max_key, d, group_count, group_bytes)?);
                group_count = 0;
                group_bytes = 0;
            }
        }
        if !group.is_empty() {
            if next_children.is_empty() {
                let node = ProllyInternal::new(map_kind, level, group)?;
                return store.put_block(&node.encode());
            }
            let max_key = group.last().expect("non-empty tail").max_key().to_vec();
            let node = ProllyInternal::new(map_kind, level, group)?;
            let d = store.put_block(&node.encode())?;
            next_children.push(ProllyChild::new(max_key, d, group_count, group_bytes)?);
        }
        children = next_children;
        level += 1;
    }
}

/// Build a canonical `SRP1` Prolly tree from strictly sorted unique `(key, value)` pairs.
pub(crate) fn prolly_build_from_sorted(
    store: &mut dyn BlockStore,
    map_kind: MapKind,
    entries: Vec<(Vec<u8>, Value)>,
    mask: u32,
) -> Result<[u8; DIGEST_SIZE]> {
    if entries.is_empty() {
        return prolly_empty_root(store, map_kind);
    }
    let leaf_children = write_leaf_chunks(store, map_kind, entries, mask)?;
    if leaf_children.len() == 1 {
        return Ok(*leaf_children[0].child());
    }
    build_internal_levels(store, map_kind, leaf_children, 1, mask)
}

/// Return `(entry_count, byte_total, root_map_kind)` for an `SRP1` root in `O(1)` root
/// block read.
///
/// The totals are the ones the root states. A walk checks them against the nodes it visits.
pub(crate) fn prolly_stats(
    store: &dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
) -> Result<(u64, u64, MapKind)> {
    let raw = store.get_block(root)?;
    let view = ProllyNodeRef::new(&raw)?;
    let (count, bytes) = node_totals(&view)?;
    Ok((count, bytes, view.map_kind()))
}

/// Look up `key` in `O(log N)` block reads.
pub(crate) fn prolly_get(
    store: &dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
    key: &[u8],
) -> Result<Option<Value>> {
    let mut cur = NodeAt::Root(*root);
    loop {
        let raw = store.get_block(cur.digest())?;
        let view = cur.open(&raw)?;
        if view.level() == 0 {
            let Some(val_raw) = view.lookup_leaf(key) else {
                return Ok(None);
            };
            let val = livery_cbor::decode(val_raw).expect("pre-validated prolly leaf value");
            return Ok(Some(val));
        }
        let mut after = cur.after();
        let mut found = None;
        for child in view.iter_children() {
            if child.max_key >= key {
                found = Some(ChildClaim::new(&view, &child, after));
                break;
            }
            after = Some(child.max_key);
        }
        let Some(next) = found else {
            return Ok(None);
        };
        cur = NodeAt::Child(next);
    }
}

/// Append every `(key, value)` pair in `[start, end)` below `nodes`, which are in key order.
fn collect_range(
    store: &dyn BlockStore,
    nodes: Vec<NodeAt>,
    start: Option<&[u8]>,
    end: Option<&[u8]>,
    out: &mut Vec<(Vec<u8>, Value)>,
) -> Result<()> {
    let mut stack = nodes;
    stack.reverse();
    while let Some(node) = stack.pop() {
        if let (Some(e), Some(after)) = (end, node.after())
            && after >= e
        {
            break;
        }
        let raw = store.get_block(node.digest())?;
        let view = node.open(&raw)?;
        for (k, v_raw) in view.iter_leaf() {
            if start.is_some_and(|s| k < s) {
                continue;
            }
            if end.is_some_and(|e| k >= e) {
                break;
            }
            let val = livery_cbor::decode(v_raw).expect("pre-validated prolly leaf value");
            out.push((k.to_vec(), val));
        }
        let mut children = ChildClaim::all_of(&view, node.after());
        children.retain(|ch| start.is_none_or(|s| ch.max_key.as_slice() >= s));
        stack.extend(children.into_iter().rev().map(NodeAt::Child));
    }
    Ok(())
}

/// Return all `(key, value)` pairs in `[start, end)` (`end` exclusive when `Some`).
pub(crate) fn prolly_range(
    store: &dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
    start: Option<&[u8]>,
    end: Option<&[u8]>,
) -> Result<Vec<(Vec<u8>, Value)>> {
    if let (Some(s), Some(e)) = (start, end)
        && s >= e
    {
        return Ok(Vec::new());
    }
    let mut out = Vec::new();
    collect_range(store, vec![NodeAt::Root(*root)], start, end, &mut out)?;
    Ok(out)
}

/// Look up the `index`-th (`0`-based) `(key, value)` pair in `O(log N)` using internal
/// `subtree_count` aggregates.
pub(crate) fn prolly_rank(
    store: &dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
    mut index: u64,
) -> Result<Option<(Vec<u8>, Value)>> {
    let mut cur = NodeAt::Root(*root);
    loop {
        let raw = store.get_block(cur.digest())?;
        let view = cur.open(&raw)?;
        if view.level() == 0 {
            let idx_usize = usize::try_from(index).unwrap_or(usize::MAX);
            let Some((k, v_raw)) = view.iter_leaf().nth(idx_usize) else {
                return Ok(None);
            };
            let val = livery_cbor::decode(v_raw).expect("pre-validated prolly leaf value");
            return Ok(Some((k.to_vec(), val)));
        }
        let mut after = cur.after();
        let mut found = None;
        for ch in view.iter_children() {
            if index < ch.subtree_count {
                found = Some(ChildClaim::new(&view, &ch, after));
                break;
            }
            index -= ch.subtree_count;
            after = Some(ch.max_key);
        }
        let Some(next) = found else {
            return Ok(None);
        };
        cur = NodeAt::Child(next);
    }
}

/// Verify structural invariants, key ordering, rolling-hash boundaries, and parent
/// `subtree_count` / `subtree_bytes` aggregates across an entire `SRP1` tree.
#[allow(dead_code)]
pub(crate) fn prolly_verify_tree(
    store: &dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
) -> Result<(u64, u64)> {
    type VerifiedSubtree = (u64, u64, Option<Vec<u8>>, MapKind, u8);

    fn rec(
        store: &dyn BlockStore,
        digest: &[u8; DIGEST_SIZE],
        expected_kind: Option<MapKind>,
    ) -> Result<VerifiedSubtree> {
        let node = decode_prolly_node(&store.get_block(digest)?)?;
        let mk = node.map_kind();
        if let Some(exp) = expected_kind
            && mk != exp
        {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "prolly child map_kind disagrees with parent",
            ));
        }
        match node {
            ProllyNode::Leaf(leaf) => {
                let mut bytes = 0u64;
                for (k, v) in leaf.entries() {
                    bytes += encoded_pair_bytes(k, v);
                }
                let max_k = leaf.entries().last().map(|(k, _)| k.clone());
                Ok((leaf.entries().len() as u64, bytes, max_k, mk, 0))
            }
            ProllyNode::Internal(internal) => {
                let lvl = internal.level();
                let mut total_c = 0u64;
                let mut total_b = 0u64;
                let mut last_max = None;
                for ch in internal.children() {
                    let (c_cnt, c_bytes, c_max, _, c_lvl) = rec(store, ch.child(), Some(mk))?;
                    if c_lvl >= lvl {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            "prolly child level must be strictly less than parent level",
                        ));
                    }
                    if c_cnt != ch.subtree_count() || c_bytes != ch.subtree_bytes() {
                        return Err(StoreError::format(
                            FormatErrorKind::SizeMismatch,
                            "prolly child aggregate count or byte total mismatch",
                        ));
                    }
                    if c_max.as_deref() != Some(ch.max_key()) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidKey,
                            "prolly child max_key disagrees with child node maximum key",
                        ));
                    }
                    total_c = add_totals(total_c, c_cnt)?;
                    total_b = add_totals(total_b, c_bytes)?;
                    last_max = Some(ch.max_key().to_vec());
                }
                Ok((total_c, total_b, last_max, mk, lvl))
            }
        }
    }
    let (cnt, bytes, _, _, _) = rec(store, root, None)?;
    Ok((cnt, bytes))
}

struct SeamCarries {
    leaves: Vec<(Vec<u8>, Value)>,
    internals: Vec<Vec<ProllyChild>>,
}

impl SeamCarries {
    fn new() -> Self {
        Self {
            leaves: Vec::new(),
            internals: vec![Vec::new()],
        }
    }

    fn ensure_level(&mut self, level: u8) {
        let needed = usize::from(level) + 1;
        if self.internals.len() < needed {
            self.internals.resize_with(needed, Vec::new);
        }
    }

    fn has_carry_below(&self, level: u8) -> bool {
        if !self.leaves.is_empty() {
            return true;
        }
        let upper = usize::from(level).min(self.internals.len());
        self.internals[1..upper].iter().any(|g| !g.is_empty())
    }
}

fn push_child_at_level(
    store: &mut dyn BlockStore,
    map_kind: MapKind,
    level: u8,
    child: ProllyChild,
    mask: u32,
    carries: &mut SeamCarries,
    out: &mut Vec<ProllyChild>,
) -> Result<()> {
    let is_bound = is_prolly_boundary(level, child.max_key(), mask);
    let grp = &mut carries.internals[usize::from(level)];
    grp.push(child);
    if is_bound {
        let taken = std::mem::take(grp);
        out.push(flush_internal_group(store, map_kind, level, taken)?);
    }
    Ok(())
}

fn flush_internal_group(
    store: &mut dyn BlockStore,
    map_kind: MapKind,
    level: u8,
    grp: Vec<ProllyChild>,
) -> Result<ProllyChild> {
    let max_key = grp
        .last()
        .expect("non-empty internal group")
        .max_key()
        .to_vec();
    let mut count = 0u64;
    let mut bytes = 0u64;
    for child in &grp {
        count = add_totals(count, child.subtree_count())?;
        bytes = add_totals(bytes, child.subtree_bytes())?;
    }
    let node = ProllyInternal::new(map_kind, level, grp)?;
    let digest = store.put_block(&node.encode())?;
    ProllyChild::new(max_key, digest, count, bytes)
}

/// Merge `muts` and the carried left neighbour into one leaf, returning the leaves it
/// becomes.
fn mutate_leaf(
    store: &mut dyn BlockStore,
    leaf: &ProllyLeaf,
    map_kind: MapKind,
    muts: &[(&[u8], Option<&Value>)],
    mask: u32,
    carries: &mut SeamCarries,
    is_tree_rightmost: bool,
) -> Result<Vec<ProllyChild>> {
    let mut combined = std::mem::take(&mut carries.leaves);
    combined.extend_from_slice(leaf.entries());

    let mut merged: Vec<(Vec<u8>, Value)> = Vec::with_capacity(combined.len() + muts.len());
    let mut i = 0usize;
    let mut j = 0usize;
    while i < combined.len() && j < muts.len() {
        match combined[i].0.as_slice().cmp(muts[j].0) {
            std::cmp::Ordering::Less => {
                merged.push(combined[i].clone());
                i += 1;
            }
            std::cmp::Ordering::Equal => {
                if let Some(val) = muts[j].1 {
                    merged.push((muts[j].0.to_vec(), val.clone()));
                }
                i += 1;
                j += 1;
            }
            std::cmp::Ordering::Greater => {
                if let Some(val) = muts[j].1 {
                    merged.push((muts[j].0.to_vec(), val.clone()));
                }
                j += 1;
            }
        }
    }
    merged.extend_from_slice(&combined[i..]);
    for &(k, val_opt) in &muts[j..] {
        if let Some(val) = val_opt {
            merged.push((k.to_vec(), val.clone()));
        }
    }

    let mut out_leaves = Vec::new();
    let mut seg: Vec<(Vec<u8>, Value)> = Vec::new();
    let mut seg_bytes = 0u64;
    for (k, v) in merged {
        let is_bound = is_prolly_boundary(0, &k, mask);
        seg_bytes += encoded_pair_bytes(&k, &v);
        seg.push((k, v));
        if is_bound {
            let mk = seg.last().expect("non-empty leaf chunk").0.clone();
            let cnt = seg.len() as u64;
            let leaf_node = ProllyLeaf::new(map_kind, std::mem::take(&mut seg))?;
            let d = store.put_block(&leaf_node.encode()?)?;
            out_leaves.push(ProllyChild::new(mk, d, cnt, seg_bytes)?);
            seg_bytes = 0;
        }
    }
    if !seg.is_empty() {
        if is_tree_rightmost {
            let mk = seg.last().expect("non-empty tail leaf").0.clone();
            let cnt = seg.len() as u64;
            let leaf_node = ProllyLeaf::new(map_kind, seg)?;
            let d = store.put_block(&leaf_node.encode()?)?;
            out_leaves.push(ProllyChild::new(mk, d, cnt, seg_bytes)?);
        } else {
            carries.leaves = seg;
        }
    }
    Ok(out_leaves)
}

/// An internal node whose children are being rewritten from left to right.
struct MutateFrame {
    level: u8,
    children: Vec<ChildClaim>,
    next_child: usize,
    /// Position in the sorted mutations of the first one that no earlier child covers.
    next_mut: usize,
    /// End of the mutations this node covers.
    end_mut: usize,
    is_tree_rightmost: bool,
    out: Vec<ProllyChild>,
}

/// Rewrite the tree at `root` with the sorted `muts`, returning the root's level and the
/// nodes that replace it. Open nodes wait on a heap stack.
fn mutate_tree(
    store: &mut dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
    map_kind: MapKind,
    muts: &[(&[u8], Option<&Value>)],
    mask: u32,
    carries: &mut SeamCarries,
) -> Result<(u8, Vec<ProllyChild>)> {
    let mut frames: Vec<MutateFrame> = Vec::new();
    let mut visit = Some((NodeAt::Root(*root), 0usize..muts.len(), true));
    loop {
        let mut done: Option<(u8, Vec<ProllyChild>)> = None;
        if let Some((node, range, is_tree_rightmost)) = visit.take() {
            let raw = store.get_block(node.digest())?;
            let view = node.open(&raw)?;
            if view.map_kind() != map_kind {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidFormat,
                    format!(
                        "prolly root map_kind {} does not match requested {map_kind}",
                        view.map_kind()
                    ),
                ));
            }
            if let ProllyNode::Leaf(leaf) = view.to_node() {
                let slice = &muts[range];
                let leaves = mutate_leaf(
                    store,
                    &leaf,
                    map_kind,
                    slice,
                    mask,
                    carries,
                    is_tree_rightmost,
                )?;
                done = Some((0, leaves));
            } else {
                carries.ensure_level(view.level());
                frames.push(MutateFrame {
                    level: view.level(),
                    children: ChildClaim::all_of(&view, node.after()),
                    next_child: 0,
                    next_mut: range.start,
                    end_mut: range.end,
                    is_tree_rightmost,
                    out: Vec::with_capacity(view.len() + 2),
                });
            }
        }

        // Give each finished node to its parent until a parent has another child to open.
        while visit.is_none() {
            let Some(top) = frames.last_mut() else {
                return Ok(done.take().expect("a walk ends with the root's result"));
            };
            if let Some((_, replacements)) = done.take() {
                for child in replacements {
                    push_child_at_level(
                        store,
                        map_kind,
                        top.level,
                        child,
                        mask,
                        carries,
                        &mut top.out,
                    )?;
                }
            }
            if let Some(child) = top.children.get(top.next_child) {
                let is_last = top.next_child + 1 == top.children.len();
                top.next_child += 1;
                let first = top.next_mut;
                while top.next_mut < top.end_mut
                    && (is_last || muts[top.next_mut].0 <= child.max_key.as_slice())
                {
                    top.next_mut += 1;
                }
                if first == top.next_mut && !carries.has_carry_below(top.level) {
                    let kept = ProllyChild::new(
                        child.max_key.clone(),
                        child.digest,
                        child.count,
                        child.bytes,
                    )?;
                    push_child_at_level(
                        store,
                        map_kind,
                        top.level,
                        kept,
                        mask,
                        carries,
                        &mut top.out,
                    )?;
                    continue;
                }
                visit = Some((
                    NodeAt::Child(child.clone()),
                    first..top.next_mut,
                    top.is_tree_rightmost && is_last,
                ));
                continue;
            }
            let mut finished = frames.pop().expect("the frame just inspected");
            let open_group = &mut carries.internals[usize::from(finished.level)];
            if finished.is_tree_rightmost && !open_group.is_empty() {
                let rest = std::mem::take(open_group);
                finished
                    .out
                    .push(flush_internal_group(store, map_kind, finished.level, rest)?);
            }
            done = Some((finished.level, finished.out));
        }
    }
}

/// Apply batched [`MapMutation`] items in `O(k log N)` with rolling-hash seam repair,
/// returning the canonical history-independent root digest.
pub(crate) fn prolly_apply_mutations(
    store: &mut dyn BlockStore,
    root: Option<&[u8; DIGEST_SIZE]>,
    map_kind: MapKind,
    mutations: &[MapMutation],
    mask: u32,
) -> Result<[u8; DIGEST_SIZE]> {
    let mut deduped: BTreeMap<&[u8], Option<&Value>> = BTreeMap::new();
    for m in mutations {
        match m {
            MapMutation::Set { key, value } => {
                deduped.insert(key.as_slice(), Some(value));
            }
            MapMutation::Remove { key } => {
                deduped.insert(key.as_slice(), None);
            }
        }
    }

    let Some(existing_root) = root else {
        let sorted: Vec<(Vec<u8>, Value)> = deduped
            .into_iter()
            .filter_map(|(k, v_opt)| v_opt.map(|v| (k.to_vec(), v.clone())))
            .collect();
        return prolly_build_from_sorted(store, map_kind, sorted, mask);
    };

    if deduped.is_empty() {
        let node = decode_prolly_node(&store.get_block(existing_root)?)?;
        if node.map_kind() != map_kind {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                "prolly root map_kind mismatch",
            ));
        }
        return Ok(*existing_root);
    }

    let ordered_muts: Vec<(&[u8], Option<&Value>)> = deduped.into_iter().collect();
    let mut carries = SeamCarries::new();
    let (level, top_nodes) = mutate_tree(
        store,
        existing_root,
        map_kind,
        &ordered_muts,
        mask,
        &mut carries,
    )?;
    if top_nodes.is_empty() {
        return prolly_empty_root(store, map_kind);
    }
    if top_nodes.len() == 1 {
        let mut cur = NodeAt::Root(*top_nodes[0].child());
        loop {
            let raw = store.get_block(cur.digest())?;
            let view = cur.open(&raw)?;
            if view.level() == 0 || view.len() != 1 {
                return Ok(*cur.digest());
            }
            let only = ChildClaim::all_of(&view, None).remove(0);
            cur = NodeAt::Child(only);
        }
    }
    build_internal_levels(store, map_kind, top_nodes, level.saturating_add(1), mask)
}

fn diff_leaf_slices(
    old_entries: &[(Vec<u8>, Value)],
    new_entries: &[(Vec<u8>, Value)],
    out: &mut Vec<DiffEntry>,
) {
    let mut i = 0usize;
    let mut j = 0usize;
    while i < old_entries.len() || j < new_entries.len() {
        if i >= old_entries.len() {
            out.push(DiffEntry {
                key: new_entries[j].0.clone(),
                kind: DiffKind::Added,
                old_value: None,
                new_value: Some(new_entries[j].1.clone()),
            });
            j += 1;
        } else if j >= new_entries.len() {
            out.push(DiffEntry {
                key: old_entries[i].0.clone(),
                kind: DiffKind::Removed,
                old_value: Some(old_entries[i].1.clone()),
                new_value: None,
            });
            i += 1;
        } else {
            match old_entries[i].0.cmp(&new_entries[j].0) {
                std::cmp::Ordering::Less => {
                    out.push(DiffEntry {
                        key: old_entries[i].0.clone(),
                        kind: DiffKind::Removed,
                        old_value: Some(old_entries[i].1.clone()),
                        new_value: None,
                    });
                    i += 1;
                }
                std::cmp::Ordering::Greater => {
                    out.push(DiffEntry {
                        key: new_entries[j].0.clone(),
                        kind: DiffKind::Added,
                        old_value: None,
                        new_value: Some(new_entries[j].1.clone()),
                    });
                    j += 1;
                }
                std::cmp::Ordering::Equal => {
                    if old_entries[i].1 != new_entries[j].1 {
                        out.push(DiffEntry {
                            key: old_entries[i].0.clone(),
                            kind: DiffKind::Modified,
                            old_value: Some(old_entries[i].1.clone()),
                            new_value: Some(new_entries[j].1.clone()),
                        });
                    }
                    i += 1;
                    j += 1;
                }
            }
        }
    }
}

/// One part of a map diff that is still to do. Parts are done in key order.
enum DiffStep {
    /// Two nodes that cover the same key range.
    Pair(NodeAt, NodeAt),
    /// Runs of children that cover the same key range with different node boundaries.
    Runs(Vec<ChildClaim>, Vec<ChildClaim>),
}

/// Match the children of two internal nodes of one level into steps, in key order,
/// leaving out children that are the same on both sides.
fn pair_children(old: Vec<ChildClaim>, new: Vec<ChildClaim>) -> Vec<DiffStep> {
    let mut steps = Vec::new();
    let mut old = old.into_iter().peekable();
    let mut new = new.into_iter().peekable();
    // Both sides have covered every key up to the start of the next step.
    let mut aligned = true;
    while old.peek().is_some() || new.peek().is_some() {
        if aligned
            && let (Some(o), Some(n)) = (old.peek(), new.peek())
            && o.max_key == n.max_key
        {
            let same = o.digest == n.digest;
            let (Some(o), Some(n)) = (old.next(), new.next()) else {
                break;
            };
            if !same {
                steps.push(DiffStep::Pair(NodeAt::Child(o), NodeAt::Child(n)));
            }
            continue;
        }
        let mut old_run: Vec<ChildClaim> = old.next().into_iter().collect();
        let mut new_run: Vec<ChildClaim> = new.next().into_iter().collect();
        loop {
            let (Some(o), Some(n)) = (old_run.last(), new_run.last()) else {
                aligned = false;
                break;
            };
            let side = match o.max_key.cmp(&n.max_key) {
                std::cmp::Ordering::Equal => break,
                std::cmp::Ordering::Less => (&mut old, &mut old_run),
                std::cmp::Ordering::Greater => (&mut new, &mut new_run),
            };
            let Some(next) = side.0.next() else {
                aligned = false;
                break;
            };
            side.1.push(next);
        }
        if !aligned {
            old_run.extend(old.by_ref());
            new_run.extend(new.by_ref());
        }
        steps.push(DiffStep::Runs(old_run, new_run));
    }
    steps
}

fn diff_nodes(
    store: &dyn BlockStore,
    old_root: &[u8; DIGEST_SIZE],
    new_root: &[u8; DIGEST_SIZE],
    out: &mut Vec<DiffEntry>,
) -> Result<()> {
    if old_root == new_root {
        return Ok(());
    }
    let mut stack = vec![DiffStep::Pair(
        NodeAt::Root(*old_root),
        NodeAt::Root(*new_root),
    )];
    while let Some(step) = stack.pop() {
        let (old_nodes, new_nodes) = match step {
            DiffStep::Runs(o, n) => (
                o.into_iter().map(NodeAt::Child).collect(),
                n.into_iter().map(NodeAt::Child).collect(),
            ),
            DiffStep::Pair(old_at, new_at) => {
                let old_raw = store.get_block(old_at.digest())?;
                let new_raw = store.get_block(new_at.digest())?;
                let old_view = old_at.open(&old_raw)?;
                let new_view = new_at.open(&new_raw)?;
                if old_view.level() == new_view.level() {
                    match (old_view.to_node(), new_view.to_node()) {
                        (ProllyNode::Leaf(ol), ProllyNode::Leaf(nl)) => {
                            diff_leaf_slices(ol.entries(), nl.entries(), out);
                        }
                        _ => stack.extend(
                            pair_children(
                                ChildClaim::all_of(&old_view, old_at.after()),
                                ChildClaim::all_of(&new_view, new_at.after()),
                            )
                            .into_iter()
                            .rev(),
                        ),
                    }
                    continue;
                }
                (vec![old_at], vec![new_at])
            }
        };
        let mut old_items = Vec::new();
        let mut new_items = Vec::new();
        collect_range(store, old_nodes, None, None, &mut old_items)?;
        collect_range(store, new_nodes, None, None, &mut new_items)?;
        diff_leaf_slices(&old_items, &new_items, out);
    }
    Ok(())
}

/// Compute the sorted [`DiffEntry`] records that transform `old_root` into `new_root`.
///
/// Children that both sides share are skipped, so the cost follows the change and the
/// height. Two roots of different heights share no level to compare, so both maps are read
/// in full.
pub(crate) fn prolly_diff(
    store: &dyn BlockStore,
    old_root: &[u8; DIGEST_SIZE],
    new_root: &[u8; DIGEST_SIZE],
) -> Result<Vec<DiffEntry>> {
    let mut out = Vec::new();
    diff_nodes(store, old_root, new_root, &mut out)?;
    Ok(out)
}

fn value_as_digest32(val: &Value) -> Option<[u8; DIGEST_SIZE]> {
    if let Value::Bytes(b) = val {
        <[u8; DIGEST_SIZE]>::try_from(b.as_slice()).ok()
    } else {
        None
    }
}

/// Three-way merge `left_root` and `right_root` against `base_root`, at the cost of two
/// [`prolly_diff`] calls and one edit.
#[allow(clippy::too_many_arguments)]
pub(crate) fn prolly_merge(
    store: &mut dyn BlockStore,
    base_root: &[u8; DIGEST_SIZE],
    left_root: &[u8; DIGEST_SIZE],
    right_root: &[u8; DIGEST_SIZE],
    map_kind: MapKind,
    policy: ProllyMergePolicy,
    conflict_resolver: Option<ConflictResolver<'_>>,
    mask: u32,
) -> Result<[u8; DIGEST_SIZE]> {
    merge_nested(
        store,
        base_root,
        left_root,
        right_root,
        map_kind,
        policy,
        conflict_resolver,
        mask,
        0,
    )
}

/// Merge a map that is `depth` maps below the one the caller named.
#[allow(clippy::too_many_arguments)]
fn merge_nested(
    store: &mut dyn BlockStore,
    base_root: &[u8; DIGEST_SIZE],
    left_root: &[u8; DIGEST_SIZE],
    right_root: &[u8; DIGEST_SIZE],
    map_kind: MapKind,
    policy: ProllyMergePolicy,
    mut conflict_resolver: Option<ConflictResolver<'_>>,
    mask: u32,
    depth: usize,
) -> Result<[u8; DIGEST_SIZE]> {
    if depth > MAX_NESTED_MAP_DEPTH {
        return Err(StoreError::format(
            FormatErrorKind::MaxDepth,
            format!("map-union merge reaches more than {MAX_NESTED_MAP_DEPTH} nested maps"),
        ));
    }
    if left_root == right_root || right_root == base_root {
        return Ok(*left_root);
    }
    if left_root == base_root {
        return Ok(*right_root);
    }

    let left_diffs: BTreeMap<Vec<u8>, DiffEntry> = prolly_diff(store, base_root, left_root)?
        .into_iter()
        .map(|d| (d.key.clone(), d))
        .collect();
    let right_diffs: BTreeMap<Vec<u8>, DiffEntry> = prolly_diff(store, base_root, right_root)?
        .into_iter()
        .map(|d| (d.key.clone(), d))
        .collect();

    let all_keys: BTreeSet<Vec<u8>> = left_diffs
        .keys()
        .chain(right_diffs.keys())
        .cloned()
        .collect();
    let mut muts: Vec<MapMutation> = Vec::with_capacity(all_keys.len());

    for key in all_keys {
        let ld = left_diffs.get(&key);
        let rd = right_diffs.get(&key);
        match (ld, rd) {
            (Some(l), Some(r)) => {
                if l.kind == r.kind && l.new_value == r.new_value {
                    let m = match &l.new_value {
                        Some(v) if l.kind != DiffKind::Removed => MapMutation::set(key, v.clone()),
                        _ => MapMutation::remove(key),
                    };
                    muts.push(m);
                    continue;
                }
                if l.kind == DiffKind::Removed || r.kind == DiffKind::Removed {
                    if policy == ProllyMergePolicy::Lww {
                        let m = match &r.new_value {
                            Some(v) if r.kind != DiffKind::Removed => {
                                MapMutation::set(key, v.clone())
                            }
                            _ => MapMutation::remove(key),
                        };
                        muts.push(m);
                        continue;
                    }
                    return Err(StoreError::format(
                        FormatErrorKind::MergeConflict,
                        format!("3-way merge delete/modify conflict on key {key:?}"),
                    ));
                }
                let lv = l.new_value.as_ref().expect("present on modified/added");
                let rv = r.new_value.as_ref().expect("present on modified/added");
                match policy {
                    ProllyMergePolicy::Lww => {
                        muts.push(MapMutation::set(key, rv.clone()));
                    }
                    ProllyMergePolicy::MapUnion => {
                        if let Some(ref mut resolver) = conflict_resolver {
                            match resolver(store, &key, l.old_value.as_ref(), lv, rv)? {
                                Some(v) => muts.push(MapMutation::set(key, v)),
                                None => muts.push(MapMutation::remove(key)),
                            }
                        } else if let (Some(ld32), Some(rd32)) =
                            (value_as_digest32(lv), value_as_digest32(rv))
                        {
                            let child_kind =
                                decode_prolly_node(&store.get_block(&ld32)?)?.map_kind();
                            let nested_base = match l.old_value.as_ref().and_then(value_as_digest32)
                            {
                                Some(bd) => bd,
                                None => prolly_empty_root(store, child_kind)?,
                            };
                            let merged_sub = merge_nested(
                                store,
                                &nested_base,
                                &ld32,
                                &rd32,
                                child_kind,
                                ProllyMergePolicy::MapUnion,
                                None,
                                mask,
                                depth + 1,
                            )?;
                            muts.push(MapMutation::set(key, Value::Bytes(merged_sub.to_vec())));
                        } else {
                            muts.push(MapMutation::set(key, rv.clone()));
                        }
                    }
                    ProllyMergePolicy::Conflict => {
                        if let Some(ref mut resolver) = conflict_resolver {
                            match resolver(store, &key, l.old_value.as_ref(), lv, rv)? {
                                Some(v) => muts.push(MapMutation::set(key, v)),
                                None => muts.push(MapMutation::remove(key)),
                            }
                        } else {
                            return Err(StoreError::format(
                                FormatErrorKind::MergeConflict,
                                format!("merge conflict on key {key:?}"),
                            ));
                        }
                    }
                }
            }
            _ => {
                let side = ld.or(rd).expect("key drawn from union of diffs");
                let m = match &side.new_value {
                    Some(v) if side.kind != DiffKind::Removed => MapMutation::set(key, v.clone()),
                    _ => MapMutation::remove(key),
                };
                muts.push(m);
            }
        }
    }

    prolly_apply_mutations(store, Some(base_root), map_kind, &muts, mask)
}

/// Persist `entries` as a flat `SRT1` ([`EntryKind::Tree`]) when `<= 256` entries and
/// `<= 16 KiB`, or automatically spill to an `SRP1` [`MapKind::Directory`]
/// ([`EntryKind::LargeDir`]).
pub(crate) fn write_directory(
    store: &mut dyn BlockStore,
    entries: Vec<TreeEntry>,
    mask: u32,
) -> Result<(EntryKind, [u8; DIGEST_SIZE])> {
    let mut ordered = entries;
    ordered.sort_by(|a, b| a.name().as_bytes().cmp(b.name().as_bytes()));
    if ordered.len() <= MAX_FLAT_TREE_ENTRIES
        && let Ok(tree) = Tree::new(ordered.clone())
        && let Ok(raw) = tree.encode()
    {
        return Ok((EntryKind::Tree, store.put_block(&raw)?));
    }
    let mut pairs = Vec::with_capacity(ordered.len());
    for entry in &ordered {
        let raw_val = entry.encode_prolly_value();
        let val = Reader::new(&raw_val)
            .read_value()
            .expect("encoded directory prolly value");
        pairs.push((entry.name().as_bytes().to_vec(), val));
    }
    let root = prolly_build_from_sorted(store, MapKind::Directory, pairs, mask)?;
    Ok((EntryKind::LargeDir, root))
}

#[inline]
pub(crate) fn is_flat_tree_bytes(raw: &[u8]) -> bool {
    raw.starts_with(b"\x84\x44SRT1")
}

/// Read all [`TreeEntry`] items from either a flat `SRT1` or `SRP1` (`MapKind::Directory`)
/// directory root in sorted UTF-8 order.
pub(crate) fn iter_directory(
    store: &dyn BlockStore,
    root_digest: &[u8; DIGEST_SIZE],
) -> Result<Vec<TreeEntry>> {
    let raw = store.get_block(root_digest)?;
    if is_flat_tree_bytes(&raw) {
        return Ok(Tree::decode(&raw, Profile::Permissive)?.entries().to_vec());
    }
    let map_kind = ProllyNodeRef::new(&raw)?.map_kind();
    if map_kind != MapKind::Directory {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!("expected a prolly directory, found map_kind {map_kind}"),
        ));
    }
    let pairs = prolly_range(store, root_digest, None, None)?;
    let mut out = Vec::with_capacity(pairs.len());
    for (key, val) in pairs {
        let raw_val = livery_cbor::encode(&val).expect("decoded prolly value re-encodes");
        out.push(TreeEntry::decode_prolly_entry(
            &key,
            &raw_val,
            Profile::Permissive,
        )?);
    }
    Ok(out)
}
