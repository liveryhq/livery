//! Zero-leaf-read mark-and-sweep garbage collector with dense `midx`-ordinal bitsets,
//! per-namespace `PrunedCut` scoping, PID-reuse-safe writer-epoch and `.roots` lease
//! protection, `index/seal.lock`-fenced final rescan, fail-closed corrupt/unreadable
//! `refs/*`, `index/writers/*`, and `ViewRecord` handling, `index/extracted/<hex>` pruning,
//! and `index/dag` pruning (`spec/lifecycle.md`).

use std::collections::{BTreeMap, BTreeSet, HashSet};
#[cfg(feature = "fs")]
use std::fs;
#[cfg(feature = "fs")]
use std::io;
#[cfg(feature = "fs")]
use std::path::Path;
#[cfg(feature = "fs")]
use std::time::UNIX_EPOCH;

#[cfg(feature = "fs")]
use livery_os::{process_alive, process_start_time, remove_sealed_all};

use crate::annotation::Annotation;
use crate::cbor_util::value_digest_32;
use crate::dag::{load_pruned_cuts_by_namespace, prune_dag_locked, pruned_cut_key};
#[cfg(feature = "fs")]
use crate::digest::hex_decode_exact;
use crate::digest::{DIGEST_SIZE, Digest, hex_encode};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;
use crate::midx::{LOOSE_PACK_ID, MultiPackIndex};
use crate::objects::{ErasedObjects, KIND_HINT_STRUCTURED, ObjectEngine, OpenPack};
use crate::prolly::{MapKind, ProllyNode, decode_prolly_node, decode_ref_candidates_raw};
use crate::recipe::{Recipe, RecipeSegment};
#[cfg(feature = "fs")]
use crate::records::ViewMarker;
use crate::records::{ViewRecord, WriterLease};
use crate::refs::RefEngine;
use crate::tree::{EntryKind, Tree, TreeEntry};
use crate::version::Version;
#[cfg(feature = "fs")]
use crate::views::VIEW_MARKER_NAME;

/// Default grace period (`0` nanoseconds) added to active writer epoch cutoffs.
pub(crate) const DEFAULT_GRACE_NS: i64 = 0;
/// Clock-skew safety cushion (`2` seconds) subtracted from active writer lease timestamps.
pub(crate) const LEASE_CLOCK_SKEW_NS: i128 = 2_000_000_000;

/// Optional callback overriding OS `process_start_time` probing in deterministic tests.
pub(crate) type ProcStartProbe<'a> = &'a dyn Fn(u64) -> Option<u64>;

/// Configuration options for [`Store::sweep`](crate::Store::sweep).
#[derive(Clone, Debug, Default)]
#[non_exhaustive]
pub struct SweepOptions {
    /// Additional root object digests to retain even if not referenced by any head or view.
    pub extra_roots: Vec<Digest>,
    /// Compute kept/reclaimed counts without deleting files on disk.
    pub dry_run: bool,
    /// Grace window in nanoseconds subtracted from active writer lease epochs (`0` by
    /// default).
    pub grace_ns: i64,
    /// Forget the views in [`SweepReport::missing_views`], so that their objects can be
    /// reclaimed.
    ///
    /// `false` by default, because a view that was moved, or is on a volume that is not
    /// mounted, looks the same as a deleted one.
    pub forget_missing_views: bool,
}

impl SweepOptions {
    /// Construct default [`SweepOptions`].
    pub fn new() -> Self {
        Self::default()
    }
}

/// Outcome report returned by [`Store::sweep`](crate::Store::sweep).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct SweepReport {
    /// Number of reachable live objects marked from roots, heads, leases, and views.
    pub reachable_objects: usize,
    /// Number of unreferenced loose objects reclaimed (or reclaimable under `dry_run`).
    pub deleted_loose: usize,
    /// Number of wholly unreferenced `.pack`/`.idx` pairs reclaimed.
    pub deleted_packs: usize,
    /// Total bytes reclaimed across loose objects, packs, and companion `.idx` files.
    pub bytes_reclaimed: u64,
    /// Complete set of reachable object digests.
    pub live_digests: BTreeSet<Digest>,
    /// Object digests retained in `index/midx` after sweep.
    pub kept_digests: BTreeSet<Digest>,
    /// Object digests reclaimed by sweep.
    pub reclaimed_digests: BTreeSet<Digest>,
    /// Ids of the views that are not at their recorded path, in sorted order.
    ///
    /// The directory was deleted or moved, its volume is not mounted, or something else has
    /// its path now. [`Store::open_view`](crate::Store::open_view) on the new directory of a
    /// moved view records its path. The objects of these views are kept unless
    /// [`SweepOptions::forget_missing_views`] is set. To forget one view, call
    /// [`Store::forget_view`](crate::Store::forget_view).
    pub missing_views: Vec<String>,
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub(crate) enum WalkTag {
    /// Typed `SRV1` version node (`refs/<ns>` head, `Version.parents`, `EntryKind::Version`).
    Version,
    /// Typed `SRT1` or `SRP1` directory/prolly node (`Version.tree`, `EntryKind::Tree | LargeDir`).
    Directory,
    /// Typed `SRR1` chunk recipe (`EntryKind::ChunkedBlob | ChunkedExecutable`, `RecipeSegment::Span`).
    Recipe,
    /// Raw leaf blob (`EntryKind::Blob | Executable`, `RecipeSegment::Chunk | Slice`):
    /// marked directly in the bitset with zero byte reads or CBOR decoding.
    LeafBlob,
    /// Untyped root (`RefCandidate.target`, `Version.attachments`, `Version.receipt`,
    /// `extra_roots`, `index/writers/*.roots`, `Store::reachable` root): only inspects
    /// bytes when `midx` has `kind_hint == KIND_HINT_STRUCTURED` (or `midx.is_none()`), and
    /// treats decode failures as raw user leaf blobs rather than failing `sweep`.
    UntypedRoot,
}

