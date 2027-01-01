//! Structural diff over flat (`SRT1`) and prolly (`SRP1`) directory trees.
//!
//! Trees come from other machines, so every walk keeps its open directories on the heap,
//! refuses a nesting deeper than [`MAX_TREE_DEPTH`], and remembers directories that have
//! nothing to report, since a small set of objects can name one directory many times.

use std::cmp::Ordering;
use std::collections::{BTreeSet, HashSet};

use crate::annotation::{Annotation, resolve_annotation_claims, validate_prefix};
use crate::digest::DIGEST_SIZE;
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;
use crate::objects::ObjectEngine;
use crate::prolly::{MapKind, decode_prolly_node};
use crate::prolly_map::{BlockStore, DiffKind, ReadOnlyBlockStore, iter_directory, prolly_diff};
use crate::tree::{EntryKind, TreeEntry};

/// Deepest directory nesting that a walk over a tree follows. The root has depth `0`.
pub(crate) const MAX_TREE_DEPTH: usize = 1024;

/// Refuse a directory nested deeper than [`MAX_TREE_DEPTH`].
pub(crate) fn check_tree_depth(depth: usize) -> Result<()> {
    if depth > MAX_TREE_DEPTH {
        return Err(StoreError::format(
            FormatErrorKind::MaxDepth,
            format!("directory tree nests more than {MAX_TREE_DEPTH} levels"),
        ));
    }
    Ok(())
}

pub(crate) fn is_dir_kind(kind: EntryKind) -> bool {
    matches!(kind, EntryKind::Tree | EntryKind::LargeDir)
}

/// Validate, deduplicate, prune nested children, and UTF-8-sort sparse checkout path
/// prefixes.
pub(crate) fn normalize_sparse_paths(paths: Option<&[String]>) -> Result<Vec<String>> {
    let Some(list) = paths else {
        return Ok(Vec::new());
    };
    if list.is_empty() {
        return Err(StoreError::format(
            FormatErrorKind::InvalidPath,
            "sparse paths must not be empty; pass None for a full view",
        ));
    }
    let mut unique = BTreeSet::new();
    for item in list {
        if item.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::InvalidPath,
                "sparse path entry must be a non-empty relative path",
            ));
        }
        validate_prefix(item)?;
        unique.insert(item.clone());
    }
    let mut out: Vec<String> = Vec::with_capacity(unique.len());
    for item in unique {
        if out.iter().any(|parent| {
            item.len() > parent.len()
                && item.starts_with(parent.as_str())
                && item.as_bytes()[parent.len()] == b'/'
        }) {
            continue;
        }
        out.push(item);
    }
    Ok(out)
}

pub(crate) fn matches_sparse_target(rel_raw: &str, norm_paths: &[String]) -> bool {
    norm_paths.iter().any(|p| {
        rel_raw == p
            || (rel_raw.len() > p.len()
                && rel_raw.starts_with(p.as_str())
                && rel_raw.as_bytes()[p.len()] == b'/')
    })
}

pub(crate) fn is_sparse_ancestor(rel_raw: &str, norm_paths: &[String]) -> bool {
    norm_paths.iter().any(|p| {
        p.len() > rel_raw.len() && p.starts_with(rel_raw) && p.as_bytes()[rel_raw.len()] == b'/'
    })
}

/// What [`Store::diff_trees`](crate::Store::diff_trees) reports.
///
/// The default reports every difference.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct DiffOptions {
    /// Report only these paths and what is below them. `None` reports all paths.
    pub paths: Option<Vec<String>>,
    /// Fail with the code `too_many_entries` when there are more differences than this.
    ///
    /// Trees share directories, so 20 small objects can name 262,144 files. Set a limit for
    /// trees that come from someone else.
    pub max_entries: Option<usize>,
}

/// One recursive path-level difference between two directory trees.
#[derive(Clone, Debug, PartialEq, Eq)]
#[non_exhaustive]
pub struct TreeDiffEntry {
    /// Slash-separated logical path relative to the tree root.
    pub path: String,
    /// Change classification (`Added`, `Removed`, or `Modified`).
    pub kind: DiffKind,
    /// Previous entry (`None` when `Added`).
    pub old: Option<TreeEntry>,
    /// New entry (`None` when `Removed`).
    pub new: Option<TreeEntry>,
}

