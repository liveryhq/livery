//! Objects on their way into packs, kept in memory up to the size of one pack.
//!
//! [`WriteBatch`](crate::WriteBatch), compaction and a checkout that fetches chunks collect
//! encoded objects here. When
//! the payloads reach `policy.pack_target`, they go to a pack file in `index/writers/`, where
//! no reader looks. Publishing moves those files into `objects/pack/`.
//!
//! A store without a local directory has no place for such a file, so there the objects stay
//! in memory.

use std::collections::BTreeMap;
#[cfg(feature = "fs")]
use std::collections::HashMap;
#[cfg(feature = "fs")]
use std::fs::{self, OpenOptions};
#[cfg(feature = "fs")]
use std::io::Write;
#[cfg(feature = "fs")]
use std::path::{Path, PathBuf};

#[cfg(feature = "fs")]
use livery_os::{Durability, sync_file, unlink_retry};

use crate::compression::compress_with_bypass;
use crate::digest::DIGEST_SIZE;
#[cfg(feature = "fs")]
use crate::digest::{Algorithm, StreamHasher, hex_encode};
use crate::error::Result;
use crate::midx_store::NewSealedPack;
#[cfg(feature = "fs")]
use crate::midx_store::RandomAccess;
use crate::objects::ObjectEngine;
#[cfg(feature = "fs")]
use crate::pack::{
    IdxEntry, append_pack_record, build_idx_from_rows, decode_pack_entry_header, pack_header,
    try_u32_count,
};
use crate::pack::{PackInputEntry, decompress_pack_payload_bounded};
use crate::policy::StoragePolicy;
#[cfg(feature = "fs")]
use crate::tier::io_at;

/// How many bytes of records are collected before they are written.
#[cfg(feature = "fs")]
const WRITE_BUFFER_LEN: usize = 256 * 1024;

/// Length of the header of an entry that names no base.
#[cfg(feature = "fs")]
const ENTRY_HEADER_LEN: usize = 20;

/// Encode `plain` as a pack entry that names no base.
pub(crate) fn encode_entry(
    policy: &StoragePolicy,
    digest: [u8; DIGEST_SIZE],
    plain: &[u8],
    kind_hint: u8,
) -> Result<PackInputEntry> {
    let (encoding, payload) =
        compress_with_bypass(plain, policy.zstd_level(), policy.min_savings_pct())?;
    let size = plain.len() as u64;
    PackInputEntry::new(digest, payload, size, kind_hint, encoding, None, 0)
}

#[cfg(feature = "fs")]
struct StagedPack {
    path: PathBuf,
    digest: [u8; DIGEST_SIZE],
    /// Index rows and labels, in the order of the digests.
    rows: Vec<(IdxEntry, u8)>,
}

#[cfg(feature = "fs")]
#[derive(Copy, Clone)]
struct StagedAt {
    pack: usize,
    offset: u64,
    kind_hint: u8,
}

/// Where and how the pack files of a stage are written.
#[cfg(feature = "fs")]
struct PackFiles {
    /// Path of the pack files up to their number.
    prefix: PathBuf,
    algorithm: Algorithm,
    durability: Durability,
}

/// Encoded objects that are not published yet. Dropping it removes its pack files.
pub(crate) struct PackStage {
    target: u64,
    pending: BTreeMap<[u8; DIGEST_SIZE], PackInputEntry>,
    pending_bytes: u64,
    #[cfg(feature = "fs")]
    files: Option<PackFiles>,
    #[cfg(feature = "fs")]
    packs: Vec<StagedPack>,
    #[cfg(feature = "fs")]
    objects: HashMap<[u8; DIGEST_SIZE], StagedAt>,
}

impl PackStage {
    /// Start a stage whose pack files have `id` in their names.
    pub(crate) fn new(
        engine: &ObjectEngine,
        #[cfg_attr(not(feature = "fs"), allow(unused_variables))] id: &str,
    ) -> Self {
        Self {
            target: engine.policy().pack_target(),
            pending: BTreeMap::new(),
            pending_bytes: 0,
            #[cfg(feature = "fs")]
            files: engine.local_tier().map(|local| PackFiles {
                prefix: local
                    .root()
                    .join("index")
                    .join("writers")
                    .join(format!(".stage-{id}-pack-")),
                algorithm: engine.algorithm(),
                durability: engine.durability().to_os_durability(),
            }),
            #[cfg(feature = "fs")]
            packs: Vec::new(),
            #[cfg(feature = "fs")]
            objects: HashMap::new(),
        }
    }

    /// Return whether `size` more bytes of payload still fit in the pack that is in memory.
    #[cfg(feature = "fs")]
    pub(crate) const fn has_room_for(&self, size: u64) -> bool {
        self.pending_bytes + size <= self.target
    }

    /// Return how many objects are in memory.
    pub(crate) fn pending_len(&self) -> usize {
        self.pending.len()
    }

