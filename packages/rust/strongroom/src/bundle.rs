//! Frontier missing-closure discovery (`index/dag` two-color `WANT`/`HAVE` walk +
//! multi-parent lockstep tree-spine diffing), depth-bounded wire-only thin-pack delta
//! emission (`PACK_FLAG_THIN = 0x0002`), and streaming thickening `.pack` import
//! (`spec/pack.md`, `spec/dag.md`).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::rc::Rc;
use std::sync::Arc;

use crate::annotation::Annotation;
use crate::batch::WriteBatch;
use crate::cbor_util::value_digest_32;
use crate::compression::compress_with_bypass;
#[cfg(feature = "zstd")]
use crate::compression::{Encoding, compress_zstd_delta};
use crate::dag::compute_dag_frontier_delta;
use crate::diff::is_dir_kind;
use crate::digest::{DIGEST_SIZE, hex_encode};
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;
use crate::midx_store::NewSealedPack;
use crate::objects::{KIND_HINT_BLOB, KIND_HINT_STRUCTURED, ObjectEngine};
use crate::pack::{
    ExternalBaseResolver, MAX_PACK_REF_DEPTH, PACK_FLAG_THIN, PackInputEntry,
    build_idx_for_decoded_pack, build_pack_and_idx, build_wire_pack_with_rows, decode_idx,
    sanitize_delta_pairs, stream_wire_pack,
};
use crate::prolly::{MapKind, ProllyNode, decode_prolly_node, decode_ref_candidates_raw};
use crate::prolly_map::{ReadOnlyLocalBlockStore, is_flat_tree_bytes, prolly_get};
use crate::recipe::Recipe;
use crate::store::Store;
use crate::sweep::{WalkTag, enqueue_tree_entry, walk_reachable};
use crate::tree::{EntryKind, Tree, TreeEntry};
use crate::version::Version;

/// Default maximum uncompressed base-object byte size (`8 MiB`) eligible for wire
/// `zstd-delta` pairing during [`Store::export_pack`].
pub(crate) const DEFAULT_MAX_DELTA_BASE_BYTES: u64 = 8 * 1024 * 1024;

/// Options governing [`Store::export_pack`].
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub struct ExportOptions {
    /// When `true`, emit a wire-only thin pack (`PACK_FLAG_THIN = 0x0002`) permitting
    /// path-matched `zstd-delta` records referencing base objects in `have_roots` or
    /// exceeding `policy.pack_threshold()`. Defaults to `false` (strictly self-contained
    /// `flags == 0` bundle).
    pub thin: bool,
    /// Maximum uncompressed byte size of a base object eligible for `zstd-delta`
    /// compression (`8 MiB` by default).
    pub max_delta_base_bytes: u64,
}

impl Default for ExportOptions {
    fn default() -> Self {
        Self {
            thin: false,
            max_delta_base_bytes: DEFAULT_MAX_DELTA_BASE_BYTES,
        }
    }
}

impl ExportOptions {
    /// Construct default self-contained [`ExportOptions`] (`thin = false`).
    pub fn new() -> Self {
        Self::default()
    }

    /// Construct thin-pack [`ExportOptions`] (`thin = true`, `8 MiB` max delta base).
    pub fn thin() -> Self {
        Self {
            thin: true,
            max_delta_base_bytes: DEFAULT_MAX_DELTA_BASE_BYTES,
        }
    }
}

/// Outcome report returned by [`Store::import_pack`].
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub struct ImportReport {
    /// Number of object entries verified and imported from the `.pack` payload.
    pub imported: usize,
    /// First self-contained filename (`<hex>.pack`) written under `objects/pack/`, or
    /// `None` for an empty `0`-entry `.pack` or a thin pack whose entries all thickened to
    /// loose whole files (or were already present locally).
    pub pack_name: Option<String>,
}

pub(crate) fn validate_structured_strict(data: &[u8]) -> Result<()> {
    if data.len() < 6 || !(0x81..=0x97).contains(&data[0]) || data[1] != 0x44 {
        return Err(StoreError::format(
            FormatErrorKind::BadMagic,
            "structured object must begin with a Strongroom CBOR magic tag",
        ));
    }
    match &data[2..6] {
        b"SRV1" => {
            let _ = Version::decode(data)?;
        }
        b"SRT1" => {
            let _ = Tree::decode(data, Profile::Permissive)?;
        }
        b"SRP1" => {
            let _ = decode_prolly_node(data)?;
        }
        b"SRR1" => {
            let _ = Recipe::decode(data)?;
        }
        b"SRA1" => {
            let _ = Annotation::decode(data)?;
        }
        _ => {
            return Err(StoreError::format(
                FormatErrorKind::BadMagic,
                "structured object has unknown Strongroom magic tag",
            ));
        }
    }
    Ok(())
}