#[cfg(feature = "fs")]
#[inline]
pub(crate) fn map_io<T>(res: io::Result<T>, op: &'static str, path: &Path) -> Result<T> {
    match res {
        Ok(v) => Ok(v),
        Err(err) => Err(StoreError::io(op, path, err)),
    }
}

#[cfg(feature = "fs")]
pub(crate) fn file_mtime_ns(meta: &fs::Metadata) -> i128 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as i128)
        .unwrap_or(0)
}

pub(crate) type ProtectedLeaseRoots = Vec<([u8; DIGEST_SIZE], WalkTag)>;

/// Scan `index/writers/*.cbor` and companion `index/writers/*.roots` keys through
/// `engine.tier()`, failing closed on unreadable or corrupt leases/roots and cleaning up
/// dead OS leases when `!dry_run`.
pub(crate) fn scan_writer_leases_and_roots(
    engine: &ObjectEngine,
    grace_ns: i64,
    dry_run: bool,
    proc_start_probe: Option<ProcStartProbe<'_>>,
) -> Result<(i128, ProtectedLeaseRoots)> {
    let now_ns = i128::from(engine.now_ns());
    let mut oldest = now_ns + 1_000_000;
    let mut protected_roots = Vec::new();

    let writer_entries = engine.tier().list("index/writers/", None)?;
    let mut lease_keys: Vec<String> = Vec::new();
    let mut all_roots_keys: Vec<String> = Vec::new();
    for m in writer_entries {
        if let Some(name) = m.key().strip_prefix("index/writers/")
            && !name.contains('/')
            && !name.starts_with('.')
        {
            if name.ends_with(".cbor") {
                lease_keys.push(m.key().to_owned());
            } else if name.ends_with(".roots") {
                all_roots_keys.push(m.key().to_owned());
            }
        }
    }
    lease_keys.sort();
    all_roots_keys.sort();
    let mut handled_roots: HashSet<String> = HashSet::new();

    for key in lease_keys {
        let roots_key = format!(
            "{}.roots",
            key.strip_suffix(".cbor").expect("checked .cbor suffix")
        );
        handled_roots.insert(roots_key.clone());
        let Some(raw) = engine.tier_get_optional(&key)? else {
            continue;
        };
        let lease = WriterLease::decode(&raw)?;

        #[cfg(feature = "fs")]
        let dead = if engine.local_tier().is_some() {
            let pid_u32 = u32::try_from(lease.pid()).ok();
            let mut is_dead = !pid_u32.is_some_and(process_alive);
            if !is_dead && let Some(expected_start) = lease.proc_start() {
                let actual_start = match proc_start_probe {
                    Some(probe) => probe(lease.pid()),
                    None => pid_u32.and_then(process_start_time),
                };
                if actual_start.is_some_and(|actual| actual != expected_start) {
                    is_dead = true;
                }
            }
            is_dead
        } else {
            let _ = proc_start_probe;
            false
        };
        #[cfg(not(feature = "fs"))]
        let dead = {
            let _ = proc_start_probe;
            false
        };

        if dead {
            if !dry_run {
                // The lease goes last: roots without a lease look like those of a writer
                // whose lease was missed by the listing.
                engine.tier().remove(&roots_key, None)?;
                engine.tier().remove(&key, None)?;
            }
            continue;
        }

        let protected = i128::from(lease.epoch_ns()) - LEASE_CLOCK_SKEW_NS;
        oldest = oldest.min(protected);

        if let Some(roots_raw) = engine.tier_get_optional(&roots_key)? {
            if roots_raw.len() % DIGEST_SIZE != 0 {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidDigest,
                    format!(
                        "{roots_key} length {} is not a multiple of {DIGEST_SIZE}",
                        roots_raw.len()
                    ),
                ));
            }
            for chunk in roots_raw.as_chunks::<DIGEST_SIZE>().0 {
                protected_roots.push((*chunk, WalkTag::UntypedRoot));
            }
        }
    }

    for orphan_roots_key in all_roots_keys {
        if handled_roots.contains(&orphan_roots_key) {
            continue;
        }
        // A batch writes its lease first and removes it last, so either the listing missed
        // the lease or the writer was killed while it cleaned up.
        #[cfg(feature = "fs")]
        if let Some(lt) = engine.local_tier()
            && let Ok(meta) = fs::metadata(lt.root().join(&orphan_roots_key))
            && file_mtime_ns(&meta) < now_ns - ABANDONED_STAGING_NS
        {
            if !dry_run {
                engine.tier().remove(&orphan_roots_key, None)?;
            }
            continue;
        }
        if let Some(roots_raw) = engine.tier_get_optional(&orphan_roots_key)? {
            if roots_raw.len() % DIGEST_SIZE != 0 {
                return Err(StoreError::format(
                    FormatErrorKind::InvalidDigest,
                    format!(
                        "{orphan_roots_key} length {} is not a multiple of {DIGEST_SIZE}",
                        roots_raw.len()
                    ),
                ));
            }
            for chunk in roots_raw.as_chunks::<DIGEST_SIZE>().0 {
                protected_roots.push((*chunk, WalkTag::UntypedRoot));
            }
        }
    }

    Ok((oldest - i128::from(grace_ns), protected_roots))
}

fn tag_for_entry_kind(kind: EntryKind) -> Option<WalkTag> {
    match kind {
        EntryKind::Blob | EntryKind::Executable => Some(WalkTag::LeafBlob),
        EntryKind::ChunkedBlob | EntryKind::ChunkedExecutable => Some(WalkTag::Recipe),
        EntryKind::Tree | EntryKind::LargeDir => Some(WalkTag::Directory),
        EntryKind::Version => Some(WalkTag::Version),
        _ => None,
    }
}

pub(crate) fn enqueue_tree_entry(entry: &TreeEntry, work: &mut Vec<([u8; DIGEST_SIZE], WalkTag)>) {
    if let Some(tag) = tag_for_entry_kind(entry.kind()) {
        let d = entry.digest().expect("sized tree entry digest");
        work.push((*d, tag));
    } else if entry.kind() == EntryKind::Conflict {
        for term in entry.removes().iter().chain(entry.adds().iter()) {
            if let Some(tag) = tag_for_entry_kind(term.kind()) {
                let d = term.digest().expect("sized conflict term digest");
                work.push((*d, tag));
            }
        }
    }
}

