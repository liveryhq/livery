//! Content-addressed object engine (`ObjectEngine`) over any [`Tier`](crate::Tier),
//! two-level `index/midx` + `index/midx.log` lookups, range-based `.pack` reads,
//! verified random-access [`ObjectReader`] and `fs`-gated [`BackingSlice`], multi-tier
//! pack range fetches, raw-tier `scrub`, `evict`, and crash-safe physical erasure
//! (`spec/lifecycle.md`).

use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet, VecDeque};
use std::fmt;
#[cfg(feature = "fs")]
use std::fs::{self, File, OpenOptions};
use std::hash::{BuildHasher, Hasher};
#[cfg(feature = "fs")]
use std::io::{self, Read, Seek, SeekFrom, Write};
#[cfg(feature = "fs")]
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError, RwLock};
use std::time::Duration;
#[cfg(not(target_arch = "wasm32"))]
use std::time::{SystemTime, UNIX_EPOCH};

#[cfg(feature = "fs")]
use livery_os::{
    FileStamp, LockFile, LockOptions, open_readonly_shared, process_start_time,
    read_at as os_read_at, read_bytes_retry, remove_sealed_all, seal_readonly, sync_file,
    unlink_retry,
};
use sha2::{Digest as _, Sha256};

#[cfg(feature = "fs")]
use crate::bundle::kind_hint_possible;
use crate::bundle::{child_digests_tagged, kind_hint_of};
#[cfg(feature = "zstd")]
use crate::compression::compress_zstd;
use crate::compression::{Encoding, compress_with_bypass};
use crate::dag::{
    DagFileReader, DagRow, DagView, dag_log_valid_len, decode_dag_log, prune_dag_locked,
    update_dag_locked,
};
#[cfg(feature = "fs")]
use crate::digest::digest_stream;
use crate::digest::{
    Algorithm, DIGEST_SIZE, Digest, STORE_ID_SIZE, compute_digest_bytes, crc32c, hex_decode_exact,
    hex_encode,
};
#[cfg(feature = "blake3")]
use crate::digest::{BAO_CHUNK_LEN, build_bao_outboard, verify_bao_slice};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;
use crate::manifest::{LAYOUT_VERSION, MANIFEST_NAME, MAX_MANIFEST_BYTES, Manifest};
#[cfg(feature = "fs")]
use crate::midx::encode_verified_log_entry;
use crate::midx::{
    LOOSE_PACK_ID, MidxRecord, MultiPackIndex, build_midx, decode_midx, decode_verified_log,
};
use crate::midx_store::{
    MIDX_LOG_FOLD_THRESHOLD, MidxFileReader, MidxOverlay, NewSealedPack, RandomAccess,
    decode_midx_log, encode_midx_log_delta, fold_midx_streaming, midx_log_valid_len,
};
use crate::pack::{
    IdxEntry, MAX_PACK_REF_DEPTH, PackIndex, PackInputEntry, build_pack_and_idx, decode_idx,
    decode_pack_entry_header, decompress_pack_payload_bounded, pack_read_entry_bounded,
    rebuild_idx_from_pack,
};
#[cfg(feature = "fs")]
use crate::pack_stage::PackStage;
use crate::pack_stage::encode_entry;
use crate::policy::{DurabilityMode, StoragePolicy};
use crate::recipe::{Recipe, RecipeSegment};
#[cfg(feature = "fs")]
use crate::records::WriterLease;
use crate::records::{SubjectKind, TierListing, Tombstone};
use crate::sweep::WalkTag;
use crate::tier::{Grant, SourceLimits, Tier};
#[cfg(feature = "fs")]
use crate::tier::{LocalTier, io_at};
use crate::version::Version;

/// `kind_hint` value (`0`) marking an opaque raw leaf blob.
pub const KIND_HINT_BLOB: u8 = 0;
/// `kind_hint` value (`1`) marking a Strongroom CBOR structured object (`SRT1`, `SRP1`,
/// `SRV1`, `SRR1`, `SRA1`).
pub(crate) const KIND_HINT_STRUCTURED: u8 = 1;
/// Default streaming buffer size (`1 MiB`) used by `WriteBatch` streaming ingestion.
#[cfg(feature = "fs")]
pub(crate) const STREAM_CHUNK_SIZE: usize = 1 << 20;

const PACK_PLAIN_CACHE_BUDGET: usize = 8 * 1024 * 1024;
const PACK_IDX_CACHE_MAX_PACKS: usize = 512;

/// Injectable epoch-nanosecond clock callback stored on [`StoreOptions`](crate::StoreOptions).
pub(crate) type ClockFn = Arc<dyn Fn() -> u64 + Send + Sync>;

static ENTROPY_SEQ: AtomicU64 = AtomicU64::new(1);

pub(crate) fn is_staged_or_hidden(name: &str) -> bool {
    name.starts_with('.') || name.ends_with(".part")
}

/// Parse a `tier.list("objects/<alg>/")` entry key into `(fan, rest)` when it names a
/// non-hidden, non-tombstone loose object (`objects/<alg>/<xx>/<rest>`).
pub(crate) fn parse_loose_object_rel<'a>(
    key: &'a str,
    alg_prefix: &str,
) -> Option<(&'a str, &'a str)> {
    if key.ends_with(".tombstone") {
        return None;
    }
    let (fan, rest) = key.strip_prefix(alg_prefix)?.split_once('/')?;
    if is_staged_or_hidden(fan) || is_staged_or_hidden(rest) || rest.contains('/') {
        return None;
    }
    Some((fan, rest))
}

/// Default epoch-nanosecond clock (`SystemTime::now()` on native targets, safe `0` on
/// `wasm32-unknown-unknown` where `SystemTime::now()` panics at runtime).
pub(crate) fn default_clock_ns() -> u64 {
    #[cfg(not(target_arch = "wasm32"))]
    {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| u64::try_from(d.as_nanos()).unwrap_or(u64::MAX))
            .unwrap_or(0)
    }
    #[cfg(target_arch = "wasm32")]
    {
        0
    }
}

pub(crate) fn default_clock_fn() -> ClockFn {
    Arc::new(default_clock_ns)
}

/// Generate 32 bytes of entropy without `getrandom`/`rand`, safe on both native OS targets
/// and `wasm32-unknown-unknown`.
pub(crate) fn random_bytes_32_with_clock(now_ns: u64) -> [u8; 32] {
    let mut hasher = Sha256::new();
    let seq = ENTROPY_SEQ.fetch_add(1, Ordering::Relaxed);
    hasher.update(seq.to_le_bytes());
    hasher.update(now_ns.to_le_bytes());

    #[cfg(feature = "fs")]
    hasher.update(std::process::id().to_le_bytes());

    for salt in [seq, !seq, now_ns.rotate_left(17) ^ seq] {
        let rs = std::collections::hash_map::RandomState::new();
        let mut h = rs.build_hasher();
        h.write_u64(salt);
        hasher.update(h.finish().to_le_bytes());
    }

    hasher.finalize().into()
}

pub(crate) fn random_store_id_with_clock(now_ns: u64) -> [u8; STORE_ID_SIZE] {
    let full = random_bytes_32_with_clock(now_ns);
    let mut out = [0u8; STORE_ID_SIZE];
    out.copy_from_slice(&full[..STORE_ID_SIZE]);
    out
}

pub(crate) fn random_hex_id_with_clock(byte_len: usize, now_ns: u64) -> String {
    let full = random_bytes_32_with_clock(now_ns);
    hex_encode(&full[..byte_len.min(32)])
}

/// Which local copies [`Store::evict`](crate::Store::evict) removes.
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum EvictScope {
    /// Evict loose, extracted, and Bao outboard copies, if the object is also in a local
    /// `.pack` or in a source.
    LooseOnly,
    /// Evict all local copies (loose, extracted, Bao outboard, and packed entries), if the
    /// object is also in a source.
    All,
}

impl EvictScope {
    /// Return the canonical `snake_case` name (`"loose_only"` or `"all"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::LooseOnly => "loose_only",
            Self::All => "all",
        }
    }
}

impl fmt::Display for EvictScope {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Storage residency tier of an object inside a [`Store`](crate::Store).
#[derive(Copy, Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum ObjectLocation {
    /// Stored inside a sealed `.pack` file under `objects/pack/`.
    Packed,
    /// Stored as a loose file under `objects/<algorithm>/<xx>/<rest>`.
    Loose,
    /// Physically erased with a `.tombstone` record.
    Erased,
    /// Not present locally.
    Absent,
}

impl ObjectLocation {
    /// Return the lowercase diagnostic name (`"packed"`, `"loose"`, `"erased"`,
    /// `"absent"`).
    #[inline]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Packed => "packed",
            Self::Loose => "loose",
            Self::Erased => "erased",
            Self::Absent => "absent",
        }
    }

    /// Return `true` when the object is locally readable (`Packed` or `Loose`).
    #[inline]
    pub const fn is_present(self) -> bool {
        matches!(self, Self::Packed | Self::Loose)
    }
}

impl fmt::Display for ObjectLocation {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Local object presence metadata returned by [`Store::stat`](crate::Store::stat).
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct ObjectStat {
    digest: Digest,
    size: u64,
    location: ObjectLocation,
    pack_name: Option<String>,
}

impl ObjectStat {
    /// Construct an [`ObjectStat`].
    pub(crate) fn new(
        digest: Digest,
        size: u64,
        location: ObjectLocation,
        pack_name: Option<String>,
    ) -> Self {
        Self {
            digest,
            size,
            location,
            pack_name,
        }
    }

    /// Return the object [`Digest`].
    #[inline]
    pub const fn digest(&self) -> Digest {
        self.digest
    }

    /// Return the uncompressed object size (`0` when `Absent` or `Erased`).
    #[inline]
    pub const fn size(&self) -> u64 {
        self.size
    }

    /// Return the local [`ObjectLocation`].
    #[inline]
    pub const fn location(&self) -> ObjectLocation {
        self.location
    }

    /// Return the `.pack` filename when `location == ObjectLocation::Packed`.
    #[inline]
    pub fn pack_name(&self) -> Option<&str> {
        self.pack_name.as_deref()
    }
}

/// Direct on-disk passthrough slice descriptor returned by [`ObjectReader::backing_file`]
/// (`#[cfg(feature = "fs")]`).
#[cfg(feature = "fs")]
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct BackingSlice {
    path: PathBuf,
    offset: u64,
    len: u64,
}

#[cfg(feature = "fs")]
impl BackingSlice {
    /// Construct a [`BackingSlice`].
    pub(crate) fn new(path: impl Into<PathBuf>, offset: u64, len: u64) -> Self {
        Self {
            path: path.into(),
            offset,
            len,
        }
    }

    /// Borrow the backing file path.
    #[inline]
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Return the byte offset inside `path`.
    #[inline]
    pub const fn offset(&self) -> u64 {
        self.offset
    }

    /// Return the logical byte length of the slice.
    #[inline]
    pub const fn len(&self) -> u64 {
        self.len
    }

    /// Return `true` when `len == 0`.
    #[inline]
    pub const fn is_empty(&self) -> bool {
        self.len == 0
    }
}

enum ObjectReaderInner {
    /// Whole verified buffer (packed entries, remote fills, non-`fs` loose objects, or
    /// loose `blake3` without `.bao`).
    Memory {
        bytes: Arc<[u8]>,
        #[cfg(feature = "fs")]
        loose_path: Option<PathBuf>,
    },
    /// Verified loose `sha256` file (`file_len == plain_size` checked on open).
    #[cfg(feature = "fs")]
    LooseSha256 { file: File, path: PathBuf },
    /// Loose `blake3` file verified per 1 KiB Bao slice on `read_at`.
    #[cfg(all(feature = "fs", feature = "blake3"))]
    LooseBlake3Bao {
        digest: [u8; DIGEST_SIZE],
        file: File,
        path: PathBuf,
        outboard: Arc<[u8]>,
        len: u64,
    },
    /// Explicit `SRR1` chunk recipe opened via [`Store::open_recipe`](crate::Store::open_recipe).
    Recipe {
        engine: Arc<ObjectEngine>,
        stream: RecipeStream,
    },
}

/// A decoded recipe, its digest, and the offset at which each of its segments ends.
struct RecipeNode {
    digest: [u8; DIGEST_SIZE],
    recipe: Recipe,
    ends: Vec<u64>,
}

impl RecipeNode {
    fn new(digest: [u8; DIGEST_SIZE], recipe: Recipe) -> Self {
        let mut end = 0u64;
        let ends = recipe
            .segments()
            .iter()
            .map(|segment| {
                end = end.saturating_add(segment.span_len());
                end
            })
            .collect();
        Self {
            digest,
            recipe,
            ends,
        }
    }
}

/// The byte stream that a recipe describes.
///
/// It keeps the last child recipe it opened at each level, so a read from start to end
/// decodes each recipe once.
pub(crate) struct RecipeStream {
    root: RecipeNode,
    open: Mutex<Vec<Option<Arc<RecipeNode>>>>,
    /// How many child recipes were decoded.
    #[cfg(test)]
    decoded: std::sync::atomic::AtomicUsize,
}

impl RecipeStream {
    /// Describe the stream of `recipe`, which is stored as `digest`.
    pub(crate) fn new(digest: [u8; DIGEST_SIZE], recipe: Recipe) -> Self {
        Self {
            root: RecipeNode::new(digest, recipe),
            open: Mutex::new(Vec::new()),
            #[cfg(test)]
            decoded: std::sync::atomic::AtomicUsize::new(0),
        }
    }

    /// Return the length of the stream.
    const fn len(&self) -> u64 {
        self.root.recipe.total_size()
    }

    /// Return the recipe `digest` that a recipe at `depth` names.
    fn child(
        &self,
        engine: &ObjectEngine,
        digest: &[u8; DIGEST_SIZE],
        depth: usize,
    ) -> Result<Arc<RecipeNode>> {
        if let Some(Some(node)) = self.open.lock().expect("recipe mutex").get(depth)
            && node.digest == *digest
        {
            return Ok(Arc::clone(node));
        }
        let node = Arc::new(RecipeNode::new(
            *digest,
            Recipe::decode(&engine.get(digest, None)?)?,
        ));
        #[cfg(test)]
        self.decoded.fetch_add(1, Ordering::Relaxed);
        let mut open = self.open.lock().expect("recipe mutex");
        // Another thread can have shortened the list in the meantime, so this also fills it.
        open.resize(depth + 1, None);
        open[depth] = Some(Arc::clone(&node));
        Ok(node)
    }
}

/// Random-access verified object handle opened via
/// [`Store::open_object`](crate::Store::open_object) or
/// [`Store::open_recipe`](crate::Store::open_recipe).
pub struct ObjectReader {
    inner: ObjectReaderInner,
    len: u64,
}

impl fmt::Debug for ObjectReader {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ObjectReader")
            .field("len", &self.len)
            .finish_non_exhaustive()
    }
}

impl ObjectReader {
    fn in_memory(bytes: Arc<[u8]>) -> Self {
        let len = bytes.len() as u64;
        Self {
            inner: ObjectReaderInner::Memory {
                bytes,
                #[cfg(feature = "fs")]
                loose_path: None,
            },
            len,
        }
    }

    /// Return the logical uncompressed byte length of the object.
    #[inline]
    pub const fn len(&self) -> u64 {
        self.len
    }

    /// Return `true` when the object's logical length is `0`.
    #[inline]
    pub const fn is_empty(&self) -> bool {
        self.len == 0
    }

    /// Read bytes starting at `offset` into `buf`, returning the number of bytes copied
    /// (`0` when `offset >= self.len()` or `buf.is_empty()`).
    pub fn read_at(&self, offset: u64, buf: &mut [u8]) -> Result<usize> {
        if offset >= self.len || buf.is_empty() {
            return Ok(0);
        }
        let max_avail = usize::try_from(self.len - offset).unwrap_or(usize::MAX);
        let take = buf.len().min(max_avail);
        let dst = &mut buf[..take];

        match &self.inner {
            ObjectReaderInner::Memory { bytes, .. } => {
                let start = offset as usize;
                dst.copy_from_slice(&bytes[start..start + take]);
                Ok(take)
            }
            #[cfg(feature = "fs")]
            ObjectReaderInner::LooseSha256 { file, .. } => Ok(os_read_at(file, offset, dst)?),
            #[cfg(all(feature = "fs", feature = "blake3"))]
            ObjectReaderInner::LooseBlake3Bao {
                digest,
                file,
                outboard,
                len,
                ..
            } => {
                let chunk_u64 = BAO_CHUNK_LEN as u64;
                let aligned_start = (offset / chunk_u64) * chunk_u64;
                let raw_end = (offset + take as u64).min(*len);
                let aligned_end = if raw_end == *len {
                    *len
                } else {
                    raw_end
                        .div_ceil(chunk_u64)
                        .saturating_mul(chunk_u64)
                        .min(*len)
                };
                let win_len = usize::try_from(aligned_end - aligned_start).unwrap_or(0);
                let mut window = vec![0u8; win_len];
                let got = os_read_at(file, aligned_start, &mut window)?;
                window.truncate(got);
                if !verify_bao_slice(digest, outboard, aligned_start, &window)? {
                    return Err(StoreError::Integrity {
                        message: format!(
                            "BLAKE3 Bao slice verification failed for {}",
                            hex_encode(digest)
                        ),
                    });
                }
                let rel = (offset - aligned_start) as usize;
                dst.copy_from_slice(&window[rel..rel + take]);
                Ok(take)
            }
            ObjectReaderInner::Recipe { engine, stream } => {
                engine.read_recipe_stream(stream, offset, dst)
            }
        }
    }

    /// Return how many child recipes this reader decoded (`0` for another object).
    #[cfg(all(test, feature = "fs"))]
    pub(crate) fn recipes_decoded(&self) -> usize {
        match &self.inner {
            ObjectReaderInner::Recipe { stream, .. } => stream.decoded.load(Ordering::Relaxed),
            _ => 0,
        }
    }

    /// Return a direct on-disk [`BackingSlice`] when the object is backed by a verified
    /// loose file still physically present on disk (`#[cfg(feature = "fs")]`).
    #[cfg(feature = "fs")]
    pub fn backing_file(&self) -> Option<BackingSlice> {
        let candidate = match &self.inner {
            ObjectReaderInner::Memory { loose_path, .. } => loose_path.as_deref(),
            ObjectReaderInner::LooseSha256 { path, .. } => Some(path.as_path()),
            #[cfg(feature = "blake3")]
            ObjectReaderInner::LooseBlake3Bao { path, .. } => Some(path.as_path()),
            ObjectReaderInner::Recipe { .. } => None,
        }?;
        let meta = fs::metadata(candidate).ok()?;
        if meta.is_file() && meta.len() == self.len {
            Some(BackingSlice::new(candidate.to_path_buf(), 0, self.len))
        } else {
            None
        }
    }
}

#[derive(Default)]
struct PackPlainCache {
    entries: HashMap<[u8; DIGEST_SIZE], Arc<[u8]>>,
    order: VecDeque<[u8; DIGEST_SIZE]>,
    total_bytes: usize,
}

impl PackPlainCache {
    fn get(&self, digest: &[u8; DIGEST_SIZE]) -> Option<Arc<[u8]>> {
        self.entries.get(digest).cloned()
    }