pub(crate) fn has_valid_structured_magic(data: &[u8]) -> bool {
    if data.len() < 6 || !(0x81..=0x97).contains(&data[0]) || data[1] != 0x44 {
        return false;
    }
    match &data[2..6] {
        b"SRV1" => Version::decode(data).is_ok(),
        b"SRT1" => Tree::decode(data, Profile::Permissive).is_ok(),
        b"SRP1" => decode_prolly_node(data).is_ok(),
        b"SRR1" => Recipe::decode(data).is_ok(),
        b"SRA1" => Annotation::decode(data).is_ok(),
        _ => false,
    }
}

fn lookup_export_kind_hint(engine: &ObjectEngine, digest: &[u8; DIGEST_SIZE], data: &[u8]) -> u8 {
    if let Some((rec, _)) = engine.lookup_midx(digest) {
        return rec.kind_hint();
    }
    kind_hint_of(data)
}

/// Digests that the structured object `data` names directly.
pub(crate) fn structured_children(
    engine: &ObjectEngine,
    digest: &[u8; DIGEST_SIZE],
    data: &[u8],
) -> Result<Vec<[u8; DIGEST_SIZE]>> {
    // `Directory` rather than `UntypedRoot`: the caller knows that the bytes are structured,
    // so the index has no say in it.
    let tagged = child_digests_tagged(engine, digest, WalkTag::Directory, data)?;
    Ok(tagged.into_iter().map(|(d, _)| d).collect())
}

/// Whether an object whose first bytes are `head` can be structured.
#[cfg(feature = "fs")]
pub(crate) fn kind_hint_possible(head: &[u8]) -> bool {
    head.len() >= 6 && (0x81..=0x97).contains(&head[0]) && head[1] == 0x44
}

/// `kind_hint` that the bytes of an object call for.
///
/// Sweep follows the references of an object only when its hint says that it is structured,
/// so bytes that arrive without a trusted hint get theirs from here.
pub(crate) fn kind_hint_of(data: &[u8]) -> u8 {
    if has_valid_structured_magic(data) {
        KIND_HINT_STRUCTURED
    } else {
        KIND_HINT_BLOB
    }
}

pub(crate) fn child_digests_tagged(
    engine: &ObjectEngine,
    digest: &[u8; DIGEST_SIZE],
    tag: WalkTag,
    data: &[u8],
) -> Result<Vec<([u8; DIGEST_SIZE], WalkTag)>> {
    if tag == WalkTag::LeafBlob {
        return Ok(Vec::new());
    }
    if tag == WalkTag::UntypedRoot
        && let Some((rec, _)) = engine.lookup_midx(digest)
        && rec.kind_hint() != KIND_HINT_STRUCTURED
    {
        return Ok(Vec::new());
    }
    if data.len() < 6 || !(0x81..=0x97).contains(&data[0]) || data[1] != 0x44 {
        return Ok(Vec::new());
    }
    match &data[2..6] {
        b"SRV1" => {
            let ver = match Version::decode(data) {
                Ok(v) => v,
                Err(_) if tag == WalkTag::UntypedRoot => return Ok(Vec::new()),
                Err(e) => return Err(e),
            };
            let mut out = Vec::with_capacity(2 + ver.parents().len() + ver.attachments().len());
            out.push((*ver.tree(), WalkTag::Directory));
            for p in ver.parents() {
                out.push((*p, WalkTag::Version));
            }
            for a in ver.attachments().values() {
                out.push((*a, WalkTag::UntypedRoot));
            }
            if let Some(rcpt) = ver.receipt() {
                out.push((*rcpt, WalkTag::UntypedRoot));
            }
            Ok(out)
        }
        b"SRT1" => {
            let tree = match Tree::decode(data, Profile::Permissive) {
                Ok(t) => t,
                Err(_) if tag == WalkTag::UntypedRoot => return Ok(Vec::new()),
                Err(e) => return Err(e),
            };
            let mut work = Vec::new();
            for entry in tree.entries() {
                enqueue_tree_entry(entry, &mut work);
            }
            Ok(work)
        }
        b"SRP1" => {
            let node = match decode_prolly_node(data) {
                Ok(n) => n,
                Err(_) if tag == WalkTag::UntypedRoot => return Ok(Vec::new()),
                Err(e) => return Err(e),
            };
            match node {
                ProllyNode::Internal(internal) => Ok(internal
                    .children()
                    .iter()
                    .map(|c| (*c.child(), WalkTag::Directory))
                    .collect()),
                ProllyNode::Leaf(leaf) => match leaf.map_kind() {
                    MapKind::Directory => {
                        let mut work = Vec::new();
                        for (k, v) in leaf.entries() {
                            let raw_v =
                                livery_cbor::encode(v).expect("validated prolly directory entry");
                            let entry =
                                TreeEntry::decode_prolly_entry(k, &raw_v, Profile::Permissive)?;
                            enqueue_tree_entry(&entry, &mut work);
                        }
                        Ok(work)
                    }
                    MapKind::Refs => {
                        let mut out = Vec::new();
                        for (_, v) in leaf.entries() {
                            let raw_v = livery_cbor::encode(v).expect("validated prolly ref entry");
                            for cand in decode_ref_candidates_raw(&raw_v)? {
                                out.push((cand.target, WalkTag::UntypedRoot));
                            }
                        }
                        Ok(out)
                    }
                    MapKind::BlobMap => Ok(leaf
                        .entries()
                        .iter()
                        .filter_map(|(_, v)| value_digest_32(v))
                        .map(|d| (d, WalkTag::UntypedRoot))
                        .collect()),
                    MapKind::Generic => {
                        let mut index = engine.index_snapshot();
                        Ok(leaf
                            .entries()
                            .iter()
                            .filter_map(|(_, v)| value_digest_32(v))
                            .filter(|d| index.has(d))
                            .map(|d| (d, WalkTag::UntypedRoot))
                            .collect())
                    }
                },
            }
        }
        b"SRR1" => {
            let recipe = match Recipe::decode(data) {
                Ok(r) => r,
                Err(_) if tag == WalkTag::UntypedRoot => return Ok(Vec::new()),
                Err(e) => return Err(e),
            };
            let mut out = Vec::new();
            for seg in recipe.segments() {
                match seg {
                    crate::recipe::RecipeSegment::Chunk { digest: cd, .. }
                    | crate::recipe::RecipeSegment::Slice { digest: cd, .. } => {
                        out.push((*cd, WalkTag::LeafBlob));
                    }
                    crate::recipe::RecipeSegment::Span { digest: sd, .. } => {
                        out.push((*sd, WalkTag::Recipe));
                    }
                    crate::recipe::RecipeSegment::Literal { .. }
                    | crate::recipe::RecipeSegment::Hole { .. } => {}
                }
            }
            Ok(out)
        }
        b"SRA1" => {
            let ann = match Annotation::decode(data) {
                Ok(a) => a,
                Err(_) if tag == WalkTag::UntypedRoot => return Ok(Vec::new()),
                Err(e) => return Err(e),
            };
            Ok(vec![(*ann.target(), WalkTag::UntypedRoot)])
        }
        _ => Ok(Vec::new()),
    }
}

