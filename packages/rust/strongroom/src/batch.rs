//! Private-staging [`WriteBatch`] transaction handle over any [`Tier`](crate::Tier),
//! append-only `index/writers/<id>.roots` deduplication leases, `pack_target` rollover,
//! and `FastCDC` streaming ingestion (`spec/lifecycle.md`).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fmt;
#[cfg(feature = "fs")]
use std::fs::{self, File, OpenOptions};
#[cfg(feature = "fs")]
use std::io::Write;
use std::io::{Cursor, Read};
#[cfg(feature = "fs")]
use std::path::{Path, PathBuf};
use std::sync::Arc;

use livery_cbor::Value;
#[cfg(feature = "fs")]
use livery_os::{process_start_time, seal_readonly, sync_file, unlink_retry};
use sha2::{Digest as _, Sha256};

use crate::annotation::Annotation;
#[cfg(feature = "fs")]
use crate::chunkers::{
    DEFAULT_FASTCDC_AVG, DEFAULT_FASTCDC_MAX, DEFAULT_FASTCDC_MIN, FastCdcStream,
};
use crate::compact::roll_pack_batches;
use crate::compression::compress_with_bypass;
#[cfg(feature = "blake3")]
use crate::digest::Blake3OutboardState;
use crate::digest::{Algorithm, DIGEST_SIZE, Digest, hex_encode};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::merge::{MergeOptions, MergeResult, merge_trees_in_batch, merge_versions_in_batch};
use crate::midx::LOOSE_PACK_ID;
#[cfg(feature = "fs")]
use crate::objects::STREAM_CHUNK_SIZE;
use crate::objects::{KIND_HINT_BLOB, KIND_HINT_STRUCTURED, ObjectEngine, ObjectLocation};
use crate::pack::PackInputEntry;
use crate::prolly::{DEFAULT_BOUNDARY_MASK, MapKind};
use crate::prolly_map::{
    BlockStore, MapMutation, prolly_apply_mutations, prolly_build_from_sorted,
};
#[cfg(feature = "fs")]
use crate::recipe::{Recipe, RecipeSegment};
use crate::records::WriterLease;
use crate::refs::{RefCommitOptions, RefExpect, StagedRefOp, commit_batch_refs};
use crate::store::Store;
#[cfg(feature = "fs")]
use crate::tier::io_at;
use crate::tree::Tree;
use crate::version::Version;
#[cfg(feature = "fs")]
use crate::views::{CollectOptions, CollectedTree, collect_into_batch};

#[derive(Clone)]
struct StagedSmall {
    plain: Arc<[u8]>,
    kind_hint: u8,
}

enum StagedLooseData {
    #[cfg(feature = "fs")]
    TempFile(PathBuf),
    Memory(Vec<u8>),
}

struct StagedLoose {
    data: StagedLooseData,
    size: u64,
    kind_hint: u8,
    outboard: Option<Vec<u8>>,
}

enum RootsLog {
    #[cfg(feature = "fs")]
    File { path: PathBuf, file: File },
    Tier {
        key: String,
        buf: Vec<u8>,
        dirty: bool,
    },
}

/// Private-staging transaction handle for all object, tree, map, and ref mutations on a
/// [`Store`].
pub struct WriteBatch<'a> {
    store: &'a Store,
    batch_id: String,
    lease_rel: String,
    #[cfg(feature = "fs")]
    lease_path: Option<PathBuf>,
    roots_log: RootsLog,
    recorded_roots: HashSet<[u8; DIGEST_SIZE]>,
    staged_small: BTreeMap<[u8; DIGEST_SIZE], StagedSmall>,
    dedup_small_fallback: HashMap<[u8; DIGEST_SIZE], StagedSmall>,
    staged_loose: BTreeMap<[u8; DIGEST_SIZE], StagedLoose>,
    staged_refs: BTreeMap<String, StagedRefOp>,
    #[cfg(feature = "fs")]
    stage_seq: u64,
    finished: bool,
}

impl fmt::Debug for WriteBatch<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("WriteBatch")
            .field("batch_id", &self.batch_id)
            .field("staged_small_len", &self.staged_small.len())
            .field("staged_loose_len", &self.staged_loose.len())
            .field("staged_refs_len", &self.staged_refs.len())
            .field("finished", &self.finished)
            .finish_non_exhaustive()
    }
}

impl<'a> WriteBatch<'a> {
    pub(crate) fn new(store: &'a Store) -> Result<Self> {
        let engine = store.engine();
        let batch_id = engine.random_hex_id(16);
        let lease_rel = format!("index/writers/{batch_id}.cbor");
        let roots_rel = format!("index/writers/{batch_id}.roots");

        #[cfg(feature = "fs")]
        let (pid, proc_start) = {
            let p = std::process::id();
            (u64::from(p), process_start_time(p))
        };
        #[cfg(not(feature = "fs"))]
        let (pid, proc_start) = (1u64, None);

        let lease = WriterLease::new(
            &batch_id,
            pid,
            engine.now_ns(),
            engine.random_hex_id(8),
            proc_start,
        )?;

        #[cfg(feature = "fs")]
        if let Some(lt) = engine.local_tier() {
            let writers_dir = lt.root().join("index").join("writers");
            io_at(
                fs::create_dir_all(&writers_dir),
                "create_dir_all",
                &writers_dir,
            )?;
            let lease_path = writers_dir.join(format!("{batch_id}.cbor"));
            let roots_path = writers_dir.join(format!("{batch_id}.roots"));
            engine
                .tier()
                .put(&lease_rel, &lease.encode(), false, None)?;
            let roots_file = io_at(
                OpenOptions::new()
                    .create_new(true)
                    .write(true)
                    .open(&roots_path),
                "open_writer_roots",
                &roots_path,
            )?;
            return Ok(Self {
                store,
                batch_id,
                lease_rel,
                lease_path: Some(lease_path),
                roots_log: RootsLog::File {
                    path: roots_path,
                    file: roots_file,
                },
                recorded_roots: HashSet::new(),
                staged_small: BTreeMap::new(),
                dedup_small_fallback: HashMap::new(),
                staged_loose: BTreeMap::new(),
                staged_refs: BTreeMap::new(),
                stage_seq: 0,
                finished: false,
            });
        }

        engine
            .tier()
            .put(&lease_rel, &lease.encode(), false, None)?;
        Ok(Self {
            store,
            batch_id,
            lease_rel,
            #[cfg(feature = "fs")]
            lease_path: None,
            roots_log: RootsLog::Tier {
                key: roots_rel,
                buf: Vec::new(),
                dirty: false,
            },
            recorded_roots: HashSet::new(),
            staged_small: BTreeMap::new(),
            dedup_small_fallback: HashMap::new(),
            staged_loose: BTreeMap::new(),
            staged_refs: BTreeMap::new(),
            #[cfg(feature = "fs")]
            stage_seq: 0,
            finished: false,
        })
    }