    /// Return how many objects are in pack files.
    pub(crate) fn written_len(&self) -> usize {
        #[cfg(feature = "fs")]
        return self.objects.len();
        #[cfg(not(feature = "fs"))]
        0
    }

    pub(crate) fn is_empty(&self) -> bool {
        self.pending_len() + self.written_len() == 0
    }

    /// Return the label of `digest`, or `None` when it is not here.
    pub(crate) fn kind_hint(&self, digest: &[u8; DIGEST_SIZE]) -> Option<u8> {
        if let Some(entry) = self.pending.get(digest) {
            return Some(entry.kind_hint());
        }
        #[cfg(feature = "fs")]
        return self.objects.get(digest).map(|at| at.kind_hint);
        #[cfg(not(feature = "fs"))]
        None
    }

    pub(crate) fn digests(&self) -> impl Iterator<Item = &[u8; DIGEST_SIZE]> {
        let digests = self.pending.keys();
        #[cfg(feature = "fs")]
        let digests = digests.chain(self.objects.keys());
        digests
    }

    /// Add `entry`, which may not name a base, and first write the others when they fill a
    /// pack.
    ///
    /// An object that is already here under another label is added again. The index keeps
    /// the label that was added last.
    pub(crate) fn add(&mut self, entry: PackInputEntry) -> Result<()> {
        let size = entry.payload().len() as u64;
        if self.pending_bytes + size > self.target {
            self.write_pending()?;
        }
        self.pending_bytes += size;
        if let Some(old) = self.pending.insert(*entry.digest(), entry) {
            self.pending_bytes -= old.payload().len() as u64;
        }
        Ok(())
    }

    /// Write the objects in memory to a pack file. When this fails they stay in memory, and
    /// no file is left.
    #[cfg(feature = "fs")]
    pub(crate) fn write_pending(&mut self) -> Result<()> {
        let Some(files) = self.files.as_ref().filter(|_| !self.pending.is_empty()) else {
            return Ok(());
        };
        let mut path = files.prefix.clone().into_os_string();
        path.push(format!("{}.part", self.packs.len()));
        let path = PathBuf::from(path);
        let pack = match write_pack(&path, &self.pending, files) {
            Ok(pack) => pack,
            Err(err) => {
                let _ = unlink_retry(&path);
                return Err(err);
            }
        };
        for (row, kind_hint) in &pack.rows {
            let at = StagedAt {
                pack: self.packs.len(),
                offset: row.offset,
                kind_hint: *kind_hint,
            };
            self.objects.insert(row.digest, at);
        }
        self.packs.push(pack);
        self.pending.clear();
        self.pending_bytes = 0;
        Ok(())
    }

    #[cfg(not(feature = "fs"))]
    #[allow(clippy::unnecessary_wraps, clippy::unused_self)]
    const fn write_pending(&mut self) -> Result<()> {
        Ok(())
    }

    /// Write the last objects too when others are already in pack files.
    ///
    /// Call it before taking `index/seal.lock`, because writing takes time.
    pub(crate) fn finish(&mut self) -> Result<()> {
        if self.written_len() > 0 {
            self.write_pending()?;
        }
        Ok(())
    }