pub(crate) type WalkOutcome = (BTreeSet<[u8; DIGEST_SIZE]>, Option<Vec<u8>>);

/// What a walk does with a structured object that is not stored here.
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub(crate) enum MissingNodes {
    /// Fail: what it kept alive is unknown.
    Refuse,
    /// Go on without it. The roots of a batch or a view in progress can name objects that
    /// are still to come from a source.
    Skip,
    /// Go on without it, and decide what is structured by its bytes, not by its label.
    SkipAndInspect,
}

/// Where walks ended before they ran out of references.
#[derive(Default)]
pub(crate) struct WalkEnds {
    /// Every version at which some namespace cut its history.
    cuts: BTreeSet<[u8; DIGEST_SIZE]>,
    /// The cuts that ended a walk. Without them a later walk fails on the missing parent.
    met_cuts: BTreeSet<[u8; DIGEST_SIZE]>,
    /// Whether a walk went on without an object that is not stored here.
    skipped_missing: bool,
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn walk_reachable_into(
    engine: &ObjectEngine,
    erased: &ErasedObjects<'_>,
    roots: &[([u8; DIGEST_SIZE], WalkTag)],
    pruned: &BTreeSet<[u8; DIGEST_SIZE]>,
    midx: Option<&MultiPackIndex>,
    missing: MissingNodes,
    bitset: &mut Option<Vec<u8>>,
    marked_extra: &mut BTreeSet<[u8; DIGEST_SIZE]>,
    seen_unscoped: &mut HashSet<[u8; DIGEST_SIZE]>,
    ends: &mut WalkEnds,
) -> Result<()> {
    let inspect = missing == MissingNodes::SkipAndInspect;
    let mark = |digest: &[u8; DIGEST_SIZE],
                bitset_opt: &mut Option<Vec<u8>>,
                extra: &mut BTreeSet<[u8; DIGEST_SIZE]>| {
        if let (Some(m), Some(bits)) = (midx, bitset_opt.as_mut())
            && let Some(ord) = m.ordinal(digest)
        {
            bits[ord >> 3] |= 1u8 << (ord & 7);
            return;
        }
        extra.insert(*digest);
    };

    let mut open = OpenPack::default();
    let mut seen_versions: HashSet<[u8; DIGEST_SIZE]> = HashSet::new();
    let mut work: Vec<([u8; DIGEST_SIZE], WalkTag)> = roots.to_vec();
    // Objects that are read only to see what they are. There can be one for each key of a
    // map, so they wait and are read in the order of the pack files.
    let mut to_inspect: Vec<[u8; DIGEST_SIZE]> = Vec::new();
    let mut inspecting: Vec<[u8; DIGEST_SIZE]> = Vec::new();

    loop {
        let (digest, tag) = if let Some((digest, tag)) = work.pop() {
            if tag == WalkTag::Version && pruned.contains(&digest) {
                ends.met_cuts.insert(digest);
                continue;
            }
            if erased.has(&digest) {
                continue;
            }
            mark(&digest, bitset, marked_extra);

            let is_labelled_leaf = tag == WalkTag::UntypedRoot
                && !inspect
                && midx.is_some_and(|m| {
                    m.lookup(&digest)
                        .is_none_or(|r| r.kind_hint() != KIND_HINT_STRUCTURED)
                });
            if tag == WalkTag::LeafBlob || is_labelled_leaf {
                continue;
            }
            let is_new = if tag == WalkTag::Version {
                seen_versions.insert(digest)
            } else {
                seen_unscoped.insert(digest)
            };
            if !is_new {
                continue;
            }
            if tag == WalkTag::UntypedRoot {
                to_inspect.push(digest);
                continue;
            }
            (digest, tag)
        } else {
            if inspecting.is_empty() {
                inspecting = std::mem::take(&mut to_inspect);
                // Backwards, because the last one is taken first.
                if let Some(m) = midx {
                    inspecting.sort_by_cached_key(|d| {
                        let place = m.lookup(d).map(|r| (r.pack_id(), r.offset_or_size()));
                        std::cmp::Reverse(place)
                    });
                } else {
                    inspecting.sort_by_cached_key(|d| std::cmp::Reverse(engine.place_in_packs(d)));
                }
            }
            let Some(digest) = inspecting.pop() else {
                return Ok(());
            };
            (digest, WalkTag::UntypedRoot)
        };

        let data = match engine.get_local_not_erased(&digest, &mut open) {
            Ok(b) => b,
            // The namespace that cut its history here let this version go, and a ref from
            // elsewhere leads to a version after the cut.
            Err(StoreError::MissingObject { .. })
                if tag == WalkTag::Version && ends.cuts.contains(&digest) =>
            {
                ends.met_cuts.insert(digest);
                continue;
            }
            // Erased since `erased` was asked.
            Err(StoreError::MissingObject { .. }) if engine.is_erased(&digest) => continue,
            Err(StoreError::MissingObject { .. }) if missing != MissingNodes::Refuse => {
                ends.skipped_missing = true;
                // Not seen: another root that needs this object must still fail on it.
                seen_unscoped.remove(&digest);
                continue;
            }
            Err(other) => return Err(other),
        };

        if tag == WalkTag::Version {
            enqueue_version(&Version::decode(&data)?, &mut work);
        } else if tag == WalkTag::Recipe {
            enqueue_recipe(&Recipe::decode(&data)?, &mut work);
        } else if tag == WalkTag::Directory {
            if data.starts_with(b"\x84\x44SRT1") {
                let tree = Tree::decode(&data, Profile::Permissive)?;
                for entry in tree.entries() {
                    enqueue_tree_entry(entry, &mut work);
                }
            } else {
                let node = decode_prolly_node(&data)?;
                enqueue_prolly_node(node, inspect, &mut work)?;
            }
        } else if data.starts_with(b"\x84\x44SRT1") {
            if let Ok(tree) = Tree::decode(&data, Profile::Permissive) {
                for entry in tree.entries() {
                    enqueue_tree_entry(entry, &mut work);
                }
            }
        } else if data.starts_with(b"\x84\x44SRP1") {
            if let Ok(node) = decode_prolly_node(&data) {
                let _ = enqueue_prolly_node(node, inspect, &mut work);
            }
        } else if data.starts_with(b"\x86\x44SRV1") {
            if let Ok(ver) = Version::decode(&data) {
                enqueue_version(&ver, &mut work);
            }
        } else if data.starts_with(b"\x84\x44SRR1") {
            if let Ok(recipe) = Recipe::decode(&data) {
                enqueue_recipe(&recipe, &mut work);
            }
        } else if data.starts_with(b"\x83\x44SRA1")
            && let Ok(ann) = Annotation::decode(&data)
        {
            work.push((*ann.target(), WalkTag::UntypedRoot));
        }
    }
}

fn enqueue_version(ver: &Version, work: &mut Vec<([u8; DIGEST_SIZE], WalkTag)>) {
    work.push((*ver.tree(), WalkTag::Directory));
    for parent in ver.parents() {
        work.push((*parent, WalkTag::Version));
    }
    for attached in ver.attachments().values().chain(ver.receipt()) {
        work.push((*attached, WalkTag::UntypedRoot));
    }
}

fn enqueue_recipe(recipe: &Recipe, work: &mut Vec<([u8; DIGEST_SIZE], WalkTag)>) {
    for seg in recipe.segments() {
        match seg {
            RecipeSegment::Chunk { digest, .. } | RecipeSegment::Slice { digest, .. } => {
                work.push((*digest, WalkTag::LeafBlob));
            }
            RecipeSegment::Span { digest, .. } => work.push((*digest, WalkTag::Recipe)),
            RecipeSegment::Literal { .. } | RecipeSegment::Hole { .. } => {}
        }
    }
}

/// Add what a map node names. The values of a generic map are only followed when asked.
pub(crate) fn enqueue_prolly_node(
    node: ProllyNode,
    follow_generic: bool,
    work: &mut Vec<([u8; DIGEST_SIZE], WalkTag)>,
) -> Result<()> {
    match node {
        ProllyNode::Internal(internal) => {
            for child in internal.children() {
                work.push((*child.child(), WalkTag::Directory));
            }
        }
        ProllyNode::Leaf(leaf) => match leaf.map_kind() {
            MapKind::Directory => {
                for (k_bytes, v_val) in leaf.entries() {
                    let raw_v =
                        livery_cbor::encode(v_val).expect("validated prolly directory entry");
                    let entry =
                        TreeEntry::decode_prolly_entry(k_bytes, &raw_v, Profile::Permissive)?;
                    enqueue_tree_entry(&entry, work);
                }
            }
            MapKind::Refs => {
                for (_, v_val) in leaf.entries() {
                    let raw_v =
                        livery_cbor::encode(v_val).expect("validated prolly ref candidates");
                    for cand in decode_ref_candidates_raw(&raw_v)? {
                        work.push((cand.target, WalkTag::UntypedRoot));
                    }
                }
            }
            MapKind::BlobMap => {
                for d in leaf
                    .entries()
                    .iter()
                    .filter_map(|(_, v)| value_digest_32(v))
                {
                    work.push((d, WalkTag::UntypedRoot));
                }
            }
            MapKind::Generic if follow_generic => {
                for d in leaf
                    .entries()
                    .iter()
                    .filter_map(|(_, v)| value_digest_32(v))
                {
                    work.push((d, WalkTag::UntypedRoot));
                }
            }
            MapKind::Generic => {}
        },
    }
    Ok(())
}

/// Traverse reachable structured nodes starting from `roots`, marking leaf blobs in a dense
/// `midx`-ordinal bitset with zero leaf-blob reads.
pub(crate) fn walk_reachable(
    engine: &ObjectEngine,
    roots: &[([u8; DIGEST_SIZE], WalkTag)],
    pruned: &BTreeSet<[u8; DIGEST_SIZE]>,
    midx: Option<&MultiPackIndex>,
    allow_missing: bool,
) -> Result<WalkOutcome> {
    let mut bitset = midx.map(|m| vec![0u8; m.len().div_ceil(8)]);
    let mut marked_extra: BTreeSet<[u8; DIGEST_SIZE]> = BTreeSet::new();
    let mut seen_unscoped: HashSet<[u8; DIGEST_SIZE]> = HashSet::new();
    walk_reachable_into(
        engine,
        &engine.erased_objects(),
        roots,
        pruned,
        midx,
        if allow_missing {
            MissingNodes::SkipAndInspect
        } else {
            MissingNodes::Refuse
        },
        &mut bitset,
        &mut marked_extra,
        &mut seen_unscoped,
        &mut WalkEnds::default(),
    )?;

    let mut live_set = marked_extra;
    if let (Some(m), Some(bits)) = (midx, bitset.as_ref()) {
        for (i, d) in m.digests().iter().enumerate() {
            if (bits[i >> 3] & (1u8 << (i & 7))) != 0 {
                live_set.insert(*d);
            }
        }
    }
    Ok((live_set, bitset))
}

pub(crate) type SeenNsHead = (String, [u8; DIGEST_SIZE]);
pub(crate) type SeenViewKey = (String, [u8; DIGEST_SIZE], [u8; DIGEST_SIZE]);

pub(crate) struct ScannedRoots {
    pub(crate) ns_heads: Vec<(String, [u8; DIGEST_SIZE])>,
    pub(crate) unscoped_roots: Vec<([u8; DIGEST_SIZE], WalkTag)>,
    pub(crate) stale_view_keys: Vec<String>,
    pub(crate) missing_views: BTreeSet<String>,
}

/// Read the marker of the tracked view `rec` at its recorded path.
///
/// `None` says that the view is not there: its directory was deleted or moved, its volume is
/// not mounted, or something else has its path now. An error that says nothing about whether
/// the view exists, such as a parent directory without search permission, is returned: the
/// caller must not reclaim the view's objects.
#[cfg(feature = "fs")]
fn read_marker_of(engine: &ObjectEngine, rec: &ViewRecord) -> Result<Option<ViewMarker>> {
    let at = Path::new(rec.at());
    match fs::metadata(at) {
        Ok(meta) if meta.is_dir() => {}
        Ok(_) => return Ok(None),
        Err(err)
            if matches!(
                err.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
            ) =>
        {
            return Ok(None);
        }
        Err(err) => return Err(StoreError::io("stat_view", at, err)),
    }
    let Some(raw) = crate::objects::read_optional_bytes(&at.join(VIEW_MARKER_NAME))? else {
        return Ok(None);
    };
    let marker = ViewMarker::decode(&raw)?;
    let is_own = marker.view_id() == rec.id() && marker.store_id() == engine.manifest().store_id();
    Ok(is_own.then_some(marker))
}

/// Scan `refs/*` and `index/views/*.cbor` through `engine.tier()`, skipping only
/// concurrently deleted (`NotFound` / `MissingObject`) files and **failing closed** on any
/// unreadable or corrupt ref head, `ViewRecord`, view directory, or live
/// `.strongroom-view` marker (`spec/lifecycle.md`).
///
/// A view that is not at its recorded path stays a root and is listed in `missing_views`,
/// unless `forget_missing_views` makes it stale.
pub(crate) fn scan_refs_and_views(
    engine: &ObjectEngine,
    refs: Option<&RefEngine>,
    seen_heads: &mut BTreeSet<SeenNsHead>,
    seen_views: &mut BTreeSet<SeenViewKey>,
    #[cfg_attr(not(feature = "fs"), allow(unused_variables))] forget_missing_views: bool,
) -> Result<ScannedRoots> {
    let mut ns_heads = Vec::new();
    #[cfg_attr(not(feature = "fs"), allow(unused_mut))]
    let mut missing_views = BTreeSet::new();
    let mut unscoped_roots = Vec::new();
    #[cfg_attr(not(feature = "fs"), allow(unused_mut))]
    let mut stale_view_keys = Vec::new();

    if let Some(ref_eng) = refs {
        for ns in ref_eng.namespaces().keys() {
            if let Some(head) = ref_eng.head_version_digest(ns)?
                && seen_heads.insert((ns.clone(), head))
            {
                ns_heads.push((ns.clone(), head));
            }
        }
    }

    let mut ref_keys: Vec<(String, String)> = engine
        .tier()
        .list("refs/", None)?
        .into_iter()
        .filter_map(|m| {
            let name = m.key().strip_prefix("refs/")?.to_owned();
            (!name.contains('/') && !name.starts_with('.') && !name.ends_with(".lock"))
                .then_some((name, m.key().to_owned()))
        })
        .collect();
    ref_keys.sort_by(|a, b| a.0.cmp(&b.0));

    for (ns_name, ref_key) in ref_keys {
        let Some(raw) = engine.tier_get_optional(&ref_key)? else {
            continue;
        };
        let head = <[u8; DIGEST_SIZE]>::try_from(raw.as_slice()).map_err(|_| {
            StoreError::format(
                FormatErrorKind::InvalidDigest,
                format!(
                    "{ref_key} holds {} bytes, expected {DIGEST_SIZE}-byte raw version digest",
                    raw.len()
                ),
            )
        })?;
        if seen_heads.insert((ns_name.clone(), head)) {
            ns_heads.push((ns_name, head));
        }
    }

    let mut rec_keys: Vec<String> = engine
        .tier()
        .list("index/views/", None)?
        .into_iter()
        .filter_map(|m| {
            let name = m.key().strip_prefix("index/views/")?;
            (!name.contains('/') && !name.starts_with('.') && name.ends_with(".cbor"))
                .then_some(m.key().to_owned())
        })
        .collect();
    rec_keys.sort();

    for rec_key in rec_keys {
        let Some(raw) = engine.tier_get_optional(&rec_key)? else {
            continue;
        };
        let view_rec = ViewRecord::decode(&raw, engine.manifest().algorithm())?;

        #[cfg(feature = "fs")]
        if engine.local_tier().is_some() {
            let marker = read_marker_of(engine, &view_rec)?;
            if marker.is_none() {
                missing_views.insert(view_rec.id().to_owned());
                if forget_missing_views {
                    stale_view_keys.push(rec_key);
                    continue;
                }
            }
            push_view_record_roots(
                &view_rec,
                marker.as_ref().map(ViewMarker::root),
                seen_views,
                &mut unscoped_roots,
            );
            continue;
        }

        push_view_record_roots(&view_rec, None, seen_views, &mut unscoped_roots);
    }

    Ok(ScannedRoots {
        ns_heads,
        unscoped_roots,
        stale_view_keys,
        missing_views,
    })
}

/// Add everything a view record names to `roots`: the tree on disk (`marker_root`, when
/// its marker was read), the recorded tree, and the objects of its open conflicts.
fn push_view_record_roots(
    rec: &ViewRecord,
    marker_root: Option<&[u8; DIGEST_SIZE]>,
    seen_views: &mut BTreeSet<SeenViewKey>,
    roots: &mut Vec<([u8; DIGEST_SIZE], WalkTag)>,
) {
    let rec_tree = *rec.tree().as_bytes();
    let on_disk = marker_root.copied().unwrap_or(rec_tree);
    if !seen_views.insert((rec.id().to_owned(), on_disk, rec_tree)) {
        return;
    }
    roots.push((on_disk, WalkTag::Directory));
    if on_disk != rec_tree {
        roots.push((rec_tree, WalkTag::Directory));
    }
    for conflict in rec.conflicts().values() {
        for term in conflict.removes().iter().chain(conflict.adds().iter()) {
            if let Some(tag) = tag_for_entry_kind(term.kind())
                && let Some(d) = term.digest()
            {
                roots.push((*d, tag));
            }
        }
    }
}

/// Remove the history cuts at which no walk ended.
///
/// Every commit of a namespace with a history window adds a cut in front of the last one.
/// `cuts_by_ns` must have been read before the heads, so that the head of each cut was
/// walked.
fn prune_superseded_cuts(
    engine: &ObjectEngine,
    cuts_by_ns: &BTreeMap<String, BTreeSet<[u8; DIGEST_SIZE]>>,
    met_cuts: &BTreeSet<[u8; DIGEST_SIZE]>,
) -> Result<()> {
    for (ns, cuts) in cuts_by_ns {
        for cut in cuts.difference(met_cuts) {
            engine
                .tier()
                .remove(&pruned_cut_key(engine, ns, cut)?, None)?;
        }
    }
    Ok(())
}

/// How long a staging file must have been left alone before a sweep removes it.
#[cfg(feature = "fs")]
const ABANDONED_STAGING_NS: i128 = 24 * 60 * 60 * 1_000_000_000;

/// Remove staging files of writers that were killed.
///
/// A file that cannot be read or removed stays for the next sweep: it takes space and does
/// no other harm.
#[cfg(feature = "fs")]
fn remove_abandoned_staging(engine: &ObjectEngine, cutoff_ns: i128) {
    let Some(lt) = engine.local_tier() else {
        return;
    };
    // A batch can be older than a day, and then its lease holds `cutoff_ns` back.
    let limit = cutoff_ns.min(i128::from(engine.now_ns()) - ABANDONED_STAGING_NS);
    let mut dirs: Vec<_> = ["objects", "index", "refs"]
        .iter()
        .map(|d| lt.root().join(d))
        .collect();
    while let Some(dir) = dirs.pop() {
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let Ok(meta) = fs::symlink_metadata(entry.path()) else {
                continue;
            };
            let name = entry.file_name();
            let staged = name
                .to_str()
                .is_some_and(|n| n.starts_with('.') && n.ends_with(".part"));
            if staged && file_mtime_ns(&meta) < limit {
                let _ = remove_sealed_all(entry.path());
            } else if !staged && meta.is_dir() && name != "extracted" {
                dirs.push(entry.path());
            }
        }
    }
}

