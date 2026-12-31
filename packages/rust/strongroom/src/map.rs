//! Read-only [`Map`] handle over a content-addressed `SRP1` sorted map (`spec/prolly.md`).

use livery_cbor::Value;

use crate::batch::WriteBatch;
use crate::digest::Digest;
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::prolly::{MapKind, ProllyNodeRef};
use crate::prolly_map::{
    DiffEntry, MapMutation, ReadOnlyBlockStore, prolly_diff, prolly_get, prolly_range, prolly_rank,
    prolly_stats,
};
use crate::store::Store;

/// Read-only `SRP1` sorted map handle opened via [`Store::map`].
#[derive(Copy, Clone, Debug)]
pub struct Map<'a> {
    store: &'a Store,
    root: Digest,
    map_kind: MapKind,
}

impl<'a> Map<'a> {
    pub(crate) fn open(store: &'a Store, root: Digest) -> Result<Self> {
        if root.algorithm() != store.algorithm() {
            return Err(StoreError::format(
                FormatErrorKind::UnknownAlgorithm,
                format!(
                    "map root algorithm {} does not match store algorithm {}",
                    root.algorithm(),
                    store.algorithm()
                ),
            ));
        }
        let raw = store.engine().get(root.as_bytes(), None)?;
        let view = ProllyNodeRef::new(&raw)?;
        Ok(Self {
            store,
            root,
            map_kind: view.map_kind(),
        })
    }

    /// Return the `SRP1` root [`Digest`] of this map.
    #[inline]
    pub const fn root(&self) -> Digest {
        self.root
    }

    /// Return the [`MapKind`] stored inside this map's `SRP1` nodes.
    #[inline]
    pub const fn map_kind(&self) -> MapKind {
        self.map_kind
    }

    /// Return the total entry count across this map in `O(1)` root-block read.
    pub fn len(&self) -> Result<u64> {
        let bs = ReadOnlyBlockStore::new(self.store.engine());
        let (count, _, _) = prolly_stats(&bs, self.root.as_bytes())?;
        Ok(count)
    }

    /// Return `true` when this map contains zero entries.
    pub fn is_empty(&self) -> Result<bool> {
        Ok(self.len()? == 0)
    }

    /// Look up `key` in `O(log N)` block reads.
    pub fn get(&self, key: impl AsRef<[u8]>) -> Result<Option<Value>> {
        let bs = ReadOnlyBlockStore::new(self.store.engine());
        prolly_get(&bs, self.root.as_bytes(), key.as_ref())
    }

    /// Return all `(key, value)` pairs in `[start, end)` (`end` exclusive when `Some`).
    pub fn range(&self, start: Option<&[u8]>, end: Option<&[u8]>) -> Result<Vec<(Vec<u8>, Value)>> {
        let bs = ReadOnlyBlockStore::new(self.store.engine());
        prolly_range(&bs, self.root.as_bytes(), start, end)
    }

    /// Return the `0`-indexed `(key, value)` pair at positional `index` in `O(log N)`.
    pub fn rank(&self, index: u64) -> Result<Option<(Vec<u8>, Value)>> {
        let bs = ReadOnlyBlockStore::new(self.store.engine());
        prolly_rank(&bs, self.root.as_bytes(), index)
    }

    /// Compute `O(k log N)` subtree-skipping [`DiffEntry`] records transforming `self`
    /// into `other`.
    pub fn diff(&self, other: &Map<'_>) -> Result<Vec<DiffEntry>> {
        if self.map_kind != other.map_kind {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!(
                    "cannot diff MapKind {} against {}",
                    self.map_kind, other.map_kind
                ),
            ));
        }
        let bs = ReadOnlyBlockStore::new(self.store.engine());
        prolly_diff(&bs, self.root.as_bytes(), other.root.as_bytes())
    }

    /// Apply `mutations` against this map in `O(k log N)` inside `batch`, returning the
    /// new root [`Digest`].
    pub fn edit(&self, batch: &mut WriteBatch<'_>, mutations: &[MapMutation]) -> Result<Digest> {
        batch.edit_map(Some(self.root), self.map_kind, mutations)
    }
}