    /// Read `digest`, or return `None` when it is not here.
    pub(crate) fn read(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Option<Vec<u8>>> {
        if let Some(entry) = self.pending.get(digest) {
            return decompress_pack_payload_bounded(
                entry.encoding(),
                entry.plain_size(),
                entry.payload(),
                None,
                u64::MAX,
            )
            .map(Some);
        }
        #[cfg(feature = "fs")]
        if let Some(at) = self.objects.get(digest) {
            let file = RandomAccess::open_path(&self.packs[at.pack].path)?;
            let mut head = [0u8; ENTRY_HEADER_LEN];
            file.read_exact_at(at.offset, &mut head)?;
            let header = decode_pack_entry_header(&head, 0, None)?;
            // This process wrote the length, and the payload was in memory then.
            let mut payload = vec![0u8; header.payload_len as usize];
            file.read_exact_at(at.offset + ENTRY_HEADER_LEN as u64, &mut payload)?;
            return decompress_pack_payload_bounded(
                header.encoding,
                header.plain_size,
                &payload,
                None,
                u64::MAX,
            )
            .map(Some);
        }
        Ok(None)
    }

    /// Take the objects that are in memory, in the order of their digests.
    pub(crate) fn take_pending(&mut self) -> Vec<PackInputEntry> {
        self.pending_bytes = 0;
        std::mem::take(&mut self.pending).into_values().collect()
    }

    /// Put the objects of every pack file that has an object `is_unwanted` names back in
    /// memory, without those objects.
    #[cfg(feature = "fs")]
    pub(crate) fn withdraw(
        &mut self,
        policy: &StoragePolicy,
        is_unwanted: impl Fn(&[u8; DIGEST_SIZE]) -> bool,
    ) -> Result<()> {
        self.pending.retain(|digest, _| !is_unwanted(digest));
        for index in 0..self.packs.len() {
            let rows = &self.packs[index].rows;
            if !rows.iter().any(|(row, _)| is_unwanted(&row.digest)) {
                continue;
            }
            for (row, kind_hint) in std::mem::take(&mut self.packs[index].rows) {
                if is_unwanted(&row.digest) {
                    self.objects.remove(&row.digest);
                } else if self
                    .objects
                    .get(&row.digest)
                    .is_some_and(|at| at.pack == index)
                {
                    let plain = self.read(&row.digest)?.expect("object of a staged pack");
                    self.objects.remove(&row.digest);
                    let entry = encode_entry(policy, row.digest, &plain, kind_hint)?;
                    self.pending.entry(row.digest).or_insert(entry);
                }
            }
        }
        Ok(())
    }

    /// Without a file system there are no pack files, and the caller drops what it takes.
    #[cfg(not(feature = "fs"))]
    #[allow(clippy::unnecessary_wraps)]
    pub(crate) fn withdraw(
        &mut self,
        _policy: &StoragePolicy,
        is_unwanted: impl Fn(&[u8; DIGEST_SIZE]) -> bool,
    ) -> Result<()> {
        self.pending.retain(|digest, _| !is_unwanted(digest));
        Ok(())
    }

    /// Move the pack files into `objects/pack/` and write their indexes (caller holds
    /// `index/seal.lock`). The objects in memory stay where they are.
    ///
    /// The result is in the order in which the packs were written. When this fails, the
    /// packs that were already moved stay there.
    #[cfg_attr(
        not(feature = "fs"),
        allow(clippy::unnecessary_wraps, clippy::unused_self)
    )]
    pub(crate) fn publish_locked(
        &mut self,
        #[cfg_attr(not(feature = "fs"), allow(unused_variables))] engine: &ObjectEngine,
    ) -> Result<Vec<NewSealedPack>> {
        #[cfg_attr(not(feature = "fs"), allow(unused_mut))]
        let mut sealed = Vec::new();
        #[cfg(feature = "fs")]
        if let Some(local) = engine.local_tier() {
            // A pack that was withdrawn has no rows.
            for pack in self.packs.iter_mut().filter(|pack| !pack.rows.is_empty()) {
                let rows = std::mem::take(&mut pack.rows);
                let index_rows = rows.iter().map(|(row, _)| *row).collect();
                let index = build_idx_from_rows(index_rows, pack.digest, engine.algorithm())?;
                let stem = hex_encode(&pack.digest);
                local.place_file(&pack.path, &format!("objects/pack/{stem}.pack"), true)?;
                engine
                    .tier()
                    .put(&format!("objects/pack/{stem}.idx"), &index, true, None)?;
                sealed.push(NewSealedPack {
                    pack_name: format!("{stem}.pack"),
                    entries: rows,
                });
            }
            self.objects.clear();
        }
        Ok(sealed)
    }

    /// Forget every object and remove the pack files that were not published.
    pub(crate) fn clear(&mut self) {
        self.pending.clear();
        self.pending_bytes = 0;
        #[cfg(feature = "fs")]
        {
            self.objects.clear();
            for pack in self.packs.drain(..) {
                let _ = unlink_retry(&pack.path);
            }
        }
    }
}

impl Drop for PackStage {
    fn drop(&mut self) {
        self.clear();
    }
}

/// Write `entries` to the new file `path`.
#[cfg(feature = "fs")]
fn write_pack(
    path: &Path,
    entries: &BTreeMap<[u8; DIGEST_SIZE], PackInputEntry>,
    files: &PackFiles,
) -> Result<StagedPack> {
    let count = try_u32_count(entries.len(), "pack entry count")?;
    let mut hasher = StreamHasher::new(files.algorithm)?;
    // The directory is gone when someone deleted `index/`, which a store allows.
    let dir = path.parent().expect("a file in index/writers");
    io_at(fs::create_dir_all(dir), "create_dir_all", dir)?;
    let mut file = io_at(
        OpenOptions::new().create_new(true).write(true).open(path),
        "open_stage",
        path,
    )?;
    let mut written = 0u64;
    let mut buf = pack_header(0, count).to_vec();
    let mut rows = Vec::with_capacity(entries.len());
    for entry in entries.values() {
        rows.push((
            append_pack_record(&mut buf, written, entry),
            entry.kind_hint(),
        ));
        if buf.len() >= WRITE_BUFFER_LEN {
            hasher.update(&buf);
            io_at(file.write_all(&buf), "write_stage", path)?;
            written += buf.len() as u64;
            buf.clear();
        }
    }
    hasher.update(&buf);
    let digest = hasher.finalize();
    buf.extend_from_slice(&digest);
    io_at(file.write_all(&buf), "write_stage", path)?;
    sync_file(&file, files.durability)?;
    Ok(StagedPack {
        path: path.to_path_buf(),
        digest,
        rows,
    })
}