#[cfg(feature = "fs")]
fn prune_unreferenced_extracted(
    engine: &ObjectEngine,
    live_set: &BTreeSet<[u8; DIGEST_SIZE]>,
    cutoff_ns: i128,
) -> Result<()> {
    let Some(lt) = engine.local_tier() else {
        return Ok(());
    };
    let extracted_dir = lt.root().join("index").join("extracted");
    if !extracted_dir.is_dir() {
        return Ok(());
    }
    for entry_res in map_io(fs::read_dir(&extracted_dir), "read_dir", &extracted_dir)? {
        let entry = map_io(entry_res, "read_dir_entry", &extracted_dir)?;
        let p = entry.path();
        if let Some(name) = p.file_name().and_then(|n| n.to_str())
            && !(name.starts_with('.') && name.ends_with(".part"))
            && let Ok(meta) = fs::symlink_metadata(&p)
            && file_mtime_ns(&meta) < cutoff_ns
        {
            let is_live =
                hex_decode_exact::<DIGEST_SIZE>(name, false).is_some_and(|d| live_set.contains(&d));
            if !is_live {
                remove_sealed_all(&p)?;
            }
        }
    }
    Ok(())
}

/// What the two scans of a sweep have found to be live.
struct SweepMarks {
    /// One bit per object of the index, by its position there.
    bitset: Option<Vec<u8>>,
    /// Live objects that the index does not list.
    extra: BTreeSet<[u8; DIGEST_SIZE]>,
    /// Objects below refs and views. Everything that they name was read, so a later walk
    /// can stop at them.
    complete: HashSet<[u8; DIGEST_SIZE]>,
    ends: WalkEnds,
}