    fn insert(&mut self, digest: [u8; DIGEST_SIZE], plain: Arc<[u8]>) {
        if plain.len() > PACK_PLAIN_CACHE_BUDGET / 2 || self.entries.contains_key(&digest) {
            return;
        }
        while self.total_bytes + plain.len() > PACK_PLAIN_CACHE_BUDGET
            && let Some(oldest) = self.order.pop_front()
        {
            if let Some(removed) = self.entries.remove(&oldest) {
                self.total_bytes = self.total_bytes.saturating_sub(removed.len());
            }
        }
        self.total_bytes += plain.len();
        self.entries.insert(digest, plain);
        self.order.push_back(digest);
    }

    fn remove(&mut self, digest: &[u8; DIGEST_SIZE]) {
        if let Some(removed) = self.entries.remove(digest) {
            self.total_bytes = self.total_bytes.saturating_sub(removed.len());
        }
    }

    fn clear(&mut self) {
        self.entries.clear();
        self.order.clear();
        self.total_bytes = 0;
    }
}

/// Structured objects that the last sweep or compact kept without reaching them: sorted
/// digests, then the digest of those bytes.
const UNREACHED_KEY: &str = "index/unreached";

/// Exists while a sweep or compact removes files that the index no longer lists.
const REMOVING_KEY: &str = "index/removing";

/// What [`UNREACHED_KEY`] says.
enum Unreached {
    Digests(Vec<[u8; DIGEST_SIZE]>),
    /// The file is damaged.
    Unknown,
}

/// How often a read of the index files starts again because a writer replaced them.
const INDEX_READ_RETRIES: usize = 16;

#[derive(Copy, Clone, PartialEq, Eq)]
struct IndexStamp {
    #[cfg(feature = "fs")]
    base_fs: Option<FileStamp>,
    #[cfg(feature = "fs")]
    log_fs: Option<FileStamp>,
    #[cfg(feature = "fs")]
    vlog_fs: Option<FileStamp>,
    base_len: Option<u64>,
    log_len: Option<u64>,
    vlog_len: Option<u64>,
}

#[derive(Default)]
struct MidxState {
    reader: Option<Arc<MidxFileReader>>,
    overlay: Arc<MidxOverlay>,
    stamp: Option<IndexStamp>,
}

/// Return the index row of `digest` and the name of its pack, if it is in one.
fn lookup_in(
    reader: Option<&MidxFileReader>,
    overlay: &MidxOverlay,
    digest: &[u8; DIGEST_SIZE],
) -> Option<(MidxRecord, Option<String>)> {
    if let Some(hit) = overlay.lookup(digest) {
        return Some(hit);
    }
    let reader = reader?;
    let rec = reader.lookup(digest).ok()??;
    let pack_name = if rec.pack_id() == LOOSE_PACK_ID {
        None
    } else {
        reader
            .pack_names()
            .get((rec.pack_id() - 1) as usize)
            .cloned()
    };
    Some((rec, pack_name))
}

#[cfg(test)]
thread_local! {
    /// How often this thread asked whether the files of the index changed.
    pub(crate) static INDEX_CHECKS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    /// How often this thread took `index/seal.lock`.
    pub(crate) static SEAL_LOCKS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    /// How often this thread asked for the tombstone of one object.
    pub(crate) static ERASED_CHECKS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    /// How often this thread opened a pack to read one object.
    pub(crate) static PACK_OPENS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

/// The index at one moment, for many look-ups in a row.
///
/// Reading the index anew for each look-up would ask the file system each time whether its
/// files changed.
pub(crate) struct IndexSnapshot<'e> {
    engine: &'e ObjectEngine,
    reader: Option<Arc<MidxFileReader>>,
    overlay: Arc<MidxOverlay>,
    /// Whether each pack that was asked for exists.
    packs: HashMap<String, bool>,
}

impl IndexSnapshot<'_> {
    pub(crate) fn lookup(
        &self,
        digest: &[u8; DIGEST_SIZE],
    ) -> Option<(MidxRecord, Option<String>)> {
        lookup_in(self.reader.as_deref(), &self.overlay, digest)
    }

    /// Whether `digest` is in a pack that exists. This does not look for a mark that it was
    /// erased.
    pub(crate) fn is_in_pack(&mut self, digest: &[u8; DIGEST_SIZE]) -> bool {
        let Some((_, Some(name))) = self.lookup(digest) else {
            return false;
        };
        let engine = self.engine;
        *self
            .packs
            .entry(name)
            .or_insert_with_key(|name| engine.pack_exists(name))
    }

    /// Whether `digest` is stored here and not erased.
    pub(crate) fn has(&mut self, digest: &[u8; DIGEST_SIZE]) -> bool {
        let engine = self.engine;
        if self.is_in_pack(digest) {
            return !engine.is_erased(digest);
        }
        match self.lookup(digest) {
            // The pack is gone, so the index changed since this was read.
            Some((_, Some(_))) => engine.has_local(digest),
            _ => engine.loose_exists(digest) && !engine.is_erased(digest),
        }
    }
}

/// Which objects are erased, for many questions in a row.
///
/// [`ObjectEngine::is_erased`] asks the file system about one object. This lists a folder of
/// `objects/<alg>/` when it is asked about a third object in it, and answers from that list.
///
/// An erase takes `index/seal.lock`. A caller that has the lock gets the current answer,
/// and one that does not must ask again with a new value once it has the lock.
pub(crate) struct ErasedObjects<'e> {
    engine: &'e ObjectEngine,
    folders: RefCell<Vec<ErasedFolder>>,
}

#[derive(Clone)]
enum ErasedFolder {
    Asked(u8),
    Listed(HashSet<[u8; DIGEST_SIZE]>),
    /// It could not be listed, so each object is asked for.
    Unlisted,
}

/// How often a folder is asked for one object before it is listed.
const ASKS_BEFORE_LISTING: u8 = 2;

impl ErasedObjects<'_> {
    pub(crate) fn has(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        let folder = &mut self.folders.borrow_mut()[usize::from(digest[0])];
        if let ErasedFolder::Asked(asked) = folder {
            if *asked < ASKS_BEFORE_LISTING {
                *asked += 1;
                return self.engine.is_erased(digest);
            }
            *folder = self
                .engine
                .list_erased(digest[0])
                .map_or(ErasedFolder::Unlisted, ErasedFolder::Listed);
        }
        match folder {
            ErasedFolder::Listed(erased) => erased.contains(digest),
            _ => self.engine.is_erased(digest),
        }
    }
}

/// A pack file that stays open for the next read, for many reads in a row.
#[derive(Default)]
pub(crate) struct OpenPack(Option<(String, RandomAccess)>);

/// The index files as read once. `complete` is `false` when one of them could not be read,
/// and such a copy is used once but not cached.
struct LoadedMidx {
    reader: Option<Arc<MidxFileReader>>,
    overlay: MidxOverlay,
    complete: bool,
}

#[derive(Default)]
struct DagState {
    view: Option<Arc<DagView>>,
    stamp: Option<IndexStamp>,
}

#[derive(Clone)]
struct PackMetaEntry {
    idx: Arc<PackIndex>,
    sorted_offsets: Arc<[u64]>,
    pack_len: u64,
}

#[derive(Default)]
struct PackFileCache {
    meta_by_name: HashMap<String, PackMetaEntry>,
    meta_order: VecDeque<String>,
    plain_cache: PackPlainCache,
}

impl PackFileCache {
    fn insert_meta(&mut self, name: String, entry: PackMetaEntry) {
        if !self.meta_by_name.contains_key(&name) {
            while self.meta_by_name.len() >= PACK_IDX_CACHE_MAX_PACKS
                && let Some(old) = self.meta_order.pop_front()
            {
                self.meta_by_name.remove(&old);
            }
            self.meta_order.push_back(name.clone());
        }
        self.meta_by_name.insert(name, entry);
    }
}

pub(crate) type SourcePackRecord = (String, Arc<PackIndex>, Arc<[u64]>);

/// Shortest time between two reads of the `listing.cbor` of one source. An object that the
/// known packs do not hold can be in a pack published since the last read.
const LISTING_REFRESH_NS: u64 = 5_000_000_000;

/// How long after a failed save no group of objects is fetched. Each group could bring up to
/// one pack that is thrown away.
#[cfg(feature = "fs")]
const SAVE_RETRY_NS: u64 = 60_000_000_000;

/// Deepest chain of `Span` segments that a recipe read follows.
pub(crate) const MAX_RECIPE_DEPTH: usize = 64;

/// The packs of one source as its listing named them.
struct SourceListing {
    packs: Vec<SourcePackRecord>,
    damaged: Option<String>,
    read_at_ns: u64,
}

/// The packs of one source whose index could be read.
pub(crate) struct SourcePacks {
    pub(crate) packs: Vec<SourcePackRecord>,
    /// Why the last damaged pack index could not be decoded.
    damaged: Option<String>,
    /// The error of a pack index that the source did not send. Another read can succeed, so
    /// the packs are not kept.
    unread: Option<StoreError>,
}

/// Where an object is in a pack of a source.
pub(crate) struct RemoteSpan {
    pub(crate) row: IdxEntry,
    /// How many bytes to read at `row.offset`. They hold the entry.
    pub(crate) length: u64,
}

/// What kept sources from answering for an object.
#[derive(Default)]
struct SourceFailures {
    /// The last source that answered with bytes that are not the object.
    corruption: Option<StoreError>,
    /// The last source that did not answer.
    unreachable: Option<StoreError>,
}

impl SourceFailures {
    /// Keep `err` and go on to the next place to look. A denied request ends the search.
    fn record(&mut self, err: StoreError) -> Result<()> {
        match err {
            StoreError::PolicyDenied { .. } => return Err(err),
            StoreError::MissingObject { .. } => {}
            StoreError::Unreachable { .. } => self.unreachable = Some(err),
            _ => self.corruption = Some(err),
        }
        Ok(())
    }
}

/// Most bytes that a pack entry of `plain_size` takes: its header, its base digest, and a
/// payload that compression made a little longer.
const fn max_entry_span(plain_size: u64) -> u64 {
    plain_size
        .saturating_add(plain_size / 128)
        .saturating_add(1024)
}

/// Return `true` when no response came back at all, so another request would fail too.
pub(crate) fn is_connection_failure(err: &StoreError) -> bool {
    matches!(err, StoreError::Unreachable { status: None, .. })
}

/// What a search of one source's packs found.
enum PackSearch {
    Found(Vec<u8>, u8),
    Absent,
    /// A pack that the listing names is gone, so the listing is out of date.
    Stale,
    /// The source cannot be reached.
    Down,
}

/// What the manifest of a source says about it.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub(crate) enum SourceIdentity {
    /// The source is this store.
    Same,
    /// The source is another store.
    Other,
    /// The source has no manifest.
    NoManifest,
    /// The source answered with something that is not a manifest, or refused to answer.
    Unreadable,
}

fn self_source_error() -> StoreError {
    StoreError::Manifest {
        message: "refusing to use this store as its own source".to_owned(),
    }
}

#[derive(Default)]
struct SourceIndexCache {
    identity: HashMap<usize, SourceIdentity>,
    by_source: HashMap<usize, SourceListing>,
    pack_map: HashMap<(usize, String), SourcePackRecord>,
    pack_sizes: HashMap<(usize, String), u64>,
}

/// RAII seal lock guard coordinating both in-process threads and (when `LocalTier` is
/// active under `#[cfg(feature = "fs")]`) cross-process `index/seal.lock`.
pub(crate) struct SealGuard<'a> {
    _thread_guard: MutexGuard<'a, ()>,
    #[cfg(feature = "fs")]
    file_lock: Option<LockFile>,
}

impl SealGuard<'_> {
    pub(crate) fn release(self) {
        #[cfg(feature = "fs")]
        if let Some(lock) = self.file_lock {
            let _ = lock.release();
        }
    }
}

/// Internal content-addressed object engine (`objects/`, `index/midx`, `index/dag`).
pub(crate) struct ObjectEngine {
    tier: Arc<dyn Tier>,
    #[cfg(feature = "fs")]
    local: Option<LocalTier>,
    manifest: Manifest,
    policy: StoragePolicy,
    durability: DurabilityMode,
    limits: EngineLimits,
    clock: ClockFn,
    sources: Vec<Arc<dyn Tier>>,
    seal_thread_lock: Mutex<()>,
    #[cfg(feature = "fs")]
    vlog_lock: Mutex<()>,
    midx_state: RwLock<MidxState>,
    dag_state: Mutex<DagState>,
    pack_cache: Mutex<PackFileCache>,
    source_cache: Mutex<SourceIndexCache>,
    /// When saving a fetched group failed last, and 0 before that.
    #[cfg(feature = "fs")]
    failed_save_ns: AtomicU64,
}

/// Limits an engine works under.
#[derive(Copy, Clone, Debug)]
pub(crate) struct EngineLimits {
    /// Largest plain size of one pack entry.
    pub(crate) max_pack_entry_bytes: u64,
    /// Longest wait for `index/seal.lock`.
    #[cfg_attr(not(feature = "fs"), expect(dead_code))]
    pub(crate) lock_timeout: Duration,
    /// Most bytes read from a source in one reply.
    pub(crate) sources: SourceLimits,
}

impl Default for EngineLimits {
    fn default() -> Self {
        Self {
            max_pack_entry_bytes: crate::compression::DEFAULT_MAX_PACK_ENTRY_BYTES,
            lock_timeout: DEFAULT_LOCK_TIMEOUT,
            sources: SourceLimits::default(),
        }
    }
}

/// Default for the longest wait for a lock of a store.
///
/// The operating system releases a lock when its holder exits, so a wait this long means
/// that the holder is alive and busy, for example with a compaction.
pub(crate) const DEFAULT_LOCK_TIMEOUT: Duration = Duration::from_secs(60);

/// Whether reading an object from a source depends on saving it here.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
enum SaveFetched {
    /// The caller wants the bytes.
    IfPossible,
    /// The caller wants the object in this store.
    Required,
}

impl fmt::Debug for ObjectEngine {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let mut s = f.debug_struct("ObjectEngine");
        #[cfg(feature = "fs")]
        s.field("local_root", &self.local.as_ref().map(LocalTier::root));
        s.field("manifest", &self.manifest)
            .field("durability", &self.durability)
            .field("sources_len", &self.sources.len())
            .finish_non_exhaustive()
    }
}

impl ObjectEngine {
    #[cfg_attr(feature = "fs", expect(clippy::too_many_arguments))]
    fn build(
        tier: Arc<dyn Tier>,
        #[cfg(feature = "fs")] local: Option<LocalTier>,
        manifest: Manifest,
        policy: StoragePolicy,
        sources: Vec<Arc<dyn Tier>>,
        durability: Option<DurabilityMode>,
        limits: EngineLimits,
        clock: ClockFn,
    ) -> Result<Self> {
        manifest.algorithm().ensure_enabled()?;
        let eff_durability = durability.unwrap_or_else(|| policy.default_namespace().durability());
        let engine = Self {
            tier,
            #[cfg(feature = "fs")]
            local,
            manifest,
            policy,
            durability: eff_durability,
            limits,
            clock,
            sources,
            seal_thread_lock: Mutex::new(()),
            #[cfg(feature = "fs")]
            vlog_lock: Mutex::new(()),
            midx_state: RwLock::new(MidxState::default()),
            dag_state: Mutex::new(DagState::default()),
            pack_cache: Mutex::new(PackFileCache::default()),
            source_cache: Mutex::new(SourceIndexCache::default()),
            #[cfg(feature = "fs")]
            failed_save_ns: AtomicU64::new(0),
        };
        engine.check_local_sources()?;
        let _ = engine.refresh_midx_view();
        Ok(engine)
    }

    #[expect(clippy::too_many_arguments)]
    pub(crate) fn create_in(
        tier: Arc<dyn Tier>,
        #[cfg(feature = "fs")] local: Option<LocalTier>,
        algorithm: Algorithm,
        profile: Option<Profile>,
        policy: StoragePolicy,
        sources: Vec<Arc<dyn Tier>>,
        durability: Option<DurabilityMode>,
        limits: EngineLimits,
        clock: ClockFn,
    ) -> Result<Self> {
        algorithm.ensure_enabled()?;
        #[cfg(feature = "fs")]
        if let Some(ref lt) = local {
            let root = lt.root();
            io_at(fs::create_dir_all(root), "create_dir_all", root)?;
            if root.join(MANIFEST_NAME).exists() {
                return Err(StoreError::Manifest {
                    message: format!("store already exists at {}", root.display()),
                });
            }
            for sub in [
                root.join("objects").join("pack"),
                root.join("refs"),
                root.join("index").join("writers"),
            ] {
                io_at(fs::create_dir_all(&sub), "create_dir_all", &sub)?;
            }
        }
        if tier.head(MANIFEST_NAME, None).is_ok() {
            return Err(StoreError::Manifest {
                message: format!("store already exists ({MANIFEST_NAME} is present)"),
            });
        }
        let now_ns = clock();
        let manifest = Manifest::new(
            algorithm,
            LAYOUT_VERSION,
            random_store_id_with_clock(now_ns),
            profile,
        )?;
        let wrote = tier.put(MANIFEST_NAME, &manifest.encode(), true, None)?;
        if !wrote {
            return Err(StoreError::Manifest {
                message: format!("store already exists ({MANIFEST_NAME} is present)"),
            });
        }
        let engine = Self::build(
            tier,
            #[cfg(feature = "fs")]
            local,
            manifest,
            policy,
            sources,
            durability,
            limits,
            clock,
        )?;
        let _ = engine.rebuild_index()?;
        Ok(engine)
    }

    #[cfg_attr(feature = "fs", expect(clippy::too_many_arguments))]
    pub(crate) fn open_in(
        tier: Arc<dyn Tier>,
        #[cfg(feature = "fs")] local: Option<LocalTier>,
        manifest: Manifest,
        policy: StoragePolicy,
        sources: Vec<Arc<dyn Tier>>,
        durability: Option<DurabilityMode>,
        limits: EngineLimits,
        clock: ClockFn,
    ) -> Result<Self> {
        manifest.algorithm().ensure_enabled()?;
        let engine = Self::build(
            tier,
            #[cfg(feature = "fs")]
            local,
            manifest,
            policy,
            sources,
            durability,
            limits,
            clock,
        )?;
        if engine.tier.capabilities().list_prefix && engine.tier.capabilities().conditional_put {
            let midx_valid = engine.open_midx_reader_verified().is_ok();
            let vlog_corrupt = match engine.tier_get_optional("index/verified.log")? {
                Some(vlog_raw) => !vlog_raw.is_empty() && decode_verified_log(&vlog_raw).is_empty(),
                None => false,
            };
            if !midx_valid || vlog_corrupt {
                let _ = engine.rebuild_index()?;
            }
        }
        Ok(engine)
    }

    #[inline]
    pub(crate) fn tier(&self) -> &Arc<dyn Tier> {
        &self.tier
    }

    #[cfg(feature = "fs")]
    #[inline]
    pub(crate) fn local_tier(&self) -> Option<&LocalTier> {
        self.local.as_ref()
    }

    #[cfg(feature = "fs")]
    pub(crate) fn expect_root(&self) -> Result<&Path> {
        self.local
            .as_ref()
            .map(LocalTier::root)
            .ok_or_else(|| StoreError::Store {
                message: "operation requires a local filesystem-backed Store".to_owned(),
            })
    }