enum ParsedBaseDir {
    Flat(BTreeMap<String, TreeEntry>),
    Prolly([u8; DIGEST_SIZE]),
}

impl ParsedBaseDir {
    fn load(engine: &ObjectEngine, dir_digest: [u8; DIGEST_SIZE]) -> Result<Self> {
        let raw = engine.get_local(&dir_digest)?;
        if is_flat_tree_bytes(&raw) {
            let tree = Tree::decode(&raw, Profile::Permissive)?;
            let mut map = BTreeMap::new();
            for e in tree.entries() {
                map.insert(e.name().to_owned(), e.clone());
            }
            Ok(Self::Flat(map))
        } else {
            Ok(Self::Prolly(dir_digest))
        }
    }

    fn lookup_entry(&self, engine: &ObjectEngine, name: &str) -> Result<Option<TreeEntry>> {
        match self {
            Self::Flat(map) => Ok(map.get(name).cloned()),
            Self::Prolly(root) => {
                let bs = ReadOnlyLocalBlockStore::new(engine);
                let Some(val) = prolly_get(&bs, root, name.as_bytes())? else {
                    return Ok(None);
                };
                let raw_v = livery_cbor::encode(&val).expect("decoded prolly value re-encodes");
                Ok(Some(TreeEntry::decode_prolly_entry(
                    name.as_bytes(),
                    &raw_v,
                    Profile::Permissive,
                )?))
            }
        }
    }

    /// Check in `O(log N)` spine reads whether an `SRP1` block digest `target_block`
    /// covering `max_key` already exists inside this `SRP1` base directory.
    fn contains_prolly_block(
        &self,
        engine: &ObjectEngine,
        target_block: &[u8; DIGEST_SIZE],
        max_key: &[u8],
    ) -> Result<bool> {
        let Self::Prolly(root) = self else {
            return Ok(false);
        };
        if root == target_block {
            return Ok(true);
        }
        let mut cur = *root;
        let mut above: Option<u8> = None;
        loop {
            let raw = engine.get_local(&cur)?;
            match decode_prolly_node(&raw)? {
                ProllyNode::Leaf(_) => return Ok(false),
                ProllyNode::Internal(internal) => {
                    if above.is_some_and(|level| internal.level() >= level) {
                        return Err(StoreError::format(
                            FormatErrorKind::InvalidFormat,
                            format!("prolly child {} is not below its parent", hex_encode(&cur)),
                        ));
                    }
                    above = Some(internal.level());
                    let pos = internal
                        .children()
                        .partition_point(|c| c.max_key() < max_key);
                    if pos >= internal.children().len() {
                        return Ok(false);
                    }
                    let next = *internal.children()[pos].child();
                    if &next == target_block {
                        return Ok(true);
                    }
                    cur = next;
                }
            }
        }
    }
}