impl SweepMarks {
    /// Mark what refs, views and extra roots reach. An object that is missing is an error.
    fn mark_roots(
        &mut self,
        engine: &ObjectEngine,
        erased: &ErasedObjects<'_>,
        midx: &MultiPackIndex,
        ns_heads: &[(String, [u8; DIGEST_SIZE])],
        unscoped_roots: &[([u8; DIGEST_SIZE], WalkTag)],
        cuts_by_ns: &BTreeMap<String, BTreeSet<[u8; DIGEST_SIZE]>>,
    ) -> Result<()> {
        self.ends.cuts.extend(cuts_by_ns.values().flatten());
        let empty_cuts = BTreeSet::new();
        for (ns, head) in ns_heads {
            walk_reachable_into(
                engine,
                erased,
                &[(*head, WalkTag::Version)],
                cuts_by_ns.get(ns).unwrap_or(&empty_cuts),
                Some(midx),
                MissingNodes::Refuse,
                &mut self.bitset,
                &mut self.extra,
                &mut self.complete,
                &mut self.ends,
            )?;
        }
        walk_reachable_into(
            engine,
            erased,
            unscoped_roots,
            &empty_cuts,
            Some(midx),
            MissingNodes::Refuse,
            &mut self.bitset,
            &mut self.extra,
            &mut self.complete,
            &mut self.ends,
        )
    }

