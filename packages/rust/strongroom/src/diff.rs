//! Recursive structural diff over flat (`SRT1`) and prolly (`SRP1`) directory trees.

use std::collections::BTreeSet;

use crate::annotation::{Annotation, resolve_annotation_claims, validate_prefix};
use crate::digest::DIGEST_SIZE;
use crate::error::{FormatErrorKind, Result, StoreError};
use crate::escape::Profile;
use crate::objects::ObjectEngine;
use crate::prolly::{MapKind, decode_prolly_node};
use crate::prolly_map::{
    BlockStore, DiffKind, ReadOnlyBlockStore, ReadOnlyLocalBlockStore, iter_directory, prolly_diff,
};
use crate::tree::{EntryKind, TreeEntry};

pub(crate) fn is_dir_kind(kind: EntryKind) -> bool {
    matches!(kind, EntryKind::Tree | EntryKind::LargeDir)
}

/// Validate, deduplicate, prune nested children, and UTF-8-sort sparse checkout path
/// prefixes.
pub fn normalize_sparse_paths(paths: Option<&[String]>) -> Result<Vec<String>> {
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

/// One recursive path-level difference between two directory trees.
#[derive(Clone, Debug, PartialEq, Eq)]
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

enum DirDelta {
    Added(TreeEntry),
    Removed(TreeEntry),
    Modified(TreeEntry, TreeEntry),
}

fn decode_prolly_dir_val(key: &[u8], val: &livery_cbor::Value) -> Result<TreeEntry> {
    let raw = livery_cbor::encode(val).expect("decoded prolly value re-encodes");
    TreeEntry::decode_prolly_entry(key, &raw, Profile::Permissive)
}

fn dir_deltas(
    adapter: &dyn BlockStore,
    old_root: &[u8; DIGEST_SIZE],
    new_root: &[u8; DIGEST_SIZE],
) -> Result<Vec<(String, DirDelta)>> {
    if is_prolly_directory(adapter, old_root)? && is_prolly_directory(adapter, new_root)? {
        let diffs = prolly_diff(adapter, old_root, new_root)?;
        let mut out = Vec::with_capacity(diffs.len());
        for delta in diffs {
            let item = match delta.kind {
                DiffKind::Added => {
                    let ne = decode_prolly_dir_val(
                        &delta.key,
                        delta.new_value.as_ref().expect("added value"),
                    )?;
                    (ne.name().to_owned(), DirDelta::Added(ne))
                }
                DiffKind::Removed => {
                    let oe = decode_prolly_dir_val(
                        &delta.key,
                        delta.old_value.as_ref().expect("removed value"),
                    )?;
                    (oe.name().to_owned(), DirDelta::Removed(oe))
                }
                DiffKind::Modified => {
                    let oe = decode_prolly_dir_val(
                        &delta.key,
                        delta.old_value.as_ref().expect("modified old value"),
                    )?;
                    let ne = decode_prolly_dir_val(
                        &delta.key,
                        delta.new_value.as_ref().expect("modified new value"),
                    )?;
                    (oe.name().to_owned(), DirDelta::Modified(oe, ne))
                }
            };
            out.push(item);
        }
        return Ok(out);
    }

    let old_list = iter_directory(adapter, old_root)?;
    let new_list = iter_directory(adapter, new_root)?;
    let mut out = Vec::new();
    let mut i = 0usize;
    let mut j = 0usize;
    while i < old_list.len() || j < new_list.len() {
        if i >= old_list.len() {
            let e = &new_list[j];
            out.push((e.name().to_owned(), DirDelta::Added(e.clone())));
            j += 1;
        } else if j >= new_list.len() {
            let e = &old_list[i];
            out.push((e.name().to_owned(), DirDelta::Removed(e.clone())));
            i += 1;
        } else {
            let ok = old_list[i].name().as_bytes();
            let nk = new_list[j].name().as_bytes();
            if ok < nk {
                let e = &old_list[i];
                out.push((e.name().to_owned(), DirDelta::Removed(e.clone())));
                i += 1;
            } else if nk < ok {
                let e = &new_list[j];
                out.push((e.name().to_owned(), DirDelta::Added(e.clone())));
                j += 1;
            } else {
                if old_list[i] != new_list[j] {
                    out.push((
                        old_list[i].name().to_owned(),
                        DirDelta::Modified(old_list[i].clone(), new_list[j].clone()),
                    ));
                }
                i += 1;
                j += 1;
            }
        }
    }
    Ok(out)
}

fn emit_subtree(
    adapter: &dyn BlockStore,
    dir_digest: &[u8; DIGEST_SIZE],
    prefix: &str,
    change_kind: DiffKind,
    filter_sparse: bool,
    norm_paths: &[String],
    out: &mut Vec<TreeDiffEntry>,
) -> Result<()> {
    for entry in iter_directory(adapter, dir_digest)? {
        let rel = if prefix.is_empty() {
            entry.name().to_owned()
        } else {
            format!("{prefix}/{}", entry.name())
        };
        if filter_sparse && !norm_paths.is_empty() {
            let matched = matches_sparse_target(&rel, norm_paths);
            if is_dir_kind(entry.kind()) {
                let ancestor = !matched && is_sparse_ancestor(&rel, norm_paths);
                if !matched && !ancestor {
                    continue;
                }
                let sub_d = entry.digest().expect("sized dir digest");
                emit_subtree(adapter, sub_d, &rel, change_kind, ancestor, norm_paths, out)?;
            } else if matched {
                let (old, new) = if change_kind == DiffKind::Added {
                    (None, Some(entry))
                } else {
                    (Some(entry), None)
                };
                out.push(TreeDiffEntry {
                    path: rel,
                    kind: change_kind,
                    old,
                    new,
                });
            }
            continue;
        }
        if is_dir_kind(entry.kind()) {
            let sub_d = entry.digest().expect("sized dir digest");
            emit_subtree(adapter, sub_d, &rel, change_kind, false, norm_paths, out)?;
        } else {
            let (old, new) = if change_kind == DiffKind::Added {
                (None, Some(entry))
            } else {
                (Some(entry), None)
            };
            out.push(TreeDiffEntry {
                path: rel,
                kind: change_kind,
                old,
                new,
            });
        }
    }
    Ok(())
}

fn walk_pair(
    adapter: &dyn BlockStore,
    old_d: &[u8; DIGEST_SIZE],
    new_d: &[u8; DIGEST_SIZE],
    prefix: &str,
    norm_paths: &[String],
    out: &mut Vec<TreeDiffEntry>,
) -> Result<()> {
    for (name, delta) in dir_deltas(adapter, old_d, new_d)? {
        let rel = if prefix.is_empty() {
            name
        } else {
            format!("{prefix}/{name}")
        };
        let (matched, ancestor) = if !norm_paths.is_empty() {
            let m = matches_sparse_target(&rel, norm_paths);
            let a = !m && is_sparse_ancestor(&rel, norm_paths);
            if !m && !a {
                continue;
            }
            (m, a)
        } else {
            (true, false)
        };

        match delta {
            DirDelta::Added(ne) => {
                if is_dir_kind(ne.kind()) {
                    let sub_d = ne.digest().expect("dir digest");
                    emit_subtree(
                        adapter,
                        sub_d,
                        &rel,
                        DiffKind::Added,
                        ancestor,
                        norm_paths,
                        out,
                    )?;
                } else if matched {
                    out.push(TreeDiffEntry {
                        path: rel,
                        kind: DiffKind::Added,
                        old: None,
                        new: Some(ne),
                    });
                }
            }
            DirDelta::Removed(oe) => {
                if is_dir_kind(oe.kind()) {
                    let sub_d = oe.digest().expect("dir digest");
                    emit_subtree(
                        adapter,
                        sub_d,
                        &rel,
                        DiffKind::Removed,
                        ancestor,
                        norm_paths,
                        out,
                    )?;
                } else if matched {
                    out.push(TreeDiffEntry {
                        path: rel,
                        kind: DiffKind::Removed,
                        old: Some(oe),
                        new: None,
                    });
                }
            }
            DirDelta::Modified(oe, ne) => {
                if is_dir_kind(oe.kind()) && is_dir_kind(ne.kind()) {
                    let od = oe.digest().expect("dir digest");
                    let nd = ne.digest().expect("dir digest");
                    if od != nd {
                        walk_pair(adapter, od, nd, &rel, norm_paths, out)?;
                    }
                } else if is_dir_kind(oe.kind()) {
                    let od = oe.digest().expect("dir digest");
                    emit_subtree(
                        adapter,
                        od,
                        &rel,
                        DiffKind::Removed,
                        ancestor,
                        norm_paths,
                        out,
                    )?;
                    if matched {
                        out.push(TreeDiffEntry {
                            path: rel,
                            kind: DiffKind::Added,
                            old: None,
                            new: Some(ne),
                        });
                    }
                } else if is_dir_kind(ne.kind()) {
                    if matched {
                        out.push(TreeDiffEntry {
                            path: rel.clone(),
                            kind: DiffKind::Removed,
                            old: Some(oe),
                            new: None,
                        });
                    }
                    let nd = ne.digest().expect("dir digest");
                    emit_subtree(
                        adapter,
                        nd,
                        &rel,
                        DiffKind::Added,
                        ancestor,
                        norm_paths,
                        out,
                    )?;
                } else if matched {
                    out.push(TreeDiffEntry {
                        path: rel,
                        kind: DiffKind::Modified,
                        old: Some(oe),
                        new: Some(ne),
                    });
                }
            }
        }
    }
    Ok(())
}

fn diff_trees_with_adapter(
    adapter: &dyn BlockStore,
    old_root: Option<&[u8; DIGEST_SIZE]>,
    new_root: Option<&[u8; DIGEST_SIZE]>,
    paths: Option<&[String]>,
) -> Result<Vec<TreeDiffEntry>> {
    let norm_paths = normalize_sparse_paths(paths)?;
    if old_root.is_some() && old_root == new_root {
        return Ok(Vec::new());
    }
    let mut out = Vec::new();
    match (old_root, new_root) {
        (None, None) => return Ok(Vec::new()),
        (None, Some(nd)) => {
            emit_subtree(
                adapter,
                nd,
                "",
                DiffKind::Added,
                !norm_paths.is_empty(),
                &norm_paths,
                &mut out,
            )?;
        }
        (Some(od), None) => {
            emit_subtree(
                adapter,
                od,
                "",
                DiffKind::Removed,
                !norm_paths.is_empty(),
                &norm_paths,
                &mut out,
            )?;
        }
        (Some(od), Some(nd)) => {
            walk_pair(adapter, od, nd, "", &norm_paths, &mut out)?;
        }
    }
    out.sort_by(|a, b| a.path.as_bytes().cmp(b.path.as_bytes()));
    Ok(out)
}

/// Compute the recursive structural diff transforming `old_root` into `new_root` (either
/// may be `None` for an empty tree), skipping identical subtrees in `O(1)` and using
/// [`prolly_diff`] whenever both directories are `SRP1` roots.
pub(crate) fn diff_trees_scoped(
    engine: &ObjectEngine,
    old_root: Option<&[u8; DIGEST_SIZE]>,
    new_root: Option<&[u8; DIGEST_SIZE]>,
    paths: Option<&[String]>,
) -> Result<Vec<TreeDiffEntry>> {
    let adapter = ReadOnlyBlockStore::new(engine);
    diff_trees_with_adapter(&adapter, old_root, new_root, paths)
}

#[allow(dead_code)]
pub(crate) fn diff_trees(
    engine: &ObjectEngine,
    old_root: Option<&[u8; DIGEST_SIZE]>,
    new_root: Option<&[u8; DIGEST_SIZE]>,
) -> Result<Vec<TreeDiffEntry>> {
    diff_trees_scoped(engine, old_root, new_root, None)
}

/// Compute the recursive structural diff using strictly local objects (never triggering
/// remote source fetches; safe to call under `index/seal.lock`).
pub(crate) fn diff_trees_local(
    engine: &ObjectEngine,
    old_root: Option<&[u8; DIGEST_SIZE]>,
    new_root: Option<&[u8; DIGEST_SIZE]>,
) -> Result<Vec<TreeDiffEntry>> {
    let adapter = ReadOnlyLocalBlockStore::new(engine);
    diff_trees_with_adapter(&adapter, old_root, new_root, None)
}

#[inline]
fn join_rel_path(prefix: &str, name: &str) -> String {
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

    fn walk(
        adapter: &dyn BlockStore,
        dir_digest: &[u8; DIGEST_SIZE],
        rel_prefix: &str,
        annotation: &Annotation,
        required_keys: &[String],
    ) -> Result<()> {
        for entry in iter_directory(adapter, dir_digest)? {
            let rel = join_rel_path(rel_prefix, entry.name());
            if is_dir_kind(entry.kind()) {
                walk(
                    adapter,
                    entry.digest().expect("dir digest"),
                    &rel,
                    annotation,
                    required_keys,
                )?;
            } else if entry.kind().is_file() {
                let claims = resolve_annotation_claims(annotation, &rel)?;
                let missing: Vec<&str> = required_keys
                    .iter()
                    .map(String::as_str)
                    .filter(|k| !claims.contains_key(*k))
                    .collect();
                if !missing.is_empty() {
                    return Err(StoreError::format(
                        FormatErrorKind::MissingAnnotation,
                        format!(
                            "entry {rel:?} missing required annotation keys: {}",
                            missing.join(", ")
                        ),
                    ));
                }
            }
        }
        Ok(())
    }

    walk(adapter, root_digest, "", annotation, required_keys)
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