    #[cfg(feature = "fs")]
    #[inline]
    pub(crate) fn root(&self) -> &Path {
        self.local
            .as_ref()
            .expect("store backed by LocalTier")
            .root()
    }

    #[cfg(all(feature = "fs", test))]
    pub(crate) fn create(
        root: PathBuf,
        algorithm: Algorithm,
        profile: Option<Profile>,
        policy: StoragePolicy,
        sources: Vec<Arc<dyn Tier>>,
        durability: Option<DurabilityMode>,
    ) -> Result<Self> {
        let local = LocalTier::new(&root, durability.unwrap_or(DurabilityMode::Os), false);
        let tier: Arc<dyn Tier> = Arc::new(local.clone());
        Self::create_in(
            tier,
            Some(local),
            algorithm,
            profile,
            policy,
            sources,
            durability,
            EngineLimits::default(),
            default_clock_fn(),
        )
    }

    #[cfg(all(feature = "fs", test))]
    pub(crate) fn open(
        root: PathBuf,
        policy: StoragePolicy,
        sources: Vec<Arc<dyn Tier>>,
        durability: Option<DurabilityMode>,
    ) -> Result<Self> {
        let local = LocalTier::new(&root, durability.unwrap_or(DurabilityMode::Os), false);
        let tier: Arc<dyn Tier> = Arc::new(local.clone());
        let raw_manifest = tier.get(MANIFEST_NAME, None).map_err(|err| match err {
            StoreError::MissingObject { message } => StoreError::Manifest { message },
            other => other,
        })?;
        let manifest = Manifest::decode(&raw_manifest).map_err(|err| match err {
            StoreError::Format {
                kind: FormatErrorKind::UnknownAlgorithm,
                ..
            } => err,
            other => StoreError::Manifest {
                message: other.to_string(),
            },
        })?;
        Self::open_in(
            tier,
            Some(local),
            manifest,
            policy,
            sources,
            durability,
            EngineLimits::default(),
            default_clock_fn(),
        )
    }

    #[cfg(all(feature = "fs", test))]
    pub(crate) fn local_backend(&self) -> &LocalTier {
        self.local.as_ref().expect("store backed by LocalTier")
    }

    #[cfg(all(feature = "fs", test))]
    pub(crate) fn loose_path(&self, digest: &[u8; DIGEST_SIZE]) -> PathBuf {
        self.loose_path_in(self.local_backend(), digest)
    }

    #[cfg(all(feature = "fs", test))]
    pub(crate) fn pack_dir(&self) -> PathBuf {
        self.root().join("objects").join("pack")
    }

    #[cfg(all(feature = "fs", test))]
    pub(crate) fn outboard_path(&self, digest: &[u8; DIGEST_SIZE]) -> PathBuf {
        self.root()
            .join("index")
            .join("outboards")
            .join(format!("{}.bao", hex_encode(digest)))
    }

    #[cfg(all(feature = "fs", test))]
    pub(crate) fn publish_loose_bytes(
        &self,
        digest: &[u8; DIGEST_SIZE],
        data: &[u8],
        kind_hint: u8,
    ) -> Result<()> {
        let guard = self.acquire_seal_lock()?;
        let res = self.publish_loose_bytes_locked(digest, data, kind_hint);
        guard.release();
        res
    }

    #[inline]
    pub(crate) const fn manifest(&self) -> &Manifest {
        &self.manifest
    }

    #[inline]
    pub(crate) const fn algorithm(&self) -> Algorithm {
        self.manifest.algorithm()
    }

    #[inline]
    pub(crate) const fn policy(&self) -> &StoragePolicy {
        &self.policy
    }

    #[cfg(feature = "fs")]
    #[inline]
    pub(crate) const fn durability(&self) -> DurabilityMode {
        self.durability
    }

    #[inline]
    pub(crate) const fn max_pack_entry_bytes(&self) -> u64 {
        self.limits.max_pack_entry_bytes
    }

    #[cfg(all(feature = "fs", feature = "http"))]
    #[inline]
    pub(crate) const fn source_limits(&self) -> &SourceLimits {
        &self.limits.sources
    }

    #[inline]
    pub(crate) fn now_ns(&self) -> u64 {
        (self.clock)()
    }

    #[inline]
    pub(crate) fn random_hex_id(&self, byte_len: usize) -> String {
        random_hex_id_with_clock(byte_len, self.now_ns())
    }

    #[cfg(feature = "fs")]
    #[inline]
    pub(crate) fn sources(&self) -> &[Arc<dyn Tier>] {
        &self.sources
    }

    pub(crate) fn tier_get_optional(&self, key: &str) -> Result<Option<Vec<u8>>> {
        match self.tier.get(key, None) {
            Ok(b) => Ok(Some(b)),
            Err(StoreError::MissingObject { .. }) => Ok(None),
            Err(other) => Err(other),
        }
    }

    pub(crate) fn tier_head_len(&self, key: &str) -> Option<u64> {
        self.tier.head(key, None).ok().map(|m| m.size())
    }

    /// Refuse a local source that is this store.
    ///
    /// A source on a network is asked on its first use instead, so that one that is slow,
    /// down or answers nonsense does not keep the store from opening.
    fn check_local_sources(&self) -> Result<()> {
        for (source_idx, source) in self.sources.iter().enumerate() {
            if !source.capabilities().network_fs
                && matches!(
                    self.ask_source_identity(source_idx, source.as_ref(), None),
                    Ok(SourceIdentity::Same)
                )
            {
                return Err(self_source_error());
            }
        }
        Ok(())
    }

    /// Return what is known about the identity of a source, asking it on first use.
    pub(crate) fn source_identity(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        grant: Option<&Grant>,
    ) -> Result<SourceIdentity> {
        let known = self
            .source_cache
            .lock()
            .expect("source cache mutex")
            .identity
            .get(&source_idx)
            .copied();
        match known {
            Some(identity) => Ok(identity),
            None => self.ask_source_identity(source_idx, source, grant),
        }
    }

    /// Read the manifest of a source and keep what it says. A source that cannot be reached
    /// is an error, and is asked again next time.
    fn ask_source_identity(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        grant: Option<&Grant>,
    ) -> Result<SourceIdentity> {
        let identity = match source.get_at_most(MANIFEST_NAME, MAX_MANIFEST_BYTES, grant) {
            Ok(raw) => match Manifest::decode(&raw) {
                Ok(remote) if remote.store_id() == self.manifest.store_id() => SourceIdentity::Same,
                Ok(_) => SourceIdentity::Other,
                Err(_) => SourceIdentity::Unreadable,
            },
            Err(StoreError::MissingObject { .. }) => SourceIdentity::NoManifest,
            Err(err) if is_connection_failure(&err) => return Err(err),
            Err(_) => SourceIdentity::Unreadable,
        };
        self.source_cache
            .lock()
            .expect("source cache mutex")
            .identity
            .insert(source_idx, identity);
        Ok(identity)
    }