    /// Mark what the roots of writers reach, and say whether all of it is stored here.
    ///
    /// A part that is missing now can arrive at any time, so the next walk must not stop at
    /// what `seen` holds unless this returned `true`.
    fn mark_leases(
        &mut self,
        engine: &ObjectEngine,
        erased: &ErasedObjects<'_>,
        midx: &MultiPackIndex,
        roots: &[([u8; DIGEST_SIZE], WalkTag)],
        seen: &mut HashSet<[u8; DIGEST_SIZE]>,
    ) -> Result<bool> {
        self.ends.skipped_missing = false;
        walk_reachable_into(
            engine,
            erased,
            roots,
            &BTreeSet::new(),
            Some(midx),
            MissingNodes::Skip,
            &mut self.bitset,
            &mut self.extra,
            seen,
            &mut self.ends,
        )?;
        Ok(!self.ends.skipped_missing)
    }
}

fn collect_live_set(
    midx: &MultiPackIndex,
    bitset: &[u8],
    marked_extra: &BTreeSet<[u8; DIGEST_SIZE]>,
) -> BTreeSet<[u8; DIGEST_SIZE]> {
    let mut live_set = marked_extra.clone();
    for (i, d) in midx.digests().iter().enumerate() {
        if (bitset[i >> 3] & (1u8 << (i & 7))) != 0 {
            live_set.insert(*d);
        }
    }
    live_set
}

