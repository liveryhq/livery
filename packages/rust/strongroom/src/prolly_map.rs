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
    MapKind, ProllyChild, ProllyInternal, ProllyLeaf, ProllyNode, ProllyNodeRef,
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

fn load_node(store: &dyn BlockStore, digest: &[u8; DIGEST_SIZE]) -> Result<ProllyNode> {
    let raw = store.get_block(digest)?;
    decode_prolly_node(&raw)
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
            group_count += ch.subtree_count();
            group_bytes += ch.subtree_bytes();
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
pub(crate) fn prolly_stats(
    store: &dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
) -> Result<(u64, u64, MapKind)> {
    let raw = store.get_block(root)?;
    let view = ProllyNodeRef::new(&raw)?;
    let mk = view.map_kind();
    if view.level() == 0 {
        let mut bytes = 0u64;
        for (k, v) in view.iter_leaf() {
            bytes += (k.len() + v.len()) as u64;
        }
        Ok((view.len() as u64, bytes, mk))
    } else {
        let mut count = 0u64;
        let mut bytes = 0u64;
        for ch in view.iter_children() {
            count += ch.subtree_count;
            bytes += ch.subtree_bytes;
        }
        Ok((count, bytes, mk))
    }
}

/// Look up `key` in `O(log N)` block reads using zero-allocation [`ProllyNodeRef`] node
/// scans.
pub(crate) fn prolly_get(
    store: &dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
    key: &[u8],
) -> Result<Option<Value>> {
    let mut cur = *root;
    loop {
        let raw = store.get_block(&cur)?;
        let view = ProllyNodeRef::new(&raw)?;
        if view.level() == 0 {
            let Some(val_raw) = view.lookup_leaf(key) else {
                return Ok(None);
            };
            let val = livery_cbor::decode(val_raw).expect("pre-validated prolly leaf value");
            return Ok(Some(val));
        }
        let Some(child) = view.lookup_child(key) else {
            return Ok(None);
        };
        cur = *child.child;
    }
}

fn collect_range(
    store: &dyn BlockStore,
    node_digest: &[u8; DIGEST_SIZE],
    start: Option<&[u8]>,
    end: Option<&[u8]>,
    out: &mut Vec<(Vec<u8>, Value)>,
) -> Result<()> {
    let raw = store.get_block(node_digest)?;
    let view = ProllyNodeRef::new(&raw)?;
    if view.level() == 0 {
        for (k, v_raw) in view.iter_leaf() {
            if let Some(s) = start
                && k < s
            {
                continue;
            }
            if let Some(e) = end
                && k >= e
            {
                break;
            }
            let val = livery_cbor::decode(v_raw).expect("pre-validated prolly leaf value");
            out.push((k.to_vec(), val));
        }
        return Ok(());
    }
    let mut prev_max: Option<&[u8]> = None;
    for ch in view.iter_children() {
        if let Some(s) = start
            && ch.max_key < s
        {
            prev_max = Some(ch.max_key);
            continue;
        }
        if let (Some(e), Some(pm)) = (end, prev_max)
            && pm >= e
        {
            break;
        }
        collect_range(store, ch.child, start, end, out)?;
        prev_max = Some(ch.max_key);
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
    collect_range(store, root, start, end, &mut out)?;
    Ok(out)
}

/// Look up the `index`-th (`0`-based) `(key, value)` pair in `O(log N)` using internal
/// `subtree_count` aggregates.
pub(crate) fn prolly_rank(
    store: &dyn BlockStore,
    root: &[u8; DIGEST_SIZE],
    mut index: u64,
) -> Result<Option<(Vec<u8>, Value)>> {
    let mut cur = *root;
    loop {
        let raw = store.get_block(&cur)?;
        let view = ProllyNodeRef::new(&raw)?;
        if view.level() == 0 {
            let idx_usize = usize::try_from(index).unwrap_or(usize::MAX);
            let Some((k, v_raw)) = view.iter_leaf().nth(idx_usize) else {
                return Ok(None);
            };
            let val = livery_cbor::decode(v_raw).expect("pre-validated prolly leaf value");
            return Ok(Some((k.to_vec(), val)));
        }
        let mut found_child = None;
        for ch in view.iter_children() {
            if index < ch.subtree_count {
                found_child = Some(*ch.child);
                break;
            }
            index -= ch.subtree_count;
        }
        let Some(next) = found_child else {
            return Ok(None);
        };
        cur = next;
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
        let node = load_node(store, digest)?;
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
                    total_c += c_cnt;
                    total_b += c_bytes;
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
    let count: u64 = grp.iter().map(ProllyChild::subtree_count).sum();
    let bytes: u64 = grp.iter().map(ProllyChild::subtree_bytes).sum();
    let node = ProllyInternal::new(map_kind, level, grp)?;
    let digest = store.put_block(&node.encode())?;
    ProllyChild::new(max_key, digest, count, bytes)
}

fn mutate_subtree(
    store: &mut dyn BlockStore,
    node_digest: &[u8; DIGEST_SIZE],
    map_kind: MapKind,
    muts: &[(&[u8], Option<&Value>)],
    mask: u32,
    carries: &mut SeamCarries,
    is_tree_rightmost: bool,
) -> Result<(u8, Vec<ProllyChild>)> {
    let node = load_node(store, node_digest)?;
    if node.map_kind() != map_kind {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!(
                "prolly root map_kind {} does not match requested {}",
                node.map_kind(),
                map_kind
            ),
        ));
    }
    match node {
        ProllyNode::Leaf(leaf) => {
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
            Ok((0, out_leaves))
        }
        ProllyNode::Internal(internal) => {
            let level = internal.level();
            carries.ensure_level(level);
            let children = internal.children();
            let mut out_nodes: Vec<ProllyChild> = Vec::with_capacity(children.len() + 2);
            let mut m_idx = 0usize;

            for (c_idx, ch) in children.iter().enumerate() {
                let is_last = c_idx + 1 == children.len();
                let child_rightmost = is_tree_rightmost && is_last;
                let start_m = m_idx;
                while m_idx < muts.len() && (is_last || muts[m_idx].0 <= ch.max_key()) {
                    m_idx += 1;
                }
                let slice = &muts[start_m..m_idx];

                if slice.is_empty() && !carries.has_carry_below(level) {
                    push_child_at_level(
                        store,
                        map_kind,
                        level,
                        ch.clone(),
                        mask,
                        carries,
                        &mut out_nodes,
                    )?;
                    continue;
                }

                let (_, sub_children) = mutate_subtree(
                    store,
                    ch.child(),
                    map_kind,
                    slice,
                    mask,
                    carries,
                    child_rightmost,
                )?;
                for sc in sub_children {
                    push_child_at_level(store, map_kind, level, sc, mask, carries, &mut out_nodes)?;
                }
            }

            if is_tree_rightmost && !carries.internals[usize::from(level)].is_empty() {
                let rem = std::mem::take(&mut carries.internals[usize::from(level)]);
                out_nodes.push(flush_internal_group(store, map_kind, level, rem)?);
            }
            Ok((level, out_nodes))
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
        let node = load_node(store, existing_root)?;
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
    let (level, top_nodes) = mutate_subtree(
        store,
        existing_root,
        map_kind,
        &ordered_muts,
        mask,
        &mut carries,
        true,
    )?;
    if top_nodes.is_empty() {
        return prolly_empty_root(store, map_kind);
    }
    if top_nodes.len() == 1 {
        let mut cur = *top_nodes[0].child();
        loop {
            let n = load_node(store, &cur)?;
            match n {
                ProllyNode::Internal(i) if i.children().len() == 1 => {
                    cur = *i.children()[0].child();
                }
                _ => return Ok(cur),
            }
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

fn collect_chain(
    store: &dyn BlockStore,
    digests: &[[u8; DIGEST_SIZE]],
) -> Result<Vec<(Vec<u8>, Value)>> {
    let mut out = Vec::new();
    for d in digests {
        collect_range(store, d, None, None, &mut out)?;
    }
    Ok(out)
}

fn diff_fast(
    store: &dyn BlockStore,
    old_root: &[u8; DIGEST_SIZE],
    new_root: &[u8; DIGEST_SIZE],
    out: &mut Vec<DiffEntry>,
) -> Result<()> {
    if old_root == new_root {
        return Ok(());
    }
    let old_node = load_node(store, old_root)?;
    let new_node = load_node(store, new_root)?;

    match (&old_node, &new_node) {
        (ProllyNode::Leaf(ol), ProllyNode::Leaf(nl)) => {
            diff_leaf_slices(ol.entries(), nl.entries(), out);
            Ok(())
        }
        (ProllyNode::Internal(oi), ProllyNode::Internal(ni)) if oi.level() == ni.level() => {
            let oc = oi.children();
            let nc = ni.children();
            let mut i = 0usize;
            let mut j = 0usize;
            while i < oc.len() || j < nc.len() {
                if i < oc.len() && j < nc.len() {
                    let o_lo = if i == 0 {
                        None
                    } else {
                        Some(oc[i - 1].max_key())
                    };
                    let n_lo = if j == 0 {
                        None
                    } else {
                        Some(nc[j - 1].max_key())
                    };
                    if o_lo == n_lo && oc[i].max_key() == nc[j].max_key() {
                        if oc[i].child() != nc[j].child() {
                            diff_fast(store, oc[i].child(), nc[j].child(), out)?;
                        }
                        i += 1;
                        j += 1;
                        continue;
                    }
                }

                let mut o_digests = Vec::new();
                let mut n_digests = Vec::new();
                let mut o_end: Option<&[u8]> = None;
                let mut n_end: Option<&[u8]> = None;
                if i < oc.len() {
                    o_digests.push(*oc[i].child());
                    o_end = Some(oc[i].max_key());
                    i += 1;
                }
                if j < nc.len() {
                    n_digests.push(*nc[j].child());
                    n_end = Some(nc[j].max_key());
                    j += 1;
                }
                while let (Some(oe), Some(ne)) = (o_end, n_end) {
                    if oe == ne {
                        break;
                    }
                    if oe < ne {
                        if i >= oc.len() {
                            break;
                        }
                        o_digests.push(*oc[i].child());
                        o_end = Some(oc[i].max_key());
                        i += 1;
                    } else {
                        if j >= nc.len() {
                            break;
                        }
                        n_digests.push(*nc[j].child());
                        n_end = Some(nc[j].max_key());
                        j += 1;
                    }
                }
                if let (Some(oe), Some(ne)) = (o_end, n_end)
                    && oe != ne
                {
                    while i < oc.len() {
                        o_digests.push(*oc[i].child());
                        i += 1;
                    }
                    while j < nc.len() {
                        n_digests.push(*nc[j].child());
                        j += 1;
                    }
                }
                let o_items = collect_chain(store, &o_digests)?;
                let n_items = collect_chain(store, &n_digests)?;
                diff_leaf_slices(&o_items, &n_items, out);
            }
            Ok(())
        }
        _ => {
            let o_items = prolly_range(store, old_root, None, None)?;
            let n_items = prolly_range(store, new_root, None, None)?;
            diff_leaf_slices(&o_items, &n_items, out);
            Ok(())
        }
    }
}

/// Compute `O(k log N)` subtree-skipping [`DiffEntry`] records transforming `old_root`
/// into `new_root`.
pub(crate) fn prolly_diff(
    store: &dyn BlockStore,
    old_root: &[u8; DIGEST_SIZE],
    new_root: &[u8; DIGEST_SIZE],
) -> Result<Vec<DiffEntry>> {
    let mut out = Vec::new();
    diff_fast(store, old_root, new_root, &mut out)?;
    Ok(out)
}

fn value_as_digest32(val: &Value) -> Option<[u8; DIGEST_SIZE]> {
    if let Value::Bytes(b) = val {
        <[u8; DIGEST_SIZE]>::try_from(b.as_slice()).ok()
    } else {
        None
    }
}

/// Three-way merge `left_root` and `right_root` against `base_root` in `O(k log N)`.
#[allow(clippy::too_many_arguments)]
pub(crate) fn prolly_merge(
    store: &mut dyn BlockStore,
    base_root: &[u8; DIGEST_SIZE],
    left_root: &[u8; DIGEST_SIZE],
    right_root: &[u8; DIGEST_SIZE],
    map_kind: MapKind,
    policy: ProllyMergePolicy,
    mut conflict_resolver: Option<ConflictResolver<'_>>,
    mask: u32,
) -> Result<[u8; DIGEST_SIZE]> {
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
                            let merged_sub = prolly_merge(
                                store,
                                &nested_base,
                                &ld32,
                                &rd32,
                                child_kind,
                                ProllyMergePolicy::MapUnion,
                                None,
                                mask,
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