/// One step of collecting what a peer is missing. Steps wait on a heap stack, so the depth
/// of a tree never reaches the thread's stack.
enum CollectStep {
    /// Collect a directory, leaving out what the base directories of the same path hold.
    Directory {
        target: [u8; DIGEST_SIZE],
        bases: Vec<[u8; DIGEST_SIZE]>,
    },
    /// Collect a node of a large directory. `max_key` is `None` for its root.
    LargeNode {
        digest: [u8; DIGEST_SIZE],
        max_key: Option<Vec<u8>>,
        bases: Rc<Vec<ParsedBaseDir>>,
    },
    Entry(TreeEntry, Rc<Vec<ParsedBaseDir>>),
    Closure([u8; DIGEST_SIZE], WalkTag),
    /// Everything below this block is collected.
    Emit([u8; DIGEST_SIZE]),
}

struct FrontierCollector<'a> {
    engine: &'a ObjectEngine,
    emitted: HashSet<[u8; DIGEST_SIZE]>,
    order: Vec<[u8; DIGEST_SIZE]>,
    delta_bases: BTreeMap<[u8; DIGEST_SIZE], [u8; DIGEST_SIZE]>,
}

impl<'a> FrontierCollector<'a> {
    fn with_known_have(engine: &'a ObjectEngine, known_have: HashSet<[u8; DIGEST_SIZE]>) -> Self {
        Self {
            engine,
            emitted: known_have,
            order: Vec::new(),
            delta_bases: BTreeMap::new(),
        }
    }

    /// Emit full post-order closure of an object according to `root_tag`.
    fn emit_object_closure(&mut self, root: [u8; DIGEST_SIZE], root_tag: WalkTag) -> Result<()> {
        if self.emitted.contains(&root) {
            return Ok(());
        }
        if root_tag == WalkTag::LeafBlob {
            let _ = self.engine.get_local(&root)?;
            self.emitted.insert(root);
            self.order.push(root);
            return Ok(());
        }
        let mut visiting = HashSet::new();
        let mut stack = vec![(root, root_tag, false)];
        while let Some((digest, tag, expanded)) = stack.pop() {
            if expanded {
                self.emitted.insert(digest);
                self.order.push(digest);
                continue;
            }
            if self.emitted.contains(&digest) || !visiting.insert(digest) {
                continue;
            }
            let data = self.engine.get(&digest, None)?;
            stack.push((digest, tag, true));
            for (child, child_tag) in child_digests_tagged(self.engine, &digest, tag, &data)?
                .into_iter()
                .rev()
            {
                if !self.emitted.contains(&child) && !visiting.contains(&child) {
                    stack.push((child, child_tag, false));
                }
            }
        }
        Ok(())
    }

    /// Push the steps that collect what `entry` names, unless a base has the same entry.
    fn process_directory_entry(
        &mut self,
        entry: &TreeEntry,
        loaded_bases: &[ParsedBaseDir],
        steps: &mut Vec<CollectStep>,
    ) -> Result<()> {
        let mut matched_exact = false;
        let mut base_subdirs = Vec::new();
        let mut base_blob_digest: Option<[u8; DIGEST_SIZE]> = None;

        for bd in loaded_bases {
            if let Some(old_entry) = bd.lookup_entry(self.engine, entry.name())? {
                if &old_entry == entry {
                    matched_exact = true;
                    break;
                }
                if is_dir_kind(old_entry.kind())
                    && let Some(od) = old_entry.digest()
                    && !base_subdirs.contains(od)
                {
                    base_subdirs.push(*od);
                } else if matches!(old_entry.kind(), EntryKind::Blob | EntryKind::Executable)
                    && base_blob_digest.is_none()
                    && let Some(od) = old_entry.digest()
                {
                    base_blob_digest = Some(*od);
                }
            }
        }
        if matched_exact {
            return Ok(());
        }

        match entry.kind() {
            EntryKind::Tree | EntryKind::LargeDir => {
                steps.push(CollectStep::Directory {
                    target: *entry.digest().expect("sized directory digest"),
                    bases: base_subdirs,
                });
            }
            EntryKind::Blob | EntryKind::Executable => {
                let new_d = *entry.digest().expect("sized blob digest");
                if let Some(old_d) = base_blob_digest
                    && old_d != new_d
                {
                    self.delta_bases.entry(new_d).or_insert(old_d);
                }
                steps.push(CollectStep::Closure(new_d, WalkTag::LeafBlob));
            }
            EntryKind::ChunkedBlob | EntryKind::ChunkedExecutable => {
                let rec_d = *entry.digest().expect("sized chunked recipe digest");
                steps.push(CollectStep::Closure(rec_d, WalkTag::Recipe));
            }
            EntryKind::Version => {
                let ver_d = *entry.digest().expect("sized version digest");
                steps.push(CollectStep::Closure(ver_d, WalkTag::Version));
            }
            EntryKind::Conflict => {
                for term in entry.removes().iter().chain(entry.adds()).rev() {
                    let Some(&target) = term.digest() else {
                        continue;
                    };
                    steps.push(match term.kind() {
                        kind if is_dir_kind(kind) => CollectStep::Directory {
                            target,
                            bases: Vec::new(),
                        },
                        EntryKind::Blob | EntryKind::Executable => {
                            CollectStep::Closure(target, WalkTag::LeafBlob)
                        }
                        kind if kind.is_chunked() => CollectStep::Closure(target, WalkTag::Recipe),
                        _ => CollectStep::Closure(target, WalkTag::Version),
                    });
                }
            }
            EntryKind::Symlink
            | EntryKind::Fifo
            | EntryKind::CharDev
            | EntryKind::BlockDev
            | EntryKind::Socket
            | EntryKind::Whiteout => {}
        }
        Ok(())
    }