fn is_prolly_directory(adapter: &dyn BlockStore, root_digest: &[u8; DIGEST_SIZE]) -> Result<bool> {
    let raw = adapter.get_block(root_digest)?;
    if raw.starts_with(b"\x84\x44SRT1") {
        return Ok(false);
    }
    let node = decode_prolly_node(&raw)?;
    if node.map_kind() != MapKind::Directory {
        return Err(StoreError::format(
            FormatErrorKind::InvalidFormat,
            format!(
                "expected prolly directory map_kind {}, got {}",
                MapKind::Directory.to_u8(),
                node.map_kind().to_u8()
            ),
        ));
    }
    Ok(true)
}

/// The entry of one name before and after a change. At least one side is present.
type EntryChange = (Option<TreeEntry>, Option<TreeEntry>);

fn decode_prolly_dir_val(key: &[u8], val: &livery_cbor::Value) -> Result<TreeEntry> {
    let raw = livery_cbor::encode(val).expect("decoded prolly value re-encodes");
    TreeEntry::decode_prolly_entry(key, &raw, Profile::Permissive)
}

/// Return the entries that differ between two directories, in name order.
fn changed_entries(
    adapter: &dyn BlockStore,
    old_root: Option<&[u8; DIGEST_SIZE]>,
    new_root: Option<&[u8; DIGEST_SIZE]>,
) -> Result<Vec<EntryChange>> {
    if let (Some(old), Some(new)) = (old_root, new_root)
        && is_prolly_directory(adapter, old)?
        && is_prolly_directory(adapter, new)?
    {
        let decode = |key: &[u8], val: Option<&livery_cbor::Value>| {
            val.map(|v| decode_prolly_dir_val(key, v)).transpose()
        };
        return prolly_diff(adapter, old, new)?
            .iter()
            .map(|delta| {
                Ok((
                    decode(&delta.key, delta.old_value.as_ref())?,
                    decode(&delta.key, delta.new_value.as_ref())?,
                ))
            })
            .collect();
    }

    let list = |root: Option<&[u8; DIGEST_SIZE]>| {
        root.map_or_else(|| Ok(Vec::new()), |d| iter_directory(adapter, d))
    };
    let mut old = list(old_root)?.into_iter().peekable();
    let mut new = list(new_root)?.into_iter().peekable();
    let mut out = Vec::new();
    loop {
        let order = match (old.peek(), new.peek()) {
            (None, None) => return Ok(out),
            (Some(_), None) => Ordering::Less,
            (None, Some(_)) => Ordering::Greater,
            (Some(o), Some(n)) => o.name().as_bytes().cmp(n.name().as_bytes()),
        };
        let change = match order {
            Ordering::Less => (old.next(), None),
            Ordering::Greater => (None, new.next()),
            Ordering::Equal => (old.next(), new.next()),
        };
        if change.0 != change.1 {
            out.push(change);
        }
    }
}

/// Receives what a tree diff finds, in no particular order. An error ends the diff.
pub(crate) trait DiffSink {
    /// Take the path of a directory that exists on one side only or differs between the
    /// sides. The root is not reported.
    fn directory(&mut self, path: &str) -> Result<()>;

    /// Take one changed entry that is not a directory.
    fn change(&mut self, entry: TreeDiffEntry) -> Result<()>;

    /// Return how many reports the sink has kept.
    fn kept(&self) -> usize;
}

/// Collects the changed entries, up to a limit.
struct DiffEntries {
    found: Vec<TreeDiffEntry>,
    max_entries: usize,
}

impl DiffSink for DiffEntries {
    fn directory(&mut self, _path: &str) -> Result<()> {
        Ok(())
    }

    fn change(&mut self, entry: TreeDiffEntry) -> Result<()> {
        if self.found.len() == self.max_entries {
            return Err(StoreError::format(
                FormatErrorKind::TooManyEntries,
                format!("trees differ in more than {} entries", self.max_entries),
            ));
        }
        self.found.push(entry);
        Ok(())
    }

    fn kept(&self) -> usize {
        self.found.len()
    }
}

/// The directory of one path before and after a change.
type DirPair = (Option<[u8; DIGEST_SIZE]>, Option<[u8; DIGEST_SIZE]>);

enum DiffStep {
    Visit {
        dirs: DirPair,
        path: String,
        depth: usize,
        /// The sparse paths still select among the entries below. `false` means every entry
        /// below is selected.
        scoped: bool,
    },
    /// Everything below an unscoped pair is done. `kept` is the sink's count before it.
    Close { dirs: DirPair, kept: usize },
}