    pub(crate) fn acquire_seal_lock(&self) -> Result<SealGuard<'_>> {
        #[cfg(test)]
        SEAL_LOCKS.with(|n| n.set(n.get() + 1));
        // The mutex guards no data, so a panic under it, for example in a caller's `Tier`,
        // leaves nothing half done that the next holder could read.
        let guard = self
            .seal_thread_lock
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let index_dir = lt.root().join("index");
            io_at(fs::create_dir_all(&index_dir), "create_dir_all", &index_dir)?;
            let opts = LockOptions {
                timeout: self.limits.lock_timeout,
                ..LockOptions::default()
            };
            let lock = LockFile::acquire(index_dir.join("seal.lock"), &opts)?;
            return Ok(SealGuard {
                _thread_guard: guard,
                file_lock: Some(lock),
            });
        }
        Ok(SealGuard {
            _thread_guard: guard,
            #[cfg(feature = "fs")]
            file_lock: None,
        })
    }

    fn compute_index_stamp(
        &self,
        base_key: &str,
        log_key: &str,
        vlog_key: Option<&str>,
    ) -> IndexStamp {
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let stamp = |key: &str| FileStamp::of(lt.root().join(key)).ok().flatten();
            let bf = stamp(base_key);
            let lf = stamp(log_key);
            let vf = vlog_key.and_then(stamp);
            return IndexStamp {
                base_fs: bf,
                log_fs: lf,
                vlog_fs: vf,
                base_len: bf.map(|s| s.len()),
                log_len: lf.map(|s| s.len()),
                vlog_len: vf.map(|s| s.len()),
            };
        }
        IndexStamp {
            #[cfg(feature = "fs")]
            base_fs: None,
            #[cfg(feature = "fs")]
            log_fs: None,
            #[cfg(feature = "fs")]
            vlog_fs: None,
            base_len: self.tier_head_len(base_key),
            log_len: self.tier_head_len(log_key),
            vlog_len: vlog_key.and_then(|vk| self.tier_head_len(vk)),
        }
    }

    fn open_midx_reader_verified(&self) -> Result<MidxFileReader> {
        let io = RandomAccess::open_tier(
            &self.tier,
            #[cfg(feature = "fs")]
            self.local.as_ref(),
            "index/midx",
        )?;
        let reader = MidxFileReader::from_random_access(io)?;
        reader.verify_trailer(self.manifest.algorithm())?;
        Ok(reader)
    }

    pub(crate) fn invalidate_midx_cache(&self) {
        let mut st = self.midx_state.write().expect("midx lock");
        st.stamp = None;
        st.reader = None;
    }

    /// Return the index as it is on disk, reusing the cached copy while its stamp matches.
    ///
    /// A writer in another thread or process can replace the files between two reads here,
    /// so the files are read again until their stamp is the same before and after. The copy
    /// is cached under the stamp taken before the read: if the files are newer than that,
    /// the next call sees a different stamp and reads again.
    fn refresh_midx_view(&self) -> (Option<Arc<MidxFileReader>>, Arc<MidxOverlay>) {
        let mut stamp = self.midx_stamp();
        {
            let st = self.midx_state.read().expect("midx lock");
            if st.stamp == Some(stamp) {
                return (st.reader.clone(), Arc::clone(&st.overlay));
            }
        }

        let mut loaded = self.read_midx_files(&stamp);
        for _ in 0..INDEX_READ_RETRIES {
            let after = self.midx_stamp();
            if after == stamp {
                break;
            }
            stamp = after;
            loaded = self.read_midx_files(&stamp);
        }
        let LoadedMidx {
            reader,
            overlay,
            complete,
        } = loaded;

        if let Some(ref reader) = reader {
            let mut active: BTreeSet<&str> =
                reader.pack_names().iter().map(String::as_str).collect();
            for (_, p_opt) in overlay.entries.values() {
                if let Some(pn) = p_opt {
                    active.insert(pn.as_str());
                }
            }
            self.pack_cache
                .lock()
                .expect("pack cache mutex")
                .meta_by_name
                .retain(|k, _| active.contains(k.as_str()));
        }

        let overlay = Arc::new(overlay);
        let mut st = self.midx_state.write().expect("midx lock");
        st.reader = reader.clone();
        st.overlay = Arc::clone(&overlay);
        st.stamp = complete.then_some(stamp);
        (reader, overlay)
    }

    /// Read the index once for many look-ups.
    pub(crate) fn index_snapshot(&self) -> IndexSnapshot<'_> {
        let (reader, overlay) = self.refresh_midx_view();
        IndexSnapshot {
            engine: self,
            reader,
            overlay,
            packs: HashMap::new(),
        }
    }

    fn midx_stamp(&self) -> IndexStamp {
        #[cfg(test)]
        INDEX_CHECKS.with(|n| n.set(n.get() + 1));
        self.compute_index_stamp("index/midx", "index/midx.log", Some("index/verified.log"))
    }

    fn read_midx_files(&self, stamp: &IndexStamp) -> LoadedMidx {
        let mut complete = true;
        let reader = if stamp.base_len.is_some() {
            let opened = RandomAccess::open_tier(
                &self.tier,
                #[cfg(feature = "fs")]
                self.local.as_ref(),
                "index/midx",
            )
            .and_then(MidxFileReader::from_random_access);
            complete &= opened.is_ok();
            opened.ok().map(Arc::new)
        } else {
            None
        };

        let mut read_log = |present: bool, key: &str| -> Vec<u8> {
            if !present {
                return Vec::new();
            }
            let raw = self.tier_get_optional(key);
            complete &= raw.is_ok();
            raw.ok().flatten().unwrap_or_default()
        };
        let raw_log = read_log(
            reader.is_some() && stamp.log_len.is_some(),
            "index/midx.log",
        );
        let raw_vlog = read_log(stamp.vlog_len.is_some(), "index/verified.log");

        let mut overlay = MidxOverlay::default();
        let (packs, loose) = decode_midx_log(&raw_log);
        for p in &packs {
            overlay.insert_pack(p);
        }
        for (d, sz, kh) in loose {
            overlay.insert_loose(d, sz, kh);
        }
        for (d, sz, kh) in decode_verified_log(&raw_vlog) {
            overlay.insert_loose(d, sz, kh);
        }
        LoadedMidx {
            reader,
            overlay,
            complete,
        }
    }

    /// Append `chunk` to an index log (caller holds `index/seal.lock`).
    ///
    /// Readers stop at the first record that is not valid. `valid_len` finds where that is,
    /// and a partial record left there by a writer that died is cut off first, because every
    /// record after it would be invisible.
    fn append_index_log_locked(
        &self,
        key: &str,
        chunk: &[u8],
        valid_len: impl Fn(&[u8]) -> usize,
    ) -> Result<()> {
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let index_dir = lt.root().join("index");
            io_at(fs::create_dir_all(&index_dir), "create_dir_all", &index_dir)?;
            let log_path = lt.root().join(key);
            // Not append mode: cutting the file needs plain write access on Windows.
            let mut f = io_at(
                OpenOptions::new()
                    .create(true)
                    .truncate(false)
                    .read(true)
                    .write(true)
                    .open(&log_path),
                "open_index_log",
                &log_path,
            )?;
            let mut existing = Vec::new();
            io_at(f.read_to_end(&mut existing), "read_index_log", &log_path)?;
            let valid = valid_len(&existing);
            if valid < existing.len() {
                io_at(f.set_len(valid as u64), "truncate_index_log", &log_path)?;
                io_at(
                    f.seek(SeekFrom::Start(valid as u64)),
                    "seek_index_log",
                    &log_path,
                )?;
            }
            if let Err(err) = f.write_all(chunk) {
                let _ = f.set_len(valid as u64);
                return Err(StoreError::io("write_index_log", &log_path, err));
            }
            sync_file(&f, self.durability.to_os_durability())?;
            return Ok(());
        }
        let mut combined = self.tier_get_optional(key)?.unwrap_or_default();
        combined.truncate(valid_len(&combined));
        combined.extend_from_slice(chunk);
        self.tier.put(key, &combined, false, None)?;
        Ok(())
    }

    pub(crate) fn lookup_midx(
        &self,
        digest: &[u8; DIGEST_SIZE],
    ) -> Option<(MidxRecord, Option<String>)> {
        let (reader, overlay) = self.refresh_midx_view();
        lookup_in(reader.as_deref(), &overlay, digest)
    }

    /// Look for `digest` in the packs of the index as it was last read, without asking the
    /// file system whether the index changed since.
    ///
    /// A pack is never changed, so a row that names one is right for as long as the pack
    /// exists. Nothing else follows from this answer: an object that is not found can have
    /// been added since, and one that is found can have left the index, so a decision to
    /// keep or remove an object needs [`Self::lookup_midx`].
    fn recall_packed(&self, digest: &[u8; DIGEST_SIZE]) -> Option<(MidxRecord, String)> {
        let (reader, overlay) = {
            let st = self.midx_state.read().expect("midx lock");
            (st.reader.clone(), Arc::clone(&st.overlay))
        };
        let (rec, pack_name) = lookup_in(reader.as_deref(), &overlay, digest)?;
        (rec.pack_id() != LOOSE_PACK_ID)
            .then_some(pack_name)
            .flatten()
            .map(|name| (rec, name))
    }

    /// Read `digest` from the pack that the last read index names, when that still works.
    fn read_recalled(&self, digest: &[u8; DIGEST_SIZE], open: &mut OpenPack) -> Option<Arc<[u8]>> {
        let (rec, pack_name) = self.recall_packed(digest)?;
        // Every failure is left to the caller, which then asks the current index.
        self.read_from_open_pack(&pack_name, Some(rec.offset_or_size()), digest, 0, open)
            .ok()
            .flatten()
    }

    /// The pack and the offset in it that the last read index names for `digest`, to put
    /// many reads in the order of the files.
    pub(crate) fn place_in_packs(&self, digest: &[u8; DIGEST_SIZE]) -> Option<(String, u64)> {
        let (rec, pack_name) = self.recall_packed(digest)?;
        Some((pack_name, rec.offset_or_size()))
    }

    pub(crate) fn open_dag_view(&self) -> Result<Arc<DagView>> {
        let cur_stamp = self.dag_stamp();
        {
            let st = self.dag_state.lock().expect("dag mutex");
            if st.stamp == Some(cur_stamp)
                && let Some(ref existing) = st.view
            {
                return Ok(Arc::clone(existing));
            }
        }
        self.reload_dag_view_uncached()
    }

    pub(crate) fn load_or_open_dag_view_locked(&self) -> Result<Arc<DagView>> {
        self.open_dag_view()
    }

    /// Read `index/dag` and `index/dag.log`, with the same stamp rules as
    /// `refresh_midx_view`.
    fn reload_dag_view_uncached(&self) -> Result<Arc<DagView>> {
        let mut stamp = self.dag_stamp();
        let mut loaded = self.read_dag_files(&stamp);
        for _ in 0..INDEX_READ_RETRIES {
            let after = self.dag_stamp();
            if after == stamp {
                break;
            }
            stamp = after;
            loaded = self.read_dag_files(&stamp);
        }
        let view = Arc::new(loaded?);
        let mut st = self.dag_state.lock().expect("dag mutex");
        st.view = Some(Arc::clone(&view));
        st.stamp = Some(stamp);
        Ok(view)
    }

    fn dag_stamp(&self) -> IndexStamp {
        self.compute_index_stamp("index/dag", "index/dag.log", None)
    }

    fn read_dag_files(&self, stamp: &IndexStamp) -> Result<DagView> {
        let base = if stamp.base_len.is_some() {
            let io = RandomAccess::open_tier(
                &self.tier,
                #[cfg(feature = "fs")]
                self.local.as_ref(),
                "index/dag",
            )?;
            Some(Arc::new(DagFileReader::from_random_access(
                io,
                Some(self.manifest.algorithm()),
            )?))
        } else {
            None
        };
        if base.is_none() && stamp.log_len.is_some() {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                "orphaned index/dag.log without index/dag base file",
            ));
        }
        let base_count = base.as_ref().map_or(0, |b| b.entry_count());
        let raw_log = if stamp.log_len.is_some() {
            self.tier_get_optional("index/dag.log")?.unwrap_or_default()
        } else {
            Vec::new()
        };
        Ok(DagView {
            base,
            overlay: decode_dag_log(&raw_log, base_count),
        })
    }

    pub(crate) fn clear_dag_files_locked(&self) -> Result<()> {
        let _ = self.tier.remove("index/dag.log", None);
        let _ = self.tier.remove("index/dag", None);
        let mut st = self.dag_state.lock().expect("dag mutex");
        st.view = None;
        st.stamp = None;
        Ok(())
    }

    pub(crate) fn write_dag_base_locked(&self, bytes: &[u8]) -> Result<()> {
        self.tier.put("index/dag", bytes, false, None)?;
        let _ = self.tier.remove("index/dag.log", None);
        {
            let mut st = self.dag_state.lock().expect("dag mutex");
            st.view = None;
            st.stamp = None;
        }
        let _ = self.reload_dag_view_uncached()?;
        Ok(())
    }

    pub(crate) fn append_dag_log_locked(
        &self,
        log_chunk: &[u8],
        added_rows: &[DagRow],
    ) -> Result<()> {
        // The new row ids count from this view, so it must be the one on disk, not a copy
        // that a reader thread cached earlier.
        let prev = self.open_dag_view()?;
        let base_count = prev.base.as_ref().map_or(0, |b| b.entry_count());
        self.append_index_log_locked("index/dag.log", log_chunk, |raw| {
            dag_log_valid_len(raw, base_count)
        })?;
        let stamp = self.dag_stamp();
        let mut overlay = prev.overlay.clone();
        let start = prev.total_count();
        for (i, r) in added_rows.iter().enumerate() {
            overlay.by_digest.insert(r.digest, start + (i as u32));
            overlay.rows.push(r.clone());
        }
        let mut st = self.dag_state.lock().expect("dag mutex");
        st.view = Some(Arc::new(DagView {
            base: prev.base.clone(),
            overlay,
        }));
        st.stamp = Some(stamp);
        Ok(())
    }

    #[cfg(feature = "fs")]
    pub(crate) fn is_verified_loose(&self, digest: &[u8; DIGEST_SIZE], file_len: u64) -> bool {
        if let Some((rec, _)) = self.lookup_midx(digest)
            && rec.pack_id() == LOOSE_PACK_ID
            && rec.plain_size() == file_len
        {
            return true;
        }
        if let Ok(Some(vlog_raw)) = self.tier_get_optional("index/verified.log") {
            return decode_verified_log(&vlog_raw)
                .iter()
                .any(|(d, sz, _)| d == digest && *sz == file_len);
        }
        false
    }

    pub(crate) fn loose_key(&self, digest: &[u8; DIGEST_SIZE]) -> String {
        let hex = hex_encode(digest);
        format!(
            "objects/{}/{}/{}",
            self.manifest.algorithm().as_str(),
            &hex[..2],
            &hex[2..]
        )
    }

    #[cfg(feature = "fs")]
    pub(crate) fn loose_path_in(&self, lt: &LocalTier, digest: &[u8; DIGEST_SIZE]) -> PathBuf {
        let hex = hex_encode(digest);
        lt.root()
            .join("objects")
            .join(self.manifest.algorithm().as_str())
            .join(&hex[..2])
            .join(&hex[2..])
    }

    pub(crate) fn tombstone_key(&self, digest: &[u8; DIGEST_SIZE]) -> String {
        format!("{}.tombstone", self.loose_key(digest))
    }

    pub(crate) fn outboard_key(&self, digest: &[u8; DIGEST_SIZE]) -> String {
        format!("index/outboards/{}.bao", hex_encode(digest))
    }

    #[cfg(feature = "fs")]
    pub(crate) fn extracted_path_in(&self, lt: &LocalTier, digest: &[u8; DIGEST_SIZE]) -> PathBuf {
        lt.root()
            .join("index")
            .join("extracted")
            .join(hex_encode(digest))
    }

    /// Answer for many objects in a row which of them are erased.
    pub(crate) fn erased_objects(&self) -> ErasedObjects<'_> {
        ErasedObjects {
            engine: self,
            folders: RefCell::new(vec![ErasedFolder::Asked(0); 256]),
        }
    }

    /// The erased objects whose digest starts with `first`, or `None` when that folder
    /// cannot be listed.
    fn list_erased(&self, first: u8) -> Option<HashSet<[u8; DIGEST_SIZE]>> {
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let fan = hex_encode(&[first]);
            let dir = lt
                .root()
                .join("objects")
                .join(self.manifest.algorithm().as_str())
                .join(&fan);
            let entries = match fs::read_dir(&dir) {
                Ok(entries) => entries,
                Err(err) if err.kind() == io::ErrorKind::NotFound => {
                    return Some(HashSet::new());
                }
                Err(_) => return None,
            };
            let mut erased = HashSet::new();
            for entry in entries {
                let entry = entry.ok()?;
                let name = entry.file_name();
                if let Some(rest) = name.to_str().and_then(|n| n.strip_suffix(".tombstone"))
                    && let Some(digest) =
                        hex_decode_exact::<DIGEST_SIZE>(&format!("{fan}{rest}"), false)
                    && entry.path().is_file()
                {
                    erased.insert(digest);
                }
            }
            return Some(erased);
        }
        let _ = first;
        None
    }

    pub(crate) fn is_erased(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        #[cfg(test)]
        ERASED_CHECKS.with(|n| n.set(n.get() + 1));
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let hex = hex_encode(digest);
            return lt
                .root()
                .join("objects")
                .join(self.manifest.algorithm().as_str())
                .join(&hex[..2])
                .join(format!("{}.tombstone", &hex[2..]))
                .is_file();
        }
        self.tier.head(&self.tombstone_key(digest), None).is_ok()
    }

    pub(crate) fn loose_exists(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            return self.loose_path_in(lt, digest).is_file();
        }
        self.tier.head(&self.loose_key(digest), None).is_ok()
    }

    pub(crate) fn pack_exists(&self, pack_name: &str) -> bool {
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            return lt
                .root()
                .join("objects")
                .join("pack")
                .join(pack_name)
                .is_file();
        }
        self.tier
            .head(&format!("objects/pack/{pack_name}"), None)
            .is_ok()
    }

    #[inline]
    pub(crate) fn digest_of(&self, data: &[u8]) -> Result<[u8; DIGEST_SIZE]> {
        compute_digest_bytes(data, self.manifest.algorithm())
    }

    #[inline]
    pub(crate) fn wrap_digest(&self, raw: [u8; DIGEST_SIZE]) -> Digest {
        Digest::from_array_unchecked(self.manifest.algorithm(), raw)
    }

    #[cfg(feature = "fs")]
    pub(crate) fn file_matches_digest(&self, path: &Path, expected: &[u8; DIGEST_SIZE]) -> bool {
        open_readonly_shared(path)
            .ok()
            .and_then(|file| digest_stream(file, self.manifest.algorithm()).ok())
            .is_some_and(|d| d.as_bytes() == expected)
    }

    /// Whether the index lists `digest` as a blob although its bytes are structured.
    pub(crate) fn is_labelled_blob(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        self.lookup_midx(digest)
            .is_some_and(|(rec, _)| rec.kind_hint() != KIND_HINT_STRUCTURED)
    }

    /// Return the first of `digests` that is neither stored here nor erased (caller holds
    /// `index/seal.lock`).
    pub(crate) fn first_absent_locked<'d>(
        &self,
        digests: impl IntoIterator<Item = &'d [u8; DIGEST_SIZE]>,
    ) -> Option<&'d [u8; DIGEST_SIZE]> {
        let mut index = self.index_snapshot();
        digests
            .into_iter()
            .find(|d| !index.is_in_pack(d) && !index.has(d) && !self.is_erased(d))
    }

    /// Return an object that one of `roots` reaches and that is gone (caller holds
    /// `index/seal.lock`).
    ///
    /// Only roots that the last sweep or compact did not reach are followed. What those
    /// name can have been removed since, while they stayed because of other objects in
    /// their pack. Everything else is complete, or was incomplete when it was stored.
    ///
    /// A store with sources can hold a tree without its files, so a file that is absent
    /// there does not count as gone.
    pub(crate) fn first_gone_below_locked(
        &self,
        roots: &HashSet<[u8; DIGEST_SIZE]>,
    ) -> Result<Option<[u8; DIGEST_SIZE]>> {
        let suspects = match self.read_unreached()? {
            Unreached::Digests(listed) => roots
                .iter()
                .filter(|d| listed.binary_search(d).is_ok())
                .copied()
                .collect(),
            Unreached::Unknown => roots.iter().copied().collect::<Vec<_>>(),
        };
        if suspects.is_empty() {
            return Ok(None);
        }
        let cuts: BTreeSet<[u8; DIGEST_SIZE]> = crate::dag::load_pruned_cuts_by_namespace(self)?
            .into_values()
            .flatten()
            .collect();
        let mut seen: HashSet<[u8; DIGEST_SIZE]> = suspects.iter().copied().collect();
        let mut work = suspects;
        while let Some(digest) = work.pop() {
            if !self.is_labelled_structured(&digest) {
                continue;
            }
            let data = match self.get_local(&digest) {
                Ok(data) => data,
                Err(StoreError::ErasedObject { .. }) => continue,
                Err(other) => return Err(other),
            };
            let mut children = child_digests_tagged(self, &digest, WalkTag::Directory, &data)?;
            children.retain(|(child, _)| seen.insert(*child));
            let must_be_here = children
                .iter()
                .filter(|(child, tag)| {
                    let is_file = matches!(tag, WalkTag::LeafBlob | WalkTag::UntypedRoot);
                    !cuts.contains(child) && !(is_file && !self.sources.is_empty())
                })
                .map(|(child, _)| child);
            if let Some(gone) = self.first_absent_locked(must_be_here) {
                return Ok(Some(*gone));
            }
            work.extend(children.into_iter().map(|(child, _)| child));
        }
        Ok(None)
    }

    pub(crate) fn is_labelled_structured(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        self.lookup_midx(digest)
            .is_some_and(|(rec, _)| rec.kind_hint() == KIND_HINT_STRUCTURED)
    }

    fn read_unreached(&self) -> Result<Unreached> {
        let Some(raw) = self.tier_get_optional(UNREACHED_KEY)? else {
            return Ok(Unreached::Digests(Vec::new()));
        };
        let (rows, torn) = raw.as_chunks::<DIGEST_SIZE>();
        match rows.split_last() {
            Some((check, listed))
                if torn.is_empty()
                    && self.digest_of(&raw[..raw.len() - DIGEST_SIZE])? == *check =>
            {
                Ok(Unreached::Digests(listed.to_vec()))
            }
            _ => Ok(Unreached::Unknown),
        }
    }

    /// Record the structured objects that stay although nothing leads to them (caller holds
    /// `index/seal.lock`).
    ///
    /// This happens before their children are removed, so that a batch that names one of
    /// them later looks below it.
    pub(crate) fn write_unreached_locked(
        &self,
        unreached: BTreeSet<[u8; DIGEST_SIZE]>,
    ) -> Result<()> {
        if unreached.is_empty() {
            return self.tier.remove(UNREACHED_KEY, None);
        }
        let mut raw: Vec<u8> = unreached.into_iter().flatten().collect();
        let check = self.digest_of(&raw)?;
        raw.extend_from_slice(&check);
        self.tier.put(UNREACHED_KEY, &raw, false, None)?;
        Ok(())
    }

    /// Add to what [`Self::write_unreached_locked`] recorded.
    pub(crate) fn add_unreached_locked(
        &self,
        mut unreached: BTreeSet<[u8; DIGEST_SIZE]>,
    ) -> Result<()> {
        match self.read_unreached()? {
            Unreached::Digests(listed) => {
                unreached.extend(listed);
                self.write_unreached_locked(unreached)
            }
            // Every object is under suspicion already.
            Unreached::Unknown => Ok(()),
        }
    }

    /// Say that files are about to be removed that the index no longer lists.
    pub(crate) fn mark_removal_started(&self) -> Result<()> {
        self.tier.put(REMOVING_KEY, b"", false, None)?;
        Ok(())
    }

    pub(crate) fn mark_removal_finished(&self) -> Result<()> {
        self.tier.remove(REMOVING_KEY, None)
    }

    /// List the files that a sweep or compact left behind when it was killed, so that this
    /// sweep can remove them, and return the new index. `None` when nothing was left behind
    /// (caller holds `index/seal.lock`).
    pub(crate) fn index_left_behind_locked(&self) -> Result<Option<MultiPackIndex>> {
        if self.tier_head_len(REMOVING_KEY).is_none() {
            return Ok(None);
        }
        // A pack is written before its `.idx` and removed before it, so this belongs to none.
        let listed = self.tier.list("objects/pack/", None)?;
        let keys: HashSet<&str> = listed.iter().map(|meta| meta.key()).collect();
        for key in &keys {
            if let Some(stem) = key.strip_suffix(".idx")
                && !keys.contains(format!("{stem}.pack").as_str())
            {
                self.tier.remove(key, None)?;
            }
        }
        let midx = self.full_rebuild_midx_locked(&BTreeSet::new(), &BTreeSet::new())?;
        self.mark_removal_finished()?;
        Ok(Some(midx))
    }

    /// Remove a pack and its `.idx`, which the index no longer lists.
    pub(crate) fn remove_pack(&self, pack_name: &str) -> Result<()> {
        self.close_pack_cache(pack_name);
        let stem = pack_name.strip_suffix(".pack").unwrap_or(pack_name);
        self.tier
            .remove(&format!("objects/pack/{pack_name}"), None)?;
        self.tier.remove(&format!("objects/pack/{stem}.idx"), None)
    }

    /// Rebuild the index if it lists one of `digests` in a pack that is gone (caller holds
    /// `index/seal.lock`).
    pub(crate) fn drop_vanished_packs_locked<'d>(
        &self,
        digests: impl IntoIterator<Item = &'d [u8; DIGEST_SIZE]>,
    ) -> Result<()> {
        let packs: HashSet<String> = digests
            .into_iter()
            .filter_map(|d| self.lookup_midx(d)?.1)
            .collect();
        if packs.iter().any(|name| !self.pack_exists(name)) {
            self.full_rebuild_midx_locked(&BTreeSet::new(), &BTreeSet::new())?;
        }
        Ok(())
    }

    pub(crate) fn has_local(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        self.stat_raw(digest).location().is_present()
    }

    #[cfg(feature = "fs")]
    pub(crate) fn append_verified_log_locked(
        &self,
        digest: &[u8; DIGEST_SIZE],
        size: u64,
        kind_hint: u8,
    ) -> Result<()> {
        let record = encode_verified_log_entry(digest, size, kind_hint);
        let _vguard = self.vlog_lock.lock().expect("vlog mutex");
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let index_dir = lt.root().join("index");
            io_at(fs::create_dir_all(&index_dir), "create_dir_all", &index_dir)?;
            let vlog_path = index_dir.join("verified.log");
            let mut file = io_at(
                OpenOptions::new()
                    .create(true)
                    .append(true)
                    .open(&vlog_path),
                "open_verified_log",
                &vlog_path,
            )?;
            io_at(file.write_all(&record), "write_verified_log", &vlog_path)?;
            sync_file(&file, self.durability.to_os_durability())?;
            self.invalidate_midx_cache();
            return Ok(());
        }
        let mut buf = self
            .tier_get_optional("index/verified.log")?
            .unwrap_or_default();
        buf.extend_from_slice(&record);
        self.tier.put("index/verified.log", &buf, false, None)?;
        self.invalidate_midx_cache();
        Ok(())
    }

    #[cfg(feature = "fs")]
    pub(crate) fn append_verified_log(
        &self,
        digest: &[u8; DIGEST_SIZE],
        size: u64,
        kind_hint: u8,
    ) -> Result<()> {
        let guard = self.acquire_seal_lock()?;
        let res = self.append_verified_log_locked(digest, size, kind_hint);
        guard.release();
        res
    }

    /// Single pack-sealing chokepoint under `index/seal.lock`: enforces tombstones
    /// (`strict_erased = true` fails closed with [`StoreError::ErasedObject`];
    /// `strict_erased = false` filters tombstoned entries during `compact()`), verifies
    /// acyclic `<= MAX_PACK_REF_DEPTH` delta chains, and writes `.pack` + `.idx` to
    /// `self.tier`.
    pub(crate) fn seal_pack_batches_locked(
        &self,
        batches: &[Vec<PackInputEntry>],
        strict_erased: bool,
    ) -> Result<Vec<NewSealedPack>> {
        if batches.is_empty() {
            return Ok(Vec::new());
        }
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let pack_dir = lt.root().join("objects").join("pack");
            io_at(fs::create_dir_all(&pack_dir), "create_dir_all", &pack_dir)?;
        }
        let alg = self.manifest.algorithm();
        let erased = self.erased_objects();
        let mut sealed = Vec::with_capacity(batches.len());

        for batch_entries in batches {
            let mut filtered = Vec::with_capacity(batch_entries.len());
            let mut hints = HashMap::with_capacity(batch_entries.len());
            for entry in batch_entries {
                if erased.has(entry.digest()) {
                    if strict_erased {
                        return Err(StoreError::ErasedObject {
                            message: format!(
                                "cannot publish erased object {}",
                                hex_encode(entry.digest())
                            ),
                        });
                    }
                    continue;
                }
                hints.insert(*entry.digest(), entry.kind_hint());
                filtered.push(entry.clone());
            }
            if filtered.is_empty() {
                continue;
            }
            // If `strict_erased == false` dropped a delta base that had just been erased,
            // make sure any child referencing a dropped base is re-encoded or rejected.
            if !strict_erased && filtered.len() != batch_entries.len() {
                let kept_set: HashSet<[u8; DIGEST_SIZE]> =
                    filtered.iter().map(|e| *e.digest()).collect();
                for entry in &filtered {
                    if let Some(rd) = entry.ref_digest()
                        && !kept_set.contains(rd)
                    {
                        return Err(StoreError::ErasedObject {
                            message: format!(
                                "pack base {} was concurrently erased",
                                hex_encode(rd)
                            ),
                        });
                    }
                }
            }
            crate::pack::validate_pack_ref_depths(&filtered)?;
            let (pack_bytes, idx_bytes, pack_digest) = build_pack_and_idx(&filtered, alg)?;
            let decoded_idx = decode_idx(&idx_bytes, alg)?;
            let stem = hex_encode(&pack_digest);
            let pack_name = format!("{stem}.pack");
            self.tier.put(
                &format!("objects/pack/{pack_name}"),
                &pack_bytes,
                true,
                None,
            )?;
            self.tier
                .put(&format!("objects/pack/{stem}.idx"), &idx_bytes, true, None)?;
            let rows = decoded_idx
                .iter()
                .map(|r| (r, hints.get(&r.digest).copied().unwrap_or(0)))
                .collect();
            sealed.push(NewSealedPack {
                pack_name,
                entries: rows,
            });
        }
        Ok(sealed)
    }

    /// Save one object that a source sent and that was verified, under `index/seal.lock`.
    ///
    /// It never fetches missing parents, which would wait for the same lock.
    pub(crate) fn persist_fetched_object(
        &self,
        digest: &[u8; DIGEST_SIZE],
        data: &[u8],
        kind_hint: u8,
    ) -> Result<()> {
        if !self.tier.capabilities().conditional_put {
            return Ok(());
        }
        // Without a writer lease: every file is written under the seal lock, and a sweep takes
        // that lock before it removes anything.
        if (data.len() as u64) > self.policy.pack_threshold() {
            return self.with_seal_lock(|| {
                self.publish_loose_bytes_locked(digest, data, kind_hint)?;
                self.record_published_in_index_locked(
                    &[],
                    &[(*digest, data.len() as u64, kind_hint)],
                    &BTreeSet::new(),
                    &BTreeSet::new(),
                    &[],
                    false,
                )
            });
        }
        let entry = encode_entry(&self.policy, *digest, data, kind_hint)?;
        self.with_seal_lock(|| {
            let sealed = self.seal_pack_batches_locked(&[vec![entry]], true)?;
            let new_ver = if data.starts_with(b"\x86\x44SRV1")
                && let Ok(v) = Version::decode(data)
            {
                vec![(*digest, v)]
            } else {
                Vec::new()
            };
            self.record_published_in_index_locked(
                &sealed,
                &[],
                &BTreeSet::new(),
                &BTreeSet::new(),
                &new_ver,
                false,
            )
        })
    }

    #[cfg(feature = "fs")]
    pub(crate) fn note_failed_save(&self) {
        self.failed_save_ns.store(self.now_ns(), Ordering::Relaxed);
    }

    /// Whether a fetched group could not be saved in the last [`SAVE_RETRY_NS`].
    #[cfg(feature = "fs")]
    pub(crate) fn failed_to_save_lately(&self) -> bool {
        let failed = self.failed_save_ns.load(Ordering::Relaxed);
        let age = self.now_ns().checked_sub(failed);
        failed != 0 && age.is_some_and(|age| age < SAVE_RETRY_NS)
    }

    /// Save the chunks and recipes in `stage`, which sources sent and which were verified, and
    /// leave it empty. An object that was erased meanwhile is left out.
    #[cfg(feature = "fs")]
    pub(crate) fn persist_fetched_stage(&self, stage: &mut PackStage) -> Result<()> {
        let saved = self.with_writer_lease(|| {
            stage.write_pending()?;
            self.with_seal_lock(|| {
                let erased = self.erased_objects();
                stage.withdraw(&self.policy, |digest| erased.has(digest))?;
                let mut sealed = stage.publish_locked(self)?;
                sealed.extend(self.seal_pack_batches_locked(&[stage.take_pending()], false)?);
                self.record_published_in_index_locked(
                    &sealed,
                    &[],
                    &BTreeSet::new(),
                    &BTreeSet::new(),
                    &[],
                    false,
                )
            })
        });
        stage.clear();
        saved
    }

    /// Run `work` while a writer lease keeps a sweep away from staged files.
    #[cfg(feature = "fs")]
    fn with_writer_lease(&self, work: impl FnOnce() -> Result<()>) -> Result<()> {
        let writer_id = self.random_hex_id(16);
        let process = std::process::id();
        let lease = WriterLease::new(
            &writer_id,
            u64::from(process),
            self.now_ns(),
            self.random_hex_id(8),
            process_start_time(process),
        )?;
        let lease_rel = format!("index/writers/{writer_id}.cbor");
        self.tier.put(&lease_rel, &lease.encode(), false, None)?;
        let res = work();
        let _ = self.tier.remove(&lease_rel, None);
        res
    }

    fn with_seal_lock(&self, work: impl FnOnce() -> Result<()>) -> Result<()> {
        let guard = self.acquire_seal_lock()?;
        let res = work();
        guard.release();
        res
    }

    pub(crate) fn publish_loose_bytes_locked(
        &self,
        digest: &[u8; DIGEST_SIZE],
        data: &[u8],
        _kind_hint: u8,
    ) -> Result<()> {
        if self.is_erased(digest) {
            return Err(StoreError::ErasedObject {
                message: format!("cannot publish erased object {}", hex_encode(digest)),
            });
        }
        let loose_key = self.loose_key(digest);
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let loose_path = self.loose_path_in(lt, digest);
            let need_heal = loose_path.is_file() && !self.file_matches_digest(&loose_path, digest);
            if need_heal {
                remove_sealed_all(&loose_path)?;
            }
            lt.put(&loose_key, data, !need_heal, None)?;
            let _ = seal_readonly(&loose_path);
        } else {
            self.tier.put(&loose_key, data, true, None)?;
        }
        #[cfg(not(feature = "fs"))]
        {
            self.tier.put(&loose_key, data, true, None)?;
        }

        #[cfg(feature = "blake3")]
        if self.manifest.algorithm() == Algorithm::Blake3 {
            let (_root, outboard) = build_bao_outboard(data);
            self.tier
                .put(&self.outboard_key(digest), &outboard, true, None)?;
        }
        Ok(())
    }

    /// Update `index/midx` (appending to L0 `index/midx.log` when `< 1,024` delta entries,
    /// or stream-folding into `index/midx` otherwise) and synchronously update `index/dag`
    /// for `new_versions` (caller holds `index/seal.lock`).
    pub(crate) fn record_published_in_index_locked(
        &self,
        new_packs: &[NewSealedPack],
        new_loose: &[([u8; DIGEST_SIZE], u64, u8)],
        exclude_packs: &BTreeSet<String>,
        exclude_loose: &BTreeSet<[u8; DIGEST_SIZE]>,
        new_versions: &[([u8; DIGEST_SIZE], Version)],
        force_fold: bool,
    ) -> Result<()> {
        for &(d, _, _) in new_loose {
            if self.is_erased(&d) {
                return Err(StoreError::ErasedObject {
                    message: format!("cannot index erased object {}", hex_encode(&d)),
                });
            }
        }

        let (reader_opt, overlay) = self.refresh_midx_view();
        let added_count: usize =
            new_loose.len() + new_packs.iter().map(|p| p.entries.len()).sum::<usize>();
        let can_append_l0 = !force_fold
            && exclude_packs.is_empty()
            && exclude_loose.is_empty()
            && reader_opt.is_some()
            && added_count > 0
            && overlay.len() + added_count < MIDX_LOG_FOLD_THRESHOLD;

        if can_append_l0 {
            self.append_midx_log_bytes_locked(reader_opt, &overlay, new_packs, new_loose)?;
        } else if force_fold
            || !exclude_packs.is_empty()
            || !exclude_loose.is_empty()
            || added_count > 0
            || overlay.len() > 0
            || reader_opt.is_none()
        {
            let _ = self.fold_or_rebuild_midx_locked(
                new_packs,
                new_loose,
                exclude_packs,
                exclude_loose,
            )?;
        }

        if !new_versions.is_empty() {
            update_dag_locked(self, new_versions)?;
        }
        Ok(())
    }

    /// Append to `index/midx.log` and cache the result. `reader` and `overlay` are the index
    /// as read under the seal lock: a reader thread can put an older copy in the cache at
    /// any time, so the cached one is no base to extend.
    fn append_midx_log_bytes_locked(
        &self,
        reader: Option<Arc<MidxFileReader>>,
        overlay: &MidxOverlay,
        new_packs: &[NewSealedPack],
        new_loose: &[([u8; DIGEST_SIZE], u64, u8)],
    ) -> Result<()> {
        let chunk = encode_midx_log_delta(new_packs, new_loose);
        self.append_index_log_locked("index/midx.log", &chunk, midx_log_valid_len)?;
        let stamp = self.midx_stamp();
        let mut next_overlay = overlay.clone();
        for p in new_packs {
            next_overlay.insert_pack(p);
        }
        for &(d, sz, kh) in new_loose {
            next_overlay.insert_loose(d, sz, kh);
        }
        let mut st = self.midx_state.write().expect("midx lock");
        st.reader = reader;
        st.overlay = Arc::new(next_overlay);
        st.stamp = Some(stamp);
        Ok(())
    }

    pub(crate) fn fold_or_rebuild_midx_locked(
        &self,
        new_packs: &[NewSealedPack],
        new_loose: &[([u8; DIGEST_SIZE], u64, u8)],
        exclude_packs: &BTreeSet<String>,
        exclude_loose: &BTreeSet<[u8; DIGEST_SIZE]>,
    ) -> Result<Vec<u8>> {
        let mut all_packs: Vec<NewSealedPack> = Vec::new();
        let mut all_loose: Vec<([u8; DIGEST_SIZE], u64, u8)> = Vec::new();

        if let Some(raw_log) = self.tier_get_optional("index/midx.log")? {
            let (lp, ll) = decode_midx_log(&raw_log);
            all_packs.extend(lp);
            all_loose.extend(ll);
        }
        if let Some(raw_vlog) = self.tier_get_optional("index/verified.log")? {
            all_loose.extend(decode_verified_log(&raw_vlog));
        }
        all_packs.extend_from_slice(new_packs);
        all_loose.extend_from_slice(new_loose);

        if let Ok(base_reader) = self.open_midx_reader_verified() {
            let erased = self.erased_objects();
            let is_loose = |d: &[u8; DIGEST_SIZE]| !erased.has(d) && self.loose_exists(d);
            if let Ok(midx_bytes) = fold_midx_streaming(
                &base_reader,
                &all_packs,
                &all_loose,
                exclude_packs,
                exclude_loose,
                is_loose,
                self.manifest.algorithm(),
            ) {
                self.write_midx_bytes_locked(&midx_bytes)?;
                return Ok(midx_bytes);
            }
        }

        let (_, bytes) = self.full_rebuild_midx_bytes_locked(exclude_packs, exclude_loose)?;
        Ok(bytes)
    }

    /// Backwards-compatible wrapper folding L0 into `index/midx`, decoding `MultiPackIndex`,
    /// and updating `index/dag` for `new_versions` (caller holds `index/seal.lock`).
    pub(crate) fn merge_or_rebuild_midx_locked(
        &self,
        new_packs: &[NewSealedPack],
        exclude_packs: &BTreeSet<String>,
        exclude_loose: &BTreeSet<[u8; DIGEST_SIZE]>,
        new_versions: &[([u8; DIGEST_SIZE], Version)],
    ) -> Result<MultiPackIndex> {
        let bytes =
            self.fold_or_rebuild_midx_locked(new_packs, &[], exclude_packs, exclude_loose)?;
        let decoded = decode_midx(&bytes, self.manifest.algorithm())?;
        if !new_versions.is_empty() {
            update_dag_locked(self, new_versions)?;
        }
        Ok(decoded)
    }

    fn write_midx_bytes_locked(&self, midx_bytes: &[u8]) -> Result<()> {
        self.tier.put("index/midx", midx_bytes, false, None)?;
        let _ = self.tier.remove("index/midx.log", None);
        let _ = self.tier.remove("index/verified.log", None);
        {
            let mut st = self.midx_state.write().expect("midx lock");
            st.reader = None;
            st.overlay = Arc::new(MidxOverlay::default());
            st.stamp = None;
        }
        let _ = self.refresh_midx_view();
        Ok(())
    }

    fn full_rebuild_midx_bytes_locked(
        &self,
        exclude_packs: &BTreeSet<String>,
        exclude_loose: &BTreeSet<[u8; DIGEST_SIZE]>,
    ) -> Result<(MultiPackIndex, Vec<u8>)> {
        let erased = self.erased_objects();
        let mut pack_names = Vec::new();
        let mut records_by_digest: BTreeMap<[u8; DIGEST_SIZE], MidxRecord> = BTreeMap::new();

        let pack_entries = self.tier.list("objects/pack/", None)?;
        let mut pack_keys = Vec::new();
        for meta in pack_entries {
            let key = meta.key();
            let name = key.rsplit('/').next().unwrap_or(key);
            if !is_staged_or_hidden(name)
                && name.ends_with(".pack")
                && !exclude_packs.contains(name)
            {
                pack_keys.push((name.to_owned(), key.to_owned(), meta.size()));
            }
        }
        pack_keys.sort_by(|a, b| a.0.cmp(&b.0));

        for (pos, (pack_name, pack_key, _pack_sz)) in pack_keys.into_iter().enumerate() {
            let pack_id = u32::try_from(pos + 1).expect("pack count fits u32");
            let idx = decode_idx(
                &self.pack_idx_bytes_locked(&pack_name)?,
                self.manifest.algorithm(),
            )?;
            let pack_io = RandomAccess::open_tier(
                &self.tier,
                #[cfg(feature = "fs")]
                self.local.as_ref(),
                &pack_key,
            )?;
            pack_names.push(pack_name);
            for row in idx.iter() {
                if erased.has(&row.digest) {
                    continue;
                }
                let mut kh_buf = [0u8; 1];
                let kh = if pack_io.read_exact_at(row.offset, &mut kh_buf).is_ok() {
                    kh_buf[0]
                } else {
                    0
                };
                // An object can be in two packs under different labels. The structured one
                // counts, because sweep follows the references of nothing else.
                let kh = records_by_digest
                    .get(&row.digest)
                    .map_or(kh, |known| kh.max(known.kind_hint()));
                records_by_digest.insert(
                    row.digest,
                    MidxRecord::new(row.digest, pack_id, row.offset, row.plain_size, kh, 0)?,
                );
            }
        }

        let alg_prefix = format!("objects/{}/", self.manifest.algorithm().as_str());
        let loose_listed = self.tier.list(&alg_prefix, None)?;
        for meta in loose_listed {
            let key = meta.key();
            let Some((fan, rest)) = parse_loose_object_rel(key, &alg_prefix) else {
                continue;
            };
            let expected_hex = format!("{fan}{rest}");
            let data = self.tier.get(key, None)?;
            let digest = self.digest_of(&data)?;
            if hex_encode(&digest) != expected_hex {
                return Err(StoreError::Integrity {
                    message: format!("loose object {key} digest mismatch"),
                });
            }
            if exclude_loose.contains(&digest) || erased.has(&digest) {
                continue;
            }
            // A loose file carries no label, so its bytes decide.
            let kh = kind_hint_of(&data);
            let record = match records_by_digest.get(&digest) {
                None => MidxRecord::loose(digest, data.len() as u64, kh),
                Some(packed) if packed.kind_hint() < kh => MidxRecord::new(
                    digest,
                    packed.pack_id(),
                    packed.offset_or_size(),
                    packed.plain_size(),
                    kh,
                    0,
                )?,
                Some(_) => continue,
            };
            records_by_digest.insert(digest, record);
        }

        let records: Vec<MidxRecord> = records_by_digest.into_values().collect();
        let midx_bytes = build_midx(&pack_names, &records, self.manifest.algorithm())?;
        let decoded = decode_midx(&midx_bytes, self.manifest.algorithm())?;
        self.write_midx_bytes_locked(&midx_bytes)?;
        Ok((decoded, midx_bytes))
    }

    pub(crate) fn full_rebuild_midx_locked(
        &self,
        exclude_packs: &BTreeSet<String>,
        exclude_loose: &BTreeSet<[u8; DIGEST_SIZE]>,
    ) -> Result<MultiPackIndex> {
        let (decoded, _) = self.full_rebuild_midx_bytes_locked(exclude_packs, exclude_loose)?;
        Ok(decoded)
    }

    pub(crate) fn rebuild_index(&self) -> Result<MultiPackIndex> {
        let guard = self.acquire_seal_lock()?;
        let res = self.full_rebuild_midx_locked(&BTreeSet::new(), &BTreeSet::new());
        guard.release();
        res
    }

    pub(crate) fn load_or_sync_full_midx_locked(&self) -> Result<MultiPackIndex> {
        if self.tier_head_len("index/midx.log").is_none()
            && self.tier_head_len("index/verified.log").is_none()
            && let Ok(Some(bytes)) = self.tier_get_optional("index/midx")
            && let Ok(decoded) = decode_midx(&bytes, self.manifest.algorithm())
        {
            return Ok(decoded);
        }
        self.merge_or_rebuild_midx_locked(&[], &BTreeSet::new(), &BTreeSet::new(), &[])
    }

    /// Load the full decoded [`MultiPackIndex`] (folding any pending `midx.log` or
    /// `verified.log` rows first) for dense-ordinal `sweep()` bitsets.
    pub(crate) fn load_or_sync_full_midx(&self) -> Result<MultiPackIndex> {
        if self.tier_head_len("index/midx.log").is_none()
            && self.tier_head_len("index/verified.log").is_none()
            && let Ok(Some(bytes)) = self.tier_get_optional("index/midx")
            && let Ok(decoded) = decode_midx(&bytes, self.manifest.algorithm())
        {
            return Ok(decoded);
        }
        let guard = self.acquire_seal_lock()?;
        let res = self.merge_or_rebuild_midx_locked(&[], &BTreeSet::new(), &BTreeSet::new(), &[]);
        guard.release();
        res
    }

    pub(crate) fn close_pack_cache(&self, pack_name: &str) {
        let mut pcache = self.pack_cache.lock().expect("pack cache mutex");
        pcache.meta_by_name.remove(pack_name);
    }

    fn load_pack_meta(&self, pack_name: &str) -> Result<Option<PackMetaEntry>> {
        if let Some(hit) = self
            .pack_cache
            .lock()
            .expect("pack cache mutex")
            .meta_by_name
            .get(pack_name)
            .cloned()
        {
            return Ok(Some(hit));
        }
        let pack_key = format!("objects/pack/{pack_name}");
        let stem = pack_name.strip_suffix(".pack").unwrap_or(pack_name);
        let idx_key = format!("objects/pack/{stem}.idx");
        let raw_idx_opt = self.tier_get_optional(&idx_key)?;
        let pack_len = match self.tier.head(&pack_key, None) {
            Ok(meta) => meta.size(),
            Err(StoreError::MissingObject { .. }) => return Ok(None),
            Err(other) => return Err(other),
        };
        if pack_len < 16 + (DIGEST_SIZE as u64) {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                format!("pack {pack_name} is truncated"),
            ));
        }
        let Some(raw_idx) = raw_idx_opt else {
            return Ok(None);
        };
        let idx = Arc::new(decode_idx(&raw_idx, self.manifest.algorithm())?);
        let mut offsets: Vec<u64> = idx.iter().map(|r| r.offset).collect();
        offsets.sort_unstable();
        let entry = PackMetaEntry {
            idx,
            sorted_offsets: Arc::<[u64]>::from(offsets),
            pack_len,
        };
        self.pack_cache
            .lock()
            .expect("pack cache mutex")
            .insert_meta(pack_name.to_owned(), entry.clone());
        Ok(Some(entry))
    }

    /// Read and decompress one packed entry via `RandomAccess` (`pread` / `get_range`)
    /// without loading the entire `.pack` file into RAM or holding a cache lock across I/O.
    fn read_from_pack(
        &self,
        pack_name: &str,
        offset: u64,
        digest: &[u8; DIGEST_SIZE],
    ) -> Result<Option<Arc<[u8]>>> {
        self.read_from_pack_with_depth(pack_name, Some(offset), digest, 0)
    }

    pub(crate) fn read_from_pack_with_depth(
        &self,
        pack_name: &str,
        offset_hint: Option<u64>,
        digest: &[u8; DIGEST_SIZE],
        depth: usize,
    ) -> Result<Option<Arc<[u8]>>> {
        let mut open = OpenPack::default();
        self.read_from_open_pack(pack_name, offset_hint, digest, depth, &mut open)
    }

    /// Read one packed entry, from the file in `open` when that is the right pack. The file
    /// that was read stays in `open`.
    fn read_from_open_pack(
        &self,
        pack_name: &str,
        offset_hint: Option<u64>,
        digest: &[u8; DIGEST_SIZE],
        depth: usize,
        open: &mut OpenPack,
    ) -> Result<Option<Arc<[u8]>>> {
        if depth > MAX_PACK_REF_DEPTH {
            return Err(StoreError::format(
                FormatErrorKind::MaxDepth,
                "pack delta reference chain exceeds maximum depth",
            ));
        }
        if let Some(cached) = self
            .pack_cache
            .lock()
            .expect("pack cache mutex")
            .plain_cache
            .get(digest)
        {
            return Ok(Some(cached));
        }

        let Some(meta) = self.load_pack_meta(pack_name)? else {
            return Ok(None);
        };
        let Some(idx_row) = meta.idx.lookup(digest) else {
            return Ok(None);
        };
        let entry_offset = offset_hint.unwrap_or(idx_row.offset);
        if entry_offset != idx_row.offset {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("pack {pack_name} midx offset disagrees with idx offset"),
            ));
        }

        let pos = meta
            .sorted_offsets
            .partition_point(|&off| off < entry_offset);
        let body_end = meta.pack_len.saturating_sub(DIGEST_SIZE as u64);
        let slice_end = if pos + 1 < meta.sorted_offsets.len() {
            meta.sorted_offsets[pos + 1]
        } else {
            body_end
        };
        if slice_end <= entry_offset || slice_end > body_end {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("pack {pack_name} entry span [{entry_offset}..{slice_end}) is invalid"),
            ));
        }
        let span_u64 = slice_end - entry_offset;
        if span_u64 > self.limits.max_pack_entry_bytes.saturating_add(128) {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!("pack {pack_name} entry compressed span exceeds max_pack_entry_bytes"),
            ));
        }
        let slice_len = usize::try_from(span_u64).unwrap_or(usize::MAX);

        if !matches!(&open.0, Some((name, _)) if name == pack_name) {
            // Two packs are never open at the same time.
            open.0 = None;
            let Some(io) = self.open_pack(pack_name)? else {
                return Ok(None);
            };
            open.0 = Some((pack_name.to_owned(), io));
        }
        let (_, pack_io) = open.0.as_ref().expect("the pack was just opened");

        let mut raw = vec![0u8; slice_len];
        pack_io.read_exact_at(entry_offset, &mut raw)?;
        let hdr = decode_pack_entry_header(&raw, 0, Some(raw.len()))?;
        if hdr.encoding != idx_row.encoding || hdr.plain_size != idx_row.plain_size {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("pack {pack_name} entry header disagrees with idx row"),
            ));
        }
        let Some(payload) = usize::try_from(hdr.payload_len)
            .ok()
            .and_then(|n| hdr.payload_offset.checked_add(n))
            .and_then(|end| raw.get(hdr.payload_offset..end))
        else {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                format!("pack {pack_name} entry payload is truncated"),
            ));
        };
        if crc32c(payload) != idx_row.crc32c {
            return Err(StoreError::Integrity {
                message: format!("pack {pack_name} entry CRC32C mismatch"),
            });
        }

        let ref_arc = if hdr.encoding.requires_ref() {
            let ref_d = hdr.ref_digest.ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::MissingRefTarget,
                    format!("pack {pack_name} dict/delta entry missing ref_digest"),
                )
            })?;
            Some(
                self.read_from_open_pack(pack_name, None, &ref_d, depth + 1, open)?
                    .ok_or_else(|| {
                        StoreError::format(
                            FormatErrorKind::MissingRefTarget,
                            format!("pack {pack_name} ref_digest target missing"),
                        )
                    })?,
            )
        } else {
            None
        };

        let plain = decompress_pack_payload_bounded(
            hdr.encoding,
            hdr.plain_size,
            payload,
            ref_arc.as_deref(),
            self.limits.max_pack_entry_bytes,
        )?;
        if &self.digest_of(&plain)? != digest {
            return Err(StoreError::Integrity {
                message: format!(
                    "packed object {} failed digest verification",
                    hex_encode(digest)
                ),
            });
        }
        let arc_plain = Arc::<[u8]>::from(plain);
        self.pack_cache
            .lock()
            .expect("pack cache mutex")
            .plain_cache
            .insert(*digest, Arc::clone(&arc_plain));
        Ok(Some(arc_plain))
    }

    /// Open a pack and check its header. `None` when it does not exist.
    fn open_pack(&self, pack_name: &str) -> Result<Option<RandomAccess>> {
        #[cfg(test)]
        PACK_OPENS.with(|n| n.set(n.get() + 1));
        let pack_io = match RandomAccess::open_tier(
            &self.tier,
            #[cfg(feature = "fs")]
            self.local.as_ref(),
            &format!("objects/pack/{pack_name}"),
        ) {
            Ok(io) => io,
            Err(StoreError::MissingObject { .. }) => return Ok(None),
            Err(other) => return Err(other),
        };
        let mut head = [0u8; 16];
        pack_io.read_exact_at(0, &mut head)?;
        if &head[..8] != crate::pack::MAGIC_PACK {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "pack magic must be b\"SRPACK\\x00\\x01\"",
            ));
        }
        if head[8..12] != [0; 4] {
            return Err(StoreError::format(
                FormatErrorKind::UnsupportedFlags,
                "on-disk pack header flags or reserved bits are non-zero",
            ));
        }
        Ok(Some(pack_io))
    }

    /// Return where `digest` is now, for a caller that only wants to know.
    ///
    /// A pack that exists has the objects that the last read index names for it. So this
    /// reads the index again only for an object that is not in such a pack.
    pub(crate) fn stat_for_reading(&self, digest: &[u8; DIGEST_SIZE]) -> ObjectStat {
        if let Some((rec, pack_name)) = self.recall_packed(digest)
            && !self.is_erased(digest)
            && self.pack_exists(&pack_name)
        {
            return ObjectStat::new(
                self.wrap_digest(*digest),
                rec.plain_size(),
                ObjectLocation::Packed,
                Some(pack_name),
            );
        }
        self.stat_raw(digest)
    }

    /// Return where `digest` is according to the index as it is on disk now.
    pub(crate) fn stat_raw(&self, digest: &[u8; DIGEST_SIZE]) -> ObjectStat {
        let wrapped = self.wrap_digest(*digest);
        if self.is_erased(digest) {
            return ObjectStat::new(wrapped, 0, ObjectLocation::Erased, None);
        }
        for attempt in 0..2 {
            if let Some((rec, pack_name_opt)) = self.lookup_midx(digest) {
                if rec.pack_id() == LOOSE_PACK_ID {
                    if self.loose_exists(digest) {
                        return ObjectStat::new(
                            wrapped,
                            rec.plain_size(),
                            ObjectLocation::Loose,
                            None,
                        );
                    }
                    return ObjectStat::new(wrapped, 0, ObjectLocation::Absent, None);
                }
                let pname = pack_name_opt.as_deref().unwrap_or("");
                if !pname.is_empty() && self.pack_exists(pname) {
                    return ObjectStat::new(
                        wrapped,
                        rec.plain_size(),
                        ObjectLocation::Packed,
                        pack_name_opt,
                    );
                }
                if attempt == 0 {
                    self.close_pack_cache(pname);
                    self.invalidate_midx_cache();
                    continue;
                }
            }
            break;
        }
        if let Some(len) = self.tier_head_len(&self.loose_key(digest)) {
            return ObjectStat::new(wrapped, len, ObjectLocation::Loose, None);
        }
        ObjectStat::new(wrapped, 0, ObjectLocation::Absent, None)
    }

    pub(crate) fn build_listing(&self, include_pack_sizes: bool) -> Result<TierListing> {
        let mut packs = Vec::new();
        let mut pack_sizes = BTreeMap::new();
        for meta in self.tier.list("objects/pack/", None)? {
            let key = meta.key();
            let name = key.rsplit('/').next().unwrap_or(key);
            if !is_staged_or_hidden(name) && name.ends_with(".pack") {
                packs.push(name.to_owned());
                if include_pack_sizes {
                    pack_sizes.insert(name.to_owned(), meta.size());
                }
            }
        }
        packs.sort();

        let mut loose_set = BTreeSet::new();
        let alg_prefix = format!("objects/{}/", self.manifest.algorithm().as_str());
        for meta in self.tier.list(&alg_prefix, None)? {
            let key = meta.key();
            let Some((fan, rest)) = parse_loose_object_rel(key, &alg_prefix) else {
                continue;
            };
            let hex_name = format!("{fan}{rest}");
            if let Some(d) = hex_decode_exact::<DIGEST_SIZE>(&hex_name, false) {
                loose_set.insert(d);
            }
        }

        TierListing::new(
            *self.manifest.store_id(),
            packs,
            loose_set.into_iter().collect(),
            pack_sizes,
        )
    }

    pub(crate) fn write_listing_to_tier(
        &self,
        key: &str,
        include_pack_sizes: bool,
    ) -> Result<TierListing> {
        let listing = self.build_listing(include_pack_sizes)?;
        self.tier.put(key, &listing.encode(), false, None)?;
        Ok(listing)
    }

    #[cfg(feature = "fs")]
    pub(crate) fn write_listing(&self, key: &str, include_pack_sizes: bool) -> Result<PathBuf> {
        let root = self.expect_root()?;
        let _ = self.write_listing_to_tier(key, include_pack_sizes)?;
        Ok(root.join(key))
    }

    fn remote_pack_size(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        pack_key: &str,
        grant: Option<&Grant>,
    ) -> Result<u64> {
        let cache_key = (source_idx, pack_key.to_owned());
        if let Some(&sz) = self
            .source_cache
            .lock()
            .expect("source cache mutex")
            .pack_sizes
            .get(&cache_key)
        {
            return Ok(sz);
        }
        let sz = source.head(pack_key, grant)?.size();
        self.source_cache
            .lock()
            .expect("source cache mutex")
            .pack_sizes
            .insert(cache_key, sz);
        Ok(sz)
    }

    /// Return the packs of a source, reading its listing if `refresh` is set or the listing
    /// is not known yet.
    ///
    /// A pack index that cannot be read hides only its own pack. A listing that could not be
    /// read is an error and is not kept, so the next call reads it again.
    pub(crate) fn source_packs(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        grant: Option<&Grant>,
        refresh: bool,
    ) -> Result<SourcePacks> {
        if !refresh
            && let Some(cached) = self
                .source_cache
                .lock()
                .expect("source cache mutex")
                .by_source
                .get(&source_idx)
        {
            return Ok(SourcePacks {
                packs: cached.packs.clone(),
                damaged: cached.damaged.clone(),
                unread: None,
            });
        }

        let max_index = self.limits.sources.index_bytes;
        let read_at_ns = self.now_ns();
        let mut pack_names = Vec::new();
        if source.capabilities().list_prefix {
            let listed = match source.list("objects/pack/", grant) {
                Ok(v) => v,
                Err(StoreError::MissingObject { .. }) => Vec::new(),
                Err(other) => return Err(other),
            };
            for meta in listed {
                let tail = meta.key().rsplit('/').next().unwrap_or(meta.key());
                if tail.ends_with(".pack") {
                    pack_names.push(tail.to_owned());
                }
            }
            pack_names.sort();
        } else {
            let raw_listing = match source.get_at_most("listing.cbor", max_index, grant) {
                Ok(v) => v,
                Err(StoreError::MissingObject { .. }) => Vec::new(),
                Err(other) => return Err(other),
            };
            if !raw_listing.is_empty() {
                let listing = TierListing::decode(&raw_listing)?;
                pack_names = listing.packs().to_vec();
                if !listing.pack_sizes().is_empty() {
                    let mut sc = self.source_cache.lock().expect("source cache mutex");
                    for (name, &sz) in listing.pack_sizes() {
                        sc.pack_sizes
                            .insert((source_idx, format!("objects/pack/{name}")), sz);
                    }
                }
            }
        }

        let missing_names: Vec<String> = {
            let sc = self.source_cache.lock().expect("source cache mutex");
            pack_names
                .iter()
                .filter(|name| !sc.pack_map.contains_key(&(source_idx, (*name).clone())))
                .cloned()
                .collect()
        };

        let mut loaded = Vec::with_capacity(missing_names.len());
        let mut damaged: Option<String> = None;
        let mut unread: Option<StoreError> = None;
        for name in missing_names {
            let pack_key = format!("objects/pack/{name}");
            let stem = name.strip_suffix(".pack").unwrap_or(&name);
            let idx_key = format!("objects/pack/{stem}.idx");
            let read = source
                .get_at_most(&idx_key, max_index, grant)
                .and_then(|raw| decode_idx(&raw, self.manifest.algorithm()));
            let idx = match read {
                Ok(idx) => idx,
                Err(StoreError::MissingObject { .. }) => continue,
                Err(err @ StoreError::PolicyDenied { .. }) => return Err(err),
                Err(err @ StoreError::Unreachable { .. }) => {
                    let is_down = is_connection_failure(&err);
                    unread = Some(err);
                    if is_down {
                        break;
                    }
                    continue;
                }
                Err(err) => {
                    damaged = Some(format!("pack index {idx_key} is damaged: {err}"));
                    continue;
                }
            };
            let mut offsets: Vec<u64> = idx.iter().map(|r| r.offset).collect();
            offsets.sort_unstable();
            loaded.push((name, (pack_key, Arc::new(idx), Arc::<[u64]>::from(offsets))));
        }

        let mut sc = self.source_cache.lock().expect("source cache mutex");
        for (name, rec) in loaded {
            sc.pack_map.insert((source_idx, name), rec);
        }
        let packs: Vec<SourcePackRecord> = pack_names
            .iter()
            .filter_map(|name| sc.pack_map.get(&(source_idx, name.clone())).cloned())
            .collect();
        if unread.is_none() {
            let listing = SourceListing {
                packs: packs.clone(),
                damaged: damaged.clone(),
                read_at_ns,
            };
            sc.by_source.insert(source_idx, listing);
        }
        Ok(SourcePacks {
            packs,
            damaged,
            unread,
        })
    }

    /// Return `true` when the listing of a source may be read again after a miss.
    ///
    /// A source that lists its own keys answers from live state and is always asked again. A
    /// static `listing.cbor` is read at most once in [`LISTING_REFRESH_NS`].
    pub(crate) fn may_refresh_listing(&self, source_idx: usize, source: &dyn Tier) -> bool {
        source.capabilities().list_prefix || self.is_listing_old(source_idx)
    }

    /// Return `true` when the listing of a source was read at least [`LISTING_REFRESH_NS`]
    /// ago.
    fn is_listing_old(&self, source_idx: usize) -> bool {
        let now = self.now_ns();
        self.source_cache
            .lock()
            .expect("source cache mutex")
            .by_source
            .get(&source_idx)
            .is_some_and(|listing| {
                // A clock that went backwards says nothing about the age of the listing.
                now.checked_sub(listing.read_at_ns)
                    .is_none_or(|age| age >= LISTING_REFRESH_NS)
            })
    }

    /// Return where the entry of `digest` is in a pack of a source, or `None` when the pack
    /// does not have it.
    pub(crate) fn remote_pack_span(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        pack: &SourcePackRecord,
        digest: &[u8; DIGEST_SIZE],
        grant: Option<&Grant>,
    ) -> Result<Option<RemoteSpan>> {
        let (pack_key, idx, sorted_offsets) = pack;
        let Some(row) = idx.lookup(digest) else {
            return Ok(None);
        };
        let pos = sorted_offsets.partition_point(|&off| off < row.offset);
        let end = if pos + 1 < sorted_offsets.len() {
            sorted_offsets[pos + 1]
        } else {
            self.remote_pack_size(source_idx, source, pack_key, grant)?
                .saturating_sub(DIGEST_SIZE as u64)
        };
        let length = end.saturating_sub(row.offset);
        if length < 20 {
            return Err(StoreError::format(
                FormatErrorKind::Truncated,
                format!("truncated remote pack entry in {pack_key} (length {length} < 20 bytes)"),
            ));
        }
        // The index and the size of the pack come from the source too.
        let max_plain = self.limits.max_pack_entry_bytes;
        if row.plain_size > max_plain {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!(
                    "entry in {pack_key} has {} bytes, over max_pack_entry_bytes {max_plain}",
                    row.plain_size
                ),
            ));
        }
        Ok(Some(RemoteSpan {
            row,
            length: length.min(max_entry_span(row.plain_size)),
        }))
    }

    /// Read and verify the entry of `digest` in a pack of a source. `read` returns the bytes
    /// of the pack at an offset and of a length.
    #[expect(clippy::too_many_arguments)]
    pub(crate) fn read_remote_pack_entry(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        pack: &SourcePackRecord,
        digest: &[u8; DIGEST_SIZE],
        grant: Option<&Grant>,
        read: &dyn Fn(u64, u64) -> Result<Vec<u8>>,
        depth: usize,
    ) -> Result<Option<(Vec<u8>, u8)>> {
        if depth > MAX_PACK_REF_DEPTH {
            return Err(StoreError::format(
                FormatErrorKind::MaxDepth,
                "remote pack delta reference chain exceeds maximum depth",
            ));
        }
        let Some(RemoteSpan { row, length }) =
            self.remote_pack_span(source_idx, source, pack, digest, grant)?
        else {
            return Ok(None);
        };
        let pack_key = &pack.0;
        let raw = read(row.offset, length)?;
        let hdr = decode_pack_entry_header(&raw, 0, None)?;
        if hdr.encoding != row.encoding || hdr.plain_size != row.plain_size {
            return Err(StoreError::format(
                FormatErrorKind::InvalidFormat,
                format!("remote pack entry header mismatch in {pack_key}"),
            ));
        }
        let Some(payload) = usize::try_from(hdr.payload_len)
            .ok()
            .and_then(|pay_len| hdr.payload_offset.checked_add(pay_len))
            .and_then(|stop| raw.get(hdr.payload_offset..stop))
        else {
            return Err(StoreError::Integrity {
                message: format!("remote pack entry truncated in {pack_key}"),
            });
        };
        if crc32c(payload) != row.crc32c {
            return Err(StoreError::Integrity {
                message: format!("remote pack entry CRC mismatch in {pack_key}"),
            });
        }
        let ref_bytes = if hdr.encoding.requires_ref() {
            let ref_d = hdr.ref_digest.ok_or_else(|| {
                StoreError::format(
                    FormatErrorKind::MissingRefTarget,
                    format!("missing ref_digest for encoded entry in {pack_key}"),
                )
            })?;
            Some(
                self.read_remote_pack_entry(
                    source_idx,
                    source,
                    pack,
                    &ref_d,
                    grant,
                    read,
                    depth + 1,
                )?
                .map(|(b, _)| b)
                .ok_or_else(|| {
                    StoreError::format(
                        FormatErrorKind::MissingRefTarget,
                        format!("missing ref_digest target in {pack_key}"),
                    )
                })?,
            )
        } else {
            None
        };
        let plain = decompress_pack_payload_bounded(
            hdr.encoding,
            hdr.plain_size,
            payload,
            ref_bytes.as_deref(),
            self.limits.max_pack_entry_bytes,
        )?;
        if plain.len() as u64 != row.plain_size || &self.digest_of(&plain)? != digest {
            return Err(StoreError::Integrity {
                message: format!(
                    "remote packed object {} failed digest check",
                    hex_encode(digest)
                ),
            });
        }
        Ok(Some((plain, hdr.kind_hint)))
    }

    fn search_source_packs(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        digest: &[u8; DIGEST_SIZE],
        grant: Option<&Grant>,
        refresh: bool,
        failures: &mut SourceFailures,
    ) -> Result<PackSearch> {
        let SourcePacks {
            packs,
            damaged,
            unread,
        } = match self.source_packs(source_idx, source, grant, refresh) {
            Ok(found) => found,
            Err(err) => {
                let is_down = is_connection_failure(&err);
                failures.record(err)?;
                return Ok(if is_down {
                    PackSearch::Down
                } else {
                    PackSearch::Absent
                });
            }
        };
        if let Some(message) = damaged {
            failures.corruption = Some(StoreError::Integrity { message });
        }
        let mut outcome = PackSearch::Absent;
        if let Some(err) = unread {
            if is_connection_failure(&err) {
                outcome = PackSearch::Down;
            }
            failures.record(err)?;
        }
        for pack in packs {
            let read = |offset, length| source.get_range(&pack.0, offset, length, grant);
            match self.read_remote_pack_entry(source_idx, source, &pack, digest, grant, &read, 0) {
                Ok(Some((data, kind_hint))) => return Ok(PackSearch::Found(data, kind_hint)),
                Ok(None) => {}
                Err(StoreError::MissingObject { .. }) => outcome = PackSearch::Stale,
                Err(err) => {
                    let is_down = is_connection_failure(&err);
                    failures.record(err)?;
                    if is_down {
                        return Ok(PackSearch::Down);
                    }
                }
            }
        }
        Ok(outcome)
    }

    /// Return `true` when a source shows now that it has the object `digest`, of `size` bytes
    /// when that is known.
    ///
    /// Nothing that was learned earlier is enough, because the source may have deleted the
    /// object since. A source that fails to answer does not have the object.
    pub(crate) fn is_confirmed_by_sources(
        &self,
        digest: &[u8; DIGEST_SIZE],
        size: Option<u64>,
    ) -> Result<bool> {
        for (source_idx, source) in self.sources.iter().enumerate() {
            let source = source.as_ref();
            // A source without a manifest at hand could be this store, so ask such a source
            // each time.
            let identity = match self.source_identity(source_idx, source, None) {
                Ok(SourceIdentity::NoManifest | SourceIdentity::Unreadable) => {
                    self.ask_source_identity(source_idx, source, None)
                }
                known => known,
            };
            match identity {
                Ok(SourceIdentity::Same) => return Err(self_source_error()),
                Ok(SourceIdentity::Other | SourceIdentity::NoManifest) => {}
                Ok(SourceIdentity::Unreadable) | Err(_) => continue,
            }
            if self.is_confirmed_by_source(source_idx, source, digest, size) {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// Return `true` when one source has `digest` in a pack or as a loose file.
    ///
    /// A packed copy is read and verified. That also shows that the known listing still
    /// holds for this pack, so one listing serves many objects. Of a loose copy, which can
    /// be large, only the size is compared.
    fn is_confirmed_by_source(
        &self,
        source_idx: usize,
        source: &dyn Tier,
        digest: &[u8; DIGEST_SIZE],
        size: Option<u64>,
    ) -> bool {
        if source.capabilities().random_read {
            let search = |refresh: bool| {
                let mut ignored = SourceFailures::default();
                self.search_source_packs(source_idx, source, digest, None, refresh, &mut ignored)
                    .unwrap_or(PackSearch::Absent)
            };
            let mut found = search(self.is_listing_old(source_idx));
            if matches!(found, PackSearch::Stale) {
                found = search(true);
            }
            match found {
                PackSearch::Found(..) => return true,
                PackSearch::Down => return false,
                PackSearch::Absent | PackSearch::Stale => {}
            }
        }
        // A larger object could not be read back.
        source
            .head(&self.loose_key(digest), None)
            .is_ok_and(|meta| {
                meta.size() <= self.limits.sources.object_bytes
                    && size.is_none_or(|size| meta.size() == size)
            })
    }

    fn fetch_and_save(
        &self,
        digest: &[u8; DIGEST_SIZE],
        grant: Option<&Grant>,
        save: SaveFetched,
    ) -> Result<Vec<u8>> {
        let (data, kind_hint) = self.fetch_from_sources(digest, grant)?;
        match self.persist_fetched_object(digest, &data, kind_hint) {
            Err(err @ StoreError::ErasedObject { .. }) => Err(err),
            Err(err) if save == SaveFetched::Required => Err(err),
            _ => Ok(data),
        }
    }

    /// Ask each source for `digest` in order, and return the first verified copy and its label.
    ///
    /// A source that fails does not keep the next one from being asked. Without a copy the
    /// result is the last corrupt answer, else [`StoreError::Unreachable`] if a source did
    /// not answer, else [`StoreError::MissingObject`]. A denied request ends the search, and
    /// so does a source that is this store.
    pub(crate) fn fetch_from_sources(
        &self,
        digest: &[u8; DIGEST_SIZE],
        grant: Option<&Grant>,
    ) -> Result<(Vec<u8>, u8)> {
        let key = self.loose_key(digest);
        let mut failures = SourceFailures::default();

        for (source_idx, source) in self.sources.iter().enumerate() {
            let source = source.as_ref();
            match self.source_identity(source_idx, source, grant) {
                Ok(SourceIdentity::Same) => return Err(self_source_error()),
                Ok(_) => {}
                Err(err) => {
                    failures.record(err)?;
                    continue;
                }
            }
            let has_packs = source.capabilities().random_read;
            let mut is_stale = false;
            if has_packs {
                match self.search_source_packs(
                    source_idx,
                    source,
                    digest,
                    grant,
                    false,
                    &mut failures,
                )? {
                    PackSearch::Found(data, kind_hint) => {
                        let kind_hint = kind_hint.max(kind_hint_of(&data));
                        return Ok((data, kind_hint));
                    }
                    PackSearch::Absent => {}
                    PackSearch::Stale => is_stale = true,
                    PackSearch::Down => continue,
                }
            }
            match source.get_at_most(&key, self.limits.sources.object_bytes, grant) {
                Ok(data) if &self.digest_of(&data)? == digest => {
                    let kind_hint = kind_hint_of(&data);
                    return Ok((data, kind_hint));
                }
                Ok(_) => {
                    failures.corruption = Some(StoreError::Integrity {
                        message: format!(
                            "source object {} failed digest verification",
                            hex_encode(digest)
                        ),
                    });
                    continue;
                }
                Err(err) => {
                    let is_down = is_connection_failure(&err);
                    failures.record(err)?;
                    if is_down {
                        continue;
                    }
                }
            }
            if has_packs
                && (is_stale || self.may_refresh_listing(source_idx, source))
                && let PackSearch::Found(data, kind_hint) = self.search_source_packs(
                    source_idx,
                    source,
                    digest,
                    grant,
                    true,
                    &mut failures,
                )?
            {
                let kind_hint = kind_hint.max(kind_hint_of(&data));
                return Ok((data, kind_hint));
            }
        }

        Err(failures
            .corruption
            .or(failures.unreachable)
            .unwrap_or_else(|| StoreError::MissingObject {
                message: format!("object {} is absent", hex_encode(digest)),
            }))
    }

    /// Read and whole-verify `digest` strictly from local storage (never consulting remote
    /// sources), retrying `index/midx` once if a concurrent `compact()` unlinked an older
    /// `.pack` file between `lookup_midx` and `read_from_pack`.
    pub(crate) fn get_local(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Vec<u8>> {
        if self.is_erased(digest) {
            return Err(StoreError::ErasedObject {
                message: format!("object {} is erased", hex_encode(digest)),
            });
        }
        self.get_local_not_erased(digest, &mut OpenPack::default())
    }

    /// As [`Self::get_local`], for a caller that knows that `digest` is not erased and
    /// reads many objects.
    pub(crate) fn get_local_not_erased(
        &self,
        digest: &[u8; DIGEST_SIZE],
        open: &mut OpenPack,
    ) -> Result<Vec<u8>> {
        if let Some(found) = self.read_recalled(digest, open) {
            return Ok(found.to_vec());
        }
        for attempt in 0..2 {
            if let Some((rec, Some(pack_name))) = self.lookup_midx(digest)
                && rec.pack_id() != LOOSE_PACK_ID
            {
                if let Some(found) =
                    self.read_from_pack(&pack_name, rec.offset_or_size(), digest)?
                {
                    return Ok(found.to_vec());
                }
                self.close_pack_cache(&pack_name);
                if attempt == 0 {
                    self.invalidate_midx_cache();
                    continue;
                }
            }
            break;
        }
        if let Some(data) = self.tier_get_optional(&self.loose_key(digest))? {
            if &self.digest_of(&data)? != digest {
                return Err(StoreError::Integrity {
                    message: format!("loose object {} failed digest check", hex_encode(digest)),
                });
            }
            return Ok(data);
        }
        Err(StoreError::MissingObject {
            message: format!("object {} is absent", hex_encode(digest)),
        })
    }

    /// Read and whole-verify the complete byte payload of `digest`, consulting configured
    /// read-through sources on a local miss.
    ///
    /// The bytes are verified before they are saved here, so a full disk or a lock timeout
    /// while saving does not fail the read.
    pub(crate) fn get(&self, digest: &[u8; DIGEST_SIZE], grant: Option<&Grant>) -> Result<Vec<u8>> {
        self.get_saving(digest, grant, SaveFetched::IfPossible)
    }

    /// Make `digest` present here, and fail when it cannot be saved.
    #[cfg_attr(not(feature = "fs"), expect(dead_code))]
    pub(crate) fn ensure_local(&self, digest: &[u8; DIGEST_SIZE]) -> Result<()> {
        self.get_saving(digest, None, SaveFetched::Required)
            .map(drop)
    }

    fn get_saving(
        &self,
        digest: &[u8; DIGEST_SIZE],
        grant: Option<&Grant>,
        save: SaveFetched,
    ) -> Result<Vec<u8>> {
        match self.get_local(digest) {
            Ok(data) => Ok(data),
            Err(StoreError::MissingObject { .. }) if !self.sources.is_empty() => {
                self.fetch_and_save(digest, grant, save)
            }
            Err(other) => Err(other),
        }
    }

    /// Open a verified raw [`ObjectReader`] over `digest` without auto-expanding `SRR1`
    /// recipes (`spec/lifecycle.md`).
    pub(crate) fn open_object(
        self: &Arc<Self>,
        digest: &[u8; DIGEST_SIZE],
    ) -> Result<ObjectReader> {
        if self.is_erased(digest) {
            return Err(StoreError::ErasedObject {
                message: format!("object {} is erased", hex_encode(digest)),
            });
        }

        // 1. Packed entry: decompress and verify whole on open (retrying midx once on
        // concurrent compact swap).
        if let Some(plain) = self.read_recalled(digest, &mut OpenPack::default()) {
            return Ok(ObjectReader::in_memory(plain));
        }
        for attempt in 0..2 {
            if let Some((rec, Some(pack_name))) = self.lookup_midx(digest)
                && rec.pack_id() != LOOSE_PACK_ID
            {
                if let Some(plain) =
                    self.read_from_pack(&pack_name, rec.offset_or_size(), digest)?
                {
                    return Ok(ObjectReader::in_memory(plain));
                }
                self.close_pack_cache(&pack_name);
                if attempt == 0 {
                    self.invalidate_midx_cache();
                    continue;
                }
            }
            break;
        }

        // 2. Loose whole file on LocalTier (`fs` fast path).
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let loose = self.loose_path_in(lt, digest);
            if loose.is_file() {
                let file = open_readonly_shared(&loose)?;
                let file_len = io_at(file.metadata(), "stat_loose", &loose)?.len();

                match self.manifest.algorithm() {
                    Algorithm::Sha256 => {
                        if !self.is_verified_loose(digest, file_len) {
                            if !self.file_matches_digest(&loose, digest) {
                                return Err(StoreError::Integrity {
                                    message: format!(
                                        "loose object {} failed digest check",
                                        hex_encode(digest)
                                    ),
                                });
                            }
                            self.append_verified_log(digest, file_len, loose_kind_hint(&loose)?)?;
                        }
                        return Ok(ObjectReader {
                            inner: ObjectReaderInner::LooseSha256 { file, path: loose },
                            len: file_len,
                        });
                    }
                    Algorithm::Blake3 => {
                        #[cfg(feature = "blake3")]
                        {
                            let bao_path = lt
                                .root()
                                .join("index")
                                .join("outboards")
                                .join(format!("{}.bao", hex_encode(digest)));
                            if bao_path.is_file() {
                                let outboard = Arc::<[u8]>::from(read_bytes_retry(&bao_path)?);
                                if file_len == 0 && !verify_bao_slice(digest, &outboard, 0, &[])? {
                                    return Err(StoreError::Integrity {
                                        message: format!(
                                            "BLAKE3 Bao outboard verification failed for {}",
                                            hex_encode(digest)
                                        ),
                                    });
                                }
                                return Ok(ObjectReader {
                                    inner: ObjectReaderInner::LooseBlake3Bao {
                                        digest: *digest,
                                        file,
                                        path: loose,
                                        outboard,
                                        len: file_len,
                                    },
                                    len: file_len,
                                });
                            }
                            let raw = self.get_local(digest)?;
                            let len = raw.len() as u64;
                            return Ok(ObjectReader {
                                inner: ObjectReaderInner::Memory {
                                    bytes: Arc::<[u8]>::from(raw),
                                    loose_path: Some(loose),
                                },
                                len,
                            });
                        }
                        #[cfg(not(feature = "blake3"))]
                        {
                            return Err(StoreError::format(
                                FormatErrorKind::UnknownAlgorithm,
                                "blake3 support is disabled in this build",
                            ));
                        }
                    }
                }
            }
        }

        // 3. Non-`fs` loose tier object (whole-verified on open, plus Bao outboard check
        // when `blake3` outboard exists).
        if let Some(data) = self.tier_get_optional(&self.loose_key(digest))? {
            if &self.digest_of(&data)? != digest {
                return Err(StoreError::Integrity {
                    message: format!("loose object {} failed digest check", hex_encode(digest)),
                });
            }
            #[cfg(feature = "blake3")]
            if self.manifest.algorithm() == Algorithm::Blake3
                && let Some(outboard) = self.tier_get_optional(&self.outboard_key(digest))?
                && !verify_bao_slice(digest, &outboard, 0, &data[..data.len().min(BAO_CHUNK_LEN)])?
            {
                return Err(StoreError::Integrity {
                    message: format!(
                        "BLAKE3 Bao outboard verification failed for {}",
                        hex_encode(digest)
                    ),
                });
            }
            let len = data.len() as u64;
            return Ok(ObjectReader {
                inner: ObjectReaderInner::Memory {
                    bytes: Arc::<[u8]>::from(data),
                    #[cfg(feature = "fs")]
                    loose_path: None,
                },
                len,
            });
        }

        // 4. Remote fetch (never range-reading unverified remote sha256 blobs directly).
        let fetched = self.fetch_and_save(digest, None, SaveFetched::IfPossible)?;
        #[cfg(feature = "fs")]
        let loose_opt = self.local.as_ref().and_then(|lt| {
            let p = self.loose_path_in(lt, digest);
            p.is_file().then_some(p)
        });
        let len = fetched.len() as u64;
        Ok(ObjectReader {
            inner: ObjectReaderInner::Memory {
                bytes: Arc::<[u8]>::from(fetched),
                #[cfg(feature = "fs")]
                loose_path: loose_opt,
            },
            len,
        })
    }

    /// Explicitly open an `SRR1` chunk [`Recipe`] as a random-access [`ObjectReader`].
    pub(crate) fn open_recipe(
        self: &Arc<Self>,
        digest: &[u8; DIGEST_SIZE],
    ) -> Result<ObjectReader> {
        let raw_recipe = self.get(digest, None)?;
        let recipe = Recipe::decode(&raw_recipe)?;
        let stream = RecipeStream::new(*digest, recipe);
        let len = stream.len();
        Ok(ObjectReader {
            inner: ObjectReaderInner::Recipe {
                engine: Arc::clone(self),
                stream,
            },
            len,
        })
    }

    /// Read `out.len()` bytes from `start` of `stream`, following at most
    /// [`MAX_RECIPE_DEPTH`] nested `Span` segments.
    pub(crate) fn read_recipe_stream(
        self: &Arc<Self>,
        stream: &RecipeStream,
        start: u64,
        out: &mut [u8],
    ) -> Result<usize> {
        self.read_recipe_node(stream, &stream.root, start, out, 0)
    }

    fn read_recipe_node(
        self: &Arc<Self>,
        stream: &RecipeStream,
        node: &RecipeNode,
        start: u64,
        out: &mut [u8],
        depth: usize,
    ) -> Result<usize> {
        let RecipeNode { recipe, ends, .. } = node;
        if depth > MAX_RECIPE_DEPTH {
            return Err(StoreError::format(
                FormatErrorKind::MaxDepth,
                format!("recipe nests more than {MAX_RECIPE_DEPTH} span levels"),
            ));
        }
        if start >= recipe.total_size() || out.is_empty() {
            return Ok(0);
        }
        let avail = usize::try_from(recipe.total_size() - start).unwrap_or(usize::MAX);
        let total_want = out.len().min(avail);
        let mut written = 0usize;
        let mut cursor = start;
        let mut idx = ends.partition_point(|&end| end <= cursor);
        let segments = recipe.segments();

        while written < total_want && idx < segments.len() {
            let seg = &segments[idx];
            let seg_start = if idx == 0 { 0 } else { ends[idx - 1] };
            let rel = cursor - seg_start;
            let seg_rem = usize::try_from(seg.span_len() - rel).unwrap_or(usize::MAX);
            let take = (total_want - written).min(seg_rem);
            let dst = &mut out[written..written + take];

            match seg {
                RecipeSegment::Hole { .. } => {
                    dst.fill(0);
                }
                RecipeSegment::Literal { data } => {
                    let r_start = rel as usize;
                    dst.copy_from_slice(&data[r_start..r_start + take]);
                }
                RecipeSegment::Chunk { digest, .. } => {
                    let child_reader = self.open_object(digest)?;
                    let n = child_reader.read_at(rel, dst)?;
                    if n != take {
                        return Err(StoreError::Integrity {
                            message: format!(
                                "recipe chunk {} short read ({n} != {take})",
                                hex_encode(digest)
                            ),
                        });
                    }
                }
                RecipeSegment::Slice { digest, offset, .. } => {
                    let s_off = offset.checked_add(rel).ok_or_else(|| {
                        StoreError::format(FormatErrorKind::OutOfRange, "slice offset overflow")
                    })?;
                    let child_reader = self.open_object(digest)?;
                    let n = child_reader.read_at(s_off, dst)?;
                    if n != take {
                        return Err(StoreError::Integrity {
                            message: format!(
                                "recipe slice {} short read ({n} != {take})",
                                hex_encode(digest)
                            ),
                        });
                    }
                }
                RecipeSegment::Span { digest, .. } => {
                    let child = stream.child(self, digest, depth)?;
                    let n = self.read_recipe_node(stream, &child, rel, dst, depth + 1)?;
                    if n != take {
                        return Err(StoreError::Integrity {
                            message: format!(
                                "recipe span {} short read ({n} != {take})",
                                hex_encode(digest)
                            ),
                        });
                    }
                }
            }

            written += take;
            cursor += take as u64;
            idx += 1;
        }
        Ok(written)
    }

    /// Return the verified loose file path `objects/<algorithm>/<xx>/<rest>` when `digest`
    /// resides as a loose whole file locally (`#[cfg(feature = "fs")]`).
    #[cfg(feature = "fs")]
    pub(crate) fn backing_file(&self, digest: &[u8; DIGEST_SIZE]) -> Result<Option<PathBuf>> {
        if self.is_erased(digest) {
            return Err(StoreError::ErasedObject {
                message: format!("object {} is erased", hex_encode(digest)),
            });
        }
        let Some(ref lt) = self.local else {
            return Ok(None);
        };
        let loose = self.loose_path_in(lt, digest);
        let Ok(meta) = fs::metadata(&loose) else {
            return Ok(None);
        };
        if !meta.is_file() {
            return Ok(None);
        }
        let len = meta.len();
        if !self.is_verified_loose(digest, len) {
            if !self.file_matches_digest(&loose, digest) {
                return Err(StoreError::Integrity {
                    message: format!("loose object {} failed digest check", hex_encode(digest)),
                });
            }
            self.append_verified_log(digest, len, loose_kind_hint(&loose)?)?;
        }
        Ok(Some(loose))
    }

    /// Materialise a packed object into `index/extracted/<hex>` (`0o444`, zero `.x` suffix
    /// on any OS) strictly for explicit `Store::path(digest)` calls (`#[cfg(feature = "fs")]`).
    #[cfg(feature = "fs")]
    pub(crate) fn extract_to_cache(&self, digest: &[u8; DIGEST_SIZE]) -> Result<PathBuf> {
        let Some(ref lt) = self.local else {
            return Err(StoreError::Store {
                message: "Store::path requires a local filesystem-backed Store".to_owned(),
            });
        };
        let target = self.extracted_path_in(lt, digest);
        if target.is_file() && self.file_matches_digest(&target, digest) {
            return Ok(target);
        }
        if target.exists() {
            remove_sealed_all(&target)?;
        }
        let data = self.get(digest, None)?;
        let rel_key = format!("index/extracted/{}", hex_encode(digest));
        lt.put(&rel_key, &data, false, None)?;
        seal_readonly(&target)?;
        Ok(target)
    }

    fn remove_loose_and_caches(&self, digest: &[u8; DIGEST_SIZE]) -> Result<bool> {
        let mut had_loose = false;
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            let loose_path = self.loose_path_in(lt, digest);
            if fs::symlink_metadata(&loose_path).is_ok() {
                remove_sealed_all(&loose_path)?;
                had_loose = true;
            }
            let extracted = self.extracted_path_in(lt, digest);
            if fs::symlink_metadata(&extracted).is_ok() {
                remove_sealed_all(&extracted)?;
            }
            let bao_path = lt
                .root()
                .join("index")
                .join("outboards")
                .join(format!("{}.bao", hex_encode(digest)));
            let _ = unlink_retry(&bao_path)?;
            return Ok(had_loose);
        }

        if self.tier.head(&self.loose_key(digest), None).is_ok() {
            self.tier.remove(&self.loose_key(digest), None)?;
            had_loose = true;
        }
        if self.tier.head(&self.outboard_key(digest), None).is_ok() {
            self.tier.remove(&self.outboard_key(digest), None)?;
        }
        Ok(had_loose)
    }

    /// Return the length of the extracted copy of `digest`, if there is one.
    fn extracted_len(&self, digest: &[u8; DIGEST_SIZE]) -> Option<u64> {
        #[cfg(feature = "fs")]
        if let Some(ref lt) = self.local {
            return fs::metadata(self.extracted_path_in(lt, digest))
                .ok()
                .filter(fs::Metadata::is_file)
                .map(|meta| meta.len());
        }
        let _ = digest;
        None
    }

    /// Return `true` when a local pack holds `digest` and its bytes verify.
    fn is_readable_from_pack(&self, digest: &[u8; DIGEST_SIZE]) -> bool {
        let Some((rec, Some(pack_name))) = self.lookup_midx(digest) else {
            return false;
        };
        rec.pack_id() != LOOSE_PACK_ID
            && self.pack_exists(&pack_name)
            && self
                .read_from_pack(&pack_name, rec.offset_or_size(), digest)
                .is_ok_and(|found| found.is_some())
    }

    /// Evict local copies of `digest` under `scope` that another copy can replace
    /// (`spec/lifecycle.md`), returning `Ok(true)` if any local file or pack entry was
    /// removed.
    pub(crate) fn evict(&self, digest: &[u8; DIGEST_SIZE], scope: EvictScope) -> Result<bool> {
        if self.is_erased(digest) {
            return Err(StoreError::ErasedObject {
                message: format!("object {} is erased", hex_encode(digest)),
            });
        }
        let stat = self.stat_raw(digest);
        let extracted_len = self.extracted_len(digest);
        let stored_size = stat.location().is_present().then_some(stat.size());
        let Some(size) = stored_size.or(extracted_len) else {
            return Ok(false);
        };
        let has_loose = self.loose_exists(digest);
        let mut evicted_any = false;

        match scope {
            EvictScope::LooseOnly => {
                if !has_loose && extracted_len.is_none() {
                    return Ok(false);
                }
                let has_other_copy = self.is_readable_from_pack(digest)
                    || self.is_confirmed_by_sources(digest, Some(size))?;
                #[cfg(feature = "fs")]
                if let Some(ref lt) = self.local
                    && extracted_len.is_some()
                    && (has_loose || has_other_copy)
                {
                    remove_sealed_all(self.extracted_path_in(lt, digest))?;
                    evicted_any = true;
                }
                if has_loose && has_other_copy {
                    let _ = self.remove_loose_and_caches(digest)?;
                    let mut ex_loose = BTreeSet::new();
                    ex_loose.insert(*digest);
                    let guard = self.acquire_seal_lock()?;
                    let r = self.record_published_in_index_locked(
                        &[],
                        &[],
                        &BTreeSet::new(),
                        &ex_loose,
                        &[],
                        true,
                    );
                    guard.release();
                    r?;
                    evicted_any = true;
                }
                Ok(evicted_any)
            }
            EvictScope::All => {
                if !self.is_confirmed_by_sources(digest, Some(size))? {
                    return Ok(false);
                }
                if has_loose {
                    let _ = self.remove_loose_and_caches(digest)?;
                    evicted_any = true;
                } else {
                    #[cfg(feature = "fs")]
                    if let Some(ref lt) = self.local
                        && extracted_len.is_some()
                    {
                        remove_sealed_all(self.extracted_path_in(lt, digest))?;
                        evicted_any = true;
                    }
                }
                let guard = self.acquire_seal_lock()?;
                let r = self.rewrite_packs_removing_digest_locked(digest, evicted_any);
                guard.release();
                let removed_from_packs = r?;
                Ok(evicted_any || removed_from_packs)
            }
        }
    }

    /// Read the `.idx` of `pack_name`, and write it first when a writer died between the
    /// pack and its `.idx`.
    ///
    /// Without the seal lock a missing `.idx` can also mean a commit in progress.
    pub(crate) fn pack_idx_bytes_locked(&self, pack_name: &str) -> Result<Vec<u8>> {
        let stem = pack_name.strip_suffix(".pack").unwrap_or(pack_name);
        let idx_key = format!("objects/pack/{stem}.idx");
        if let Some(raw) = self.tier_get_optional(&idx_key)? {
            return Ok(raw);
        }
        let pack_raw = self.tier.get(&format!("objects/pack/{pack_name}"), None)?;
        let raw = rebuild_idx_from_pack(
            &pack_raw,
            self.manifest.algorithm(),
            self.limits.max_pack_entry_bytes,
        )?;
        self.tier.put(&idx_key, &raw, true, None)?;
        Ok(raw)
    }

    fn rewrite_packs_removing_digest_locked(
        &self,
        digest: &[u8; DIGEST_SIZE],
        removed_loose: bool,
    ) -> Result<bool> {
        self.pack_cache
            .lock()
            .expect("pack cache mutex")
            .plain_cache
            .remove(digest);

        let erased = self.erased_objects();
        let index = self.index_snapshot();
        let mut superseded = BTreeSet::new();
        let mut survivor_batches: Vec<Vec<PackInputEntry>> = Vec::new();

        for meta in self.tier.list("objects/pack/", None)? {
            let key = meta.key();
            let pack_name = key.rsplit('/').next().unwrap_or(key).to_owned();
            if is_staged_or_hidden(&pack_name) || !pack_name.ends_with(".pack") {
                continue;
            }
            let idx_raw = self.pack_idx_bytes_locked(&pack_name)?;
            let idx = decode_idx(&idx_raw, self.manifest.algorithm())?;
            if idx.lookup(digest).is_none() {
                continue;
            }
            let pack_data = self.tier.get(key, None)?;
            let mut survivors = Vec::with_capacity(idx.len().saturating_sub(1));
            for row in idx.iter() {
                if &row.digest == digest || erased.has(&row.digest) {
                    continue;
                }
                let plain = pack_read_entry_bounded(
                    &pack_data,
                    row.offset,
                    Some(&row.digest),
                    Some(&idx),
                    self.manifest.algorithm(),
                    self.limits.max_pack_entry_bytes,
                )?;
                let (new_enc, new_payload) = match row.encoding {
                    Encoding::ZstdDict | Encoding::ZstdDelta => compress_with_bypass(
                        &plain,
                        self.policy.zstd_level(),
                        self.policy.min_savings_pct(),
                    )?,
                    Encoding::Zstd => {
                        #[cfg(feature = "zstd")]
                        {
                            (
                                Encoding::Zstd,
                                compress_zstd(&plain, self.policy.zstd_level())?,
                            )
                        }
                        #[cfg(not(feature = "zstd"))]
                        {
                            (Encoding::Plain, plain)
                        }
                    }
                    Encoding::Plain => (Encoding::Plain, plain),
                };
                // The index can have a newer label than this pack: the same object can be in
                // a later pack as structured.
                let kh = pack_data
                    .get(usize::try_from(row.offset).unwrap_or(0))
                    .copied()
                    .unwrap_or(0)
                    .max(
                        index
                            .lookup(&row.digest)
                            .map_or(0, |(rec, _)| rec.kind_hint()),
                    );
                survivors.push(PackInputEntry::new(
                    row.digest,
                    new_payload,
                    row.plain_size,
                    kh,
                    new_enc,
                    None,
                    0,
                )?);
            }
            superseded.insert(pack_name);
            if !survivors.is_empty() {
                survivor_batches.push(survivors);
            }
        }

        let changed_packs = !superseded.is_empty();
        if changed_packs || removed_loose {
            let written_packs = self.seal_pack_batches_locked(&survivor_batches, false)?;
            let written_names: BTreeSet<String> =
                written_packs.iter().map(|p| p.pack_name.clone()).collect();
            let to_delete: BTreeSet<String> =
                superseded.difference(&written_names).cloned().collect();
            let mut ex_loose = BTreeSet::new();
            ex_loose.insert(*digest);
            self.record_published_in_index_locked(
                &written_packs,
                &[],
                &to_delete,
                &ex_loose,
                &[],
                true,
            )?;
            for old_name in &to_delete {
                self.close_pack_cache(old_name);
                let stem = old_name.strip_suffix(".pack").unwrap_or(old_name);
                self.tier
                    .remove(&format!("objects/pack/{old_name}"), None)?;
                self.tier
                    .remove(&format!("objects/pack/{stem}.idx"), None)?;
            }
        }
        Ok(changed_packs)
    }

    /// Physically erase `digest` under `index/seal.lock` from loose storage, caches,
    /// `index/extracted/<hex>`, `index/dag`, and all local packs, persisting a permanent
    /// [`Tombstone`] and propagating any underlying removal error.
    pub(crate) fn erase(
        &self,
        digest: &[u8; DIGEST_SIZE],
        by_kind: SubjectKind,
        by_value: &str,
        reason: &str,
        at_ns: Option<u64>,
    ) -> Result<Tombstone> {
        let stone = Tombstone::new(
            *digest,
            at_ns.unwrap_or_else(|| self.now_ns()),
            by_kind,
            by_value,
            reason,
            None,
        )?;
        let guard = self.acquire_seal_lock()?;
        let res = (|| -> Result<Tombstone> {
            self.tier
                .put(&self.tombstone_key(digest), &stone.encode(), false, None)?;
            let had_loose = self.remove_loose_and_caches(digest)?;
            let _ = self.rewrite_packs_removing_digest_locked(digest, had_loose)?;
            prune_dag_locked(self, |d| d != digest && self.has_local(d))?;
            Ok(stone)
        })();
        guard.release();
        res
    }

    /// Verify every stored object directly from `self.tier` (bypassing `plain_cache` and
    /// `pack_cache`), collecting all corrupt or missing-on-disk digests without aborting on
    /// the first bad pack.
    pub(crate) fn scrub(&self) -> Result<crate::store::ScrubReport> {
        let alg = self.manifest.algorithm();
        let erased = self.erased_objects();
        let mut checked_digests: BTreeSet<[u8; DIGEST_SIZE]> = BTreeSet::new();
        let mut corrupt_digests: BTreeSet<[u8; DIGEST_SIZE]> = BTreeSet::new();

        // Snapshot midx records (if midx is readable) so missing files or entries in
        // unreadable packs are attributed accurately.
        let mut midx_by_pack: HashMap<String, Vec<[u8; DIGEST_SIZE]>> = HashMap::new();
        let mut midx_loose: Vec<[u8; DIGEST_SIZE]> = Vec::new();
        let mut indexed_seen: HashSet<[u8; DIGEST_SIZE]> = HashSet::new();
        let (_, overlay) = self.refresh_midx_view();
        for (d, (rec, p_opt)) in &overlay.entries {
            if erased.has(d) || !indexed_seen.insert(*d) {
                continue;
            }
            if rec.pack_id() == LOOSE_PACK_ID {
                midx_loose.push(*d);
            } else {
                let pname = p_opt
                    .as_deref()
                    .expect("packed overlay entry carries pack_name");
                midx_by_pack.entry(pname.to_owned()).or_default().push(*d);
            }
        }
        if let Ok(Some(midx_raw)) = self.tier_get_optional("index/midx")
            && let Ok(midx) = decode_midx(&midx_raw, alg)
        {
            for rec in midx.iter() {
                if erased.has(rec.digest()) || !indexed_seen.insert(*rec.digest()) {
                    continue;
                }
                if rec.pack_id() == LOOSE_PACK_ID {
                    midx_loose.push(*rec.digest());
                } else {
                    let pname = &midx.pack_names()[(rec.pack_id() - 1) as usize];
                    midx_by_pack
                        .entry(pname.clone())
                        .or_default()
                        .push(*rec.digest());
                }
            }
        }

        // 1. Verify every `.pack` + `.idx` pair directly from `self.tier`.
        let mut seen_packs: HashSet<String> = HashSet::new();
        for meta in self.tier.list("objects/pack/", None)? {
            let key = meta.key();
            let pack_name = key.rsplit('/').next().unwrap_or(key).to_owned();
            if is_staged_or_hidden(&pack_name) || !pack_name.ends_with(".pack") {
                continue;
            }
            seen_packs.insert(pack_name.clone());
            let stem = pack_name.strip_suffix(".pack").unwrap_or(&pack_name);
            let idx_key = format!("objects/pack/{stem}.idx");

            let pack_raw = match self.tier.get(key, None) {
                Ok(b) => b,
                Err(_) => {
                    if let Some(known) = midx_by_pack.get(&pack_name) {
                        for d in known {
                            checked_digests.insert(*d);
                            corrupt_digests.insert(*d);
                        }
                    }
                    continue;
                }
            };
            let idx_opt = self
                .tier_get_optional(&idx_key)?
                .and_then(|b| decode_idx(&b, alg).ok());
            let pack_trailer_ok =
                crate::pack::verify_binary_trailer(&pack_raw, alg, "pack").is_ok();

            let Some(idx) = idx_opt else {
                if let Some(known) = midx_by_pack.get(&pack_name) {
                    for d in known {
                        checked_digests.insert(*d);
                        corrupt_digests.insert(*d);
                    }
                }
                continue;
            };
            for row in idx.iter() {
                if erased.has(&row.digest) {
                    continue;
                }
                checked_digests.insert(row.digest);
                if !pack_trailer_ok {
                    corrupt_digests.insert(row.digest);
                    continue;
                }
                let ok = pack_read_entry_bounded(
                    &pack_raw,
                    row.offset,
                    Some(&row.digest),
                    Some(&idx),
                    alg,
                    self.limits.max_pack_entry_bytes,
                )
                .is_ok();
                if !ok {
                    corrupt_digests.insert(row.digest);
                }
            }
        }
        // Any pack listed in `midx` that vanished from `objects/pack/` marks its entries corrupt.
        for (pname, known) in &midx_by_pack {
            if !seen_packs.contains(pname) {
                for d in known.iter().filter(|d| !self.loose_exists(d)) {
                    checked_digests.insert(*d);
                    corrupt_digests.insert(*d);
                }
            }
        }

        // 2. Verify every loose file directly from `self.tier`.
        let alg_prefix = format!("objects/{}/", alg.as_str());
        let mut seen_loose: HashSet<[u8; DIGEST_SIZE]> = HashSet::new();
        for meta in self.tier.list(&alg_prefix, None)? {
            let key = meta.key();
            let Some((fan, rest)) = parse_loose_object_rel(key, &alg_prefix) else {
                continue;
            };
            let hex_name = format!("{fan}{rest}");
            let Some(expected_d) = hex_decode_exact::<DIGEST_SIZE>(&hex_name, false) else {
                continue;
            };
            if erased.has(&expected_d) {
                continue;
            }
            seen_loose.insert(expected_d);
            checked_digests.insert(expected_d);
            match self.tier.get(key, None) {
                Ok(bytes) => {
                    if self.digest_of(&bytes).ok().as_ref() != Some(&expected_d) {
                        corrupt_digests.insert(expected_d);
                    }
                }
                Err(_) => {
                    corrupt_digests.insert(expected_d);
                }
            }
        }
        for d in midx_loose {
            if !seen_loose.contains(&d) && !checked_digests.contains(&d) {
                checked_digests.insert(d);
                corrupt_digests.insert(d);
            }
        }

        let corrupt = corrupt_digests
            .into_iter()
            .map(|d| self.wrap_digest(d))
            .collect();
        Ok(crate::store::ScrubReport {
            checked: checked_digests.len(),
            corrupt,
        })
    }

    pub(crate) fn clear_caches(&self) {
        let mut pcache = self.pack_cache.lock().expect("pack cache mutex");
        pcache.meta_by_name.clear();
        pcache.meta_order.clear();
        pcache.plain_cache.clear();
    }
}

/// `kind_hint` of a loose file. Only a file that starts like a structured object is read.
#[cfg(feature = "fs")]
fn loose_kind_hint(path: &Path) -> Result<u8> {
    let mut head = [0u8; 6];
    let mut file = open_readonly_shared(path)?;
    let starts_structured = file.read_exact(&mut head).is_ok() && kind_hint_possible(&head);
    drop(file);
    if !starts_structured {
        return Ok(KIND_HINT_BLOB);
    }
    Ok(kind_hint_of(&read_bytes_retry(path)?))
}

#[cfg(feature = "fs")]
pub(crate) fn read_optional_bytes(path: &Path) -> Result<Option<Vec<u8>>> {
    match read_bytes_retry(path) {
        Ok(b) => Ok(Some(b)),
        Err(livery_os::OsError::Io { ref source, .. })
            if source.kind() == io::ErrorKind::NotFound =>
        {
            Ok(None)
        }
        Err(other) => Err(StoreError::from(other)),
    }
}