    /// Push the steps that collect one node of a large directory.
    fn open_large_node(
        &mut self,
        digest: [u8; DIGEST_SIZE],
        max_key: Option<Vec<u8>>,
        bases: Rc<Vec<ParsedBaseDir>>,
        steps: &mut Vec<CollectStep>,
    ) -> Result<()> {
        let in_bases = |key: &[u8]| -> Result<bool> {
            for base in bases.iter() {
                if base.contains_prolly_block(self.engine, &digest, key)? {
                    return Ok(true);
                }
            }
            Ok(false)
        };
        if let Some(key) = &max_key
            && in_bases(key)?
        {
            return Ok(());
        }
        let raw = self.engine.get(&digest, None)?;
        match decode_prolly_node(&raw)? {
            ProllyNode::Internal(internal) => {
                steps.push(CollectStep::Emit(digest));
                steps.extend(internal.children().iter().rev().map(|child| {
                    CollectStep::LargeNode {
                        digest: *child.child(),
                        max_key: Some(child.max_key().to_vec()),
                        bases: Rc::clone(&bases),
                    }
                }));
            }
            ProllyNode::Leaf(leaf) => {
                if max_key.is_none()
                    && let Some((last, _)) = leaf.entries().last()
                    && in_bases(last)?
                {
                    return Ok(());
                }
                steps.push(CollectStep::Emit(digest));
                for (k, v) in leaf.entries().iter().rev() {
                    let raw_v = livery_cbor::encode(v).expect("decoded prolly value re-encodes");
                    let entry = TreeEntry::decode_prolly_entry(k, &raw_v, Profile::Permissive)?;
                    steps.push(CollectStep::Entry(entry, Rc::clone(&bases)));
                }
            }
        }
        Ok(())
    }

    /// Multi-parent lockstep tree-spine diff emitting only changed directory blocks and
    /// leaf closures in strict post-order (children before parents).
    fn emit_dir_diff(
        &mut self,
        target_dir: [u8; DIGEST_SIZE],
        base_dirs: &[[u8; DIGEST_SIZE]],
    ) -> Result<()> {
        let mut steps = vec![CollectStep::Directory {
            target: target_dir,
            bases: base_dirs.to_vec(),
        }];
        while let Some(step) = steps.pop() {
            match step {
                CollectStep::Directory { target, bases } => {
                    if self.emitted.contains(&target) || bases.contains(&target) {
                        continue;
                    }
                    let mut loaded = Vec::with_capacity(bases.len());
                    for base in bases {
                        if self.engine.has_local(&base) {
                            loaded.push(ParsedBaseDir::load(self.engine, base)?);
                        }
                    }
                    let loaded = Rc::new(loaded);
                    let raw = self.engine.get(&target, None)?;
                    if is_flat_tree_bytes(&raw) {
                        let tree = Tree::decode(&raw, Profile::Permissive)?;
                        steps.push(CollectStep::Emit(target));
                        steps.extend(
                            tree.entries()
                                .iter()
                                .rev()
                                .map(|e| CollectStep::Entry(e.clone(), Rc::clone(&loaded))),
                        );
                    } else {
                        self.open_large_node(target, None, loaded, &mut steps)?;
                    }
                }
                CollectStep::LargeNode {
                    digest,
                    max_key,
                    bases,
                } => {
                    if !self.emitted.contains(&digest) {
                        self.open_large_node(digest, max_key, bases, &mut steps)?;
                    }
                }
                CollectStep::Entry(entry, bases) => {
                    self.process_directory_entry(&entry, &bases, &mut steps)?;
                }
                CollectStep::Closure(digest, tag) => self.emit_object_closure(digest, tag)?,
                CollectStep::Emit(digest) => {
                    self.emitted.insert(digest);
                    self.order.push(digest);
                }
            }
        }
        Ok(())
    }
}