    #[inline]
    pub(crate) fn store(&self) -> &'a Store {
        self.store
    }

    #[inline]
    pub(crate) fn engine(&self) -> &Arc<ObjectEngine> {
        self.store.engine()
    }

    #[inline]
    pub(crate) fn staged_refs(&self) -> &BTreeMap<String, StagedRefOp> {
        &self.staged_refs
    }

    fn check_digest_algorithm(&self, digest: Digest, ctx: &str) -> Result<[u8; DIGEST_SIZE]> {
        if digest.algorithm() != self.engine().algorithm() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidDigest,
                format!(
                    "{ctx} digest algorithm {} does not match store algorithm {}",
                    digest.algorithm(),
                    self.engine().algorithm()
                ),
            ));
        }
        Ok(*digest.as_bytes())
    }

    /// Record `digest` in `index/writers/<id>.roots` if not already recorded.
    pub(crate) fn record_root_raw(&mut self, digest: [u8; DIGEST_SIZE]) -> Result<()> {
        if self.recorded_roots.insert(digest) {
            match &mut self.roots_log {
                #[cfg(feature = "fs")]
                RootsLog::File { path, file } => {
                    io_at(file.write_all(&digest), "write_writer_roots", path)?;
                }
                RootsLog::Tier { buf, dirty, .. } => {
                    buf.extend_from_slice(&digest);
                    *dirty = true;
                }
            }
        }
        Ok(())
    }

    fn flush_roots_log(&mut self) -> Result<()> {
        let engine = Arc::clone(self.engine());
        match &mut self.roots_log {
            #[cfg(feature = "fs")]
            RootsLog::File { file, .. } => {
                sync_file(file, engine.durability().to_os_durability())?;
            }
            RootsLog::Tier { key, buf, dirty } => {
                if *dirty {
                    engine.tier().put(key, buf, false, None)?;
                    *dirty = false;
                }
            }
        }
        Ok(())
    }

    /// Record `digest` in `.roots`, make it visible to other handles, and fence against any in-flight
    /// `sweep()` or `compact()` holding `index/seal.lock`, returning `Ok(true)` only if
    /// `digest` is still physically present in the local store.
    pub(crate) fn record_and_verify_existing_local(
        &mut self,
        digest: [u8; DIGEST_SIZE],
    ) -> Result<bool> {
        if self.staged_small.contains_key(&digest)
            || self.staged_loose.contains_key(&digest)
            || self.dedup_small_fallback.contains_key(&digest)
        {
            return Ok(true);
        }
        self.record_root_raw(digest)?;
        // A root in the log file is visible to every sweep once it is written. Syncing it
        // would only matter after a power loss, which ends this batch too.
        if matches!(self.roots_log, RootsLog::Tier { .. }) {
            self.flush_roots_log()?;
        }
        let guard = self.engine().acquire_seal_lock()?;
        let st = self.engine().stat_raw(&digest);
        let present = match st.location() {
            ObjectLocation::Packed => true,
            ObjectLocation::Loose => {
                #[cfg(feature = "fs")]
                if let Some(lt) = self.engine().local_tier() {
                    let loose_p = self.engine().loose_path_in(lt, &digest);
                    let ok = fs::metadata(&loose_p).is_ok_and(|meta| {
                        self.engine().is_verified_loose(&digest, meta.len())
                            || self.engine().file_matches_digest(&loose_p, &digest)
                    });
                    guard.release();
                    return Ok(ok);
                }
                self.engine().loose_exists(&digest)
            }
            ObjectLocation::Absent | ObjectLocation::Erased => false,
        };
        guard.release();
        Ok(present)
    }

    /// Record every object that a staged structured object names and that is already stored,
    /// so that a sweep during this batch keeps it.
    ///
    /// The commit checks that they are still there. An object that is absent now is left
    /// alone: a store may hold a tree without all of its files.
    fn protect_children(&mut self, digest: &[u8; DIGEST_SIZE], data: &[u8]) -> Result<()> {
        let engine = Arc::clone(self.engine());
        for child in crate::bundle::structured_children(&engine, digest, data)? {
            if !self.recorded_roots.contains(&child)
                && !self.is_privately_staged(&child)
                && engine.has_local(&child)
            {
                self.record_root_raw(child)?;
            }
        }
        Ok(())
    }

    /// Whether `digest` is stored as a blob and must be stored again as a structured object.
    fn needs_relabel(&self, digest: &[u8; DIGEST_SIZE], kind_hint: u8) -> bool {
        kind_hint == KIND_HINT_STRUCTURED && self.engine().is_labelled_blob(digest)
    }

    /// Refuse the commit when a recorded object is gone (caller holds `index/seal.lock`).
    ///
    /// A sweep that had already read the roots files when this batch recorded the object
    /// does not know about it and deletes it. That sweep is over once this batch has the
    /// lock, and a later one sees the record.
    fn check_roots_locked(&self) -> Result<()> {
        if let Some(gone) = self.engine().first_absent_locked(&self.recorded_roots) {
            return Err(StoreError::MissingObject {
                message: format!(
                    "object {} was removed while this batch was open; stage it again",
                    hex_encode(gone)
                ),
            });
        }
        match self
            .engine()
            .first_gone_below_locked(&self.recorded_roots)?
        {
            None => Ok(()),
            Some(gone) => Err(StoreError::MissingObject {
                message: format!(
                    "this batch names an object that nothing kept, and a sweep removed {} \
                     below it; stage or fetch that again",
                    hex_encode(&gone)
                ),
            }),
        }
    }

    /// Read an object visible to this batch (checking private staged buffers/files first,
    /// then falling back to the committed [`Store`]).
    pub(crate) fn get_visible(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Vec<u8>> {
        if let Some(small) = self.staged_small.get(digest) {
            return Ok(small.plain.to_vec());
        }
        if let Some(small) = self.dedup_small_fallback.get(digest) {
            return Ok(small.plain.to_vec());
        }
        if let Some(loose) = self.staged_loose.get(digest) {
            return match &loose.data {
                #[cfg(feature = "fs")]
                StagedLooseData::TempFile(p) => Ok(livery_os::read_bytes_retry(p)?),
                StagedLooseData::Memory(buf) => Ok(buf.clone()),
            };
        }
        self.engine().get(digest, None)
    }

    pub(crate) fn has_visible(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        self.staged_small.contains_key(digest)
            || self.dedup_small_fallback.contains_key(digest)
            || self.staged_loose.contains_key(digest)
            || self.engine().has_local(digest)
    }

    pub(crate) fn is_privately_staged(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        self.staged_small.contains_key(digest) || self.staged_loose.contains_key(digest)
    }

    /// Stage `data` (`expected` checked when `Some`) using the explicit `kind_hint`
    /// supplied by the caller (never guessing structure from raw blob bytes).
    pub(crate) fn put_raw(
        &mut self,
        data: &[u8],
        expected: Option<&[u8; DIGEST_SIZE]>,
        kind_hint: u8,
    ) -> Result<[u8; DIGEST_SIZE]> {
        let digest = self.engine().digest_of(data)?;
        if let Some(exp) = expected
            && &digest != exp
        {
            return Err(StoreError::Integrity {
                message: format!(
                    "put bytes digest {} does not match expected {}",
                    hex_encode(&digest),
                    hex_encode(exp)
                ),
            });
        }
        if self.engine().is_erased(&digest) {
            return Err(StoreError::ErasedObject {
                message: format!("object {} is erased", hex_encode(&digest)),
            });
        }

        if kind_hint == KIND_HINT_STRUCTURED {
            self.protect_children(&digest, data)?;
        }

        if (data.len() as u64) <= self.engine().policy().pack_threshold() {
            if let Some(existing) = self.staged_small.get_mut(&digest) {
                if kind_hint == KIND_HINT_STRUCTURED {
                    existing.kind_hint = KIND_HINT_STRUCTURED;
                }
                return Ok(digest);
            }
            if let Some(existing) = self.dedup_small_fallback.get_mut(&digest) {
                if kind_hint == KIND_HINT_STRUCTURED {
                    existing.kind_hint = KIND_HINT_STRUCTURED;
                }
                return Ok(digest);
            }
            if self.engine().has_local(&digest) {
                self.record_root_raw(digest)?;
                self.dedup_small_fallback.insert(
                    digest,
                    StagedSmall {
                        plain: Arc::<[u8]>::from(data),
                        kind_hint,
                    },
                );
                return Ok(digest);
            }
            self.staged_small.insert(
                digest,
                StagedSmall {
                    plain: Arc::<[u8]>::from(data),
                    kind_hint,
                },
            );
            return Ok(digest);
        }

        let mut cursor = Cursor::new(data);
        let (d, _) = self.put_unchunked_stream(&mut cursor, expected, kind_hint)?;
        Ok(*d.as_bytes())
    }

    #[cfg(feature = "fs")]
    fn next_stage_path(&mut self, root: &Path) -> PathBuf {
        let seq = self.stage_seq;
        self.stage_seq += 1;
        root.join("index")
            .join("writers")
            .join(format!(".stage-{}-{seq}.part", self.batch_id))
    }

    pub(crate) fn put_unchunked_stream(
        &mut self,
        reader: &mut dyn Read,
        expected: Option<&[u8; DIGEST_SIZE]>,
        kind_hint: u8,
    ) -> Result<(Digest, u64)> {
        let threshold =
            usize::try_from(self.engine().policy().pack_threshold()).unwrap_or(usize::MAX - 1);
        let limit = threshold.saturating_add(1);
        let mut head = Vec::with_capacity(limit.min(64 * 1024));
        let mut scratch = vec![0u8; 64 * 1024];
        while head.len() < limit {
            let want = (limit - head.len()).min(scratch.len());
            let n = reader.read(&mut scratch[..want]).map_err(|err| {
                #[cfg(feature = "fs")]
                if let Some(lt) = self.engine().local_tier() {
                    return StoreError::io("read_stream", lt.root(), err);
                }
                StoreError::Store {
                    message: format!("read_stream failed: {err}"),
                }
            })?;
            if n == 0 {
                break;
            }
            head.extend_from_slice(&scratch[..n]);
        }

        if head.len() <= threshold {
            let raw_d = self.put_raw(&head, expected, kind_hint)?;
            return Ok((self.engine().wrap_digest(raw_d), head.len() as u64));
        }

        #[cfg(feature = "fs")]
        if let Some(lt_root) = self.engine().local_tier().map(|lt| lt.root().to_path_buf()) {
            return self.put_unchunked_stream_local(reader, head, expected, kind_hint, &lt_root);
        }

        self.put_unchunked_stream_memory(reader, head, expected, kind_hint)
    }

    #[cfg(feature = "fs")]
    fn put_unchunked_stream_local(
        &mut self,
        reader: &mut dyn Read,
        mut head: Vec<u8>,
        expected: Option<&[u8; DIGEST_SIZE]>,
        kind_hint: u8,
        lt_root: &Path,
    ) -> Result<(Digest, u64)> {
        let stage_path = self.next_stage_path(lt_root);
        let res = (|| -> Result<([u8; DIGEST_SIZE], u64, Option<Vec<u8>>)> {
            let mut stage_file = io_at(
                OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .open(&stage_path),
                "open_stage",
                &stage_path,
            )?;

            let mut primary_sha =
                (self.engine().algorithm() == Algorithm::Sha256).then(Sha256::new);
            #[cfg(feature = "blake3")]
            let mut b3_state =
                (self.engine().algorithm() == Algorithm::Blake3).then(Blake3OutboardState::new);

            let mut total_size = head.len() as u64;
            if let Some(ref mut h) = primary_sha {
                h.update(&head);
            }
            #[cfg(feature = "blake3")]
            if let Some(ref mut b3) = b3_state {
                b3.update(&head);
            }
            io_at(stage_file.write_all(&head), "write_stage", &stage_path)?;
            head.clear();

            let mut stream_buf = vec![0u8; STREAM_CHUNK_SIZE];
            loop {
                let n = io_at(reader.read(&mut stream_buf), "read_stream", lt_root)?;
                if n == 0 {
                    break;
                }
                let slice = &stream_buf[..n];
                if let Some(ref mut h) = primary_sha {
                    h.update(slice);
                }
                #[cfg(feature = "blake3")]
                if let Some(ref mut b3) = b3_state {
                    b3.update(slice);
                }
                io_at(stage_file.write_all(slice), "write_stage", &stage_path)?;
                total_size += n as u64;
            }
            sync_file(&stage_file, self.engine().durability().to_os_durability())?;
            drop(stage_file);

            let (digest, outboard): ([u8; DIGEST_SIZE], Option<Vec<u8>>) =
                if let Some(h) = primary_sha {
                    (h.finalize().into(), None)
                } else {
                    #[cfg(feature = "blake3")]
                    {
                        let (d, ob) = b3_state.expect("blake3 state").finalize();
                        (d, Some(ob))
                    }
                    #[cfg(not(feature = "blake3"))]
                    {
                        return Err(StoreError::format(
                            FormatErrorKind::UnknownAlgorithm,
                            "blake3 support is disabled in this build",
                        ));
                    }
                };
            Ok((digest, total_size, outboard))
        })();

        let (digest, total_size, outboard) = match res {
            Ok(v) => v,
            Err(err) => {
                let _ = unlink_retry(&stage_path);
                return Err(err);
            }
        };

        if let Some(exp) = expected
            && &digest != exp
        {
            let _ = unlink_retry(&stage_path);
            return Err(StoreError::Integrity {
                message: format!(
                    "stream digest {} does not match expected {}",
                    hex_encode(&digest),
                    hex_encode(exp)
                ),
            });
        }
        if self.engine().is_erased(&digest) {
            let _ = unlink_retry(&stage_path);
            return Err(StoreError::ErasedObject {
                message: format!("object {} is erased", hex_encode(&digest)),
            });
        }
        if let Some(existing) = self.staged_loose.get_mut(&digest) {
            if kind_hint == KIND_HINT_STRUCTURED {
                existing.kind_hint = KIND_HINT_STRUCTURED;
            }
            let _ = unlink_retry(&stage_path);
            return Ok((self.engine().wrap_digest(digest), total_size));
        }
        let loose_corrupt = self.engine().local_tier().is_some_and(|lt| {
            let lp = self.engine().loose_path_in(lt, &digest);
            lp.is_file() && !self.engine().file_matches_digest(&lp, &digest)
        });
        if !loose_corrupt
            && !self.needs_relabel(&digest, kind_hint)
            && self.record_and_verify_existing_local(digest)?
        {
            let _ = unlink_retry(&stage_path);
            return Ok((self.engine().wrap_digest(digest), total_size));
        }

        self.staged_loose.insert(
            digest,
            StagedLoose {
                data: StagedLooseData::TempFile(stage_path),
                size: total_size,
                kind_hint,
                outboard,
            },
        );
        Ok((self.engine().wrap_digest(digest), total_size))
    }

    fn put_unchunked_stream_memory(
        &mut self,
        reader: &mut dyn Read,
        mut buf: Vec<u8>,
        expected: Option<&[u8; DIGEST_SIZE]>,
        kind_hint: u8,
    ) -> Result<(Digest, u64)> {
        let mut chunk = vec![0u8; 64 * 1024];
        loop {
            let n = reader.read(&mut chunk).map_err(|err| StoreError::Store {
                message: format!("read_stream failed: {err}"),
            })?;
            if n == 0 {
                break;
            }
            buf.extend_from_slice(&chunk[..n]);
        }
        let total_size = buf.len() as u64;
        let (digest, outboard): ([u8; DIGEST_SIZE], Option<Vec<u8>>) =
            match self.engine().algorithm() {
                Algorithm::Sha256 => {
                    let mut h = Sha256::new();
                    h.update(&buf);
                    (h.finalize().into(), None)
                }
                Algorithm::Blake3 => {
                    #[cfg(feature = "blake3")]
                    {
                        let mut b3 = Blake3OutboardState::new();
                        b3.update(&buf);
                        let (d, ob) = b3.finalize();
                        (d, Some(ob))
                    }
                    #[cfg(not(feature = "blake3"))]
                    {
                        return Err(StoreError::format(
                            FormatErrorKind::UnknownAlgorithm,
                            "blake3 support is disabled in this build",
                        ));
                    }
                }
            };

        if let Some(exp) = expected
            && &digest != exp
        {
            return Err(StoreError::Integrity {
                message: format!(
                    "stream digest {} does not match expected {}",
                    hex_encode(&digest),
                    hex_encode(exp)
                ),
            });
        }
        if self.engine().is_erased(&digest) {
            return Err(StoreError::ErasedObject {
                message: format!("object {} is erased", hex_encode(&digest)),
            });
        }
        if let Some(existing) = self.staged_loose.get_mut(&digest) {
            existing.kind_hint = existing.kind_hint.max(kind_hint);
            return Ok((self.engine().wrap_digest(digest), total_size));
        }
        if !self.needs_relabel(&digest, kind_hint)
            && self.record_and_verify_existing_local(digest)?
        {
            return Ok((self.engine().wrap_digest(digest), total_size));
        }
        self.staged_loose.insert(
            digest,
            StagedLoose {
                data: StagedLooseData::Memory(buf),
                size: total_size,
                kind_hint,
                outboard,
            },
        );
        Ok((self.engine().wrap_digest(digest), total_size))
    }

    /// Stream `reader` through normalized FastCDC into an `SRR1` [`Recipe`].
    #[cfg(feature = "fs")]
    pub(crate) fn put_chunked_stream(
        &mut self,
        reader: &mut dyn Read,
        min_size: usize,
        avg_size: usize,
        max_size: usize,
    ) -> Result<(Digest, Recipe)> {
        let mut segments = Vec::new();
        let mut total = 0u64;
        let chunker = FastCdcStream::new(reader, min_size, avg_size, max_size, STREAM_CHUNK_SIZE)?;
        for chunk_res in chunker {
            let chunk = chunk_res?;
            let chunk_digest = self.put_raw(&chunk, None, KIND_HINT_BLOB)?;
            let sz = chunk.len() as u64;
            segments.push(RecipeSegment::chunk(chunk_digest, sz)?);
            total = total.saturating_add(sz);
        }
        if segments.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::EmptyRecipe,
                "cannot build chunked SRR1 recipe from an empty stream",
            ));
        }
        let recipe = Recipe::new(total, segments, Some("fastcdc".to_owned()))?;
        let recipe_digest = self.put_raw(&recipe.encode(), None, KIND_HINT_STRUCTURED)?;
        Ok((self.engine().wrap_digest(recipe_digest), recipe))
    }

    /// Ingest a disk file with known `known_size` respecting optional `chunk_threshold`,
    /// returning `(digest, logical_size, is_chunked_recipe)` (`#[cfg(feature = "fs")]`).
    #[cfg(feature = "fs")]
    pub(crate) fn put_file_with_chunking(
        &mut self,
        path: &Path,
        known_size: u64,
        chunk_threshold: Option<u64>,
    ) -> Result<(Digest, u64, bool)> {
        let mut file = livery_os::open_readonly_shared(path)?;
        if let Some(ct) = chunk_threshold
            && known_size >= ct
            && known_size > 0
        {
            let (d, recipe) = self.put_chunked_stream(
                &mut file,
                DEFAULT_FASTCDC_MIN,
                DEFAULT_FASTCDC_AVG,
                DEFAULT_FASTCDC_MAX,
            )?;
            return Ok((d, recipe.total_size(), true));
        }
        let (d, sz) = self.put_unchunked_stream(&mut file, None, KIND_HINT_BLOB)?;
        Ok((d, sz, false))
    }

    /// Stage an in-memory raw blob slice (`KIND_HINT_BLOB`) and return its content
    /// [`Digest`].
    pub fn put(&mut self, data: &[u8]) -> Result<Digest> {
        let raw = self.put_raw(data, None, KIND_HINT_BLOB)?;
        Ok(self.engine().wrap_digest(raw))
    }

    /// Stage a validated Strongroom structured CBOR payload (`SRT1`, `SRP1`, `SRV1`,
    /// `SRR1`, `SRA1`) with [`KIND_HINT_STRUCTURED`] (`1`) and return its [`Digest`].
    pub fn put_structured(&mut self, data: &[u8]) -> Result<Digest> {
        crate::bundle::validate_structured_strict(data)?;
        let raw = self.put_raw(data, None, KIND_HINT_STRUCTURED)?;
        Ok(self.engine().wrap_digest(raw))
    }

    /// Encode and stage a flat directory [`Tree`] (`SRT1`) with [`KIND_HINT_STRUCTURED`].
    pub fn put_tree(&mut self, tree: &Tree) -> Result<Digest> {
        let raw = self.put_raw(&tree.encode()?, None, KIND_HINT_STRUCTURED)?;
        Ok(self.engine().wrap_digest(raw))
    }

    /// Encode and stage a [`Version`] (`SRV1`) with [`KIND_HINT_STRUCTURED`].
    pub fn put_version(&mut self, version: &Version) -> Result<Digest> {
        let raw = self.put_raw(&version.encode()?, None, KIND_HINT_STRUCTURED)?;
        Ok(self.engine().wrap_digest(raw))
    }

    /// Encode and stage an [`Annotation`] (`SRA1`) with [`KIND_HINT_STRUCTURED`].
    pub fn put_annotation(&mut self, annotation: &Annotation) -> Result<Digest> {
        let raw = self.put_raw(&annotation.encode()?, None, KIND_HINT_STRUCTURED)?;
        Ok(self.engine().wrap_digest(raw))
    }

    #[cfg(all(test, feature = "fs"))]
    pub(crate) fn put_recipe(&mut self, recipe: &Recipe) -> Result<Digest> {
        let raw = self.put_raw(&recipe.encode(), None, KIND_HINT_STRUCTURED)?;
        Ok(self.engine().wrap_digest(raw))
    }

    /// Stream `reader` into private staging as a raw blob (`KIND_HINT_BLOB`) and return its
    /// content [`Digest`].
    pub fn put_reader(&mut self, reader: &mut dyn Read) -> Result<Digest> {
        let (digest, _) = self.put_unchunked_stream(reader, None, KIND_HINT_BLOB)?;
        Ok(digest)
    }

    /// Stream the file at `path` into private staging as a raw blob and return its content
    /// [`Digest`] (`#[cfg(feature = "fs")]`).
    #[cfg(feature = "fs")]
    pub fn put_file(&mut self, path: impl AsRef<Path>) -> Result<Digest> {
        let p = path.as_ref();
        let mut file = livery_os::open_readonly_shared(p)?;
        self.put_reader(&mut file)
    }

    /// Walk `path`, ingesting new and modified files into this batch and returning the
    /// resulting [`CollectedTree`] (`#[cfg(feature = "fs")]`).
    ///
    /// # Errors
    ///
    /// Fails with [`FormatErrorKind::InvalidName`] when the directory has a name that the
    /// profile ([`CollectOptions::profile`]) cannot store, such as `aux.c` or `what?.md` under
    /// [`Profile::Portable`](crate::Profile::Portable). The message lists the paths.
    /// [`CollectOptions::skip_unstorable`] leaves such files out and reports them in
    /// [`CollectedTree::quarantined`]. A [`WalkFilter`](crate::WalkFilter) that ignores or
    /// quarantines a path decides about it first.
    ///
    /// Fails with [`StoreError::MissingObject`] when `path` is a view of some paths only and
    /// its tree is no longer stored, because the entries that it leaves out are in that tree.
    #[cfg(feature = "fs")]
    pub fn collect(
        &mut self,
        path: impl AsRef<Path>,
        opts: &mut CollectOptions<'_>,
    ) -> Result<CollectedTree> {
        collect_into_batch(self, path.as_ref(), opts)
    }

    /// Build a canonical `SRP1` sorted map of `map_kind` from `(key, value)` pairs into
    /// this batch and return its root [`Digest`].
    pub fn build_map<K, I>(&mut self, map_kind: MapKind, entries: I) -> Result<Digest>
    where
        K: AsRef<[u8]>,
        I: IntoIterator<Item = (K, Value)>,
    {
        let mut sorted: Vec<(Vec<u8>, Value)> = entries
            .into_iter()
            .map(|(k, v)| (k.as_ref().to_vec(), v))
            .collect();
        sorted.sort_by(|a, b| a.0.cmp(&b.0));
        for win in sorted.windows(2) {
            if win[0].0 == win[1].0 {
                return Err(StoreError::format(
                    FormatErrorKind::DuplicateEntry,
                    "duplicate key passed to WriteBatch::build_map",
                ));
            }
        }
        let mut bs = BatchBlockStore::new(self);
        let root_raw = prolly_build_from_sorted(&mut bs, map_kind, sorted, DEFAULT_BOUNDARY_MASK)?;
        Ok(self.engine().wrap_digest(root_raw))
    }

    /// Apply `mutations` in `O(k log N)` against an existing `SRP1` map `root` (or build
    /// from empty when `root` is `None`) into this batch and return the new root
    /// [`Digest`].
    pub fn edit_map(
        &mut self,
        root: Option<Digest>,
        map_kind: MapKind,
        mutations: &[MapMutation],
    ) -> Result<Digest> {
        let raw_root = match root {
            Some(d) => {
                let r = self.check_digest_algorithm(d, "edit_map root")?;
                if !self.record_and_verify_existing_local(r)? {
                    return Err(StoreError::MissingObject {
                        message: format!("map root {} is absent", hex_encode(&r)),
                    });
                }
                Some(r)
            }
            None => None,
        };
        let mut bs = BatchBlockStore::new(self);
        let new_raw = prolly_apply_mutations(
            &mut bs,
            raw_root.as_ref(),
            map_kind,
            mutations,
            DEFAULT_BOUNDARY_MASK,
        )?;
        Ok(self.engine().wrap_digest(new_raw))
    }

    /// Perform a conflict-preserving algebraic 3-way merge of directory trees inside this
    /// batch and return the resulting [`MergeResult`].
    pub fn merge_trees(
        &mut self,
        base_tree: Option<Digest>,
        ours_tree: Digest,
        theirs_tree: Digest,
        options: &MergeOptions,
    ) -> Result<MergeResult> {
        let base_raw = match base_tree {
            Some(d) => Some(self.check_digest_algorithm(d, "merge_trees base_tree")?),
            None => None,
        };
        let ours_raw = self.check_digest_algorithm(ours_tree, "merge_trees ours_tree")?;
        let theirs_raw = self.check_digest_algorithm(theirs_tree, "merge_trees theirs_tree")?;
        merge_trees_in_batch(
            self,
            base_raw.as_ref(),
            &ours_raw,
            &theirs_raw,
            options.text_merge,
        )
    }

    /// Merge two `SRV1` versions using [`Store::merge_base`] and 3-way tree merging inside
    /// this batch, returning the resulting [`MergeResult`].
    pub fn merge_versions(
        &mut self,
        ours_version: Digest,
        theirs_version: Digest,
        options: &MergeOptions,
    ) -> Result<MergeResult> {
        let ours_raw = self.check_digest_algorithm(ours_version, "merge_versions ours_version")?;
        let theirs_raw =
            self.check_digest_algorithm(theirs_version, "merge_versions theirs_version")?;
        merge_versions_in_batch(self, &ours_raw, &theirs_raw, options.text_merge)
    }

    /// Queue a ref assignment `(key -> (target, meta))` guarded by compare-and-swap
    /// precondition `expect`, to be published atomically by [`WriteBatch::commit_refs`].
    pub fn set_ref(
        &mut self,
        key: impl Into<String>,
        target: Digest,
        meta: BTreeMap<String, Value>,
        expect: RefExpect,
    ) -> Result<()> {
        let key_s = key.into();
        crate::prolly::validate_ref_key(key_s.as_bytes())?;
        for mk in meta.keys() {
            if mk.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidKey,
                    "ref metadata key must not be empty",
                ));
            }
        }
        let raw_target = self.check_digest_algorithm(target, "set_ref target")?;
        if !self.staged_small.contains_key(&raw_target)
            && !self.staged_loose.contains_key(&raw_target)
            && !self.dedup_small_fallback.contains_key(&raw_target)
        {
            self.record_root_raw(raw_target)?;
        }
        self.check_ref_expect_alg(&expect)?;
        self.staged_refs.insert(
            key_s,
            StagedRefOp::Set {
                target: raw_target,
                meta,
                expect,
            },
        );
        Ok(())
    }

    /// Queue a ref deletion on `key` guarded by `expect`, to be published atomically by
    /// [`WriteBatch::commit_refs`].
    pub fn remove_ref(&mut self, key: impl Into<String>, expect: RefExpect) -> Result<()> {
        let key_s = key.into();
        crate::prolly::validate_ref_key(key_s.as_bytes())?;
        self.check_ref_expect_alg(&expect)?;
        self.staged_refs
            .insert(key_s, StagedRefOp::Remove { expect });
        Ok(())
    }

    /// Queue conflict resolution on `key` setting it cleanly to `(target, meta)`, failing
    /// with [`StoreError::RefConflict`] during [`WriteBatch::commit_refs`] if `key` is not
    /// currently in conflict (`len >= 2`).
    pub fn resolve_ref(
        &mut self,
        key: impl Into<String>,
        target: Digest,
        meta: BTreeMap<String, Value>,
    ) -> Result<()> {
        let key_s = key.into();
        crate::prolly::validate_ref_key(key_s.as_bytes())?;
        for mk in meta.keys() {
            if mk.is_empty() {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidKey,
                    "ref metadata key must not be empty",
                ));
            }
        }
        let raw_target = self.check_digest_algorithm(target, "resolve_ref target")?;
        if !self.staged_small.contains_key(&raw_target)
            && !self.staged_loose.contains_key(&raw_target)
            && !self.dedup_small_fallback.contains_key(&raw_target)
        {
            self.record_root_raw(raw_target)?;
        }
        self.staged_refs.insert(
            key_s,
            StagedRefOp::Resolve {
                target: raw_target,
                meta,
            },
        );
        Ok(())
    }

    fn check_ref_expect_alg(&self, expect: &RefExpect) -> Result<()> {
        match expect {
            RefExpect::Any | RefExpect::Absent => Ok(()),
            RefExpect::Target(d) => {
                let _ = self.check_digest_algorithm(*d, "RefExpect::Target")?;
                Ok(())
            }
            RefExpect::Exact { target, meta } => {
                let _ = self.check_digest_algorithm(*target, "RefExpect::Exact")?;
                for mk in meta.keys() {
                    if mk.is_empty() {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidKey,
                            "RefExpect::Exact metadata key must not be empty",
                        ));
                    }
                }
                Ok(())
            }
        }
    }

    /// Durably flush `.roots`, acquire `index/seal.lock`, enforce tombstones across all
    /// staged loose and small objects, publish loose files and `policy.pack_target()`-rolled
    /// `.pack`/`.idx` files, and update `index/midx` + `index/dag`.
    pub(crate) fn seal_staged_objects(&mut self) -> Result<Vec<String>> {
        let engine = Arc::clone(self.engine());
        self.flush_roots_log()?;

        let loose_drained: Vec<([u8; DIGEST_SIZE], StagedLoose)> =
            std::mem::take(&mut self.staged_loose).into_iter().collect();
        let small_drained = std::mem::take(&mut self.staged_small);
        let fallback_drained = std::mem::take(&mut self.dedup_small_fallback);

        if loose_drained.is_empty() && small_drained.is_empty() && fallback_drained.is_empty() {
            if !self.recorded_roots.is_empty() {
                let guard = engine.acquire_seal_lock()?;
                let res = self.check_roots_locked();
                guard.release();
                res?;
            }
            return Ok(Vec::new());
        }

        let guard = engine.acquire_seal_lock()?;
        let res = (|| -> Result<Vec<String>> {
            // 1. Pre-check tombstones under `index/seal.lock` BEFORE writing any file to
            // `objects/` so an `erase()` that ran while this batch was open cannot have its
            // erased bytes resurrected on disk!
            for digest in loose_drained
                .iter()
                .map(|(d, _)| d)
                .chain(small_drained.keys())
                .chain(fallback_drained.keys())
            {
                if engine.is_erased(digest) {
                    #[cfg(feature = "fs")]
                    for (_, rem) in &loose_drained {
                        if let StagedLooseData::TempFile(ref p) = rem.data {
                            let _ = unlink_retry(p);
                        }
                    }
                    return Err(StoreError::ErasedObject {
                        message: format!("cannot commit erased object {}", hex_encode(digest)),
                    });
                }
            }

            // 2. Publish staged loose objects under `index/seal.lock`.
            let mut new_versions: Vec<([u8; DIGEST_SIZE], Version)> = Vec::new();
            let mut published_loose: Vec<([u8; DIGEST_SIZE], u64, u8)> =
                Vec::with_capacity(loose_drained.len());

            for (digest, item) in loose_drained {
                let loose_key = engine.loose_key(&digest);
                match item.data {
                    #[cfg(feature = "fs")]
                    StagedLooseData::TempFile(temp_path) => {
                        let lt = engine.local_tier().expect("TempFile requires LocalTier");
                        let loose_path = engine.loose_path_in(lt, &digest);
                        let replace_corrupt = loose_path.is_file()
                            && (fs::metadata(&loose_path).map(|m| m.len()).unwrap_or(0)
                                != item.size
                                || !engine.file_matches_digest(&loose_path, &digest));
                        if replace_corrupt {
                            livery_os::remove_sealed_all(&loose_path)?;
                        }
                        if let Err(err) = lt.place_file(&temp_path, &loose_key, !replace_corrupt) {
                            let _ = unlink_retry(&temp_path);
                            return Err(err);
                        }
                        let _ = seal_readonly(&loose_path);
                        if item.kind_hint == KIND_HINT_STRUCTURED
                            && let Ok(raw) = livery_os::read_bytes_retry(&loose_path)
                            && raw.starts_with(b"\x86\x44SRV1")
                            && let Ok(ver) = Version::decode(&raw)
                        {
                            new_versions.push((digest, ver));
                        }
                    }
                    StagedLooseData::Memory(bytes) => {
                        if item.kind_hint == KIND_HINT_STRUCTURED
                            && bytes.starts_with(b"\x86\x44SRV1")
                            && let Ok(ver) = Version::decode(&bytes)
                        {
                            new_versions.push((digest, ver));
                        }
                        engine.tier().put(&loose_key, &bytes, true, None)?;
                    }
                }
                if let Some(ob) = item.outboard {
                    engine
                        .tier()
                        .put(&engine.outboard_key(&digest), &ob, true, None)?;
                }
                published_loose.push((digest, item.size, item.kind_hint));
            }

            // 3. Compress and roll staged small objects via `seal_pack_batches_locked`.
            engine.drop_vanished_packs_locked(small_drained.keys())?;
            let mut to_pack: BTreeMap<[u8; DIGEST_SIZE], StagedSmall> = BTreeMap::new();
            for (d, item) in small_drained {
                if item.kind_hint == KIND_HINT_STRUCTURED
                    && item.plain.starts_with(b"\x86\x44SRV1")
                    && let Ok(ver) = Version::decode(&item.plain)
                {
                    new_versions.push((d, ver));
                }
                let already_packed = engine
                    .lookup_midx(&d)
                    .is_some_and(|(rec, _)| rec.pack_id() != LOOSE_PACK_ID);
                if !already_packed || self.needs_relabel(&d, item.kind_hint) {
                    to_pack.insert(d, item);
                }
            }
            for (d, item) in fallback_drained {
                if item.kind_hint == KIND_HINT_STRUCTURED
                    && item.plain.starts_with(b"\x86\x44SRV1")
                    && let Ok(ver) = Version::decode(&item.plain)
                {
                    new_versions.push((d, ver));
                }
                if !engine.has_local(&d) || self.needs_relabel(&d, item.kind_hint) {
                    to_pack.insert(d, item);
                }
            }

            let policy = engine.policy();
            let mut pack_inputs = Vec::with_capacity(to_pack.len());
            for (d, item) in to_pack {
                let (enc, pay) = compress_with_bypass(
                    &item.plain,
                    policy.zstd_level(),
                    policy.min_savings_pct(),
                )?;
                pack_inputs.push(PackInputEntry::new(
                    d,
                    pay,
                    item.plain.len() as u64,
                    item.kind_hint,
                    enc,
                    None,
                    0,
                )?);
            }

            let batches = roll_pack_batches(pack_inputs, policy.pack_target());
            let sealed_packs = engine.seal_pack_batches_locked(&batches, true)?;
            let pack_names: Vec<String> =
                sealed_packs.iter().map(|p| p.pack_name.clone()).collect();

            engine.record_published_in_index_locked(
                &sealed_packs,
                &published_loose,
                &BTreeSet::new(),
                &BTreeSet::new(),
                &new_versions,
                false,
            )?;
            self.check_roots_locked()?;
            Ok(pack_names)
        })();
        guard.release();
        res
    }

    pub(crate) fn cleanup_lease_and_staging(&mut self) {
        if self.finished {
            return;
        }
        self.finished = true;
        for (_, item) in std::mem::take(&mut self.staged_loose) {
            #[cfg(feature = "fs")]
            if let StagedLooseData::TempFile(p) = item.data {
                let _ = unlink_retry(&p);
            }
            #[cfg(not(feature = "fs"))]
            let _ = item;
        }
        self.staged_small.clear();
        self.dedup_small_fallback.clear();
        self.staged_refs.clear();
        match &self.roots_log {
            #[cfg(feature = "fs")]
            RootsLog::File { path, .. } => {
                let _ = unlink_retry(path);
            }
            RootsLog::Tier { key, .. } => {
                let _ = self.engine().tier().remove(key, None);
            }
        }
        let _ = self.engine().tier().remove(&self.lease_rel, None);
        #[cfg(feature = "fs")]
        if let Some(ref lp) = self.lease_path {
            let _ = unlink_retry(lp);
        }
    }

    /// Publish all staged objects, trees, and maps durably into the [`Store`].
    pub fn commit(mut self) -> Result<()> {
        if !self.staged_refs.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPolicy,
                "WriteBatch has queued ref updates; call commit_refs(namespace, &opts) instead of commit()",
            ));
        }
        let res = self.seal_staged_objects();
        self.cleanup_lease_and_staging();
        let _ = res?;
        Ok(())
    }

    /// Publish all staged objects and commit queued ref mutations atomically into the
    /// single `namespace`, returning the new `SRV1` head [`Digest`].
    pub fn commit_refs(mut self, namespace: &str, opts: &RefCommitOptions) -> Result<Digest> {
        let res = commit_batch_refs(&mut self, namespace, opts);
        self.cleanup_lease_and_staging();
        res
    }

    /// Explicitly roll back all staged writes and release the writer lease without
    /// publishing anything to the [`Store`].
    pub fn abort(mut self) {
        self.cleanup_lease_and_staging();
    }
}

impl Drop for WriteBatch<'_> {
    fn drop(&mut self) {
        self.cleanup_lease_and_staging();
    }
}

/// Internal [`BlockStore`] adapter reading and staging `SRP1` / `SRT1` nodes inside an
/// active [`WriteBatch`].
pub(crate) struct BatchBlockStore<'b, 'a> {
    batch: &'b mut WriteBatch<'a>,
}

impl<'b, 'a> BatchBlockStore<'b, 'a> {
    pub(crate) fn new(batch: &'b mut WriteBatch<'a>) -> Self {
        Self { batch }
    }
}

impl BlockStore for BatchBlockStore<'_, '_> {
    fn get_block(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Vec<u8>> {
        self.batch.get_visible(digest)
    }

    fn put_block(&mut self, data: &[u8]) -> Result<[u8; DIGEST_SIZE]> {
        self.batch.put_raw(data, None, KIND_HINT_STRUCTURED)
    }
}