fn object_older_than_cutoff(
    engine: &ObjectEngine,
    rel_key: &str,
    cutoff_ns: i128,
    started_ns: i128,
) -> Option<u64> {
    #[cfg(feature = "fs")]
    if let Some(lt) = engine.local_tier() {
        let path = lt.root().join(rel_key);
        let meta = fs::metadata(&path).ok()?;
        return (file_mtime_ns(&meta) < cutoff_ns).then_some(meta.len());
    }
    let meta = engine.tier().head(rel_key, None).ok()?;
    (cutoff_ns >= started_ns).then_some(meta.size())
}

/// Mark live objects from namespace heads, `extra_roots`, live views, and active
/// `index/writers/*.roots` leases, holding `index/seal.lock` across the final rescan and
/// deletion phase (`spec/lifecycle.md`).
pub(crate) fn sweep(
    engine: &ObjectEngine,
    refs: &RefEngine,
    grace_ns: i64,
    extra_roots: &[[u8; DIGEST_SIZE]],
    dry_run: bool,
    forget_missing_views: bool,
    proc_start_probe: Option<ProcStartProbe<'_>>,
) -> Result<SweepReport> {
    for root_d in extra_roots {
        if engine.is_erased(root_d) {
            return Err(StoreError::ErasedObject {
                message: format!("extra_root {} is erased", hex_encode(root_d)),
            });
        }
    }

    let mut midx = engine.load_or_sync_full_midx()?;
    let mut all_before: BTreeSet<[u8; DIGEST_SIZE]> = midx.digests().iter().copied().collect();

    let started_ns = i128::from(engine.now_ns());
    let (mut cutoff_ns, writer_roots) =
        scan_writer_leases_and_roots(engine, grace_ns, dry_run, proc_start_probe)?;
    let mut cuts_by_ns = load_pruned_cuts_by_namespace(engine)?;

    let mut seen_heads: BTreeSet<SeenNsHead> = BTreeSet::new();
    let mut seen_views: BTreeSet<SeenViewKey> = BTreeSet::new();
    let scanned = scan_refs_and_views(
        engine,
        Some(refs),
        &mut seen_heads,
        &mut seen_views,
        forget_missing_views,
    )?;
    let mut unscoped_roots = scanned.unscoped_roots;

    let mut seen_extra = BTreeSet::new();
    for root_d in extra_roots {
        if !seen_extra.insert(*root_d) {
            continue;
        }
        if engine.has_local(root_d) {
            unscoped_roots.push((*root_d, WalkTag::UntypedRoot));
        }
    }

    let mut marks = SweepMarks {
        bitset: Some(vec![0u8; midx.len().div_ceil(8)]),
        extra: BTreeSet::new(),
        complete: HashSet::new(),
        ends: WalkEnds::default(),
    };
    let erased = engine.erased_objects();
    marks.mark_roots(
        engine,
        &erased,
        &midx,
        &scanned.ns_heads,
        &unscoped_roots,
        &cuts_by_ns,
    )?;
    let mut seen_by_leases = HashSet::new();
    let leases_complete =
        marks.mark_leases(engine, &erased, &midx, &writer_roots, &mut seen_by_leases)?;
    let mut live_set = collect_live_set(
        &midx,
        marks.bitset.as_ref().expect("midx bitset"),
        &marks.extra,
    );

    let seal_guard = engine.acquire_seal_lock()?;
    let outcome = (|| -> Result<SweepReport> {
        let left_behind = if dry_run {
            None
        } else {
            engine.index_left_behind_locked()?
        };
        midx = match left_behind {
            Some(rebuilt) => rebuilt,
            None => {
                let none = BTreeSet::new();
                engine.merge_or_rebuild_midx_locked(&[], &none, &BTreeSet::new(), &[])?
            }
        };
        all_before.extend(midx.digests().iter().copied());
        let mut bitset = vec![0u8; midx.len().div_ceil(8)];
        for d in &live_set {
            if let Some(ord) = midx.ordinal(d) {
                bitset[ord >> 3] |= 1u8 << (ord & 7);
            }
        }
        marks.bitset = Some(bitset);

        cuts_by_ns = load_pruned_cuts_by_namespace(engine)?;
        let (late_cutoff, late_writer_roots) =
            scan_writer_leases_and_roots(engine, grace_ns, true, proc_start_probe)?;
        cutoff_ns = cutoff_ns.min(late_cutoff);
        // The answer under the lock decides which views are stale or missing: a view that was
        // absent in the first scan can be back by now.
        let late_scanned = scan_refs_and_views(
            engine,
            Some(refs),
            &mut seen_heads,
            &mut seen_views,
            forget_missing_views,
        )?;
        // An object can have been erased since the last answer.
        let erased = engine.erased_objects();
        marks.mark_roots(
            engine,
            &erased,
            &midx,
            &late_scanned.ns_heads,
            &late_scanned.unscoped_roots,
            &cuts_by_ns,
        )?;
        if !leases_complete {
            seen_by_leases.clear();
        }
        let late_leases_complete = marks.mark_leases(
            engine,
            &erased,
            &midx,
            &late_writer_roots,
            &mut seen_by_leases,
        )?;
        let bitset = marks.bitset.take().expect("locked midx bitset");
        live_set.extend(collect_live_set(&midx, &bitset, &marks.extra));

        if !dry_run {
            for stale_key in &late_scanned.stale_view_keys {
                engine.tier().remove(stale_key, None)?;
            }
            prune_superseded_cuts(engine, &cuts_by_ns, &marks.ends.met_cuts)?;
            #[cfg(feature = "fs")]
            remove_abandoned_staging(engine, cutoff_ns);
        }

        let is_marked = |d: &[u8; DIGEST_SIZE]| -> bool {
            live_set.contains(d)
                || midx
                    .ordinal(d)
                    .is_some_and(|ord| (bitset[ord >> 3] & (1u8 << (ord & 7))) != 0)
        };

        let mut deleted_loose = 0usize;
        let mut deleted_packs = 0usize;
        let mut bytes_reclaimed = 0u64;
        let mut reclaimed_loose = BTreeSet::new();
        let mut reclaimed_pack_ids = BTreeSet::new();
        let mut reclaimed_pack_names = BTreeSet::new();

        for rec in midx.iter() {
            if rec.pack_id() == LOOSE_PACK_ID && !is_marked(rec.digest()) {
                let loose_key = engine.loose_key(rec.digest());
                if let Some(file_len) =
                    object_older_than_cutoff(engine, &loose_key, cutoff_ns, started_ns)
                {
                    reclaimed_loose.insert(*rec.digest());
                    deleted_loose += 1;
                    bytes_reclaimed += file_len;
                }
            }
        }

        let pack_count = midx.pack_names().len();
        let mut pack_live = vec![false; pack_count + 1];
        for rec in midx.iter() {
            if rec.pack_id() != LOOSE_PACK_ID && is_marked(rec.digest()) {
                pack_live[rec.pack_id() as usize] = true;
            }
        }

        for (idx0, pack_name) in midx.pack_names().iter().enumerate() {
            let pack_id = idx0 + 1;
            if pack_live[pack_id] {
                continue;
            }
            let pack_key = format!("objects/pack/{pack_name}");
            let Some(pack_len) = object_older_than_cutoff(engine, &pack_key, cutoff_ns, started_ns)
            else {
                continue;
            };
            let idx_key = format!(
                "objects/pack/{}.idx",
                pack_name.strip_suffix(".pack").unwrap_or(pack_name)
            );
            let idx_size = engine
                .tier()
                .head(&idx_key, None)
                .map(|m| m.size())
                .unwrap_or(0);
            reclaimed_pack_ids.insert(pack_id as u32);
            reclaimed_pack_names.insert(pack_name.clone());
            deleted_packs += 1;
            bytes_reclaimed += pack_len + idx_size;
        }

        if !dry_run {
            let unreached = midx
                .iter()
                .filter(|rec| {
                    rec.kind_hint() == KIND_HINT_STRUCTURED
                        && !is_marked(rec.digest())
                        && !reclaimed_loose.contains(rec.digest())
                        && !reclaimed_pack_ids.contains(&rec.pack_id())
                })
                .map(|rec| *rec.digest());
            let mut unreached: BTreeSet<_> = unreached.collect();
            if !late_leases_complete {
                // What lies below the missing part is unknown and can be removed here.
                unreached.extend(late_writer_roots.iter().map(|(d, _)| *d));
            }
            engine.write_unreached_locked(unreached)?;
        }

        #[cfg(feature = "fs")]
        if !dry_run {
            prune_unreferenced_extracted(engine, &live_set, cutoff_ns)?;
        }

        let (kept_raw, reclaimed_raw) = if !dry_run && (deleted_loose > 0 || deleted_packs > 0) {
            // The index goes first. A sweep that stops in between leaves files that take
            // space, and never an index that lists objects that are gone.
            engine.mark_removal_started()?;
            let updated = engine.merge_or_rebuild_midx_locked(
                &[],
                &reclaimed_pack_names,
                &reclaimed_loose,
                &[],
            )?;
            for digest in &reclaimed_loose {
                engine.tier().remove(&engine.loose_key(digest), None)?;
                engine.tier().remove(&engine.outboard_key(digest), None)?;
            }
            for pack_name in &reclaimed_pack_names {
                engine.remove_pack(pack_name)?;
            }
            engine.mark_removal_finished()?;
            let kept: BTreeSet<[u8; DIGEST_SIZE]> = updated.digests().iter().copied().collect();
            let reclaimed: BTreeSet<[u8; DIGEST_SIZE]> =
                all_before.difference(&kept).copied().collect();
            prune_dag_locked(engine, |d| kept.contains(d))?;
            (kept, reclaimed)
        } else if deleted_loose > 0 || deleted_packs > 0 {
            let mut reclaimed = BTreeSet::new();
            for rec in midx.iter() {
                if (rec.pack_id() == LOOSE_PACK_ID && reclaimed_loose.contains(rec.digest()))
                    || reclaimed_pack_ids.contains(&rec.pack_id())
                {
                    reclaimed.insert(*rec.digest());
                }
            }
            let kept: BTreeSet<[u8; DIGEST_SIZE]> =
                all_before.difference(&reclaimed).copied().collect();
            (kept, reclaimed)
        } else {
            if !dry_run {
                prune_dag_locked(engine, |d| all_before.contains(d))?;
            }
            (all_before, BTreeSet::new())
        };

        let wrap = |set: BTreeSet<[u8; DIGEST_SIZE]>| -> BTreeSet<Digest> {
            set.into_iter().map(|d| engine.wrap_digest(d)).collect()
        };
        let reachable_count = live_set.len();
        Ok(SweepReport {
            reachable_objects: reachable_count,
            deleted_loose,
            deleted_packs,
            bytes_reclaimed,
            live_digests: wrap(live_set),
            kept_digests: wrap(kept_raw),
            reclaimed_digests: wrap(reclaimed_raw),
            missing_views: late_scanned.missing_views.into_iter().collect(),
        })
    })();
    seal_guard.release();
    outcome
}