fn missing_objects_dfs(
    engine: &ObjectEngine,
    want_roots: &[[u8; DIGEST_SIZE]],
    have_roots: &[[u8; DIGEST_SIZE]],
) -> Result<Vec<[u8; DIGEST_SIZE]>> {
    let mut index = engine.index_snapshot();
    let present_have: Vec<([u8; DIGEST_SIZE], WalkTag)> = have_roots
        .iter()
        .copied()
        .filter(|d| index.has(d))
        .map(|d| (d, WalkTag::UntypedRoot))
        .collect();

    let have: HashSet<[u8; DIGEST_SIZE]> = if present_have.is_empty() {
        HashSet::new()
    } else {
        let (walked, _) = walk_reachable(engine, &present_have, &BTreeSet::new(), None, true)?;
        walked.into_iter().filter(|d| index.has(d)).collect()
    };

    let mut seen: HashSet<[u8; DIGEST_SIZE]> = HashSet::new();
    let mut order: Vec<[u8; DIGEST_SIZE]> = Vec::new();
    let mut stack: Vec<([u8; DIGEST_SIZE], WalkTag, bool)> = want_roots
        .iter()
        .rev()
        .map(|&r| (r, WalkTag::UntypedRoot, false))
        .collect();

    while let Some((digest, tag, expanded)) = stack.pop() {
        if expanded {
            order.push(digest);
            continue;
        }
        if have.contains(&digest) || !seen.insert(digest) {
            continue;
        }
        let data = engine.get(&digest, None)?;
        stack.push((digest, tag, true));
        let children = child_digests_tagged(engine, &digest, tag, &data)?;
        for (child, child_tag) in children.into_iter().rev() {
            if !have.contains(&child) && !seen.contains(&child) {
                stack.push((child, child_tag, false));
            }
        }
    }
    Ok(order)
}

type DeltaBaseMap = BTreeMap<[u8; DIGEST_SIZE], [u8; DIGEST_SIZE]>;

fn discover_missing_and_deltas(
    engine: &ObjectEngine,
    want_roots: &[[u8; DIGEST_SIZE]],
    have_roots: &[[u8; DIGEST_SIZE]],
) -> Result<(Vec<[u8; DIGEST_SIZE]>, DeltaBaseMap)> {
    if let Some(frontier) = compute_dag_frontier_delta(engine, want_roots, have_roots)? {
        let mut collector = FrontierCollector::with_known_have(engine, frontier.known_have);
        for (ver_digest, ver_tree, base_trees) in frontier.wanted_commits {
            let ver_raw = engine.get(&ver_digest, None)?;
            let ver = Version::decode(&ver_raw)?;
            collector.emit_dir_diff(ver_tree, &base_trees)?;
            for att_d in ver.attachments().values() {
                collector.emit_object_closure(*att_d, WalkTag::UntypedRoot)?;
            }
            if let Some(rcpt_d) = ver.receipt() {
                collector.emit_object_closure(*rcpt_d, WalkTag::UntypedRoot)?;
            }
            collector.emitted.insert(ver_digest);
            collector.order.push(ver_digest);
        }
        return Ok((collector.order, collector.delta_bases));
    }

    let order = missing_objects_dfs(engine, want_roots, have_roots)?;
    Ok((order, BTreeMap::new()))
}

/// Return digests reachable from `want_roots` minus those reachable from locally present
/// `have_roots`, ordered in deterministic post-order (children before parents).
///
/// When `want_roots` are indexed `SRV1` versions in `index/dag`, uses a two-color
/// (`WANT` / `HAVE`) generation-ordered max-heap frontier walk paired with multi-parent
/// lockstep tree-spine diffing (`O(k log N)`), never walking `have_roots` back to commit 0.
pub(crate) fn missing_objects(
    engine: &ObjectEngine,
    want_roots: &[[u8; DIGEST_SIZE]],
    have_roots: &[[u8; DIGEST_SIZE]],
) -> Result<Vec<[u8; DIGEST_SIZE]>> {
    let (order, _) = discover_missing_and_deltas(engine, want_roots, have_roots)?;
    Ok(order)
}

/// Refuse an object that is too large for a pack entry.
fn check_export_size(
    digest: &[u8; DIGEST_SIZE],
    plain_len: u64,
    max_entry_bytes: u64,
) -> Result<()> {
    if plain_len > max_entry_bytes {
        return Err(StoreError::format(
            FormatErrorKind::OutOfRange,
            format!(
                "cannot export object {} of {plain_len} bytes: a pack entry holds at most \
                 {max_entry_bytes} bytes (StoreOptions::max_pack_entry_bytes)",
                hex_encode(digest)
            ),
        ));
    }
    Ok(())
}