/// Report every difference between `old_root` and `new_root` that `norm_paths` selects.
///
/// The work follows what the sink keeps: a pair of directories that reports nothing is
/// visited once, however many paths lead to it.
pub(crate) fn walk_tree_diff(
    adapter: &dyn BlockStore,
    old_root: Option<&[u8; DIGEST_SIZE]>,
    new_root: Option<&[u8; DIGEST_SIZE]>,
    norm_paths: &[String],
    sink: &mut dyn DiffSink,
) -> Result<()> {
    if old_root == new_root {
        return Ok(());
    }
    let mut silent: HashSet<DirPair> = HashSet::new();
    let mut stack = vec![DiffStep::Visit {
        dirs: (old_root.copied(), new_root.copied()),
        path: String::new(),
        depth: 0,
        scoped: !norm_paths.is_empty(),
    }];
    while let Some(step) = stack.pop() {
        let (dirs, path, depth, scoped) = match step {
            DiffStep::Close { dirs, kept } => {
                if sink.kept() == kept {
                    silent.insert(dirs);
                }
                continue;
            }
            DiffStep::Visit {
                dirs,
                path,
                depth,
                scoped,
            } => (dirs, path, depth, scoped),
        };
        if !scoped {
            if silent.contains(&dirs) {
                continue;
            }
            stack.push(DiffStep::Close {
                dirs,
                kept: sink.kept(),
            });
        }
        check_tree_depth(depth)?;
        if !path.is_empty() {
            sink.directory(&path)?;
        }
        for (old, new) in changed_entries(adapter, dirs.0.as_ref(), dirs.1.as_ref())? {
            let name = old.as_ref().or(new.as_ref()).map_or("", TreeEntry::name);
            let rel = join_rel_path(&path, name);
            let matched = !scoped || matches_sparse_target(&rel, norm_paths);
            if !matched && !is_sparse_ancestor(&rel, norm_paths) {
                continue;
            }
            let dir_of = |entry: &Option<TreeEntry>| {
                entry
                    .as_ref()
                    .filter(|e| is_dir_kind(e.kind()))
                    .map(|e| *e.digest().expect("directory entry carries digest"))
            };
            let sub_dirs = (dir_of(&old), dir_of(&new));
            let old = old.filter(|_| sub_dirs.0.is_none());
            let new = new.filter(|_| sub_dirs.1.is_none());
            let kind = match (&old, &new) {
                (Some(_), Some(_)) => Some(DiffKind::Modified),
                (Some(_), None) => Some(DiffKind::Removed),
                (None, Some(_)) => Some(DiffKind::Added),
                (None, None) => None,
            };
            if matched && let Some(kind) = kind {
                sink.change(TreeDiffEntry {
                    path: rel.clone(),
                    kind,
                    old,
                    new,
                })?;
            }
            if sub_dirs.0 != sub_dirs.1 {
                stack.push(DiffStep::Visit {
                    dirs: sub_dirs,
                    path: rel,
                    depth: depth + 1,
                    scoped: !matched,
                });
            }
        }
    }
    Ok(())
}

/// Compute the recursive structural diff transforming `old_root` into `new_root` (either
/// may be `None` for an empty tree), skipping identical subtrees in `O(1)` and using
/// [`prolly_diff`] whenever both directories are `SRP1` roots.
pub(crate) fn diff_trees(
    engine: &ObjectEngine,
    old_root: Option<&[u8; DIGEST_SIZE]>,
    new_root: Option<&[u8; DIGEST_SIZE]>,
    options: &DiffOptions,
) -> Result<Vec<TreeDiffEntry>> {
    let norm_paths = normalize_sparse_paths(options.paths.as_deref())?;
    let mut entries = DiffEntries {
        found: Vec::new(),
        max_entries: options.max_entries.unwrap_or(usize::MAX),
    };
    let adapter = ReadOnlyBlockStore::new(engine);
    walk_tree_diff(&adapter, old_root, new_root, &norm_paths, &mut entries)?;
    let mut out = entries.found;
    out.sort_by(|a, b| a.path.as_bytes().cmp(b.path.as_bytes()));
    Ok(out)
}

#[inline]
pub(crate) fn join_rel_path(prefix: &str, name: &str) -> String {
    if prefix.is_empty() {
        name.to_owned()
    } else {
        format!("{prefix}/{name}")
    }
}