/// Export a `.pack` stream containing the post-order closure of `want_roots` minus
/// `have_roots` according to `opts`.
///
/// An object above the store's `max_pack_entry_bytes` is refused with `out_of_range`,
/// because a receiver with the same limit refuses the whole pack.
pub(crate) fn export_pack(
    engine: &Arc<ObjectEngine>,
    want_roots: &[[u8; DIGEST_SIZE]],
    have_roots: &[[u8; DIGEST_SIZE]],
    opts: &ExportOptions,
) -> Result<Vec<u8>> {
    let (missing, raw_delta_bases) = discover_missing_and_deltas(engine, want_roots, have_roots)?;
    // Cap intra-pack delta chains to `MAX_PACK_REF_DEPTH - 1` (`15`) so even when the
    // chain's root deltas against an external `HAVE` base (`+1` hop), total chain depth on
    // decode never exceeds `MAX_PACK_REF_DEPTH` (`16`).
    let delta_bases = if opts.thin {
        sanitize_delta_pairs(&raw_delta_bases, MAX_PACK_REF_DEPTH - 1)
    } else {
        BTreeMap::new()
    };
    #[cfg(not(feature = "zstd"))]
    let _ = &delta_bases;

    let policy = engine.policy();
    let max_entry_bytes = engine.max_pack_entry_bytes();
    #[cfg(feature = "zstd")]
    let max_base_bytes = opts.max_delta_base_bytes.min(max_entry_bytes);
    let mut entries = Vec::with_capacity(missing.len());

    for digest in missing {
        // The index knows the size of most objects before they are read.
        if let Some((rec, _)) = engine.lookup_midx(&digest) {
            check_export_size(&digest, rec.plain_size(), max_entry_bytes)?;
        }
        let data = engine.get(&digest, None)?;
        let plain_len = data.len() as u64;
        check_export_size(&digest, plain_len, max_entry_bytes)?;
        let kind_hint = lookup_export_kind_hint(engine, &digest, &data);

        #[cfg(feature = "zstd")]
        if opts.thin
            && let Some(&base_d) = delta_bases.get(&digest)
            && engine.has_local(&base_d)
            && let Ok(base_reader) = engine.open_object(&base_d)
            && base_reader.len() <= max_base_bytes
            && let Ok(base_bytes) = engine.get_local(&base_d)
            && let Ok(delta_payload) = compress_zstd_delta(&data, &base_bytes, policy.zstd_level())
        {
            let savings_ok = plain_len > 0
                && (delta_payload.len() as u64) < plain_len
                && (plain_len - delta_payload.len() as u64).saturating_mul(100)
                    >= plain_len.saturating_mul(u64::from(policy.min_savings_pct()));
            if savings_ok {
                entries.push(PackInputEntry::new(
                    digest,
                    delta_payload,
                    plain_len,
                    kind_hint,
                    Encoding::ZstdDelta,
                    Some(base_d),
                    0,
                )?);
                continue;
            }
        }

        let (encoding, payload) =
            compress_with_bypass(&data, policy.zstd_level(), policy.min_savings_pct())?;
        entries.push(PackInputEntry::new(
            digest, payload, plain_len, kind_hint, encoding, None, 0,
        )?);
    }

    if opts.thin {
        let (pack_bytes, _rows, _digest) =
            build_wire_pack_with_rows(&entries, PACK_FLAG_THIN, engine.algorithm())?;
        Ok(pack_bytes)
    } else {
        let (pack_bytes, _idx_bytes, _pack_digest) =
            build_pack_and_idx(&entries, engine.algorithm())?;
        Ok(pack_bytes)
    }
}

/// Import a pack by staging each of its entries, labelled by what its bytes are.
fn import_entries(
    store: &Store,
    pack_bytes: &[u8],
    resolver: ExternalBaseResolver<'_>,
) -> Result<ImportReport> {
    let engine = store.engine();
    let mut batch = WriteBatch::new(store)?;
    let mut imported = 0usize;
    stream_wire_pack(
        pack_bytes,
        store.algorithm(),
        engine.max_pack_entry_bytes(),
        Some(resolver),
        |entry| {
            if engine.is_erased(&entry.digest) {
                return Err(StoreError::ErasedObject {
                    message: format!("cannot import erased object {}", hex_encode(&entry.digest)),
                });
            }
            if entry.kind_hint == KIND_HINT_STRUCTURED {
                validate_structured_strict(&entry.plain)?;
            }
            let kind_hint = kind_hint_of(&entry.plain);
            let _ = batch.put_raw(&entry.plain, Some(&entry.digest), kind_hint)?;
            if kind_hint == KIND_HINT_STRUCTURED
                && let Ok(recipe) = Recipe::decode(&entry.plain)
            {
                batch.pack_chunks(&recipe)?;
            }
            imported += 1;
            Ok(())
        },
    )?;
    let pack_names = if imported == 0 {
        Vec::new()
    } else {
        batch.seal_staged_objects()?
    };
    Ok(ImportReport {
        imported,
        pack_name: pack_names.into_iter().next(),
    })
}

/// Verify end-to-end and import a self-contained (`flags == 0`) or wire-only thin
/// (`flags == PACK_FLAG_THIN`) `.pack` payload into `store` with bounded streaming memory.
///
/// Thin packs resolve external `ref_digest` delta bases from `store` (failing closed with
/// [`StoreError::MissingObject`] if absent or [`StoreError::ErasedObject`] if tombstoned)
/// and thicken on landing via [`WriteBatch`].
pub(crate) fn import_pack(store: &Store, pack_bytes: &[u8]) -> Result<ImportReport> {
    let engine = store.engine();
    let alg = store.algorithm();
    let max_entry_bytes = engine.max_pack_entry_bytes();
    let is_thin = pack_bytes.len() >= 10
        && u16::from_be_bytes([pack_bytes[8], pack_bytes[9]]) == PACK_FLAG_THIN;

    let mut resolver = |ref_d: &[u8; DIGEST_SIZE]| -> Result<Vec<u8>> {
        if engine.is_erased(ref_d) {
            return Err(StoreError::ErasedObject {
                message: format!("pack references erased base object {}", hex_encode(ref_d)),
            });
        }
        if !engine.has_local(ref_d) {
            return Err(StoreError::MissingObject {
                message: format!(
                    "thin pack references absent base object {}",
                    hex_encode(ref_d)
                ),
            });
        }
        let base_len = engine.open_object(ref_d)?.len();
        if base_len > max_entry_bytes {
            return Err(StoreError::format(
                FormatErrorKind::OutOfRange,
                format!(
                    "thin pack base {} of {base_len} bytes exceeds maximum {max_entry_bytes} bytes",
                    hex_encode(ref_d)
                ),
            ));
        }
        engine.get_local(ref_d)
    };

    if is_thin {
        return import_entries(store, pack_bytes, &mut resolver);
    }

    let mut lease_batch = WriteBatch::new(store)?;
    let mut mislabelled = false;
    let mut new_versions = Vec::new();
    let mut hints_by_digest: HashMap<[u8; DIGEST_SIZE], u8> = HashMap::new();
    let mut imported = 0usize;

    let summary_res = stream_wire_pack(
        pack_bytes,
        alg,
        max_entry_bytes,
        Some(&mut resolver),
        |entry| {
            if engine.is_erased(&entry.digest) {
                return Err(StoreError::ErasedObject {
                    message: format!("cannot import erased object {}", hex_encode(&entry.digest)),
                });
            }
            if entry.kind_hint == KIND_HINT_STRUCTURED {
                validate_structured_strict(&entry.plain)?;
                if entry.plain.starts_with(b"\x86\x44SRV1")
                    && let Ok(ver) = Version::decode(&entry.plain)
                {
                    new_versions.push((entry.digest, ver));
                }
            }
            mislabelled |= entry.kind_hint != kind_hint_of(&entry.plain);
            hints_by_digest.insert(entry.digest, entry.kind_hint);
            lease_batch.record_root_raw(entry.digest)?;
            imported += 1;
            Ok(())
        },
    );
    let summary = match summary_res {
        Ok(s) => s,
        Err(err) => {
            lease_batch.cleanup_lease_and_staging();
            return Err(err);
        }
    };

    if mislabelled {
        // This path stores the pack as it came, labels included, so write the entries again.
        lease_batch.cleanup_lease_and_staging();
        return import_entries(store, pack_bytes, &mut resolver);
    }

    if imported == 0 {
        lease_batch.cleanup_lease_and_staging();
        return Ok(ImportReport {
            imported: 0,
            pack_name: None,
        });
    }

    let idx_bytes = build_idx_for_decoded_pack(summary.idx_rows, summary.pack_digest, alg)?;
    let idx = decode_idx(&idx_bytes, alg)?;
    let rows: Vec<_> = idx
        .iter()
        .map(|r| (r, hints_by_digest.get(&r.digest).copied().unwrap_or(0)))
        .collect();

    let stem = hex_encode(&summary.pack_digest);
    let pack_name = format!("{stem}.pack");
    let idx_name = format!("{stem}.idx");

    let seal_guard = match engine.acquire_seal_lock() {
        Ok(g) => g,
        Err(err) => {
            lease_batch.cleanup_lease_and_staging();
            return Err(err);
        }
    };
    let res = (|| -> Result<()> {
        for (row, _) in &rows {
            if engine.is_erased(&row.digest) {
                return Err(StoreError::ErasedObject {
                    message: format!("cannot import erased object {}", hex_encode(&row.digest)),
                });
            }
        }
        engine
            .tier()
            .put(&format!("objects/pack/{pack_name}"), pack_bytes, true, None)?;
        engine
            .tier()
            .put(&format!("objects/pack/{idx_name}"), &idx_bytes, true, None)?;
        let sealed = NewSealedPack {
            pack_name: pack_name.clone(),
            entries: rows,
        };
        engine.record_published_in_index_locked(
            &[sealed],
            &[],
            &BTreeSet::new(),
            &BTreeSet::new(),
            &new_versions,
            false,
        )
    })();
    seal_guard.release();
    lease_batch.cleanup_lease_and_staging();
    res?;

    Ok(ImportReport {
        imported,
        pack_name: Some(pack_name),
    })
}