/// Fetch only structured directory nodes under `root_digest` (optionally scoped to sparse
/// `paths`), returning the number of distinct directory nodes visited without fetching leaf
/// blobs.
pub(crate) fn prefetch(
    engine: &ObjectEngine,
    root_digest: &[u8; DIGEST_SIZE],
    paths: Option<&[String]>,
) -> Result<usize> {
    let norm_paths = normalize_sparse_paths(paths)?;
    let adapter = ReadOnlyBlockStore::new(engine);
    if norm_paths.is_empty() {
        let mut visited = 0usize;
        let mut stack = vec![*root_digest];
        let mut seen = BTreeSet::new();
        while let Some(cur) = stack.pop() {
            if !seen.insert(cur) {
                continue;
            }
            visited += 1;
            for entry in iter_directory(&adapter, &cur)? {
                if is_dir_kind(entry.kind()) {
                    let d = entry.digest().expect("directory entry carries digest");
                    stack.push(*d);
                }
            }
        }
        return Ok(visited);
    }

    let mut visited = 0usize;
    let mut seen_nodes = BTreeSet::new();
    let mut seen_full = BTreeSet::new();
    let mut work = vec![(*root_digest, String::new(), false)];
    while let Some((cur, rel_prefix, full_subtree)) = work.pop() {
        if full_subtree && !seen_full.insert(cur) {
            continue;
        }
        if seen_nodes.insert(cur) {
            visited += 1;
        }
        for entry in iter_directory(&adapter, &cur)? {
            if !is_dir_kind(entry.kind()) {
                continue;
            }
            let sub_d = entry.digest().expect("directory entry carries digest");
            if full_subtree {
                if !seen_full.contains(sub_d) {
                    work.push((*sub_d, String::new(), true));
                }
            } else {
                let child_rel = join_rel_path(&rel_prefix, entry.name());
                if matches_sparse_target(&child_rel, &norm_paths) {
                    work.push((*sub_d, child_rel, true));
                } else if is_sparse_ancestor(&child_rel, &norm_paths) {
                    work.push((*sub_d, child_rel, false));
                }
            }
        }
    }
    Ok(visited)
}

/// Verify that every file entry (`Blob`, `Executable`, `ChunkedBlob`, `ChunkedExecutable`)
/// under `root_digest` resolves all `required_keys` via `annotation` using `adapter`.
pub(crate) fn check_required_annotations_blocks(
    adapter: &dyn BlockStore,
    root_digest: &[u8; DIGEST_SIZE],
    annotation: &Annotation,
    required_keys: &[String],
) -> Result<()> {
    if annotation.target() != root_digest {
        return Err(StoreError::format(
            FormatErrorKind::InvalidDigest,
            "annotation target digest does not match tree root",
        ));
    }
    if required_keys.is_empty() {
        return Ok(());
    }

    // Claims only gain keys on the way down, so a directory with no rule below it gives
    // every file in it the same keys. Such a directory needs one visit for each answer.
    let mut seen: HashSet<([u8; DIGEST_SIZE], bool)> = HashSet::new();
    let mut stack = vec![(
        iter_directory(adapter, root_digest)?.into_iter(),
        String::new(),
    )];
    while let Some((entries, path)) = stack.last_mut() {
        let Some(entry) = entries.next() else {
            stack.pop();
            continue;
        };
        let rel = join_rel_path(path, entry.name());
        let is_dir = is_dir_kind(entry.kind());
        if !is_dir && !entry.kind().is_file() {
            continue;
        }
        let claims = resolve_annotation_claims(annotation, &rel)?;
        let missing: Vec<&str> = required_keys
            .iter()
            .map(String::as_str)
            .filter(|k| !claims.contains_key(*k))
            .collect();
        if is_dir {
            let sub_dir = entry.digest().expect("directory entry carries digest");
            let has_rule_below = annotation
                .rules()
                .iter()
                .filter_map(|rule| rule.prefix().strip_prefix(rel.as_str()))
                .any(|rest| rest.starts_with('/'));
            if !has_rule_below && !seen.insert((*sub_dir, missing.is_empty())) {
                continue;
            }
            check_tree_depth(stack.len())?;
            stack.push((iter_directory(adapter, sub_dir)?.into_iter(), rel));
        } else if !missing.is_empty() {
            return Err(StoreError::format(
                FormatErrorKind::MissingAnnotation,
                format!(
                    "entry {rel:?} missing required annotation keys: {}",
                    missing.join(", ")
                ),
            ));
        }
    }
    Ok(())
}

pub(crate) fn check_required_annotations(
    engine: &ObjectEngine,
    root_digest: &[u8; DIGEST_SIZE],
    annotation: &Annotation,
    required_keys: &[String],
) -> Result<()> {
    let adapter = ReadOnlyBlockStore::new(engine);
    check_required_annotations_blocks(&adapter, root_digest, annotation, required_keys)
}
